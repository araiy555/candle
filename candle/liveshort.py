"""テスト売買（窓+3%・ストップ高の翌日）と同じ判断で、本物の空売りの注文を出す。ここは実際のお金が動く。

流れ（1銘柄ずつ別スレッド）
  1. テスト売買が「売った」と判断した瞬間に enter() が呼ばれる
  2. 上限を確かめる（1単元15万円まで・同時に15銘柄・合計150万円・信用新規可能額・同じ日に同じ銘柄は1回だけ）
     株数は1銘柄だいたい10万円になるように決める。見送った分も記録と通知に残す
  3. 信用新規売り・成行を出し、約定を待つ（60秒で約定しなければ取り消す）
  4. 約定したら、約定値の 5%下に返済買いの「不成（後場）」を出す
     （場中は指値＝利確、引けまで約定しなければ引けで成行＝テスト売買の「引けで買い戻し」と同じ）
     不成を受け付けない場合は指値にして、15:25 に取り消して成行（引けの板寄せ＝引けの値段）で買い戻す
  5. 約定したら結果を通知する。15:24 になっても返済の注文が生きていなければ、成行で返済する

config.toml の [live_short] で enabled = true にしたときだけ動く。本番用ポート（18080）でないと動かない。
注文はすべて、このファイルの中だけで組み立てる。
"""
from __future__ import annotations

import logging
import math
import sqlite3
import threading
import time as _time
from dataclasses import dataclass, field
from datetime import datetime, time

from .bars import JST
from .kabu_client import KabuApiError
from .trade import tick_size

log = logging.getLogger(__name__)

KIND_NAMES = {"stop": "ストップ高の翌日", "gap3": "窓+3%"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS live_short (
    day TEXT NOT NULL, symbol TEXT NOT NULL, kind TEXT, name TEXT, qty INTEGER, signal_px REAL, tp_rate REAL,
    state TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
    order_id TEXT, entry_px REAL, entry_time TEXT, holds TEXT,
    tp_px REAL, tp_order_id TEXT, tp_type TEXT, close_order_id TEXT,
    exit_px REAL, exit_time TEXT, exit_kind TEXT,
    PRIMARY KEY (day, symbol));
"""
OPEN_STATES = ("sending", "entered", "closing")


@dataclass
class ShortConfig:
    enabled: bool = False
    kinds: list = field(default_factory=lambda: ["stop", "gap3"])   # stop=ストップ高の翌日, gap3=窓+3%
    target_yen: float = 100_000        # 1銘柄の目安。これに近くなるように株数を決める（最低1単元）
    per_trade_yen: float = 150_000     # 1回の上限。1単元がこれを超える株は見送る
    max_positions: int = 15            # 同時に持つ上限（全部の手法で）
    max_total_yen: float = 1_500_000   # 同時に持つ金額の合計の上限（追証を防ぐ）
    margin_trade_type: int = 1         # 1=制度信用, 3=一般信用（デイトレ）
    entry_last: str = "15:25"          # これより後は新しく売らない（テスト売買と同じ）
    close_at: str = "15:25"            # 不成が使えなかったとき、指値を取り消して引けで買い戻す時刻（テスト売買と同じ）


def _t(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def floor_tick(px: float, group: str = "10000") -> float:
    """px 以下で一番近い呼値（買いの指値は、利確の値段より高くしない）。"""
    t = tick_size(px, group)
    return round(math.floor(round(px / t, 6)) * t, 1)


class LiveShort:
    def __init__(self, db_path, client, cfg: ShortConfig, exchange: int = 9, account_type: int = 4, port: int = 18080,
                 notify=None, clock=None, sleep=_time.sleep, poll: float = 5.0, spawn=None):
        self.db_path = str(db_path)
        self.client = client              # 呼ぶと KabuClient（無ければ None）を返す
        self.cfg = cfg
        self.exchange = exchange
        self.account_type = account_type
        self.port = port
        self.notify = notify
        self.clock = clock or (lambda: datetime.now(JST))
        self.sleep = sleep
        self.poll = poll
        self.spawn = spawn or (lambda fn, *a: threading.Thread(target=fn, args=a, daemon=True).start())
        self._lock = threading.Lock()
        with self._conn() as c:
            c.executescript(SCHEMA)

    # --- 記録 ---
    def _conn(self):
        return sqlite3.connect(self.db_path, timeout=10)

    def _set(self, day, symbol, **kw):
        with self._conn() as c:
            c.execute(f"UPDATE live_short SET {','.join(k + '=?' for k in kw)} WHERE day=? AND symbol=?",
                      (*kw.values(), day, symbol))

    def _row(self, day, symbol) -> dict | None:
        with self._conn() as c:
            c.row_factory = sqlite3.Row
            r = c.execute("SELECT * FROM live_short WHERE day=? AND symbol=?", (day, symbol)).fetchone()
        return dict(r) if r else None

    def rows(self, day: str) -> list[dict]:
        with self._conn() as c:
            c.row_factory = sqlite3.Row
            return [dict(r) for r in c.execute("SELECT * FROM live_short WHERE day=? ORDER BY entry_time", (day,))]

    def _say(self, title, body, symbol=None):
        log.info("%s %s", title, body.replace("\n", " / "))
        if self.notify:
            try:
                self.notify(title, body, symbol)
            except Exception:
                log.exception("通知を送れませんでした")

    # --- 注文の中身 ---
    def _base(self, symbol: str, qty: int) -> dict:
        return {"Symbol": symbol, "Exchange": self.exchange, "SecurityType": 1, "MarginTradeType": self.cfg.margin_trade_type,
                "AccountType": self.account_type, "Qty": int(qty), "ExpireDay": 0}

    def short_body(self, symbol: str, qty: int) -> dict:
        """信用新規売り・成行。"""
        return {**self._base(symbol, qty), "Side": "1", "CashMargin": 2, "DelivType": 0, "FrontOrderType": 10, "Price": 0}

    def cover_body(self, symbol: str, qty: int, order_type: int, price: float = 0, holds=None) -> dict:
        """信用返済買い。order_type 26=不成（後場）・20=指値・16=引成（後場）・10=成行。"""
        from .broker import KabuBroker
        return {**self._base(symbol, qty), "Side": "2", "CashMargin": 3, "DelivType": 2,
                **KabuBroker._target(qty, holds), "FrontOrderType": order_type, "Price": price}

    def _send(self, body: dict) -> str:
        cl = self.client()
        if cl is None:
            raise RuntimeError("kabuステーションにつながっていません")
        try:
            return cl.send_order(body)
        except KabuApiError:
            if "ClosePositions" not in body:
                raise
            retry = {k: v for k, v in body.items() if k != "ClosePositions"}
            return cl.send_order({**retry, "ClosePositionOrder": 0})

    def _status(self, order_id: str):
        from .broker import parse_order, OrderStatus
        cl = self.client()
        if cl is None:
            return OrderStatus(False)
        rows = cl.orders(id=order_id)
        row = next((r for r in rows if r.get("ID") == order_id), None)
        return parse_order(row) if row else OrderStatus(False)

    # --- 入口（テスト売買から呼ばれる） ---
    def enter(self, kind: str, symbol: str, name: str, signal_px: float, tp_rate: float) -> bool:
        """テスト売買が売ったと判断した時に呼ぶ。条件を満たせば別スレッドで本物の注文を出す。"""
        if not self.cfg.enabled or kind not in self.cfg.kinds:
            return False
        now = self.clock()
        day = now.date().isoformat()
        label = KIND_NAMES.get(kind, kind)
        why, qty = self._check(day, now, symbol, signal_px)
        if why:
            if not why.startswith("今日はもう"):
                try:                          # 見送った分も残す（テスト売買とどれだけずれたかを後で数える）
                    with self._conn() as c:
                        c.execute("INSERT INTO live_short (day, symbol, kind, name, qty, signal_px, tp_rate, state, note, entry_time) "
                                  "VALUES (?,?,?,?,0,?,?,'skipped',?,?)",
                                  (day, symbol, kind, name, signal_px, tp_rate, why, now.strftime("%H:%M:%S")))
                except sqlite3.IntegrityError:
                    pass
            self._say(f"【本番】{label} {symbol} {name} は見送り（テスト売買では売り）", why, symbol)
            return False
        with self._lock:
            try:
                with self._conn() as c:
                    c.execute("INSERT INTO live_short (day, symbol, kind, name, qty, signal_px, tp_rate, state) "
                              "VALUES (?,?,?,?,?,?,?,'sending')",
                              (day, symbol, kind, name, qty, signal_px, tp_rate))
            except sqlite3.IntegrityError:
                return False                  # 同じ日に同じ銘柄はもう売った（ほかの手法もふくめて）
        self.spawn(self._safe, day, symbol)
        return True

    def _check(self, day, now, symbol, px) -> tuple[str | None, int]:
        """(売れない理由（無ければ None）, 売る株数)。"""
        why = self._why(day, now, symbol, px)
        return (why, 0) if isinstance(why, str) else (None, why)

    def _why(self, day, now, symbol, px):
        """売れない理由の文字列か、売る株数。"""
        if self.port != 18080:
            return "本番用ポート（18080）ではないので注文しません"
        if now.time() > _t(self.cfg.entry_last):
            return f"{self.cfg.entry_last} より後なので新しく売りません"
        if self._row(day, symbol):
            return "今日はもうこの銘柄を売りました"
        cl = self.client()
        if cl is None:
            return "kabuステーションにつながっていません"
        try:
            info = cl.symbol_info(symbol, 1) or {}
        except Exception as e:
            return f"銘柄情報を取れませんでした：{e}"
        unit = int(info.get("TradingUnit") or 100)
        if unit * px > self.cfg.per_trade_yen:
            return f"1単元（{unit}株）で {unit * px:,.0f}円 になり、上限 {self.cfg.per_trade_yen:,.0f}円 を超えます"
        qty = unit * max(1, int(self.cfg.target_yen // (unit * px)))
        yen = qty * px
        open_rows = [r for r in self.rows(day) if r["state"] in OPEN_STATES]
        if len(open_rows) >= self.cfg.max_positions:
            return f"同時に持つ上限（{self.cfg.max_positions}銘柄）です"
        used = sum((r["entry_px"] or r["signal_px"] or 0) * (r["qty"] or 0) for r in open_rows)
        if used + yen > self.cfg.max_total_yen:
            return f"合計の金額が上限 {self.cfg.max_total_yen:,.0f}円 を超えます（今 {used:,.0f}円）"
        try:
            room = cl.wallet_margin()
        except Exception:
            room = None
        if room is not None and room < yen:
            return f"信用新規可能額 {room:,.0f}円 が足りません"
        return qty

    def _safe(self, day, symbol):
        try:
            self._run(day, symbol)
        except Exception as e:
            log.exception("本番の空売りでエラー %s", symbol)
            r = self._row(day, symbol) or {}
            self._set(day, symbol, state="error", note=f"エラー：{str(e)[:200]}")
            self._say(f"【本番】{symbol} {r.get('name') or ''} でエラー", f"{e}\n証券会社の画面で注文と建玉を確かめてください", symbol)

    # --- 1銘柄の流れ ---
    def _run(self, day, symbol):
        r = self._row(day, symbol)
        label = KIND_NAMES.get(r["kind"], r["kind"])
        nm = f"{symbol} {r['name'] or ''}"
        if r["state"] == "sending" and not r["order_id"]:
            try:
                oid = self._send(self.short_body(symbol, r["qty"]))
            except Exception as e:
                self._set(day, symbol, state="rejected", note=f"注文を受け付けられませんでした：{str(e)[:200]}")
                self._say(f"【本番】{label} {nm} の売りを受け付けられませんでした", str(e)[:300], symbol)
                return
            self._set(day, symbol, order_id=oid)
            r["order_id"] = oid
        # 約定を待つ（60秒。約定しなければ取り消す）
        if r["state"] == "sending":
            st = None
            for k in range(int(60 / self.poll) + 1):
                st = self._status(r["order_id"])
                if st.done:
                    break
                self.sleep(self.poll)
            if not st.done:
                try:
                    self.client().cancel_order(r["order_id"])
                except Exception:
                    pass
                for _k in range(6):
                    st = self._status(r["order_id"])
                    if st.done:
                        break
                    self.sleep(self.poll)
            if not st.cum_qty:
                self._set(day, symbol, state="unfilled", note="売りが約定しませんでした（取り消し）")
                self._say(f"【本番】{label} {nm} の売りは約定しませんでした", "取り消しました", symbol)
                return
            qty = st.cum_qty
            px = st.avg_price
            holds = ",".join(f"{h}:{q}" for h, q in st.fills)
            now = self.clock()
            self._set(day, symbol, state="entered", qty=qty, entry_px=px, entry_time=now.strftime("%H:%M:%S"), holds=holds)
            r.update(state="entered", qty=qty, entry_px=px, holds=holds)
        holds = [(h.split(":")[0], int(h.split(":")[1])) for h in (r["holds"] or "").split(",") if ":" in h]
        # 利確（不成）を置く
        if not r.get("tp_order_id"):
            try:
                group = str((self.client().symbol_info(symbol, 1) or {}).get("PriceRangeGroup") or "10000")
            except Exception:
                group = "10000"
            tp = floor_tick(r["entry_px"] * (1 - r["tp_rate"]), group)
            try:
                oid, typ = self._send(self.cover_body(symbol, r["qty"], 26, tp, holds)), "funari"
            except Exception as e:
                log.warning("不成を受け付けられなかったので指値にします %s: %s", symbol, e)
                oid, typ = self._send(self.cover_body(symbol, r["qty"], 20, tp, holds)), "limit"
            self._set(day, symbol, tp_px=tp, tp_order_id=oid, tp_type=typ)
            r.update(tp_px=tp, tp_order_id=oid, tp_type=typ)
            self._say(f"【本番・空売り】{label} {nm} を売りました",
                      f"{r['qty']}株 {r['entry_px']:g}円で売り（{r['qty'] * r['entry_px']:,.0f}円）\n"
                      f"利確の買い戻し {tp:g}円（5%下）。届かなければ引けで買い戻します", symbol)
        self._watch(day, symbol, r, holds)

    def _watch(self, day, symbol, r, holds):
        label = KIND_NAMES.get(r["kind"], r["kind"])
        nm = f"{symbol} {r['name'] or ''}"
        close_at = _t(self.cfg.close_at)
        oid = r.get("close_order_id") or r["tp_order_id"]
        switched = bool(r.get("close_order_id"))
        need = r["qty"]
        while True:
            st = self._status(oid)
            now = self.clock()
            if st.done and st.cum_qty >= need:
                kind = "tp" if not switched and now.time() < time(15, 25) else "close"
                px = st.avg_price
                y = (r["entry_px"] - px) * r["qty"]
                self._set(day, symbol, state="done", exit_px=px, exit_time=now.strftime("%H:%M:%S"), exit_kind=kind)
                self._say(f"【本番・空売り】{label} {nm} {'利確' if kind == 'tp' else '引けで買い戻し'} {y:+,.0f}円",
                          f"{r['qty']}株 {r['entry_px']:g}円で売り → {px:g}円で買い戻し（費用・金利の前）", symbol)
                return
            if st.done and st.cum_qty < need:
                # 取消・失効した。残りを引成か成行で返済する
                left = need - st.cum_qty
                t = 16 if now.time() < time(15, 25) else 10
                oid = self._send(self.cover_body(symbol, left, t, 0, holds))
                switched, need = True, left
                self._set(day, symbol, state="closing", close_order_id=oid, note="返済の注文が終わっていたので出し直した")
                self._say(f"【本番】{label} {nm} 返済の注文を出し直しました", f"{left}株を{'引成' if t == 16 else '成行'}で返済", symbol)
            elif r["tp_type"] == "limit" and not switched and now.time() >= close_at:
                try:
                    self.client().cancel_order(oid)
                except Exception as e:
                    log.warning("指値を取り消せませんでした %s: %s", symbol, e)
                self.sleep(self.poll)
                st = self._status(oid)
                if st.done and st.cum_qty >= need:
                    continue                      # 取り消す前に利確した
                left = need - st.cum_qty
                t = 10 if now.time() >= time(15, 25) else 16     # 15:25 からは引けの板寄せ。成行は引けの値段で約定
                oid = self._send(self.cover_body(symbol, left, t, 0, holds))
                switched, need = True, left
                self._set(day, symbol, state="closing", close_order_id=oid)
            elif now.time() >= time(15, 45):
                self._set(day, symbol, note="15:45 になっても買い戻しの約定が確かめられません")
                self._say(f"【本番】{label} {nm} 買い戻しを確かめられません", "証券会社の画面で建玉を確かめてください", symbol)
                return
            self.sleep(self.poll)

    def resume(self):
        """起動し直したとき、今日の持っている分の見張りを続ける。"""
        day = self.clock().date().isoformat()
        for r in self.rows(day):
            if r["state"] in ("entered", "closing") or (r["state"] == "sending" and r["order_id"]):
                self.spawn(self._safe, day, r["symbol"])
