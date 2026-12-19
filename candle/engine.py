"""リアルタイム仮想売買（第4段階）。実際の注文は一切出さない。

足の確定ごとに全戦略を独立に判定し、サインが出たら次の約定価格で仮想的に買う。
損切り・トレーリング・時間決済は配信価格で判定する。
"""
from __future__ import annotations

import json

import logging
from dataclasses import replace
from collections import defaultdict, deque
from datetime import datetime, time, timedelta

from .bars import JST, SESSIONS, Bar, in_continuous
from types import SimpleNamespace

from . import discount, forward, fvg, mtf, opening, runbuy, sweep, vabreak
from .flow import FlowDetector, FlowParams, best_quotes
from .market import MarketMonitor
from .patterns import (BOS_STRATEGY, DIP_STRATEGY, EXT_STRATEGY, FLOW_STRATEGY, VA_STRATEGY, FVG_STRATEGIES, OPEN_STRATEGY, RUN_STRATEGY, STRATEGIES, STRATEGY_BY_ID, SWEEP_STRATEGY,
                       WALL_STRATEGIES, Params, contiguous_tail, decline)
from .wall import WallTracker
from .risk import RiskManager
from .settings import TradeSettings
from .squeeze_log import SqueezeLog
from .store import Store
from .trade import Trade, summarize

log = logging.getLogger(__name__)
RUN_STOP = 0.02      # 連の損切り（買値の2%下）。検証の「10分たったら売る＋-2%で損切り」と同じ
# 画面に表示する銘柄情報（すべて配信で受信した値。判定には使わない）
QUOTE_FIELDS = ("CurrentPrice", "PreviousClose", "ChangePreviousClose", "ChangePreviousClosePer",
                "VWAP", "OpeningPrice", "HighPrice", "LowPrice", "TradingVolume", "TradingValue")


class PaperEngine:
    mode = "paper"
    mode_label = "テスト（仮想売買）"

    def __init__(self, store: Store, risk: RiskManager, params: Params | None = None,
                 slippage: float = 0.0005, exit_after: time = time(15, 20), entry_until: time = time(15, 0),
                 enabled: set[str] | None = None, trade_enabled: bool = True,
                 notify=None, notify_ids: set[str] | None = None,
                 settings: TradeSettings | None = None, flow_params: FlowParams | None = None,
                 squeeze_log=None, tape_fetcher=None, market: MarketMonitor | None = None):
        self.store, self.risk = store, risk
        self.settings = settings or TradeSettings(
            per_trade_cap=risk.limits.per_symbol_cap, total_cap=risk.limits.total_cap,
            daily_max_loss=risk.limits.daily_max_loss)
        self.buying_power: float | None = None     # 信用新規可能額（APIから取得した値。無ければ None）
        self.buying_power_note: str = "未取得"
        self.cash_power: float | None = None       # 現物の買付余力（表示だけ）
        self.cash_power_note: str = "未取得"
        self.close_all = False        # 管理画面の「全決済」
        self.close_ids: set[int] = set()   # 管理画面で個別に「決済」を押した取引
        self.last_tick: datetime | None = None   # 最後に株価を受信した時刻（動作確認用）
        self.last_bar: datetime | None = None    # 最後に足が確定した時刻
        self.warnings: dict[str, str] = {}
        self.params = params or Params()
        self.slippage, self.exit_after, self.entry_until = slippage, exit_after, entry_until
        self.strategies = [s for s in STRATEGIES if enabled is None or s.id in enabled]
        ids = {s.id for s in self.strategies}
        wanted = ids | (notify_ids or set())
        # 大口の売り板の観察（約定の向きと出来高の差分が要るので、スクイーズの検出器と一緒に動かす）
        self.walls = WallTracker() if wanted & set(WALL_STRATEGIES.values()) else None
        self.sweep_on = bool(wanted & {SWEEP_STRATEGY, BOS_STRATEGY, EXT_STRATEGY})
        self.sweep_params = sweep.SweepParams()
        self.sweep_seen: set[tuple[str, str]] = set()      # (銘柄, 押し安値の時刻)。同じプールは1回だけ
        self.last_msg: dict[str, dict] = {}                # 銘柄ごとの最新の配信（記録に板などを残すため）
        # 寄り付き後の押し目買い（厚い買い板を背に、数ティック上を狙う）。通知と記録のみ
        self.opening = opening.OpenTracker() if OPEN_STRATEGY in wanted else None
        self.prev_days: dict[str, dict] = {}
        # バリューエリア上抜け（15分足）。前日の足・最後に判定した15分足・結果を見ている検知
        self.va_on = VA_STRATEGY in wanted
        self.va_params = vabreak.VaParams()
        self.prev_bars: dict[str, list[Bar]] = {}
        self._va_bucket: dict[str, datetime] = {}
        self.va_active: list[dict] = []
        self._va_done: set = set()
        self.pocs: dict[str, list[dict]] = {}   # 銘柄ごとの、過去の日のPOC
        self._range_stats: dict[str, tuple] = {}
        self._reached: set = set()          # その日に届いた外部流動性（同じ線では1回だけ知らせる）
        self.bias: dict[str, dict] = {}     # 銘柄ごとの目線（当日、最後にタッチした流動性から決める）
        self.hourly_past: dict[str, list[Bar]] = {}
        self.daily: dict[str, list[Bar]] = {}        # 過去の日足（取り込んだ過去データ。遠い高値・安値を見る）
        self._own_past: dict[str, list[Bar]] = {}
        self._history_ref: dict[str, str] = {}
        self.last_day: dict[str, list[Bar]] = {}     # 当日の足が無いときに表示する、直近の営業日の足
        self._hourly_ext: dict[str, tuple] = {}
        self._frames: dict[str, tuple] = {}
        self.open_active: list[dict] = []                  # 目標・損切りのどちらに先に届くかを見ている検知
        self.dip_params = discount.DipParams()
        self.runs = runbuy.RunTracker()      # 連（買い連続型）。テスト売買と本番で売買する
        try:
            self.forward = forward.ForwardLog(store)   # これからのデータで確かめる（鈍）。記録だけ
        except Exception as e:
            log.warning("前向きの検証の記録を始められませんでした: %s", e)
            self.forward = None
        self.predictor = None                # 配信で予測して照合する（記録だけ）。app が用意する
        self.run_wait: dict[str, list[tuple[datetime, datetime, float]]] = defaultdict(list)   # 銘柄 → [(買う時刻, 合図の時刻, 安値)]
        self.entry_meta: dict = {}           # 合図 → 判定の条件と数値（買った時のデータとして残す）
        self.company_fn = None               # 銘柄 → 会社のデータ（手元にある分だけ。ネットに行かない）
        self.dip_trace: dict | None = None   # シミュレーション用：銘柄 → [(足の開始, 通った条件の数, 買わない理由)]
        self._dip_lost: set = set()      # 割安ゾーンの押し目で、その日に負けた銘柄（銘柄, 日付）
        self.dip_on = True        # 通知をオフにしていても、自動売買に使うので、いつも判定する
        self.targets: dict = {}
        self._dip_done: set = set()
        self._resolved_saved = False
        want_flow = (self.va_on or FLOW_STRATEGY in wanted or self.walls is not None or self.sweep_on
                     or self.opening is not None or bool(wanted & set(FVG_STRATEGIES.values())))
        self.flow_notify = FLOW_STRATEGY in wanted   # スクイーズそのものを通知・記録するか
        self.flow = FlowDetector(flow_params) if want_flow else None
        self.flow_trades = FLOW_STRATEGY in ids      # スクイーズで売買もするか（通知だけなら False）
        # 検知の記録と、その後の値動きの追跡（モードを切り替えても同じものを使い続ける）
        self.squeeze_log = squeeze_log if squeeze_log is not None else (
            SqueezeLog(store, tape_fetcher) if self.flow is not None or self.dip_on else None)
        self.notes: dict[tuple[str, str, str], str] = {}
        self.drops: dict[tuple[str, str, str], float | None] = {}
        # FVGの通知（対象の戦略IDが、有効な戦略か通知対象に入っているものだけ）
        self.fvg_kinds = {k for k, sid in FVG_STRATEGIES.items()
                          if sid in ids or (notify_ids is not None and sid in notify_ids)}
        self.fvg_params = fvg.FvgParams()
        self.fvg_seen: set[tuple[str, str, str]] = set()   # (銘柄, FVGができた時刻, 種類)。同じFVGは1回だけ
        self.quotes: dict[str, dict] = {}    # 銘柄ごとの最新の受信値（VWAP・前日比・高安など。表示用）
        self.market = market if market is not None else MarketMonitor()   # 地合いの監視
        self.history: dict[str, deque[Bar]] = defaultdict(lambda: deque(maxlen=400))  # 1分足でも当日分が収まる
        self.prices: dict[str, float] = {}
        self.watchlist: list[str] = []
        self.names: dict[str, str] = {}
        self.trade_enabled = trade_enabled   # False: 通知のみ（仮想売買もしない）
        self.notify, self.notify_ids = notify, notify_ids
        self.auto_chart = False   # サイン発生時にkabuステーションのチャートを自動で切り替える
        self.on_auto_chart = None  # 切り替えを行う関数（symbol を受け取る）
        self.pending: dict[str, list[tuple[str, datetime, float]]] = defaultdict(list)
        self.open: list[Trade] = store.load_trades(self.mode, open_only=True)
        self.day = None
        # 同一戦略・同一銘柄・同一発生時刻のサインは1回だけ扱う（再起動後も重複させない）
        self.seen: set[tuple[str, str, str]] = {
            (r["strategy_id"], r["symbol"], r["time"]) for r in store.recent_signals(self.mode, 2000)}
        self.snapshot: dict = {}
        today = datetime.now(JST).date()
        risk.realized_today = sum(t.pnl() for t in store.load_trades(self.mode)
                                  if t.exit_time and t.exit_time.astimezone(JST).date() == today)
        self.apply_sizing()

    def load_history(self, symbols: list[str], minutes: int, today=None) -> None:
        """保存済みの足を読み込む。再起動してもチャートと判定を途切れさせないため。

        当日の足のほか、過去の日の足から1時間足と前日の高値・安値を作る。当日の足がまだ無いとき
        （休日・寄り付き前）は、直近の営業日の足を表示用に持っておく（サインの判定には使わない）。
        """
        today = today or datetime.now(JST).date()
        if not self._resolved_saved:
            self._resolved_saved = True
            try:
                n = self.resolve_saved_events()
                if n:
                    log.info("保存した足から、検知 %d 件に結果を付けました", n)
            except Exception:
                log.exception("保存した検知の結果付けでエラーが発生しました")
        for sym in symbols:
            if self.history[sym]:
                continue
            bars = [b for b in self.store.load_bars(sym, minutes, limit=400)
                    if b.start.date() == today]
            self.history[sym].extend(bars)
            if bars:
                self.prices.setdefault(sym, bars[-1].close)
                self._restore_bias(sym, today)
            past = self.store.past_bars(sym, minutes, today.isoformat())
            ref = today.isoformat()
            if past and not bars:
                last = past[-1].start.date()
                self.last_day[sym] = [b for b in past if b.start.date() == last]
                past = [b for b in past if b.start.date() != last]
                ref = last.isoformat()
            self._own_past[sym] = mtf.aggregate(past, 60) if past else []   # 自分で受信した分の1時間足
            if past:                                   # 前日の足（バリューエリアの計算と、出来高の平均に使う）
                d = past[-1].start.date()
                self.prev_bars[sym] = [b for b in past if b.start.date() == d]
            self.pocs[sym] = self._day_pocs(past)       # 過去の日ごとのPOC（チャートはPOCからPOCへ動く）
            self._history_ref[sym] = ref
            self.rebuild_history(sym)
            prev = self.store.prev_day(sym, minutes, ref)
            if prev:
                self.prev_days[sym] = prev     # 前日の高値・安値（上位足の流動性として表示する）

    def rebuild_history(self, symbol: str) -> None:
        """過去の1時間足と日足を組み立てる。自分で受信した日はそれを使い、無い日は取り込んだ過去データで埋める。"""
        own = self._own_past.get(symbol, [])
        ref = self._history_ref.get(symbol) or datetime.now(JST).date().isoformat()
        have = {b.start.date() for b in own}
        ext = [b for b in self.store.load_bars(symbol, 60, source="history")
               if b.start.date() not in have and b.start.date().isoformat() < ref]
        merged = sorted(own + ext, key=lambda b: b.start)
        if merged:
            self.hourly_past[symbol] = merged
        self.daily[symbol] = [b for b in self.store.load_bars(symbol, 1440, source="history")
                              if b.start.date().isoformat() < ref]
        self._hourly_ext.pop(symbol, None)
        self._frames.pop(symbol, None)

    def _day_pocs(self, bars: list[Bar], keep: int = 10) -> list[dict]:
        """日ごとのPOC（その日、出来高が一番多かった価格）。直近 keep 日分。"""
        days: dict = {}
        for b in bars:
            days.setdefault(b.start.date(), []).append(b)
        out = []
        for d in sorted(days)[-keep:]:
            v = fvg.poc(days[d], self.fvg_params.bin_pct)
            if v is not None:
                out.append(dict(day=d.isoformat(), level=round(v, 1)))
        return out

    def poc_levels(self, symbol: str) -> list[dict]:
        """過去の日のPOCと、当日ここまでのPOC（当日の足が無いときは、表示中の直近営業日のPOC）。"""
        out = list(self.pocs.get(symbol, []))
        today = self.day_bars(symbol)
        if len(today) >= 10:
            v = fvg.poc(today, self.fvg_params.bin_pct)
            if v is not None:
                out.append(dict(day=today[0].start.date().isoformat(), level=round(v, 1), today=True))
        return out

    def resolve_saved_events(self) -> int:
        """起動し直しで結果が付かなかった検知（割安ゾーンの押し目・バリューエリア上抜け）に、保存した足から結果を付ける。

        検知の後の足を順に見て、損切りと利確のどちらに先に届いたか（同じ足なら損切りが先）。
        どちらにも届かずにその日が終わっていれば「引けまで届かず」。まだ途中の日なら、追跡を続ける。
        """
        if self.squeeze_log is None:
            return 0
        import json
        try:
            rows = self.store.conn.execute(
                "SELECT id, symbol, time, metrics, kind FROM squeeze_events WHERE kind IN ('dip','va')").fetchall()
        except Exception:
            return 0
        tracked = {a["id"] for a in self.va_active}
        now = datetime.now(JST)
        done = 0
        for eid, sym, t_iso, mj, kind in rows:
            m = json.loads(mj or "{}")
            if m.get("outcome") or eid in tracked or m.get("stop") is None:
                continue
            t0 = datetime.fromisoformat(t_iso).astimezone(JST)
            bars = [b for b in self.store.load_bars(sym, 1) if b.start >= t0 and b.start.date() == t0.date()
                    and b.start.time() < self.exit_after]
            result, price, at = None, None, None
            for b in bars:
                if b.low <= m["stop"]:
                    result, price, at = "stop", m["stop"], b.end
                    break
                if b.high >= m["target"]:
                    result, price, at = "target", m["target"], b.end
                    break
            if result is None:
                day_over = t0.date() < now.date() or now.time() >= self.exit_after
                if not day_over:
                    self.va_active.append(dict(id=eid, symbol=sym, time=t0, metrics=m, kind=kind))   # 続けて見る
                    continue
                result = "timeout"
                price, at = (bars[-1].close, bars[-1].end) if bars else (None, t0)
            m.update(outcome=result, outcome_label=vabreak.RESULTS[result], result_price=price,
                     result_seconds=round((at - t0).total_seconds(), 1), from_saved_bars=True)
            self.squeeze_log.set_metrics(eid, m)
            done += 1
        return done

    def _restore_bias(self, symbol: str, today) -> None:
        """起動し直したとき、その日の最後の流動性タッチ（保存したサイン）から目線を戻す。"""
        import re
        rows = self.store.conn.execute(
            "SELECT time, note, price FROM signals WHERE strategy_id=? AND symbol=? AND substr(time,1,10)=? "
            "ORDER BY time DESC LIMIT 1", (SWEEP_STRATEGY, symbol, today.isoformat())).fetchall()
        if not rows:
            return
        time_s, note, price = rows[0]
        m = re.search(r"→ 目線 (上|下)", note or "")
        if m:
            up_dir = m.group(1) == "上"
        else:
            side = re.search(r"([上下])の(?:外部|内部)流動性", note or "")
            if not side:
                return
            up_dir = side.group(1) == "下"              # 下の流動性にタッチ → 目線 上
        lv = re.search(r"流動性(?:（[^）]*）)?\s*([\d,\.]+) にタッチ", note or "")
        tg = re.search(r"次のオーダーブロック：[上下]の外部流動性 ([\d,\.]+)", note or "")
        num = lambda x: float(x.group(1).replace(",", "")) if x else None
        self.bias[symbol] = dict(dir="up" if up_dir else "down", time=time_s, level=num(lv) or price,
                                 target=num(tg), cleared="もう流動性" in (note or "") or "残っていません" in (note or ""),
                                 liquidity="external" if "外部流動性" in (note or "").split("にタッチ")[0] else "internal",
                                 restored=True)

    def _roll_day(self, symbol: str, old: list[Bar]) -> None:
        """日が変わった。前の日の足を1時間足にまとめて過去分に足し、前日の高値・安値を入れ替える。"""
        if not old:
            return
        self.hourly_past[symbol] = self.hourly_past.get(symbol, []) + mtf.aggregate(old, 60)
        self.pocs[symbol] = (self.pocs.get(symbol, []) + self._day_pocs(old))[-10:]
        self.prev_bars[symbol] = list(old)
        self._va_bucket.pop(symbol, None)
        self.prev_days[symbol] = dict(day=old[0].start.date().isoformat(), high=max(b.high for b in old),
                                      low=min(b.low for b in old), close=old[-1].close)

    def day_bars(self, symbol: str) -> list[Bar]:
        """表示・向きの判定に使う足。当日の足、まだ無ければ直近の営業日の足。"""
        for _ in range(3):
            try:
                return list(self.history.get(symbol, ())) or list(self.last_day.get(symbol, ()))
            except RuntimeError:   # 追加と読み出しが重なった場合はやり直す
                continue
        return []

    # --- 入力 ---------------------------------------------------------------
    def on_bar(self, bar: Bar) -> None:
        if self.market.is_market_symbol(bar.symbol):
            return   # 先物・TOPIXは地合いの判定にだけ使う（売買や通知の対象にしない）
        h = self.history[bar.symbol]
        if h and h[-1].start.date() != bar.start.date():
            self._roll_day(bar.symbol, list(h))
            h.clear()
            self.bias.pop(bar.symbol, None)       # 日をまたいだら、流動性の見方は数え直す
        if bar.symbol in self.last_day:
            self._roll_day(bar.symbol, self.last_day.pop(bar.symbol))   # 当日の足が来たので、表示用の前営業日分を過去へ
        h.append(bar)
        self.last_bar = bar.end
        if not bar.complete or bar.start.time() >= self.exit_after or self.in_quiet_open(bar.end):
            if self.dip_trace is not None:
                self._dip_note(bar, -1, "足が欠けている（データの抜け）" if not bar.complete else
                               "寄り付き直後で判定しない時間" if self.in_quiet_open(bar.end) else "引けの手じまいの時刻を過ぎた")
            return
        if bar.close < self.settings.min_price:
            if self.dip_trace is not None:
                self._dip_note(bar, -1, f"株価が{self.settings.min_price:,.0f}円未満なので対象外（設定）")
            return   # 株価の低い銘柄は対象外（1ティックが相対的に大きく、足の形が崩れやすい）
        if self.is_ranging(bar.symbol):
            if self.dip_trace is not None:
                self._dip_note(bar, -1, f"値動きが小さい（足の平均値幅率 {self.range_pct(bar.symbol):.2f}% が設定の"
                                        f"{self.settings.min_range_pct:.2f}%未満）ので判定しない")
            return   # 値動きが小さい（レンジ）間は、通知も売買もしない
        window = contiguous_tail(list(h)[-80:])
        self._check_fvg(bar, h)
        self._check_sweep(bar, h)
        self._check_reach(bar, h)
        self._check_va(bar, h)
        self._check_dip(bar, h)
        params = replace(self.params, min_drop=self.settings.min_drop_pct / 100)
        drop = decline(window, 2, params)
        drop_pct = None if drop is None else round(drop * 100, 3)
        for s in self.strategies:
            low = s.detect(window, params)
            if low is None:
                continue
            key = (s.id, bar.symbol, bar.end.isoformat())
            if key in self.seen:
                continue
            self.seen.add(key)
            # 通知しないサイン（毛抜き底など）は、黒い画面にも出さない
            (log.info if self._wants(s.id) else log.debug)("サイン %s %s %s 安値%s", s.name, bar.symbol,
                                                           bar.end.strftime("%H:%M"), low)
            if self.notify and self._wants(s.id):
                label = f"{bar.symbol} {self.names.get(bar.symbol) or ''}".strip()
                self._notify(f"{s.name}  {label}",
                            f"{bar.end:%H:%M} 終値 {bar.close:,.1f} / パターン安値 {low:,.1f}",
                            bar.symbol)
            if self.auto_chart and self.on_auto_chart:
                self.on_auto_chart(bar.symbol)
            if self.trade_enabled and (s.id != "tweezer_bottom" or self.settings.tweezer_trade == "on"):
                self.drops[(s.id, bar.symbol, bar.end.isoformat())] = drop_pct
                self.pending[bar.symbol].append((s.id, bar.end, low))
            elif self._wants(s.id):            # 通知も売買もしないサイン（毛抜き底など）は、一覧にも出さない
                self._signal(self.mode, s.id, bar.symbol, bar.end, bar.close, low, "通知のみ",
                             vwap=self.vwap(bar.symbol), drop_pct=drop_pct)

    def _wants(self, strategy_id: str) -> bool:
        """このサインを通知するか（起動時の対象に入っていて、管理画面でオンになっているもの）。"""
        return ((self.notify_ids is None or strategy_id in self.notify_ids)
                and self.settings.notifies(strategy_id))

    def in_quiet_open(self, ts: datetime) -> bool:
        """寄り付き直後の、サインを出さない時間帯か。値動きが荒く、サインが出すぎるため。"""
        ts = ts.astimezone(JST)
        minutes = (ts.hour - 9) * 60 + ts.minute + ts.second / 60
        return 0 <= minutes < self.settings.quiet_open_min

    def _signal(self, mode, strategy_id, symbol, *args, **kw) -> None:
        """サインを保存する。そのときの平均値幅率も一緒に残す。"""
        self.store.add_signal(mode, strategy_id, symbol, *args, range_pct=self.range_pct(symbol), **kw)

    def range_pct(self, symbol: str, n: int = 30) -> float | None:
        """足1本あたりの平均値幅率（%）。直近 n 本の（高値−安値）÷終値の平均。5本未満なら None。"""
        bars = [b for b in list(self.history.get(symbol, ()))[-n:] if b.complete and b.close > 0]
        if len(bars) < 5:
            return None
        return sum((b.high - b.low) / b.close for b in bars) / len(bars) * 100

    def frames(self, symbol: str) -> list[dict]:
        """足ごとの向き（1分足・5分足・15分足）。足が確定するまで同じ結果を使い回す。"""
        h = self.day_bars(symbol)   # 当日の足すべて（約定の無かった分や昼休みで途切れていても使う）
        if not h:
            return []
        key = (h[-1].start, len(h))
        hit = self._frames.get(symbol)
        if hit is None or hit[0] != key:
            bars = h
            hit = (key, mtf.summary(bars, bars[0].minutes, self.hourly_past.get(symbol, ())))
            self._frames[symbol] = hit
        return hit[1]

    def direction_text(self, symbol: str) -> str:
        """通知に添える方向性。例: '方向：5分足 上昇／15分足 レンジ'。上位足が無ければ空。"""
        fr = [f for f in self.frames(symbol)[1:] if f["trend"]]      # 判定できない足は書かない
        return "方向：" + "／".join(f"{f['name']} {f['label']}" for f in fr) if fr else ""

    def _notify(self, title: str, body: str, symbol: str) -> None:
        """通知を送る。上位足の方向性を添える。"""
        d = self.direction_text(symbol)
        self.notify(title, f"{body}　{d}" if d else body, symbol)

    def chart_liquidity(self, symbol: str, bars: list[Bar], minutes: int, day: list[Bar]) -> list[dict]:
        """チャートに線で出す流動性。

        短い足（1分・5分・15分）は当日の流動性だけにする（デイトレでは、日をまたいだら流動性は数え直す）。
        数日〜数か月の大きな高値・安値は、1時間足のチャートで見る（上位足の外部流動性）。
        """
        out = sweep.liquidity_levels(bars, self.swing_params(minutes))
        if minutes < 60 or not bars:
            return out
        hi, lo = max(b.high for b in bars), min(b.low for b in bars)
        first = bars[0].start.isoformat()
        for x in self.hourly_external(symbol):      # 日足から見た遠い高値・安値も、1時間足には出す
            lv = x["level"]
            if (x["side"] == "high" and hi > lv) or (x["side"] == "low" and lo < lv):
                continue
            same = next((o for o in out if o["side"] == x["side"] and abs(o["level"] - lv) <= lv * 0.0002), None)
            if same:
                same["kind"] = "external"
            else:
                out.append(dict(side=x["side"], t=first, level=lv, kind="external"))
        return out

    def swing_params(self, minutes: int) -> "sweep.SweepParams":
        """外部流動性とみなす「大きな波」の幅を、足の長さに合わせる（左右それぞれ約45分。最低10本）。"""
        return replace(self.sweep_params, major=max(10, 45 // max(1, minutes)))

    def hourly_external(self, symbol: str) -> list[dict]:
        """過去の日をつなげた1時間足から見た外部流動性（数日間の大きな高値・安値）。上位足の流動性として使う。"""
        past, daily = self.hourly_past.get(symbol) or [], self.daily.get(symbol) or []
        if not past and not daily:
            return []
        hit = self._hourly_ext.get(symbol)
        if hit is None or hit[0] != (len(past), len(daily)):
            lv = sweep.liquidity_levels(past, self.sweep_params, major=6, max_internal=0) if past else []
            # 日足から見た大きな高値・安値（数か月〜2年）。今より上にどこまで流動性があるかを見るため
            lv += sweep.liquidity_levels(daily, self.sweep_params, major=5, max_internal=0) if daily else []
            seen, levels = set(), []
            for x in lv:
                if (x["side"], x["level"]) not in seen:
                    seen.add((x["side"], x["level"]))
                    levels.append(dict(side=x["side"], level=x["level"], t=x["t"]))
            hit = ((len(past), len(daily)), levels)
            self._hourly_ext[symbol] = hit
        today = list(self.history.get(symbol, ()))
        hi = max((b.high for b in today[:-2]), default=None)
        lo = min((b.low for b in today[:-2]), default=None)
        # 今日すでに抜かれたものは、流動性を使い切ったものとして除く
        return [x for x in hit[1] if not ((x["side"] == "high" and hi is not None and hi > x["level"])
                                          or (x["side"] == "low" and lo is not None and lo < x["level"]))]

    def range_used(self, symbol: str) -> float | None:
        """当日の値幅が、その銘柄の1日の平均値幅の何%まで来ているか。取引の記録用。"""
        d = self.daily_range(symbol)
        return round(d["used"], 1) if d and d.get("used") is not None else None

    def htf(self, symbol: str) -> str:
        """上位足（5分足・15分足）の向き。取引の記録用。"""
        bars = list(self.history.get(symbol, ()))
        return mtf.code(bars, bars[0].minutes, self.hourly_past.get(symbol, ())) if bars else ""

    def hourly_trend(self, symbol: str) -> str | None:
        """1時間足の向き（前の日の1時間足もつなげる）。'up' / 'down' / 'range' / None。"""
        today = mtf.aggregate(list(self.history.get(symbol, ())), 60)
        return mtf.trend(list(self.hourly_past.get(symbol, ()))[-30:] + today)

    def is_ranging(self, symbol: str) -> bool:
        """値動きが小さい（レンジ）か。足の平均値幅率が設定の下限より小さいとき。足が足りなければ False。"""
        r = self.range_pct(symbol)
        return r is not None and r < self.settings.min_range_pct

    def day_range_pct(self, symbol: str) -> float | None:
        """当日の値幅率（%）。（当日高値−当日安値）÷始値。受信していなければ None。"""
        q = self.quotes.get(symbol) or {}
        hi, lo, op = q.get("HighPrice"), q.get("LowPrice"), q.get("OpeningPrice")
        return (hi - lo) / op * 100 if hi and lo and op else None

    def daily_range(self, symbol: str) -> dict | None:
        """1日の値幅率（当日高値−当日安値）÷前日終値 の、過去の平均と95%点、当日の値。

        銘柄ごとに「1日にどれくらい動くか」の目安。平均を使い切った後は、動きが鈍りやすい。
        過去の日足（取り込んだ過去データ）から計算する。日足が無ければ None。
        """
        days = self.daily.get(symbol) or []
        hit = self._range_stats.get(symbol)
        if hit is None or hit[0] != len(days):
            last = days[-251:]                  # 直近およそ1年。前日終値に対する、その日の高値−安値
            vals = sorted((b.high - b.low) / a.close * 100 for a, b in zip(last, last[1:]) if a.close > 0)
            stats = None if len(vals) < 20 else dict(
                avg=sum(vals) / len(vals), p95=vals[min(len(vals) - 1, int(len(vals) * 0.95))], days=len(vals))
            hit = (len(days), stats)
            self._range_stats[symbol] = hit
        if hit[1] is None:
            return None
        q = self.quotes.get(symbol) or {}
        hi, lo, pc = q.get("HighPrice"), q.get("LowPrice"), q.get("PreviousClose")
        today = (hi - lo) / pc * 100 if hi and lo and pc else None
        if today is None:                       # 受信した値が無いとき（休日など）は、表示中の足と前日終値から
            bars, prev = self.day_bars(symbol), self.prev_days.get(symbol)
            if bars and prev and prev.get("close"):
                today = (max(b.high for b in bars) - min(b.low for b in bars)) / prev["close"] * 100
        return dict(hit[1], today=today, used=today / hit[1]["avg"] * 100 if today is not None else None)

    def vwap(self, symbol: str) -> float | None:
        v = (self.quotes.get(symbol) or {}).get("VWAP")
        return float(v) if v else None

    def market_state(self, now: datetime) -> dict:
        """地合いの状態。設定の基準を反映して判定する。"""
        st, p = self.settings, self.market.p
        p.fut_drop, p.topix_drop = st.mkt_fut_drop, st.mkt_topix_drop
        p.breadth = st.mkt_breadth if st.mkt_breadth > 0 else 101.0   # 0 は「止めない」
        p.day_drop = st.mkt_day_drop
        return self.market.state(now.astimezone(JST), self.watchlist)

    def _check_walls(self, symbol: str, msg: dict, now: datetime) -> None:
        """大口の売り板の出来事（接近・突破・取消・跳ね返し）を記録し、対象のものを通知する。"""
        if self.walls is None:
            return
        for ev in self.walls.update(symbol, msg, now.astimezone(JST), self.flow.last_trade[0]):
            if self.in_quiet_open(now) or now.astimezone(JST).time() >= self.exit_after:
                continue
            if ev.kind != "approach" and self.squeeze_log is not None:
                # 突破だけでなく、取消で消えた・跳ね返された場合も、比較のためにすべて残す
                self.squeeze_log.on_signal(ev, msg, self.names.get(symbol), kind="wall")
            sid = WALL_STRATEGIES.get(ev.kind)
            if sid is None or not self._wants(sid):
                continue
            key = (sid, symbol, ev.time.isoformat())
            if key in self.seen:
                continue
            self.seen.add(key)
            name = STRATEGY_BY_ID[sid].name
            log.info("サイン %s %s %s", name, symbol, ev.note)
            if self.notify:
                label = f"{symbol} {self.names.get(symbol) or ''}".strip()
                self._notify(f"{name}  {label}", f"{ev.time:%H:%M:%S} {ev.price:,.1f}円　{ev.note}", symbol)
            if self.auto_chart and self.on_auto_chart:
                self.on_auto_chart(symbol)
            self._signal(self.mode, sid, symbol, ev.time, ev.price, ev.wall.price, "通知のみ",
                                  ev.note, self.vwap(symbol))

    def _check_opening(self, symbol: str, msg: dict, now: datetime) -> None:
        """寄り付き後の押し目買いを判定して通知・記録し、目標と損切りのどちらに先に届いたかを残す。

        寄り付き直後を狙うものなので、「寄り付き後に待つ時間」の対象にはしない。
        """
        if self.opening is None:
            return
        now = now.astimezone(JST)
        price = msg.get("CurrentPrice")
        for a in list(self.open_active):
            if a["symbol"] != symbol or price is None:
                continue
            secs = (now - a["time"]).total_seconds()
            result = ("target" if price >= a["metrics"]["target"] else
                      "stop" if price <= a["metrics"]["stop"] else
                      "timeout" if secs >= self.opening.p.timeout else None)
            if result:
                self.open_active.remove(a)
                a["metrics"].update(outcome=result, outcome_label=opening.RESULTS[result],
                                    result_seconds=round(secs, 1))
                if self.squeeze_log is not None:
                    self.squeeze_log.set_metrics(a["id"], a["metrics"])
        if not self._wants(OPEN_STRATEGY):
            return
        sig = self.opening.update(symbol, msg, now)
        key = (OPEN_STRATEGY, symbol, now.isoformat())
        if sig is None or key in self.seen:
            return
        self.seen.add(key)
        name = STRATEGY_BY_ID[OPEN_STRATEGY].name
        log.info("サイン %s %s %s", name, symbol, sig.note)
        if self.squeeze_log is not None:
            event_id = self.squeeze_log.on_signal(sig, msg, self.names.get(symbol), kind="open")
            self.open_active.append(dict(id=event_id, symbol=symbol, time=now, metrics=sig.metrics))
        if self.notify:
            label = f"{symbol} {self.names.get(symbol) or ''}".strip()
            self._notify(f"{name}  {label}", f"{now:%H:%M:%S} {sig.note}", symbol)
        if self.auto_chart and self.on_auto_chart:
            self.on_auto_chart(symbol)
        self._signal(self.mode, OPEN_STRATEGY, symbol, now, sig.price, sig.low, "通知のみ",
                     sig.note, self.vwap(symbol))

    def _check_reach(self, bar: Bar, history) -> None:
        """外部流動性に届いたか（戻したかどうかは問わない）。届いたら目線を切り替えて知らせる。

        note の考え方：流動性に触れたら（抜けたら）その流動性は使われ、反対側の流動性に向かう。
        対象は、当日の外部流動性・前日の高値と安値・上位足（1時間足・日足）の外部流動性。
        """
        if not self.sweep_on:
            return
        bars = list(history)
        before = bars[:-1]
        if len(before) < 5:
            return
        cands = [(x["side"], x["level"], "当日の大きな波") for x in
                 sweep.liquidity_levels(before[-330:], self.swing_params(bar.minutes)) if x["kind"] == "external"]
        prev = self.prev_days.get(bar.symbol)
        if prev:
            cands += [("high", prev["high"], "前日高値"), ("low", prev["low"], "前日安値")]
        cands += [(x["side"], x["level"], "上位足") for x in self.hourly_external(bar.symbol)]
        hi, lo = max(b.high for b in before), min(b.low for b in before)
        day = bar.start.date()
        hits = [(sd, lv, k) for sd, lv, k in cands if lv is not None
                and ((sd == "high" and lv >= hi and bar.high > lv) or (sd == "low" and lv <= lo and bar.low < lv))
                and (bar.symbol, day, sd, round(lv, 4)) not in self._reached]
        if not hits:
            return
        for sd, lv, _ in hits:
            self._reached.add((bar.symbol, day, sd, round(lv, 4)))
        b = self.bias.get(bar.symbol)
        if b and b.get("time") == bar.end.isoformat():
            return                    # 同じ足で「タッチして戻した」として、すでに知らせた
        ups = [h for h in hits if h[0] == "high"]
        downs = [h for h in hits if h[0] == "low"]
        if ups and downs:
            return                    # 上下両方に届いた足（大きく振れた足）は、目線を決めない
        up = bool(ups)
        sd, lv, kind = max(ups, key=lambda h: h[1]) if up else min(downs, key=lambda h: h[1])
        held = (bar.close > lv) if up else (bar.close < lv)
        # 向かう先：反対側の流動性（当日の足から。無ければ上位足・前日）
        t = sweep.targets(bars[-330:], bar.close, self.swing_params(bar.minutes), side="high" if up else "low")
        if t.get("target") is None:
            other = [lv2 for sd2, lv2, _ in cands if sd2 == ("low" if up else "high")
                     and ((lv2 < bar.close) if up else (lv2 > bar.close))]
            if other:
                goal = max(other) if up else min(other)
                t.update(target=goal, target_pct=(goal / bar.close - 1) * 100)
        self.bias[bar.symbol] = dict(dir="down" if up else "up", time=bar.end.isoformat(), level=lv,
                                     target=t.get("target"), cleared=False, liquidity="external", held=held)
        where = "上" if up else "下"
        note = (f"{where}の外部流動性（{kind}）{lv:,.1f} にタッチ（{'抜けたまま' if held else '戻した'}）"
                f"→ 目線 {'下' if up else '上'}。" + sweep.target_text(t))
        log.info("流動性に到達 %s %s", bar.symbol, note)
        if kind == "当日の大きな波":
            return                    # 当日の波は目線だけ切り替える（数が多いので通知しない）
        if self.notify and self._wants(SWEEP_STRATEGY):
            label = f"{bar.symbol} {self.names.get(bar.symbol) or ''}".strip()
            self._notify(f"{STRATEGY_BY_ID[SWEEP_STRATEGY].name}  {label}", f"{bar.end:%H:%M} {note}", bar.symbol)
        self._signal(self.mode, SWEEP_STRATEGY, bar.symbol, bar.end, bar.close, lv, "通知のみ",
                     note, self.vwap(bar.symbol))

    def _check_sweep(self, bar: Bar, history) -> None:
        """足の確定ごとに、流動性スイープ（押し安値を割って反転）を判定して通知・記録する。

        下の流動性にタッチ（→上へ）、上の流動性にタッチ（→下へ）のどちらも「流動性タッチ」として知らせ、
        どの流動性にタッチしたか、次のオーダーブロック（反対側の外部流動性）、途中の内部流動性を文面に入れる。
        """
        if not self.sweep_on:
            return
        # 流動性は当日の足すべてから探す（約定の無かった分や昼休みで途切れていても、高値・安値は有効）
        sig = sweep.detect(list(history)[-330:], self.swing_params(bar.minutes))
        if sig is None:
            return
        m, prev = sig.metrics, self.prev_days.get(bar.symbol)
        up = m.get("side") == "high"                  # 上の流動性にタッチ（下へ向かう合図）
        if prev:
            # 前日の高値・安値は、上位足の外部流動性として扱う
            touched = prev.get("high") if up else prev.get("low")
            if touched and ((bar.close <= touched < sig.low) if up else (sig.low < touched <= bar.close)):
                label = "前日高値" if up else "前日安値"
                m.update(liquidity="external", ext_kind=label, bos_setup=False, prev_level=touched)
                sig.note = f"{label} {touched:,.1f} にもタッチ。" + sig.note
        # 次のオーダーブロックは、当日の流動性から決める（日をまたいだら数え直す）。当日の足の中に目標が無いとき
        # （当日高値を更新中など）だけ、上位足（前日の高値・安値、過去の1時間足・日足）の外部流動性を使う。
        cands = [(x["level"], "上位足") for x in self.hourly_external(bar.symbol) if x["side"] == ("low" if up else "high")]
        if prev and prev.get("low" if up else "high"):
            cands.append((prev["low" if up else "high"], "前日安値" if up else "前日高値"))
        cands = [(lv, k) for lv, k in cands if ((lv < bar.close) if up else (lv > bar.close))]
        if cands:
            goal, kind = min(cands, key=lambda c: abs(c[0] - bar.close))
            if m.get("target") is None:      # 当日の足の中に目標が無いときだけ、上位足の流動性を目標にする
                old_target = sweep.target_text(m)
                m.update(target=goal, target_pct=(goal / bar.close - 1) * 100, target_kind=kind,
                         waypoints=[v for v in m.get("waypoints", []) if abs(v - bar.close) < abs(goal - bar.close)])
                sig.note = sig.note.replace(old_target, sweep.target_text(m) + f"（{kind}）")
        # 向かう方向にある、いちばん近い過去のPOC（チャートはPOCからPOCへ動く、という見方）
        ahead = [x for x in self.poc_levels(bar.symbol) if not x.get("today")
                 and ((x["level"] < bar.close) if up else (x["level"] > bar.close))]
        if ahead:
            near = min(ahead, key=lambda x: abs(x["level"] - bar.close))
            m["poc_target"], m["poc_day"] = near["level"], near["day"]
            sig.note += f"　近い過去のPOC {near['level']:,.1f}（{near['day'][5:]}。{(near['level'] / bar.close - 1) * 100:+.2f}%）"
        # リスクリワード：損切りを「行き過ぎた価格」に置き、次のオーダーブロックを目標にした場合
        risk = abs(bar.close - sig.low)
        if m.get("target") is not None and risk > 0:
            m["rr"] = round(abs(m["target"] - bar.close) / risk, 2)
            sig.note += f"　リスクリワード 1:{m['rr']:.1f}（損切り {sig.low:,.1f}）" + ("" if m["rr"] >= 2 else "※2未満")
        dr = self.daily_range(bar.symbol)
        if dr and dr.get("used") is not None:
            m["range_used"] = round(dr["used"], 1)
            sig.note += f"　1日の値幅 {dr['today']:.1f}%（平均 {dr['avg']:.1f}% の {dr['used']:.0f}%）"
        # 1時間足（数日分）の外部流動性にもタッチしたか。タッチした側にもう流動性が残っていなければ、より強い場面
        hx = [x for x in self.hourly_external(bar.symbol) if x["side"] == ("high" if up else "low")]
        hit = [x["level"] for x in hx if ((bar.close <= x["level"] < sig.low) if up else (sig.low < x["level"] <= bar.close))]
        if hit:
            left = [x["level"] for x in hx if ((x["level"] > sig.low) if up else (x["level"] < sig.low))]
            lv = max(hit) if up else min(hit)
            m.update(liquidity="external", ext_kind="1時間足の外部流動性", bos_setup=False, htf_level=lv,
                     htf_cleared=not left)
            side_word = "上" if up else "下"
            other = "下" if up else "上"
            sig.note = (f"1時間足の外部流動性 {lv:,.1f} にもタッチ"
                        + (f"（{side_word}にはもう流動性が残っておらず、{other}にしか流動性がありません）" if not left else "")
                        + "。" + sig.note)
        sid = SWEEP_STRATEGY
        key = (bar.symbol, sig.level_time.isoformat() + (":high" if up else ""))
        if key in self.sweep_seen or any((x, bar.symbol, bar.end.isoformat()) in self.seen
                                         for x in (SWEEP_STRATEGY, BOS_STRATEGY, EXT_STRATEGY)):
            return
        self.sweep_seen.add(key)
        # 目線：下の流動性にタッチしたら上、上の流動性にタッチしたら下（流動性に触れるまでは決めない）
        self.bias[bar.symbol] = dict(
            dir="down" if up else "up", time=bar.end.isoformat(), level=sig.level, target=m.get("target"),
            cleared=bool(m.get("cleared")), liquidity=m.get("liquidity"))
        self.seen.add((sid, bar.symbol, bar.end.isoformat()))
        name = STRATEGY_BY_ID[sid].name
        log.info("サイン %s %s %s", name, bar.symbol, sig.note)
        if self.squeeze_log is not None:
            self.squeeze_log.on_signal(sig, self.last_msg.get(bar.symbol, {}), self.names.get(bar.symbol),
                                       kind="sweep")
        if not self._wants(sid):
            return                    # 記録だけ残す（通知をオフにしていても、後で比べられるように）
        if not up and self.settings.touch_zone == "discount" and m.get("zone") != "discount":
            return                    # 上昇の割安ゾーンまで下がっていない流動性では、反転を見込まない（記録だけ残す）
        if self.notify:
            label = f"{bar.symbol} {self.names.get(bar.symbol) or ''}".strip()
            self._notify(f"{name}  {label}", f"{bar.end:%H:%M} {sig.note}", bar.symbol)
        if self.auto_chart and self.on_auto_chart:
            self.on_auto_chart(bar.symbol)
        self._signal(self.mode, sid, bar.symbol, bar.end, bar.close, sig.low,
                     "通知のみ", sig.note, self.vwap(bar.symbol))

    def _check_va(self, bar: Bar, history) -> None:
        """15分足が1本確定するたびに、バリューエリア上抜けを判定して通知・記録する（売買はしない）。

        新しい15分の区切りに入った足が来たら、その前までの足で、直前の15分足を判定する。
        """
        if not self.va_on or bar.minutes > 15 or 15 % bar.minutes:
            return
        bucket = bar.start.replace(minute=bar.start.minute - bar.start.minute % 15, second=0, microsecond=0)
        last = self._va_bucket.get(bar.symbol)
        self._va_bucket[bar.symbol] = bucket
        prev = self.prev_bars.get(bar.symbol)
        if last is None or last == bucket or not prev:
            return
        base = [b for b in history if b.start < bucket]
        if len(base) < 2:
            return
        sig = vabreak.detect(mtf.aggregate(prev, 15), mtf.aggregate(base, 15), base, prev, self.va_params)
        key = (VA_STRATEGY, bar.symbol, bucket.isoformat())
        if sig is None or key in self.seen or any(a["symbol"] == bar.symbol and a.get("kind") != "dip" for a in self.va_active) \
                or (bar.symbol, bar.start.date()) in self._va_done:
            return                      # 1銘柄につき1日1回（2回目以降の買い増しは扱わない）
        self.seen.add(key)
        self._va_done.add((bar.symbol, bar.start.date()))
        name = STRATEGY_BY_ID[VA_STRATEGY].name
        log.info("サイン %s %s %s", name, bar.symbol, sig.note)
        if self.squeeze_log is not None:
            event_id = self.squeeze_log.on_signal(sig, self.last_msg.get(bar.symbol, {}), self.names.get(bar.symbol),
                                                  kind="va")
            self.va_active.append(dict(id=event_id, symbol=bar.symbol, time=sig.time, metrics=sig.metrics))
        if not self._wants(VA_STRATEGY):
            return
        if self.notify:
            label = f"{bar.symbol} {self.names.get(bar.symbol) or ''}".strip()
            self._notify(f"{name}  {label}", f"{sig.time:%H:%M} {sig.note}", bar.symbol)
        if self.auto_chart and self.on_auto_chart:
            self.on_auto_chart(bar.symbol)
        self._signal(self.mode, VA_STRATEGY, bar.symbol, sig.time, sig.price, sig.low, "通知のみ",
                     sig.note, self.vwap(bar.symbol))

    @staticmethod
    def _dip_gap(history, leg_time: str, before_min: int = 30, max_gap_min: int = 3) -> bool:
        """上昇の高値の30分前（寄り付きより前なら寄り付き）から今までの足に、途中の抜けがあるか。"""
        bars = list(history)
        if not bars:
            return True
        leg = datetime.fromisoformat(leg_time)
        open_ = leg.replace(hour=9, minute=0, second=0, microsecond=0)
        since = max(open_, leg - timedelta(minutes=before_min))
        span = [b for b in bars if b.start >= since]
        if not span:
            return True
        return any((b.start - a.start).total_seconds() > max_gap_min * 60 for a, b in zip(span, span[1:]))

    def _check_dip(self, bar: Bar, history) -> None:
        """足の確定ごとに、割安ゾーンの押し目から戻し始めたかを判定して通知・記録する（売買はしない）。"""
        if not self.dip_on:
            return
        tr: dict | None = {} if self.dip_trace is not None else None
        sig = discount.detect(list(history)[-330:], self.dip_params, tr)
        if sig is None:
            if tr is not None:
                k = tr.get("passed", 0)
                self._dip_note(bar, k, tr.get("why") or (f"「{discount.STAGES[k]}」がまだ" if k < len(discount.STAGES) else ""))
            return
        if self._dip_gap(history, sig.metrics["leg_time"]):
            if tr is not None:
                self._dip_note(bar, len(discount.STAGES), "条件はそろったが、足が抜けている（受信の途切れ）ので使わない")
            return          # 受信が途切れて足が抜けている間の判定は、値動きを見誤るので使わない
        key = (bar.symbol, sig.metrics["leg_time"])           # 同じ上昇については1回だけ
        if key in self._dip_done:
            if tr is not None:
                self._dip_note(bar, len(discount.STAGES), "この上昇ではもう合図を出した（1つの上昇で1回だけ）")
            return
        if tr is not None:
            self._dip_note(bar, len(discount.STAGES), "条件がそろった → 合図")
        self._dip_done.add(key)
        self.seen.add((DIP_STRATEGY, bar.symbol, bar.end.isoformat()))
        name = STRATEGY_BY_ID[DIP_STRATEGY].name
        log.info("サイン %s %s %s", name, bar.symbol, sig.note)
        if self.squeeze_log is not None:
            event_id = self.squeeze_log.on_signal(sig, self.last_msg.get(bar.symbol, {}), self.names.get(bar.symbol),
                                                  kind="dip")
            self.va_active.append(dict(id=event_id, symbol=bar.symbol, time=sig.time, metrics=sig.metrics, kind="dip"))
        trade = self.trade_enabled and self.settings.dip_trade == "on"
        if self._wants(DIP_STRATEGY):
            if self.notify:
                label = f"{bar.symbol} {self.names.get(bar.symbol) or ''}".strip()
                self._notify(f"{name}  {label}", f"{bar.end:%H:%M} {sig.note}", bar.symbol)
            if self.auto_chart and self.on_auto_chart:
                self.on_auto_chart(bar.symbol)
        lost = (bar.symbol, bar.end.astimezone(JST).date()) in self._dip_lost
        if trade and self.dip_params.no_retry and lost:
            self._signal(self.mode, DIP_STRATEGY, bar.symbol, sig.time, sig.price, sig.low, "今日この銘柄で損切りになった",
                         sig.note, self.vwap(bar.symbol))
        elif trade and self.dip_params.htf_up and self.hourly_trend(bar.symbol) != "up":
            self._signal(self.mode, DIP_STRATEGY, bar.symbol, sig.time, sig.price, sig.low, "1時間足が上向きでない",
                         sig.note, self.vwap(bar.symbol))
        elif trade:
            # 次に届いた株価で買う。損切りは押しの安値、利確は上昇の高値
            k = (DIP_STRATEGY, bar.symbol, sig.time.isoformat())
            self.notes[k], self.targets[k] = sig.note, sig.target
            self.entry_meta[k] = dict(conditions=sig.conditions, metrics=sig.metrics)   # 買った時の記録用
            self.pending[bar.symbol].append((DIP_STRATEGY, sig.time, sig.low))
        elif self._wants(DIP_STRATEGY):
            self._signal(self.mode, DIP_STRATEGY, bar.symbol, sig.time, sig.price, sig.low, "通知のみ",
                         sig.note, self.vwap(bar.symbol))

    def _dip_note(self, bar: Bar, passed: int, text: str) -> None:
        """シミュレーション用に、押し目買いの判定の結果を残す（前と同じなら残さない）。"""
        rows = self.dip_trace.setdefault(bar.symbol, [])
        if not rows or rows[-1][1:] != (passed, text):
            rows.append((bar.start, passed, text))

    def _resolve_va(self, now: datetime) -> None:
        """バリューエリア上抜けの検知が、利確と損切りのどちらに先に届いたか（引けまで）を記録する。"""
        late = now.astimezone(JST).time() >= self.exit_after
        for a in list(self.va_active):
            px = self.prices.get(a["symbol"])
            m = a["metrics"]
            result = None if px is None else "target" if px >= m["target"] else "stop" if px <= m["stop"] else None
            if result is None and late:
                result = "timeout"
            if result:
                self.va_active.remove(a)
                m.update(outcome=result, outcome_label=vabreak.RESULTS[result],
                         result_seconds=round((now.astimezone(JST) - a["time"]).total_seconds(), 1),
                         result_price=px)
                if self.squeeze_log is not None:
                    self.squeeze_log.set_metrics(a["id"], m)

    def _check_fvg(self, bar: Bar, history) -> None:
        """足の確定ごとに、FVGの反発・割れを判定して通知する（売買はしない）。"""
        if not self.fvg_kinds:
            return
        sig = fvg.detect(contiguous_tail(list(history)[-200:]), self.fvg_params)
        if sig is None or sig.kind not in self.fvg_kinds:
            return
        key = (bar.symbol, sig.formed.isoformat(), sig.kind)
        if key in self.fvg_seen:
            return
        self.fvg_seen.add(key)
        sid = FVG_STRATEGIES[sig.kind]
        name = STRATEGY_BY_ID[sid].name
        log.info("サイン %s %s %s", name, bar.symbol, sig.note)
        if (sid, bar.symbol, bar.end.isoformat()) in self.seen:
            return   # 再起動などで同じ足をもう一度見た場合
        self.seen.add((sid, bar.symbol, bar.end.isoformat()))
        if self.squeeze_log is not None:
            # 反発も割れも検知履歴に残し、その後の値動きを追う
            vol_ok = f"出来高は直近平均の {sig.volume_ratio:.1f}倍。"
            conditions = [
                dict(key="fvg", label="割安ゾーンのFVG", ok=True,
                     text=f"{sig.formed:%H:%M} の足でできたFVG {sig.bottom:,.1f}〜{sig.top:,.1f}円。"
                          f"上昇の範囲は {sig.leg_low:,.1f}〜{sig.leg_high:,.1f}円。"),
                dict(key="close", label="FVGより上で確定" if sig.kind == "hold" else "FVGを終値で下抜け", ok=True,
                     text=f"終値 {bar.close:,.1f}円。押しの安値 {sig.pullback_low:,.1f}円。"),
                dict(key="volume", label="出来高の増加", ok=True, text=vol_ok),
            ]
            metrics = dict(outcome=sig.kind, outcome_label=name, bottom=sig.bottom, top=sig.top,
                           leg_low=sig.leg_low, leg_high=sig.leg_high, pullback_low=sig.pullback_low,
                           volume_ratio=sig.volume_ratio, poc=sig.poc, poc_source=sig.poc_source,
                           formed=sig.formed.isoformat())
            self.squeeze_log.on_signal(
                SimpleNamespace(symbol=bar.symbol, time=bar.end, price=bar.close, metrics=metrics,
                                conditions=conditions),
                self.last_msg.get(bar.symbol, {}), self.names.get(bar.symbol), kind="fvg")
        if self.notify and self._wants(sid):
            label = f"{bar.symbol} {self.names.get(bar.symbol) or ''}".strip()
            self._notify(f"{name}  {label}", f"{bar.end:%H:%M} 終値 {bar.close:,.1f}　{sig.note}", bar.symbol)
        if self.auto_chart and self.on_auto_chart and self._wants(sid):
            self.on_auto_chart(bar.symbol)
        self._signal(self.mode, sid, bar.symbol, bar.end, bar.close, sig.bottom, "通知のみ",
                              sig.note, self.vwap(bar.symbol))

    def capacity(self) -> float | None:
        """信用で建てられる総額。本番では、余力に、すでに建てている分を足し戻す。"""
        if self.buying_power is None:
            return None
        used = sum(t.entry_price * t.qty for t in self.open) if self.mode == "live" else 0.0
        return self.buying_power + used

    def apply_sizing(self) -> None:
        """設定（金額または余力に対する割合）から、買いの上限を決める。"""
        ok = self.settings.apply_to(self.risk.limits, self.capacity())
        if ok:
            self.warnings.pop("sizing", None)
        else:
            self.warnings["sizing"] = ("信用の買付余力を取得できていないため、割合ではなく金額の上限"
                                       f"（1回 {self.settings.per_trade_cap:,.0f}円）で動いています。")

    def set_feed(self, ok: bool) -> None:
        """API接続の状態が変わった。切断中は新規の買いを止め、追跡中の検知は欠損として扱う。"""
        self.risk.feed_ok = ok
        if not ok and self.squeeze_log is not None:
            self.squeeze_log.on_gap("株価の受信が途切れたため、以降は記録できていません", datetime.now(JST))

    def on_board(self, symbol: str, msg: dict, now: datetime) -> None:
        """配信1件ごとに呼ばれる。板と約定の流れからスクイーズを判定する。"""
        self.quotes[symbol] = {k: msg.get(k) for k in QUOTE_FIELDS}
        self.last_msg[symbol] = msg
        if self.predictor is not None:
            try:
                if not self.market.is_market_symbol(symbol):
                    self.predictor.update(symbol, msg, now)
            except Exception as e:                 # 予測の記録に失敗しても売買は止めない
                log.warning("予測の記録に失敗 %s: %s", symbol, e)
                self.predictor = None
        if not self.market.is_market_symbol(symbol):
            self._check_run(symbol, msg, now)
            if self.forward is not None:
                try:
                    self.forward.update(symbol, msg, now)
                except Exception as e:             # 記録に失敗しても売買は止めない
                    log.warning("前向きの検証の記録に失敗 %s: %s", symbol, e)
                    self.forward = None
        if self.flow is None or self.market.is_market_symbol(symbol):
            return
        sig = self.flow.update(symbol, msg, now)
        if self.squeeze_log is not None:
            self.squeeze_log.on_tick(symbol, msg, now, *self.flow.last_trade)
        cheap = (msg.get("CurrentPrice") or 0) < self.settings.min_price
        if cheap:
            return
        if not in_continuous(now):
            if self.walls is not None:
                self.walls.walls.pop(symbol, None)   # 昼休みなどをまたいで売り板を追わない
            return
        self._check_opening(symbol, msg, now)     # 寄り付き直後は足が少なく、レンジの判定はしない
        if self.is_ranging(symbol):
            return
        self._check_walls(symbol, msg, now)
        if (sig is None or not self.flow_notify or now.astimezone(JST).time() >= self.exit_after
                or self.in_quiet_open(now)):
            return
        name = STRATEGY_BY_ID[FLOW_STRATEGY].name
        key = (FLOW_STRATEGY, symbol, sig.time.isoformat())
        if key in self.seen:
            return
        self.seen.add(key)
        log.info("サイン %s %s %s", name, symbol, sig.note)
        if self.squeeze_log is not None:
            self.squeeze_log.on_signal(sig, msg, self.names.get(symbol))
        if self.notify and self._wants(FLOW_STRATEGY):
            label = f"{symbol} {self.names.get(symbol) or ''}".strip()
            self._notify(f"{name}  {label}", f"{sig.time:%H:%M:%S} {sig.price:,.1f}円　{sig.note}", symbol)
        if self.auto_chart and self.on_auto_chart and self._wants(FLOW_STRATEGY):
            self.on_auto_chart(symbol)
        if self.trade_enabled and self.flow_trades:
            self.notes[key] = sig.note
            self.entry_meta[key] = dict(conditions=sig.conditions, metrics=sig.metrics)   # 買った時の記録用
            self.pending[symbol].append((FLOW_STRATEGY, sig.time, sig.low))
        else:
            self._signal(self.mode, FLOW_STRATEGY, symbol, sig.time, sig.price, sig.low,
                                  "通知のみ", sig.note, self.vwap(symbol))

    def _check_run(self, symbol: str, msg: dict, now: datetime) -> None:
        """連（買い連続型）を判定する。出たら、決めた秒数だけ待ってから買う（テスト売買と本番）。"""
        sig = self.runs.update(symbol, msg, now)
        if sig is None:
            return
        st = self.settings
        if (msg.get("CurrentPrice") or 0) < st.min_price:
            return
        trade = self.trade_enabled and st.paper_strategy in (RUN_STRATEGY, "*") and self.mode in ("paper", "live")
        key = (RUN_STRATEGY, symbol, sig.time.isoformat())
        if key in self.seen or not trade:
            return
        self.seen.add(key)
        log.info("サイン %s %s %s", STRATEGY_BY_ID[RUN_STRATEGY].name, symbol, sig.note)
        if not runbuy.in_hours(sig.time, st.run_hours):
            why = "寄りのあとの時間帯ではない" if st.run_hours == "open" else "午後は買わない"
            self._signal(self.mode, RUN_STRATEGY, symbol, sig.time, sig.price, sig.low, why, sig.note, self.vwap(symbol))
            return
        self.notes[key] = sig.note
        self.entry_meta[key] = dict(conditions=sig.conditions, metrics=sig.metrics)
        self.run_wait[symbol].append((sig.time + timedelta(seconds=st.run_wait_sec), sig.time, sig.low))

    def _due_runs(self, symbol: str, ts: datetime) -> None:
        """待つ秒数がたった連を、次の株価で買う列に移す。"""
        waits = self.run_wait.get(symbol)
        if not waits:
            return
        due = [w for w in waits if ts >= w[0]]
        if due:
            self.run_wait[symbol] = [w for w in waits if ts < w[0]]
            lim = self.settings.run_max_spread
            if lim > 0:                                # 買うときのスプレッドが広ければ買わない
                ask, _q, bid = best_quotes(self.last_msg.get(symbol) or {})
                spr = (ask - bid) / ((ask + bid) / 2) * 100 if ask and bid and ask >= bid else None
                if spr is None or spr >= lim:
                    for _due, sig_time, low in due:
                        key = (RUN_STRATEGY, symbol, sig_time.isoformat())
                        note = self.notes.pop(key, "")
                        self.entry_meta.pop(key, None)
                        self._signal(self.mode, RUN_STRATEGY, symbol, sig_time, self.prices.get(symbol) or 0, low,
                                     "スプレッドが広い" if spr is not None else "気配が分からない",
                                     f"{note}　スプレッド {spr:.3f}%" if spr is not None else note, self.vwap(symbol))
                    return
            self.pending[symbol].extend((RUN_STRATEGY, sig_time, low) for _due, sig_time, low in due)

    def _market_price(self, symbol: str, price: float, ts: datetime) -> bool:
        """先物・TOPIXなら取り込んで True。先物は予測の記録にも渡す。"""
        if not self.market.on_price(symbol, price, ts.astimezone(JST)):
            return False
        if self.predictor is not None and self.market.symbols.get(symbol) == "fut":
            try:
                self.predictor.on_future(price, ts)
            except Exception as e:
                log.warning("予測の記録に失敗（先物）: %s", e)
        return True

    def on_price(self, symbol: str, price: float, ts: datetime) -> None:
        self.last_tick = datetime.now(JST)
        if self._market_price(symbol, price, ts):
            return   # 先物・TOPIX
        self.prices[symbol] = price
        if self.day != ts.date():
            self.day = ts.date()
            self.risk.new_day()
        for t in [t for t in self.open if t.symbol == symbol]:
            if price < t.stop:
                reason = "初期損切り" if t.stop == t.initial_stop else "トレーリング"
                self._close(t, ts, price, reason)
            elif t.take_profit is not None and price >= t.take_profit and self._runs_on(t):
                # 利確の値段に届いたら売らずに、そこから高値の一定率下への追従に切り替える
                t.take_profit, t.trail_mode, t.trail_value = None, "percent", self.dip_params.runner_pct
                t.trail(price)
                self.store.save_trade(t)
                log.info("利確の値段を超えたので追従に切り替え %s %s 損切り %s", t.strategy_id, symbol, t.stop)
            elif t.take_profit is not None and price >= t.take_profit:
                self._close(t, ts, price, "利確")
            elif t.trail(price):
                self.store.save_trade(t)
                log.info("損切り引き上げ %s %s → %s", t.strategy_id, symbol, t.stop)
        self._due_runs(symbol, ts)
        for strategy_id, sig_time, low in self.pending.pop(symbol, []):
            self._enter(strategy_id, symbol, sig_time, low, price, ts)

    def _runs_on(self, t: Trade) -> bool:
        """利確の値段で売らずに、追従に切り替える取引か（割安ゾーンの押し目で、runner_pct が設定されているとき）。"""
        return t.strategy_id == DIP_STRATEGY and self.dip_params.runner_pct > 0

    def on_clock(self, now: datetime) -> None:
        now = now.astimezone(JST)
        if self.predictor is not None:
            try:
                self.predictor.tick(now)
            except Exception as e:
                log.warning("予測の記録に失敗: %s", e)
                self.predictor = None
        late = now.time() >= self.exit_after
        if late:
            self.pending.clear()
            self.run_wait.clear()
        self._resolve_va(now)
        for t in list(self.open):
            price = self.prices.get(t.symbol)
            stale = t.entry_time.astimezone(JST).date() < now.date()  # 停止中に持ち越した分
            reason = self.exit_reason_by_time(t, now, late or stale)
            if reason and price is None:
                self.warnings[f"price{t.id}"] = (f"{t.symbol}: 株価をまだ受信できていないため、"
                                                 "決済を保留しています。受信でき次第、決済します。")
            elif reason:
                self.warnings.pop(f"price{t.id}", None)
                self._close(t, now, price, reason)
        self.close_all = False
        self.close_ids &= {t.id for t in self.open}
        if self.squeeze_log is not None:
            self.squeeze_log.on_clock(now)
        self.snapshot = self.build_snapshot(now)

    # --- 売買 ---------------------------------------------------------------
    def _plan(self, strategy_id, symbol, sig_time, entry, low) -> tuple[float, float | None, str]:
        """損切り・利確・トレーリングの決め方。割安ゾーンの押し目は、押しの安値で切り、上昇の高値で利確する。
        損切りは、+1R（損切り幅と同じだけ上がった）で建値へ、+2Rで+1Rへ…と1Rごとに引き上げる。"""
        st = self.settings
        target = self.targets.pop((strategy_id, symbol, sig_time.isoformat()), None)
        if strategy_id == DIP_STRATEGY:
            return low, target, "r_step"
        if strategy_id == RUN_STRATEGY:
            return entry * (1 - RUN_STOP), None, "none"     # 決めた分数で売る。損切りは大きく崩れたときの安全のためだけ
        return st.initial_stop(entry, low), target, st.trail_mode

    def _trail_value(self, strategy_id, trail_mode) -> float:
        """取引に残すトレーリングの値。R方式では「買値へ上げる利益（R）」（割安ゾーンの押し目だけ設定あり）。"""
        if strategy_id == DIP_STRATEGY:
            return self.dip_params.be_at
        if strategy_id == RUN_STRATEGY:
            return 0.0
        return 0.0 if trail_mode == "r_step" else self.settings.trail_value

    def _enter(self, strategy_id, symbol, sig_time, low, price, ts) -> None:
        ps = self.settings.paper_strategy
        if self.mode == "paper" and ps != "*" and strategy_id != ps:
            k = (strategy_id, symbol, sig_time.isoformat())
            self.targets.pop(k, None)
            self.entry_meta.pop(k, None)
            self._signal(self.mode, strategy_id, symbol, sig_time, price, low, "テスト売買の手法ではない",
                         self.notes.pop(k, ""), self.vwap(symbol), self.drops.pop(k, None))
            return
        entry = price * (1 + self.slippage)
        st = self.settings
        stop, target, trail_mode = self._plan(strategy_id, symbol, sig_time, entry, low)
        if target is not None and price >= target:
            self._signal(self.mode, strategy_id, symbol, sig_time, price, low, "利確の価格を超えていた",
                         self.notes.pop((strategy_id, symbol, sig_time.isoformat()), ""), self.vwap(symbol))
            return
        qty, why = self._check(strategy_id, symbol, entry, stop, ts)
        note = self.notes.pop((strategy_id, symbol, sig_time.isoformat()), "")
        meta = self.entry_meta.pop((strategy_id, symbol, sig_time.isoformat()), None)
        self._signal(self.mode, strategy_id, symbol, sig_time, price, low, why,
                              note,
                              self.vwap(symbol),
                              self.drops.pop((strategy_id, symbol, sig_time.isoformat()), None))
        if qty <= 0:
            log.info("見送り %s %s: %s", strategy_id, symbol, why)
            return
        t = Trade(self.mode, strategy_id, symbol, sig_time, ts, entry, qty, stop, stop, high=entry,
                  trail_mode=trail_mode, trail_value=self._trail_value(strategy_id, trail_mode), pattern_low=low,
                  range_pct=self.range_pct(symbol), htf=self.htf(symbol), range_used=self.range_used(symbol),
                  take_profit=target)
        try:
            t.entry_info = json.dumps(self.entry_snapshot(t, price, note, meta, ts), ensure_ascii=False, default=str)
        except Exception as e:                     # 記録に失敗しても売買は止めない
            log.warning("買った時のデータを残せませんでした %s: %s", symbol, e)
        self.store.save_trade(t)
        self.open.append(t)
        log.info("仮想買い %s %s %d株 @%.1f 損切り%.1f", strategy_id, symbol, qty, entry, stop)

    def entry_snapshot(self, t: Trade, signal_price: float, note: str, meta: dict | None, ts: datetime) -> dict:
        """買った時点のデータ。あとで「なぜ買ったか・そのとき何が起きていたか」を見るために残す。"""
        sym = t.symbol
        q = self.quotes.get(sym) or {}
        msg = self.last_msg.get(sym) or {}
        vwap = self.vwap(sym)
        risk = t.entry_price - t.initial_stop

        def lv(side):
            out = []
            for i in range(1, 11):
                v = msg.get(f"{side}{i}")
                if isinstance(v, dict) and v.get("Price"):
                    out.append([v.get("Price"), v.get("Qty")])
            return out
        sells, buys = lv("Sell"), lv("Buy")
        sq, bq = sum(x[1] or 0 for x in sells), sum(x[1] or 0 for x in buys)
        bars = list(self.history.get(sym, ()))[-15:]
        mk = self.market_state(ts)
        info = dict(
            time=ts.isoformat(), signal_time=t.signal_time.isoformat(), strategy=STRATEGY_BY_ID[t.strategy_id].name
            if t.strategy_id in STRATEGY_BY_ID else t.strategy_id,
            name=self.names.get(sym), signal_price=signal_price, entry=t.entry_price, qty=t.qty,
            stop=t.initial_stop, target=t.take_profit, risk_pct=risk / t.entry_price * 100 if t.entry_price else None,
            rr=(t.take_profit - t.entry_price) / risk if t.take_profit and risk > 0 else None, note=note,
            vwap=vwap, vwap_diff_pct=(t.entry_price / vwap - 1) * 100 if vwap else None,
            open=q.get("OpeningPrice"), high=q.get("HighPrice"), low=q.get("LowPrice"),
            prev_close=q.get("PreviousClose"), change_pct=q.get("ChangePreviousClosePer"),
            volume=msg.get("TradingVolume") or q.get("TradingVolume"), value=msg.get("TradingValue"),
            range_pct=t.range_pct, day_range_pct=self.day_range_pct(sym), range_used=t.range_used,
            htf=t.htf, hourly=self.hourly_trend(sym) if self.history.get(sym) else None,
            board=dict(sells=sells, buys=buys, sell_qty=sq, buy_qty=bq,
                       buy_ratio=bq / (sq + bq) * 100 if sq + bq else None,
                       over=msg.get("OverSellQty"), under=msg.get("UnderBuyQty")) if sells or buys else None,
            market=dict(level=mk.get("label"), halt=mk.get("halt"),
                        fut=mk.get("fut"), topix=mk.get("topix"), breadth=mk.get("breadth")),
            bars=[[b.start.isoformat(), b.open, b.high, b.low, b.close, b.volume] for b in bars],
        )
        if self.company_fn is not None:
            try:
                info["company"] = self.company_fn(sym, ts, t.entry_price)   # 買った時点で分かっていた値
            except Exception as e:
                info["company"] = dict(error=str(e)[:120])
        if meta:
            info["conditions"] = meta.get("conditions")
            m = meta.get("metrics") or {}
            info["metrics"] = {k: v for k, v in m.items() if isinstance(v, (int, float, str, list, type(None)))}
            if m.get("leg_low") is not None:
                info["zone"] = {k: m.get(k) for k in ("leg_low", "leg_high", "mid", "dip", "confirm", "pool", "fvg")}
            if m.get("leg_low") is not None and m.get("leg_high") and m["leg_high"] > m["leg_low"]:
                info["zone"]["pos_pct"] = (t.entry_price - m["leg_low"]) / (m["leg_high"] - m["leg_low"]) * 100
        return info

    def exit_reason_by_time(self, t: Trade, now: datetime, late: bool) -> str | None:
        """時刻・保有時間・手動操作による決済の理由。該当しなければ None。"""
        if late:
            return "時間決済"
        if self.close_all or t.id in self.close_ids:
            return "手動決済"
        if t.strategy_id == RUN_STRATEGY and (now - t.entry_time).total_seconds() >= self.settings.run_hold_min * 60:
            return f"{self.settings.run_hold_min:g}分たった"
        limit = self.settings.max_hold_min
        if limit > 0 and (now - t.entry_time).total_seconds() >= limit * 60:
            return "保有時間切れ"
        lunch = self.dip_params.lunch_exit
        if t.strategy_id == DIP_STRATEGY and lunch and lunch <= now.astimezone(JST).strftime("%H:%M") < "12:30":
            px = self.prices.get(t.symbol)
            if px is not None and px <= t.entry_price:
                return "昼休み前の決済"          # 利益が出ていない分は、昼休みをまたがない
        return None

    def _check(self, strategy_id, symbol, entry, stop, ts) -> tuple[int, str]:
        """新規買いの可否と数量。"""
        if ts.time() >= self.exit_after:
            return 0, "時間外"
        if ts.astimezone(JST).time() >= self.entry_until:
            return 0, "15時以降は買わない"
        if strategy_id == RUN_STRATEGY and self.mode in ("paper", "live"):
            return self._run_qty(symbol, entry)   # 連は、テストも本番も検証と同じ決まりで買う
        self.apply_sizing()
        if self.market_state(ts)["halt"]:
            return 0, "地合い悪化で新規停止中"
        vwap, px = self.vwap(symbol), self.prices.get(symbol, entry)
        use_vwap = strategy_id not in (DIP_STRATEGY, RUN_STRATEGY) or (strategy_id == DIP_STRATEGY and self.dip_params.use_vwap)
        if use_vwap and self.settings.vwap_rule == "above" and vwap and px < vwap:
            return 0, "VWAPより下"     # 下げている途中の一時的な止まりであることが多い（VWAPが分からなければ見送らない）
        unreal = sum(t.pnl(self.prices.get(t.symbol, t.entry_price)) for t in self.open)
        return self.risk.check_entry(strategy_id, symbol, entry, stop, self.open, unreal)

    def _run_qty(self, symbol: str, entry: float) -> tuple[int, str]:
        """連のテスト売買の数量。検証（板読みの「連を磨く」）と同じ決まり：
        元手 runbuy.CAPITAL を連の売買だけで使い回し、1回もそこまで。100株単位で買えるだけ買う。
        地合いの新規買い停止・1日の最大損失・資金の設定は使わない（検証にはないため）。同じ銘柄は売るまで買わない。"""
        if self.risk.halted:
            return 0, "緊急停止中"
        if not self.risk.feed_ok:
            return 0, "API切断中"
        runs = [t for t in self.open if t.strategy_id == RUN_STRATEGY]
        if any(t.symbol == symbol for t in runs):
            return 0, "同じ銘柄を保有中"
        cap = runbuy.CAPITAL
        if self.mode == "live":                    # 本番は、信用の買付余力を超えて買わない
            room = self.capacity()
            if room is None:
                return 0, "信用の買付余力が分からない"
            cap = min(cap, room)
        lot = entry * 100
        if lot > cap:
            return 0, "100株でも高い" if cap >= runbuy.CAPITAL else "100株でも余力が足りない"
        free = cap - sum(t.entry_price * t.qty for t in runs)
        n = int(free // lot)
        if n < 1:
            return 0, "お金が空いていない"
        return n * 100, "entry"

    def _close(self, t: Trade, ts: datetime, price: float, reason: str) -> None:
        t.close(ts, price * (1 - self.slippage), reason)
        if t.strategy_id == DIP_STRATEGY and t.pnl() < 0:
            self._dip_lost.add((t.symbol, ts.astimezone(JST).date()))
        self.store.save_trade(t)
        self.open.remove(t)
        self.risk.on_close(t)
        log.info("仮想決済 %s %s %s 損益%+.0f円", t.strategy_id, t.symbol, reason, t.pnl())

    # --- 管理画面用 ---------------------------------------------------------
    def state_label(self, t: Trade) -> str:
        return "保有中"

    def health(self, now: datetime) -> dict:
        """動いているかを画面で確かめるための情報。"""
        need = self.params.trend_bars + 2
        ready = sum(1 for s in self.watchlist
                    if len(contiguous_tail(list(self.history.get(s, ()))[-need:])) >= need)
        today = now.date().isoformat()
        return dict(
            last_tick=self.last_tick.isoformat() if self.last_tick else None,
            tick_age=(now - self.last_tick).total_seconds() if self.last_tick else None,
            last_bar=self.last_bar.isoformat() if self.last_bar else None,
            bars_today=sum(len(self.history.get(s, ())) for s in self.watchlist),
            ready=ready, watching=len(self.watchlist),
            signals_today=sum(1 for k in self.seen if k[2].startswith(today)),
            market_open=any(a <= now.time() <= b for a, b in SESSIONS))

    def update_settings(self, data: dict) -> None:
        """管理画面からの設定変更。以後の新規の買いに適用する（保有中の分は変えない）。"""
        self.settings = TradeSettings.from_dict({**vars(self.settings), **data})
        self.apply_sizing()

    def chart_data(self, symbol: str, tf: int | None = None) -> dict:
        """チャート表示用の当日の足。tf を指定すると、その分足にまとめて返す。管理画面のスレッドから呼ばれる。"""
        base = self.day_bars(symbol)
        minutes = base[0].minutes if base else None
        frames = self.frames(symbol) if base else []
        bars = base
        if base and tf and tf > minutes and tf % minutes == 0:
            bars, minutes = mtf.aggregate(base, tf), tf
            if tf == 60:
                bars = list(self.hourly_past.get(symbol, ())) + bars      # 1時間足は過去の日もつなげる
        tail = contiguous_tail(bars[-200:]) if bars else []
        return dict(symbol=symbol, name=self.names.get(symbol), minutes=minutes,
                    base_minutes=base[0].minutes if base else None, frames=frames,
                    prev_day=self.prev_days.get(symbol),
                    daily_range=self.daily_range(symbol),
                    pocs=self.poc_levels(symbol),
                    htf_external=self.hourly_external(symbol),
                    bias=self.bias.get(symbol),
                    shown_day=base[0].start.date().isoformat() if base else None,
                    live=bool(self.history.get(symbol)),
                    quote=self.quotes.get(symbol),
                    range_pct=self.range_pct(symbol), day_range_pct=self.day_range_pct(symbol),
                    # 上昇の範囲・割高/割安ゾーンは、その日の大きな上昇で見る（足が途切れていても、当日すべての足から探す）
                    structure=fvg.structure(bars[-330:], replace(self.fvg_params, leg_lookback=max(60, 330 // max(1, minutes))))
                    if bars else None,
                    liquidity=self.chart_liquidity(symbol, bars[-330:], minutes, base) if bars else [],
                    pools=[dict(t=tail[i].start.isoformat(), level=lv)
                           for i, lv in sweep.pools(tail, self.sweep_params)] if bars else [],
                    bars=[dict(t=b.start.isoformat(), o=b.open, h=b.high, l=b.low, c=b.close,
                               v=b.volume, ok=b.complete, vwap=b.vwap) for b in bars])

    def build_snapshot(self, now: datetime) -> dict:
        trades = self.store.load_trades(self.mode)
        by_strategy = defaultdict(list)
        for t in trades:
            by_strategy[t.strategy_id].append(t)
        name = lambda sid: STRATEGY_BY_ID[sid].name if sid in STRATEGY_BY_ID else sid
        positions = []
        for t in self.open:
            px = self.prices.get(t.symbol)
            positions.append(dict(
                id=t.id, strategy=name(t.strategy_id), symbol=t.symbol, qty=t.qty,
                state=self.state_label(t), name=self.names.get(t.symbol),
                signal_time=t.signal_time.isoformat(), entry_time=t.entry_time.isoformat(),
                entry_price=t.entry_price, price=px,
                initial_stop=t.initial_stop, stop=t.stop, vwap=self.vwap(t.symbol),
                range_pct=self.range_pct(t.symbol),
                next_raise=t.next_raise(), trail_mode=t.trail_mode, trail_value=t.trail_value,
                pnl=None if px is None else t.pnl(px),
                r=None if px is None else t.r_multiple(px),
                hold_min=(now - t.entry_time).total_seconds() / 60))
        history = [dict(id=t.id, name=self.names.get(t.symbol), initial_stop=t.initial_stop,
                        strategy=name(t.strategy_id), symbol=t.symbol, qty=t.qty,
                        entry_time=t.entry_time.isoformat(), entry_price=t.entry_price,
                        exit_time=t.exit_time.isoformat(), exit_price=t.exit_price,
                        reason=t.exit_reason, pnl=t.pnl(), r=t.r_multiple(), range_pct=t.range_pct,
                        stop_pct=(t.entry_price - t.initial_stop) / t.entry_price * 100)
                   for t in reversed(trades) if not t.is_open][:200]
        # 通知だけのサインは、管理画面でチェックが入っているものだけ一覧に出す（売買したもの・見送りは常に出す）
        signals = [s for s in self.store.recent_signals(self.mode, 300)
                   if s["action"] != "通知のみ" or self._wants(s["strategy_id"])][:50]
        for s in signals:
            s["strategy"] = name(s.pop("strategy_id"))
            s["name"] = self.names.get(s["symbol"])
        return dict(
            time=now.isoformat(), mode=self.mode_label if self.trade_enabled else "通知のみ",
            live=self.mode == "live", trading=self.trade_enabled,
            settings=vars(self.settings), warnings=list(self.warnings.values()),
            health=self.health(now),
            buying_power=self.buying_power, buying_power_note=self.buying_power_note,
            cash_power=self.cash_power, cash_power_note=self.cash_power_note,
            capacity=self.capacity(),
            market=self.market_state(now), halted=self.risk.halted,
            feed_ok=self.risk.feed_ok, auto_chart=self.auto_chart, realized_today=self.risk.realized_today,
            limits=vars(self.risk.limits),
            exposure=sum(t.entry_price * t.qty for t in self.open),
            watchlist=[dict(symbol=s, name=self.names.get(s), price=self.prices.get(s),
                            excluded=(self.prices.get(s) or 0) < self.settings.min_price
                            and self.prices.get(s) is not None,
                            ranging=self.is_ranging(s),
                            frames=[dict(minutes=f["minutes"], trend=f["trend"]) for f in self.frames(s)[1:]],
                            vwap=self.vwap(s),
                            range_pct=self.range_pct(s), day_range_pct=self.day_range_pct(s),
                            change_pct=(self.quotes.get(s) or {}).get("ChangePreviousClosePer"))
                       for s in self.watchlist],
            positions=positions, signals=signals, history=history,
            stats=[dict(strategy=s.name, **summarize(by_strategy.get(s.id, [])))
                   for s in STRATEGIES if s.id not in (BOS_STRATEGY, EXT_STRATEGY)])   # 一本化した旧サインは出さない
