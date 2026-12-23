"""PUSH配信を受信して分足を作り、保存する。発注は一切行わない。"""
from __future__ import annotations

import asyncio
import threading
from collections import deque
import time
import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable

from .bars import JST, Bar, BarBuilder, in_continuous
from .config import Config
from .kabu_client import KabuApiError, KabuClient
from .store import Store
from .universe import select_universe

log = logging.getLogger(__name__)

# 記録・足生成に使う項目だけを残す（板全体は保存しない）
RAW_FIELDS = ("Symbol", "CurrentPrice", "CurrentPriceTime", "TradingVolume", "TradingValue",
              "VWAP", "HighPrice", "LowPrice", "BidPrice", "AskPrice", "BidQty", "AskQty")


def _parse_time(value) -> datetime | None:
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(value)
    except ValueError:
        return None
    return ts.replace(tzinfo=JST) if ts.tzinfo is None else ts.astimezone(JST)


class Pipeline:
    """配信1件 → 足生成 → 保存。実接続と記録データの再生で共通に使う。"""

    def __init__(self, store: Store, minutes: int = 5, raw_dir: Path | None = None,
                 on_bar: Callable[[Bar], None] | None = None,
                 on_price: Callable[[str, float, datetime], None] | None = None,
                 on_board: Callable[[str, dict, datetime], None] | None = None,
                 board_saver=None):
        self.store = store
        self.board_saver = board_saver
        self.builder = BarBuilder(minutes)
        self.raw_dir = raw_dir
        self.on_bar = on_bar
        self.on_price = on_price
        self.on_board = on_board
        self.messages = 0
        self._raw_file = None
        self._raw_day = None

    def handle(self, msg: dict, recv: datetime | None = None) -> list[Bar]:
        self.messages += 1
        slim = {k: msg.get(k) for k in RAW_FIELDS}
        if self.raw_dir is not None:
            self._record(slim, recv or datetime.now(JST))
        if self.board_saver is not None and slim["Symbol"]:
            try:
                self.board_saver.on_msg(str(slim["Symbol"]), msg, recv or datetime.now(JST))
            except Exception:
                log.exception("板の保存でエラーが発生しました")
        if self.on_board and slim["Symbol"]:
            self.on_board(str(slim["Symbol"]), msg, recv or datetime.now(JST))
        ts = _parse_time(slim["CurrentPriceTime"])
        if ts is None or not slim["Symbol"]:
            return []
        bars = self.builder.on_tick(str(slim["Symbol"]), ts, slim["CurrentPrice"],
                                    slim["TradingVolume"], slim["HighPrice"], slim["LowPrice"],
                                    slim["VWAP"])
        self._emit(bars)
        if self.on_price and slim["CurrentPrice"] is not None:
            self.on_price(str(slim["Symbol"]), float(slim["CurrentPrice"]), ts)
        return bars

    def flush(self, now: datetime | None = None) -> list[Bar]:
        bars = self.builder.flush(now or datetime.now(JST))
        self._emit(bars)
        return bars

    def finish(self) -> list[Bar]:
        bars = self.builder.close_all()
        self._emit(bars)
        if self._raw_file:
            self._raw_file.close()
            self._raw_file = None
        if self.board_saver is not None:
            self.board_saver.close()
        return bars

    def _emit(self, bars: list[Bar]) -> None:
        if not bars:
            return
        self.store.save_bars(bars)
        for b in bars:
            log.debug("足確定 %s %s O%s H%s L%s C%s V%s%s", b.symbol, b.start.strftime("%H:%M"),
                      b.open, b.high, b.low, b.close, b.volume, "" if b.complete else " (不完全)")
            if self.on_bar:
                self.on_bar(b)

    def _record(self, slim: dict, recv: datetime) -> None:
        day = recv.strftime("%Y%m%d")
        if day != self._raw_day:
            if self._raw_file:
                self._raw_file.close()
            self.raw_dir.mkdir(parents=True, exist_ok=True)
            self._raw_file = open(self.raw_dir / f"{day}.jsonl", "a", encoding="utf-8")
            self._raw_day = day
        self._raw_file.write(json.dumps({"recv": recv.isoformat(), **slim},
                                        ensure_ascii=False) + "\n")


def replay(lines: Iterable[str], store: Store, minutes: int = 5) -> Pipeline:
    """記録したJSONLを再生して足を作り直す（検証・バックテスト用）。"""
    pipe = Pipeline(store, minutes)
    for line in lines:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        recv = _parse_time(msg.get("recv"))
        pipe.handle(msg, recv)
        if recv:
            pipe.flush(recv)
    pipe.finish()
    return pipe


def market_sources(cfg: Config, client) -> tuple[list[dict], dict, dict, dict]:
    """地合いの判定に使う先物・TOPIXの登録内容を用意する。

    戻り値: (登録する項目, 銘柄コード→種類, 種類→表示名, 種類→取得できない理由)
    """
    items, symbols, labels, problems = [], {}, {"fut": "日経225先物", "topix": "TOPIX"}, {}
    if cfg.market_future:
        try:
            info = client.future_symbol(cfg.market_future, 0)
            sym = str(info["Symbol"])
            items.append({"Symbol": sym, "Exchange": cfg.market_future_exchange})
            symbols[sym] = "fut"
            labels["fut"] = info.get("SymbolName") or labels["fut"]
        except Exception as e:
            problems["fut"] = f"先物の銘柄コードを取得できませんでした（{e}）"
    else:
        problems["fut"] = "設定で使わないことになっています"
    if cfg.market_topix:
        items.append({"Symbol": cfg.market_topix, "Exchange": 1})
        symbols[cfg.market_topix] = "topix"
    else:
        problems["topix"] = "設定で使わないことになっています"
    # 今の相場の状態（隠れマルコフ・分足）を出すための 1321・1306。表示だけで、売買や地合いの判定には使わない
    for sym, key, name in (("1321", "hmm_nk", "1321 日経225連動型"), ("1306", "hmm_tp", "1306 TOPIX連動型")):
        if sym not in symbols:
            items.append({"Symbol": sym, "Exchange": 1})
            symbols[sym] = key
            labels[key] = name
    return items, symbols, labels, problems


class _EngineSink:
    """エンジン1つをそのまま使う場合の受け口（コマンドでモードを指定して起動したとき）。"""

    def __init__(self, cfg: Config, engine):
        self.cfg, self.engine = cfg, engine

    def on_bar(self, bar) -> None:
        if self.engine:
            self.engine.on_bar(bar)

    def on_price(self, symbol, price, ts) -> None:
        if self.engine:
            self.engine.on_price(symbol, price, ts)

    def on_clock(self, now) -> None:
        if self.engine:
            self.engine.on_clock(now)

    def on_board(self, symbol, msg, now) -> None:
        if self.engine:
            self.engine.on_board(symbol, msg, now)

    def set_feed(self, ok: bool) -> None:
        if self.engine:
            self.engine.set_feed(ok)

    def set_universe(self, symbols, names, minutes) -> None:
        if self.engine:
            self.engine.watchlist, self.engine.names = symbols, names
            self.engine.load_history(symbols, minutes)

    @property
    def password(self) -> str:
        return self.cfg.api_password

    def login_failed(self) -> None:
        pass

    def set_client(self, client) -> None:
        pass

    def set_market(self, symbols, labels, problems) -> None:
        if self.engine:
            self.engine.market.set_sources(symbols, labels, problems)

    def report(self, key: str, message: str | None) -> None:
        """接続や処理の問題を画面に出す（message が None なら解消）。"""
        if self.engine:
            if message:
                self.engine.warnings[key] = message
            else:
                self.engine.warnings.pop(key, None)


SILENCE_SEC = 120          # 取引時間中に、個別株の配信がこの秒数届かなければ接続し直す
REFRESH_AT = (8, 45)       # 日をまたいで動かし続けているときは、この時刻に接続し直す（監視銘柄も選び直す）


def reconnect_reason(now: datetime, connected_at: datetime, last_stock: datetime | None) -> str | None:
    """つながったままでも、接続し直すべきかを判断する。理由を返す（不要なら None）。

    ・取引時間中なのに、個別株の配信が SILENCE_SEC 秒以上届いていない
      （kabuステーションの再ログインやメンテナンスで、配信の登録が消えていることがある）
    ・日をまたいで動かし続けていて、新しい日の朝になった（監視銘柄を選び直し、登録し直す）
    """
    now, connected_at = now.astimezone(JST), connected_at.astimezone(JST)
    refresh = now.replace(hour=REFRESH_AT[0], minute=REFRESH_AT[1], second=0, microsecond=0)
    if connected_at < refresh <= now:
        return "新しい取引日になったため、監視銘柄を選び直して接続し直します"
    if not in_continuous(now):
        return None                                    # 昼休み・引けの後は、届かなくて当たり前
    session = now.replace(hour=9 if now.hour < 12 else 12, minute=0 if now.hour < 12 else 30,
                          second=0, microsecond=0)     # 今の場（前場・後場）の始まり
    since = max(connected_at, session, last_stock.astimezone(JST) if last_stock else session)
    if (now - since).total_seconds() >= SILENCE_SEC:
        return f"取引時間中なのに、株価が{SILENCE_SEC // 60}分以上届いていないため、接続し直します"
    return None



def _sync_connect(url: str):
    """PUSH配信に（別スレッド用の同期版で）つなぐ。localhost宛てなのでOSのプロキシ設定は使わない。"""
    import inspect
    from websockets.sync.client import connect
    extra = {"proxy": None} if "proxy" in inspect.signature(connect).parameters else {}
    # kabuステーションは ping に応答しないので、ping は送らない
    return connect(url, max_size=None, ping_interval=None, **extra)

class Reconnect(Exception):
    """つながったままだが、接続し直す必要がある。"""


async def run_collector(cfg: Config, stop: asyncio.Event | None = None,
                        engine_factory=None, app=None) -> None:
    """トークン取得 → 監視銘柄選定 → 登録 → PUSH受信。切断時は自動で再接続する。

    app を渡すと、パスワードの入力とモードの切り替えをブラウザから行える。
    """
    import websockets  # 実接続時のみ必要

    try:   # websockets 15以降は、WindowsのOSのプロキシ設定を自動で使う。localhost宛てなので使わせない
        import inspect as _inspect
        _NO_PROXY = {"proxy": None} if "proxy" in _inspect.signature(websockets.connect.__init__).parameters else {}
    except (TypeError, ValueError):
        _NO_PROXY = {}

    stop = stop or asyncio.Event()
    store = Store(cfg.db_path)
    if app is not None:
        app.setup(store)
        sink = app
    else:
        sink = _EngineSink(cfg, engine_factory(store) if engine_factory else None)
    saver = None
    if cfg.board_save:
        from .boardsave import BoardSaver
        saver = BoardSaver(cfg.data_dir / "boardsave")
    pipe = Pipeline(store, cfg.bar_minutes, cfg.data_dir / "raw" if cfg.record_raw else None,
                    on_bar=sink.on_bar, on_price=sink.on_price, on_board=sink.on_board, board_saver=saver)
    feed = sink.set_feed

    async def flusher():
        while not stop.is_set():
            await asyncio.sleep(1)
            pipe.flush()
            if saver is not None:
                try:
                    saver.on_clock(datetime.now(JST))
                except Exception:
                    log.exception("板の保存でエラーが発生しました")
            try:
                sink.on_clock(datetime.now(JST))
            except Exception:
                log.exception("定期処理でエラーが発生しました")

    flush_task = asyncio.create_task(flusher())
    backoff = 1.0
    errors = 0
    keep_symbols: list[str] = []
    silent_count = 0
    try:
        while not stop.is_set():
            try:
                while not sink.password and not stop.is_set():   # ブラウザでの入力を待つ
                    await asyncio.sleep(0.5)
                if stop.is_set():
                    break
                client = KabuClient(cfg.rest_url, sink.password)
                sink.set_client(client)   # 発注や歩み値の取得も同じ接続（同じトークン）を使う
                try:
                    await asyncio.to_thread(client.token)
                except KabuApiError as e:
                    if e.status == 401:
                        sink.login_failed()
                    raise
                # SQLiteは作成したスレッドでのみ使えるため、ここは同期で呼ぶ（起動時のみ・短時間）
                # 先物・TOPIX（地合いの判定用）の分だけ、個別株の枠を空ける
                extras, mkt_symbols, mkt_labels, mkt_problems = await asyncio.to_thread(
                    market_sources, cfg, client)
                size = cfg.universe_size
                cfg.universe_size = max(1, min(size, 50 - len(extras)))
                try:
                    if keep_symbols:            # 取引時間中のつなぎ直しは、同じ銘柄のまま（途中で入れ替えない）
                        symbols = list(dict.fromkeys(keep_symbols + store.open_symbols()))
                    else:
                        symbols = select_universe(cfg, client, store, must=store.open_symbols())
                finally:
                    cfg.universe_size = size
                keep_symbols = []
                await asyncio.to_thread(client.unregister_all)
                await asyncio.to_thread(client.register, symbols)
                if extras:
                    try:
                        done = await asyncio.to_thread(client.register_items, extras)
                        got = {str(d.get("Symbol")) for d in done}
                        for sym, key in list(mkt_symbols.items()):
                            if sym not in got:
                                mkt_problems[key] = "登録できませんでした（kabuステーションが受け付けませんでした）"
                                del mkt_symbols[sym]
                    except Exception as e:
                        for key in set(mkt_symbols.values()):
                            mkt_problems[key] = f"登録できませんでした（{e}）"
                        mkt_symbols = {}
                sink.set_market(mkt_symbols, mkt_labels, mkt_problems)
                log.info("監視銘柄 %d 件を登録しました: %s", len(symbols), " ".join(symbols))
                # 保存済みの足の読み込みは、配信につなぐ前に済ませる（つないだ後だと受信が止まり、
                # kabuステーションに切られる）
                t0 = time.monotonic()
                sink.set_universe(symbols, store.known_names(), cfg.bar_minutes)
                log.info("保存済みの足を読み込みました（%.1f秒）", time.monotonic() - t0)
                if hasattr(sink, "fetch_gaps"):
                    # 受信が途切れていた分の当日の足を、公開データから取って埋める
                    try:
                        got = await asyncio.to_thread(sink.fetch_gaps, symbols, cfg.bar_minutes)
                        n = sink.fill_gaps(got) if got else 0
                        if n:
                            log.info("抜けていた当日の足 %d 本を公開データで埋めました（%d 銘柄）", n, len(got))
                    except Exception:
                        log.exception("当日の足の穴埋めでエラーが発生しました")
                # 受信は別スレッドで行う。candle の処理が重くても、受信が止まって切られないように
                ws = await asyncio.to_thread(_sync_connect, cfg.ws_url)
                inbox: deque = deque()
                failure: list = []

                def reader():
                    try:
                        while True:
                            inbox.append(ws.recv())
                    except Exception as e:
                        failure.append(e)

                threading.Thread(target=reader, daemon=True).start()
                if True:
                    log.info("PUSH配信に接続しました (%s)", cfg.ws_url)
                    opened = time.monotonic()
                    feed(True)
                    sink.report("feed", None)
                    connected_at, last_stock, checked = datetime.now(JST), None, 0.0
                    market = set(mkt_symbols)
                    try:
                        while not stop.is_set():
                            now_t = time.monotonic()
                            if backoff > 1.0 and now_t - opened >= 60:
                                backoff = 1.0       # 1分つながり続けたら、待ち時間を元に戻す
                            if now_t - checked >= 5:
                                checked = now_t
                                why = reconnect_reason(datetime.now(JST), connected_at, last_stock)
                                if why:
                                    raise Reconnect(why)
                            if failure and not inbox:
                                raise failure[0]            # 切断などの例外をここで出す
                            if not inbox:
                                await asyncio.sleep(0.05)
                                continue
                            raw = inbox.popleft()
                            if len(inbox) > 2000 and len(inbox) % 1000 == 0:
                                log.warning("配信の処理が追いついていません（未処理 %d 件）", len(inbox))
                            try:
                                data = json.loads(raw)
                                if str(data.get("Symbol")) not in market:
                                    if last_stock is None and in_continuous(datetime.now(JST)):
                                        sink.report("silence", None)      # 取引時間中に株価が届き始めた
                                        silent_count = 0
                                    last_stock = datetime.now(JST)
                                t1 = time.monotonic()
                                pipe.handle(data)
                                if time.monotonic() - t1 > 1.0:
                                    log.warning("配信1件の処理に %.1f 秒かかりました（%s）",
                                                time.monotonic() - t1, data.get("Symbol"))
                            except Exception as e:
                                # 1件の処理の失敗で受信全体を止めない。原因は画面とログに残す。
                                errors += 1
                                if errors <= 5 or errors % 500 == 0:
                                    log.exception("配信の処理でエラーが発生しました（%d回目）", errors)
                                sink.report("handle", f"配信の処理でエラーが発生しています（{errors}回）: "
                                                      f"{type(e).__name__}: {e}")
                            await asyncio.sleep(0)    # 受信側に順番を回す
                    finally:
                        ws.close()
            except asyncio.CancelledError:
                raise
            except Reconnect as e:
                log.warning("%s", e)
                silent_count = silent_count + 1 if "新しい取引日" not in str(e) else 0
                if silent_count >= 2:
                    sink.report("silence", "取引時間中なのに、kabuステーションから個別株の株価が届いていません。"
                                           "登録し直しても直らない場合は、kabuステーションを再起動してログインし直してください。")
                if "新しい取引日" not in str(e):
                    keep_symbols = list(symbols)
                sink.report("feed", f"{e}（{datetime.now(JST):%H:%M}）")
                pipe.builder.mark_gap()
                continue                    # すぐに、トークン取得・銘柄選び・登録からやり直す
            except Exception as e:  # 切断・kabuステーション未起動など
                feed(False)  # 切断中は新規の仮想買いを止める
                pipe.builder.mark_gap()
                log.warning("接続エラー: %s — %.0f秒後に再接続します", e, backoff)
                sink.report("feed", f"kabuステーションに接続できていません: {type(e).__name__}: {e}")
                try:
                    await asyncio.wait_for(stop.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2, 60.0)
    finally:
        flush_task.cancel()
        pipe.finish()
        store.close()
        log.info("終了しました（受信 %d 件）", pipe.messages)
