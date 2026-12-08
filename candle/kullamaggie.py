"""クラマギ式（Kristjan Kullamägi）の2つの形を探して通知する（売買はしない）。

1. ブレイクアウト（日足）
   ・1〜6か月で大きく上げた強い銘柄（21・63・126日の安値からの上昇率のどれかが30%以上）
   ・値幅がだんだん狭くなっている（直近5日の平均値幅が、20日の平均値幅の75%以下。直近10日の高安が15%以内）
   ・10日線・20日線に支えられて横ばい（終値が20日線より上、10日線の2%下より上、10日線が20日線より上、20日線が上向き）
   ・横ばいの高値（直近10日の高値）＝上抜けの値段。今の終値がその5%以内の下
   → 毎朝、候補の一覧を通知。監視中の銘柄が出来高を伴ってその値段を上抜けたら、もう一度通知する。

2. エピソード・ピボット（寄り付き）
   ・前日の終値から +10% 以上の窓を開けて始まった
   ・寄り付きからの出来高が、普段（20日平均）の1日分を超えた（9:00〜10:30 の間に判定）
   → 最初の5分足の高値（ここを上抜けたら買いの目安）と一緒に通知する。

しきい値は初期値で、検証はこれから。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Sequence

from .bars import JST, Bar

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class BreakoutParams:
    min_gain: float = 0.30        # 21・63・126日の安値からの上昇率のどれかがこれ以上
    tight_ratio: float = 0.75     # 直近5日の平均値幅 ÷ 20日の平均値幅 がこれ以下（値幅の収縮）
    max_range: float = 0.15       # 直近10日の（高値−安値）÷終値 がこれ以下（横ばい）
    near_pivot: float = 0.05      # 終値が上抜けの値段のこの割合以内の下
    min_turnover: float = 3e8     # 20日平均の売買代金（円）。これ未満は除く（流動性）
    min_price: float = 100


@dataclass(frozen=True)
class EpParams:
    min_gap: float = 0.10         # 始値が前日終値からこの割合以上の上
    vol_mult: float = 1.0         # 寄り付きからの出来高が、20日平均のこの倍以上


def _sma(values: Sequence[float], n: int, end: int | None = None) -> float | None:
    end = len(values) if end is None else end
    if end < n:
        return None
    return sum(values[end - n:end]) / n


def breakout_setup(daily: Sequence[Bar], p: BreakoutParams | None = None) -> dict | None:
    """日足（古い順。最後が直近の確定した日）から、ブレイクアウトの候補かを判定する。"""
    p = p or BreakoutParams()
    if len(daily) < 30:
        return None
    closes = [b.close for b in daily]
    last = daily[-1]
    c = last.close
    if c < p.min_price:
        return None
    turnover = sum(b.close * b.volume for b in daily[-20:]) / 20
    if turnover < p.min_turnover:
        return None
    gains = {}
    for days in (21, 63, 126):
        window = daily[-days:]
        lo = min(b.low for b in window)
        gains[days] = c / lo - 1 if lo > 0 else 0
    best = max(gains.values())
    if best < p.min_gain:
        return None
    sma10, sma20 = _sma(closes, 10), _sma(closes, 20)
    sma20_prev = _sma(closes, 20, len(closes) - 5)
    if None in (sma10, sma20, sma20_prev):
        return None
    if not (c > sma20 and c >= sma10 * 0.98 and sma10 > sma20 and sma20 > sma20_prev):
        return None
    rng = [(b.high - b.low) / b.close for b in daily if b.close > 0]
    r5, r20 = sum(rng[-5:]) / 5, sum(rng[-20:]) / 20
    if r20 <= 0 or r5 / r20 > p.tight_ratio:
        return None
    last10 = daily[-10:]
    pivot = max(b.high for b in last10)
    width = (pivot - min(b.low for b in last10)) / c
    if width > p.max_range:
        return None
    if c > pivot or pivot / c - 1 > p.near_pivot:
        return None
    avg_vol = sum(b.volume for b in daily[-20:]) / 20
    return dict(symbol=last.symbol, pivot=pivot, close=c, gain=best, gain_days=max(gains, key=gains.get),
                contraction=r5 / r20, width=width, sma10=sma10, sma20=sma20, avg_volume=avg_vol,
                day=last.start.date().isoformat())


def breakout_note(s: dict) -> str:
    return (f"{s['gain_days']}日で +{s['gain'] * 100:.0f}%。値幅が縮んで（直近5日は20日平均の{s['contraction'] * 100:.0f}%）"
            f"10日・20日線の上で横ばい。上抜けの値段 {s['pivot']:,.1f}円（終値 {s['close']:,.1f}円）")


def breakout_triggered(s: dict, price: float, cum_volume: float | None, now: datetime,
                       pace: float = 1.5) -> bool:
    """当日、上抜けの値段を超え、出来高が普段のペースの pace 倍以上か。"""
    if price is None or price <= s["pivot"]:
        return False
    frac = session_fraction(now)
    if not cum_volume or frac <= 0 or not s.get("avg_volume"):
        return False
    return cum_volume >= s["avg_volume"] * frac * pace


def session_fraction(now: datetime) -> float:
    """取引時間（9:00〜11:30・12:30〜15:30 の計5時間半）のうち、経過した割合。"""
    now = now.astimezone(JST)
    m = now.hour * 60 + now.minute
    am = min(max(m - 540, 0), 150)
    pm = min(max(m - 750, 0), 180)
    return (am + pm) / 330


def ep_check(daily: Sequence[Bar], today: Sequence[Bar], p: EpParams | None = None) -> dict | None:
    """エピソード・ピボットか。daily は前日までの日足、today は当日の5分足（古い順）。

    窓が足りないときは None。窓は開いたが出来高がまだ足りないときは ok=False の dict を返す。
    """
    p = p or EpParams()
    past = [b for b in daily if today and b.start.date() < today[0].start.date()]
    if len(past) < 5 or not today:
        return None
    prev_close = past[-1].close
    open_ = today[0].open
    gap = open_ / prev_close - 1 if prev_close > 0 else 0
    if gap < p.min_gap:
        return None
    avg_vol = sum(b.volume for b in past[-20:]) / len(past[-20:])
    vol = sum(b.volume for b in today)
    first = today[0]
    return dict(symbol=first.symbol, gap=gap, prev_close=prev_close, open=open_, volume=vol, avg_volume=avg_vol,
                vol_ratio=vol / avg_vol if avg_vol > 0 else 0, first_high=first.high,
                at=today[-1].end.astimezone(JST).strftime("%H:%M"),
                ok=avg_vol > 0 and vol >= avg_vol * p.vol_mult)


def ep_note(e: dict, price: float | None = None) -> str:
    s = (f"前日終値 {e['prev_close']:,.1f}円 から +{e['gap'] * 100:.1f}% の窓。出来高は普段の1日分の"
         f"{e['vol_ratio']:.1f}倍（{e['at']}時点）。最初の5分足の高値 {e['first_high']:,.1f}円 を上抜けたら買いの目安")
    if price:
        s += f"（今 {price:,.1f}円：{'上抜け済み' if price > e['first_high'] else 'まだ下'}）"
    return s


class Scanner:
    """クラマギ式の候補を別スレッドで探して通知する。公開データ（Yahoo）と kabu の値上がり率ランキングを使う。

    notify(title, body, symbol) はどのスレッドから呼んでもよいもの（通知は別スレッドで送られる）。
    """

    def __init__(self, notify, ranking=None, daily_fetcher=None, intraday_fetcher=None,
                 bp: BreakoutParams | None = None, ep: EpParams | None = None, pause: float = 0.5):
        from .yahoo import fetch, fetch_history
        self.notify = notify
        self.ranking = ranking                       # () -> kabu の値上がり率ランキングの行
        self.daily = daily_fetcher or (lambda s: fetch_history(s, 1440))
        self.intraday = intraday_fetcher or (lambda s: fetch(s, days=1, minutes=5))
        self.bp, self.ep = bp or BreakoutParams(), ep or EpParams()
        self.pause = pause
        self.setups: dict[str, dict] = {}            # 今日のブレイクアウト候補（銘柄 → 内容）
        self.names: dict[str, str] = {}
        self._fired: set = set()                     # 今日すでに通知した（種類, 銘柄）
        self._ep_seen: set = set()                   # 今日、値上がり率 +10%以上で確かめた銘柄
        self._day = None

    def _label(self, sym: str) -> str:
        return f"{sym} {self.names.get(sym) or ''}".strip()

    def start(self, symbols: list[str], names: dict[str, str], now: datetime | None = None) -> bool:
        """その日の最初の1回だけ、探す処理を始める。始めたら True。"""
        import threading
        now = (now or datetime.now(JST)).astimezone(JST)
        if self._day == now.date():
            return False
        self._day, self._fired, self.setups, self._ep_seen = now.date(), set(), {}, set()
        self.names = dict(names)
        threading.Thread(target=self._run, args=(list(dict.fromkeys(symbols)),), daemon=True).start()
        return True

    def _run(self, symbols: list[str]) -> None:
        try:
            self.scan_breakouts(symbols)
        except Exception:
            log.exception("クラマギ式（ブレイクアウト）の候補探しでエラーが発生しました")
        try:
            self.watch_ep()
        except Exception:
            log.exception("クラマギ式（エピソード・ピボット）の監視でエラーが発生しました")

    # --- ブレイクアウト ---------------------------------------------------------
    def scan_breakouts(self, symbols: list[str], now: datetime | None = None) -> list[dict]:
        import time
        now = (now or datetime.now(JST)).astimezone(JST)
        found, failed = [], 0
        for sym in symbols:
            if not sym.isdigit() and not sym[:3].isdigit():
                continue
            try:
                daily = self.daily(sym)
                failed = 0
            except Exception as e:
                failed += 1
                log.info("日足を取れませんでした %s: %s", sym, e)
                if failed >= 5:
                    break
                continue
            finally:
                if self.pause:
                    time.sleep(self.pause)
            done = [b for b in daily if b.start.date() < now.date() or now.hour * 60 + now.minute >= 15 * 60 + 30]
            s = breakout_setup(done, self.bp)
            if s:
                found.append(s)
        found.sort(key=lambda s: -s["gain"])
        self.setups = {s["symbol"]: s for s in found}
        log.info("クラマギ式ブレイクアウトの候補: %d 件（%d 銘柄を確認）", len(found), len(symbols))
        if found:
            lines = [f"{self._label(s['symbol'])}：上抜け {s['pivot']:,.1f}円（{s['gain_days']}日で +{s['gain'] * 100:.0f}%）"
                     for s in found[:10]]
            self.notify(f"クラマギ式 ブレイクアウト候補 {len(found)}件", "\n".join(lines), None)
        else:
            # 候補が無くても、探したことが分かるように知らせる
            self.notify("クラマギ式 ブレイクアウト候補なし", f"今日は条件に合う銘柄がありませんでした（{len(symbols)}銘柄を確認）", None)
        return found

    def check_breakouts(self, prices: dict, volumes: dict, now: datetime) -> None:
        """監視中の銘柄が、候補の上抜けの値段を出来高を伴って超えたら通知する（受信側から1分ごとに呼ぶ）。"""
        for sym, s in list(self.setups.items()):
            if ("bo", sym) in self._fired:
                continue
            if breakout_triggered(s, prices.get(sym), volumes.get(sym), now):
                self._fired.add(("bo", sym))
                self.notify(f"クラマギ式 ブレイクアウト  {self._label(sym)}",
                            f"{now.astimezone(JST):%H:%M} {prices[sym]:,.1f}円で上抜け。{breakout_note(s)}", sym)

    # --- エピソード・ピボット -----------------------------------------------------
    def watch_ep(self, stop_at: str = "10:30", interval: float = 60.0) -> None:
        import time
        ran = False
        while True:
            now = datetime.now(JST)
            hm = now.strftime("%H:%M")
            if hm >= stop_at or now.weekday() >= 5:
                break
            if hm >= "09:00":
                self.scan_ep(now)
                ran = True
            time.sleep(interval)
        if ran:
            hits = sum(1 for k, _ in self._fired if k == "ep_hit")
            seen = len(self._ep_seen)
            if not hits:
                self.notify("クラマギ式 エピソード・ピボットなし",
                            f"9:00〜{stop_at} に、+10%以上の窓と大商いの両方を満たす銘柄はありませんでした"
                            f"（値上がり率ランキングで +10%以上だった銘柄 {seen}件を確認）", None)

    def scan_ep(self, now: datetime) -> list[dict]:
        if self.ranking is None:
            return []
        out = []
        for r in self.ranking() or []:
            sym = str(r.get("Symbol") or "")
            pct = r.get("ChangePercentage")
            if not sym or pct is None or float(pct) < self.ep.min_gap * 100 or ("ep", sym) in self._fired:
                continue
            self.names.setdefault(sym, r.get("SymbolName") or "")
            self._ep_seen.add(sym)
            try:
                e = ep_check(self.daily(sym), self.intraday(sym), self.ep)
            except Exception as ex:
                log.info("エピソード・ピボットの確認に失敗しました %s: %s", sym, ex)
                continue
            if e is None:
                self._fired.add(("ep", sym))          # 窓を開けて始まっていない（途中から上げた）
                continue
            if not e["ok"]:
                continue                              # 出来高がまだ足りない。次の回にもう一度見る
            self._fired.add(("ep", sym))
            self._fired.add(("ep_hit", sym))
            price = r.get("CurrentPrice")
            self.notify(f"クラマギ式 エピソード・ピボット  {self._label(sym)}",
                        f"{now.astimezone(JST):%H:%M} {ep_note(e, float(price) if price else None)}", sym)
            out.append(e)
        return out
