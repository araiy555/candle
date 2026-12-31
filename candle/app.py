"""ブラウザから操作するための本体。モード（通知のみ・テスト・本番）を動かしたまま切り替える。

起動直後は必ず「通知のみ」。本番への切り替えは、ブラウザで明示的に操作したときだけ行う。
"""
from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
from datetime import datetime, time as dtime

from .bars import JST
from .config import Config
from .engine import PaperEngine
from .patterns import NOTIFY_CHOICES, STRATEGIES
from .risk import RiskManager
from .settings import TradeSettings

log = logging.getLogger(__name__)
MODES = {"watch": "通知のみ", "paper": "テスト（仮想売買）", "live": "本番（実際に発注）"}


class App:
    def __init__(self, cfg: Config, notify=None, chart_switcher=None):
        self.cfg = cfg
        self.notify = notify
        self.chart_switcher = chart_switcher
        self.password = os.environ.get("KABU_API_PASSWORD", "")
        self.login_error = ""
        self.mode = "watch"
        self.want: str | None = None    # ブラウザから要求された切り替え先
        self.engine: PaperEngine | None = None
        self.store = None
        self.client = None              # 受信側と共有するAPI接続
        self.problems: dict[str, str] = {}
        self._tape_lock = threading.Lock()
        self.wallet: tuple[float | None, str] = (None, "未取得")   # (信用新規可能額, 状況)
        self.cash_wallet: tuple[float | None, str] = (None, "未取得")   # (現物の買付余力, 状況)
        self._wallet_at: datetime | None = None
        self._wallet_wait = 60.0      # 次に余力を取りに行くまでの秒数
        self._hist_queue: queue.Queue = queue.Queue()   # 取り込んだ過去データ（別スレッド → 受信スレッド）
        self._hist_started = False
        self.kull = None                # クラマギ式の候補探し（公開データを使うときだけ）
        self.tdnet = None               # 適時開示のチェック（中長期の補助）
        self.companies = None           # 会社のデータ（PER・開示など。1日1回）
        from .autolab import AutoLab
        self.autolab = AutoLab(cfg.data_dir, notify)   # 引けのあとに検証を自動で回す（研究専用）
        from .hmmlive import LiveHMM
        self.hmmlive = LiveHMM(cfg.data_dir)           # 今の相場の状態（隠れマルコフ）を出す。表示だけ
        self.gapfwd = None                             # 窓売りの前向きの検証（記録だけ）
        self.vwapfwd = None                            # 小型株のVWAP売りの前向きの検証（記録だけ）
        self.gap3fwd = None                            # 窓売り（窓+3%版）のテスト売買（記録と通知だけ）
        self.stopfwd = None                            # 前日ストップ高の翌日売りのテスト売買（記録と通知だけ）
        self.aifwd = None                              # 開示AIの判定で買うテスト売買（記録と通知だけ）
        self.liveshort = None                          # 本番の空売り（[live_short] enabled のときだけ）
        self._ls_resumed = False

    # --- 受信側（collector）から呼ばれる ---------------------------------------
    def setup(self, store) -> None:
        self.store = store
        self.engine = self._build("watch", None)
        if getattr(store, "path", None) is not None and self.cfg.fetch_history and not os.environ.get("CANDLE_NO_HISTORY"):
            # 窓売り（9:05すぎに売って引けまで持つ）のテストは止めた（引けまで持つやり方は使わないため）。
            # 今までの記録は管理画面にそのまま出る。
            self.liveshort = None
            if self.cfg.live_short is not None and self.cfg.live_short.enabled:
                try:
                    from .liveshort import LiveShort
                    # 本番の空売り（テスト売買と同じ判断で、本物の注文を出す。実際のお金が動く）
                    self.liveshort = LiveShort(store.path, lambda: self.client, self.cfg.live_short,
                                               exchange=self.cfg.live.exchange, account_type=self.cfg.live.account_type,
                                               port=self.cfg.port, notify=self.notify)
                    log.info("本番の空売りを有効にしました（%s・1回 %s円まで・同時に %s銘柄まで）",
                             "・".join(self.cfg.live_short.kinds), f"{self.cfg.live_short.per_trade_yen:,.0f}",
                             self.cfg.live_short.max_positions)
                except Exception:
                    log.exception("本番の空売りを始められませんでした")
            try:
                from .gap3fwd import Gap3Forward
                # 窓売り（窓+3%版）のテスト売買（記録と通知だけ・お金は動かさない）
                self.gap3fwd = Gap3Forward(store.path, lambda: self.client, self.cfg.data_dir, notify=self.notify,
                                           live=self.liveshort)
            except Exception:
                log.exception("窓+3%のテスト売買を始められませんでした")
            try:
                from .stopfwd import StopForward
                # 前日ストップ高の翌日売りのテスト売買（記録と通知だけ・お金は動かさない）
                self.stopfwd = StopForward(store.path, lambda: self.client, self.cfg.data_dir, notify=self.notify,
                                           live=self.liveshort)
            except Exception:
                log.exception("ストップ高の翌日売りのテスト売買を始められませんでした")
            try:
                from .aifwd import AiForward
                # 開示AIの判定で買うテスト売買（記録と通知だけ・お金は動かさない）
                self.aifwd = AiForward(store.path, self.cfg.data_dir, notify=self.notify)
            except Exception:
                log.exception("開示AIのテスト売買を始められませんでした")
            # VWAP売りのテストは止めた（14:00〜15:20に板を読み続けて、売買の問い合わせを遅らせるため）。
            # 今までの記録は管理画面にそのまま出る。

    def on_bar(self, bar) -> None:
        try:
            self.hmmlive.on_bar(bar)
        except Exception:
            log.exception("隠れマルコフの状態の推定でエラーが発生しました")
        self.engine.on_bar(bar)

    def on_price(self, symbol, price, ts) -> None:
        self.engine.on_price(symbol, price, ts)

    def on_board(self, symbol, msg, now) -> None:
        self.engine.on_board(symbol, msg, now)

    def on_clock(self, now: datetime) -> None:
        if self.want and self.want != self.mode:
            self.engine = self._build(self.want, self.engine)
            self.mode = self.want
            log.info("モードを切り替えました: %s", MODES[self.mode])
        self.want = None
        self._refresh_wallet(now)
        self._apply_history()
        if self.kull is not None and self.kull.setups and now.second < 5:
            e = self.engine
            vols = {s: (e.last_msg.get(s) or {}).get("TradingVolume") for s in self.kull.setups}
            self.kull.check_breakouts(e.prices, vols, now)
        self.engine.buying_power, self.engine.buying_power_note = self.wallet
        self.engine.cash_power, self.engine.cash_power_note = self.cash_wallet
        self.engine.on_clock(now)
        if self.gapfwd is not None:
            try:
                self.gapfwd.on_clock(now)
            except Exception:
                log.exception("窓売りの前向きの検証でエラーが発生しました")
        if self.gap3fwd is not None:
            try:
                self.gap3fwd.on_clock(now)
            except Exception:
                log.exception("窓+3%のテスト売買でエラーが発生しました")
        if self.stopfwd is not None:
            try:
                self.stopfwd.on_clock(now)
            except Exception:
                log.exception("ストップ高の翌日売りのテスト売買でエラーが発生しました")
        if self.liveshort is not None and not self._ls_resumed and self.client is not None:
            self._ls_resumed = True
            try:
                self.liveshort.resume()            # 起動し直したときは、今日持っている分の見張りを続ける
            except Exception:
                log.exception("本番の空売りの見張りを続けられませんでした")
        if self.aifwd is not None:
            try:
                self.aifwd.on_clock(now)
            except Exception:
                log.exception("開示AIのテスト売買でエラーが発生しました")
        if self.vwapfwd is not None:
            try:
                self.vwapfwd.on_clock(now)
            except Exception:
                log.exception("VWAP売りの前向きの検証でエラーが発生しました")
        try:
            self.autolab.on_clock(now)
        except Exception:
            log.exception("自動検証でエラーが発生しました")

    def set_market(self, symbols, labels, problems) -> None:
        self.engine.market.set_sources(symbols, labels, problems)

    def set_feed(self, ok: bool) -> None:
        self.engine.set_feed(ok)

    def set_universe(self, symbols: list[str], names: dict[str, str], minutes: int) -> None:
        self.engine.watchlist, self.engine.names = symbols, names
        self.engine.load_history(symbols, minutes)
        self.fetch_history(symbols)
        self.start_kullamaggie(symbols, names)
        self.start_companies(symbols)
        self.start_tdnet()

    def start_tdnet(self) -> None:
        """適時開示（TDnet）を15分ごとに見て、中小型株の良い変化と、持ち株の悪い変化を通知する（別スレッド）。

        持ち株は data/long_holdings.txt に銘柄コードを1行に1つ書く（中長期で持っている銘柄）。
        """
        if self.tdnet is not None or not self.cfg.fetch_history or os.environ.get("CANDLE_NO_HISTORY"):
            return
        from .tdnet import Watcher
        path = self.cfg.data_dir / "long_holdings.txt"
        try:
            holdings = [x.strip() for x in path.read_text(encoding="utf-8").splitlines() if x.strip()[:1].isalnum()]
        except OSError:
            holdings = []

        cap = self._cap

        on_picked = None
        if self.cfg.tdnet_ai_limit > 0:
            from .disclosure_ai import Reader
            reader = Reader(self.cfg.data_dir, self.notify, daily_limit=self.cfg.tdnet_ai_limit)
            on_picked = reader.submit
            if reader.claude:
                log.info("開示をAI（Claude Code）で読みます（1日 %d 件まで）", self.cfg.tdnet_ai_limit)
            else:
                log.info("Claude Code（claude コマンド）が見つからないため、開示はAIで読まずに表題だけ残します")
        from .company import save_day
        self.tdnet = Watcher(self.notify or (lambda *a: None), cap_fn=cap, holdings=holdings,
                             state_path=self.cfg.data_dir / "tdnet_seen.json", on_picked=on_picked,
                             on_items=lambda day, items: save_day(self.cfg.data_dir, day, items))
        self.tdnet.start()
        log.info("適時開示のチェックを始めました（持ち株 %d 銘柄）", len(holdings))

    def _cap(self, symbol):
        """時価総額（円）。kabuステーションAPIから。取れなければ None。"""
        client = self.client
        if client is None:
            return None
        v = (client.symbol_info(symbol) or {}).get("TotalMarketValue")
        return float(v) if v else None

    def start_companies(self, symbols: list[str]) -> None:
        """会社のデータ（S3。PER・開示など）を、監視銘柄の分だけ先に取っておく（別スレッド）。"""
        if not self.cfg.fetch_history or os.environ.get("CANDLE_NO_HISTORY"):
            return
        from .s3data import aws
        if not aws():
            log.info("aws コマンドが無いので、会社のデータ（S3）は取りません")
            return
        from .company import Companies
        if self.companies is None:
            self.companies = Companies(self.cfg.data_dir)
            self.engine.company_fn = self.companies.at
        self.companies.prefetch(list(symbols))

    # --- クラマギ式（通知のみ） ---------------------------------------------------
    def start_kullamaggie(self, symbols: list[str], names: dict[str, str]) -> None:
        """1日1回、クラマギ式の候補を探し始める（別スレッド）。対象は、これまで監視した銘柄すべて。"""
        if not self.cfg.fetch_history or os.environ.get("CANDLE_NO_HISTORY"):
            return
        from .kullamaggie import Scanner
        if self.kull is None:
            def ranking():
                client = self.client
                return client.ranking(1, self.cfg.exchange_division) if client is not None else []
            self.kull = Scanner(self.notify or (lambda *a: None), ranking=ranking)
        past = [r[0] for r in self.store.conn.execute("SELECT DISTINCT symbol FROM watchlist").fetchall()]
        if self.kull.start(list(symbols) + past, names):
            log.info("クラマギ式の候補探しを始めました（%d 銘柄）", len(set(symbols) | set(past)))

    # --- 受信が途切れた分の、当日の足の穴埋め -----------------------------------
    def fetch_gaps(self, symbols: list[str], minutes: int) -> dict:
        """当日の足が抜けている銘柄について、公開データ（Yahoo）から当日の足を取る（ネット通信。別スレッド用）。"""
        if os.environ.get("CANDLE_NO_HISTORY") or self.engine is None or minutes not in (1, 5):
            return {}
        from .yahoo import fetch
        now = datetime.now(JST)
        if now.hour < 9:
            return {}
        open_ = now.replace(hour=9, minute=0, second=0, microsecond=0)
        got, failed = {}, 0
        for sym in symbols:
            if not sym.isdigit() and not sym[:3].isdigit():
                continue
            bars = [b for b in self.engine.history.get(sym, ()) if b.start >= open_]
            expected = int((min(now, now.replace(hour=15, minute=30)) - open_).total_seconds() // (minutes * 60))
            if len(bars) >= expected - 3:
                continue                      # ほぼ揃っている
            try:
                got[sym] = [b for b in fetch(sym, days=1, minutes=minutes) if b.start >= open_]
                failed = 0
            except Exception as e:
                failed += 1
                log.info("当日の足を取れませんでした %s: %s", sym, e)
                if failed >= 5:
                    break
            time.sleep(0.3)
        return got

    def fill_gaps(self, got: dict) -> int:
        """取った当日の足で、抜けている分だけを埋める（自分で受信した足は上書きしない）。"""
        now, added = datetime.now(JST), 0
        for sym, bars in got.items():
            h = self.engine.history[sym]
            have = {b.start for b in h}
            new = [b for b in bars if b.start not in have and b.end <= now]
            if not new:
                continue
            merged = sorted(list(h) + new, key=lambda b: b.start)
            h.clear()
            h.extend(merged)
            self.store.save_bars(new, source="yahoo", replace=False)
            added += len(new)
        return added

    # --- 過去データ（1時間足・日足）の取り込み ---------------------------------
    def fetch_history(self, symbols: list[str], fetcher=None, pause: float = 0.6) -> None:
        """上位足の流動性を見るために、過去の1時間足と日足を1日1回だけ取り込む（別スレッド）。

        kabuステーションAPIには過去の足を取る手段が無いので、公開されている株価データを使う。
        取れなくても動作には影響しない（自分で受信した分だけで表示する）。
        """
        if self._hist_started or not self.cfg.fetch_history:
            return
        if fetcher is None and os.environ.get("CANDLE_NO_HISTORY"):
            return                                  # テスト中は外へ取りに行かない
        self._hist_started = True
        mark = self.cfg.data_dir / "history_fetched.json"
        try:
            done = json.loads(mark.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            done = {}
        today = datetime.now().strftime("%Y-%m-%d")
        todo = [s for s in symbols if done.get(s) != today and s.isdigit()]

        def work():
            from .yahoo import fetch_history as default
            get, failed = fetcher or default, 0
            for sym in todo:
                try:
                    self._hist_queue.put((sym, get(sym, 60), get(sym, 1440)))
                    done[sym] = today
                    failed = 0
                except Exception as e:            # 取れない銘柄・通信できない場合は飛ばす
                    failed += 1
                    log.info("過去データを取れませんでした %s: %s", sym, e)
                    if failed >= 5:
                        self.report("history", "過去の株価データを取り込めませんでした"
                                               "（上位足の流動性は、受信した分だけで表示します）")
                        break
                time.sleep(pause)
            try:
                mark.parent.mkdir(parents=True, exist_ok=True)
                mark.write_text(json.dumps(done), encoding="utf-8")
            except OSError:
                pass

        if todo:
            threading.Thread(target=work, daemon=True).start()

    def _apply_history(self) -> None:
        """取り込んだ過去データを保存して、表示に反映する（データベースは受信スレッドからだけ触る）。"""
        for _ in range(5):
            try:
                sym, hourly, daily = self._hist_queue.get_nowait()
            except queue.Empty:
                return
            self.store.save_bars(hourly, source="history", replace=False)
            self.store.save_bars(daily, source="history", replace=False)
            self.engine.rebuild_history(sym)

    def login_failed(self) -> None:
        # 起動時に確認済みのパスワードなので消さない（消すと再接続できなくなる）。画面に知らせて再試行する。
        self.login_error = "APIパスワードが受け付けられませんでした。kabuステーションの状態を確認してください。"

    def set_client(self, client) -> None:
        """受信側が作った接続を共有する。

        kabuステーションはトークンを発行し直すと前のトークンが無効になるため、
        発注や歩み値の取得で別のトークンを作らないようにする。
        """
        self.client = client
        broker = getattr(self.engine, "broker", None)
        if broker is not None:
            broker.client = client

    def report(self, key: str, message: str | None) -> None:
        if message:
            self.problems[key] = message
        else:
            self.problems.pop(key, None)
        self._show_problems()

    def _show_problems(self) -> None:
        if self.engine is not None:
            for k in ("feed", "handle"):
                self.engine.warnings.pop(k, None)
            self.engine.warnings.update(self.problems)

    # --- ブラウザ側（web）から呼ばれる -----------------------------------------
    def login(self, password: str) -> None:
        self.login_error = ""
        self.password = password.strip()

    def request_mode(self, mode: str) -> tuple[bool, str]:
        if mode not in MODES:
            return False, "不明なモードです"
        e = self.engine
        if e is None:
            return False, "まだ起動中です"
        if mode == self.mode:
            return True, ""
        if e.trade_enabled and e.open:
            return False, "保有中のポジションがあります。先に「全ポジションを決済」を押して、決済が終わってから切り替えてください。"
        if mode == "live" and self.cfg.port != 18080:
            return False, "本番は本番用ポート（18080）でのみ使えます。config.toml の port を確認してください。"
        self.want = mode
        return True, ""

    def _refresh_wallet(self, now: datetime) -> None:
        """信用の買付余力を1分ごとに取得する（受信を止めないよう別スレッドで）。"""
        if self.client is None or (self._wallet_at and (now - self._wallet_at).total_seconds() < self._wallet_wait):
            return
        self._wallet_at = now

        def work(client=self.client):
            try:
                value = client.wallet_margin()
                self.wallet = (value, f"{now:%H:%M} 取得") if value is not None else \
                    (None, "応答に金額が含まれていません")
                self._wallet_wait = 60
            except Exception as e:
                # 失敗のたびにトークンを取り直すことになるので、次に試すまで30分あける
                self._wallet_wait = 1800
                hint = "信用口座が無いか、kabuステーション側で余力を取得できない状態です。" if "401" in str(e) else ""
                self.wallet = (None, f"取得できません。{hint}30分後にもう一度試します（{e}）")
            try:
                cash = client.wallet_cash()
                self.cash_wallet = (cash, f"{now:%H:%M} 取得") if cash is not None else (None, "応答に金額が含まれていません")
            except Exception as e:
                self.cash_wallet = (None, f"取得できません（{e}）")

        threading.Thread(target=work, daemon=True).start()

    def _fetch_tape(self, symbol: str) -> list[dict]:
        """歩み値APIから当日の約定を取る（スクイーズ検知の記録用。秒間2件の制限あり）。"""
        if self.client is None:
            raise RuntimeError("APIに接続していません")
        with self._tape_lock:          # 秒間2件の制限があるため、間隔を空けて1件ずつ
            time.sleep(0.6)
            return self.client.time_and_sales(symbol)

    # --- エンジンの作り直し -----------------------------------------------------
    def _build(self, mode: str, old: PaperEngine | None) -> PaperEngine:
        cfg = self.cfg
        h, m = map(int, cfg.exit_after.split(":"))
        ids = {s.id for s in STRATEGIES}
        enabled = set(cfg.watch_strategies if mode == "watch" else cfg.trade_strategies) & ids
        common = dict(slippage=cfg.slippage, exit_after=dtime(h, m), enabled=enabled,
                      notify=self.notify, notify_ids=set(cfg.watch_strategies) | set(NOTIFY_CHOICES),
                      settings=TradeSettings.load(cfg.data_dir / "settings.json"),
                      squeeze_log=old.squeeze_log if old is not None else None,
                      market=old.market if old is not None else None,
                      tape_fetcher=self._fetch_tape)
        risk = RiskManager(cfg.risk)
        if mode == "live":
            from .broker import KabuBroker
            from .kabu_client import KabuClient
            from .live import LiveEngine
            client = self.client or KabuClient(cfg.rest_url, self.password, timeout=5.0)
            engine = LiveEngine(self.store, risk, broker=KabuBroker(client, cfg.live),
                                stop_method=cfg.live.stop_method, **common)
        else:
            engine = PaperEngine(self.store, risk, trade_enabled=mode != "watch", **common)
        engine.on_auto_chart = self.chart_switcher
        engine.predictor = old.predictor if old is not None and old.predictor is not None else _predictor(self.store, cfg)
        engine.company_fn = self.companies.at if getattr(self, "companies", None) else None   # 買った時の会社のデータ
        flag = cfg.data_dir / "auto_chart.txt"
        engine.auto_chart = flag.exists() and flag.read_text().strip() == "1"
        if old is not None:   # 受信済みの足や価格は引き継ぐ（切り替えで判定を途切れさせない）
            engine.history, engine.prices = old.history, old.prices
            for name in ("prev_days", "hourly_past", "last_day", "daily", "_own_past", "_history_ref", "bias", "pocs",
                         "prev_bars", "va_active", "_va_done", "_va_bucket", "_reached", "_dip_done"):
                setattr(engine, name, getattr(old, name))     # 過去の足・上位足の流動性も引き継ぐ
            engine.watchlist, engine.names = old.watchlist, old.names
            engine.quotes = old.quotes
            engine.buying_power, engine.buying_power_note = self.wallet
            engine.cash_power, engine.cash_power_note = self.cash_wallet
            engine.apply_sizing()
            engine.auto_chart = old.auto_chart
            engine.risk.feed_ok = old.risk.feed_ok
            if engine.flow is not None and old.flow is not None:
                engine.flow = old.flow   # 直近の約定の流れも引き継ぐ
            if engine.walls is not None and old.walls is not None:
                engine.walls = old.walls   # 追跡中の売り板も引き継ぐ
            if engine.opening is not None and old.opening is not None:
                engine.opening, engine.open_active = old.opening, old.open_active
            engine.last_tick, engine.last_bar = old.last_tick, old.last_bar
            engine.warnings.update(self.problems)
            engine.snapshot = {}
        return engine


def _predictor(store, cfg):
    """配信で予測して照合する（記録だけ）。用意できなくても、ほかは動かす。"""
    try:
        from .predict import LivePredictor
        return LivePredictor(store, cfg.data_dir)
    except Exception as e:
        log.warning("予測の記録を始められませんでした: %s", e)
        return None
