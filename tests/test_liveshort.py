from datetime import datetime, timedelta

from candle.bars import JST
from candle.kabu_client import KabuApiError
from candle.liveshort import LiveShort, ShortConfig, floor_tick


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, sec):
        self.t += timedelta(seconds=sec)


class Fake:
    """kabuステーションのかわり。script[注文番号] = 呼ばれるたびに返す (状態, 約定株数, 値段) の並び。"""

    def __init__(self, clock, fill_px=1000.0, reject=(), unit=100, room=1e7):
        self.clock, self.fill_px, self.reject, self.unit, self.room = clock, fill_px, set(reject), unit, room
        self.sent, self.cancelled, self.n = [], [], 0
        self.when = {}                    # 注文番号 → (約定させる時刻, 値段)

    def symbol_info(self, s, ex=1):
        return {"TradingUnit": self.unit, "PriceRangeGroup": "10000"}

    def wallet_margin(self):
        return self.room

    def send_order(self, body):
        if body["FrontOrderType"] in self.reject:
            raise KabuApiError(200, "rejected")
        self.n += 1
        oid = f"O{self.n}"
        self.sent.append((oid, body))
        if body["CashMargin"] == 2:
            self.when[oid] = (self.clock(), self.fill_px)
        return oid

    def fill(self, oid, at, px):
        self.when[oid] = (at, px)

    def cancel_order(self, oid):
        self.cancelled.append(oid)
        at = self.when.get(oid)
        if not at or at[0] > self.clock():
            self.when[oid] = ("cancelled", None)

    def orders(self, id=None):
        body = dict(self.sent)[id]
        w = self.when.get(id)
        if w and w[0] == "cancelled":
            return [{"ID": id, "State": 5, "CumQty": 0, "Details": []}]
        if w and w[0] <= self.clock():
            return [{"ID": id, "State": 5, "CumQty": body["Qty"],
                     "Details": [{"RecType": 8, "Qty": body["Qty"], "Price": w[1], "ExecutionID": "E" + id}]}]
        return [{"ID": id, "State": 3, "CumQty": 0, "Details": []}]


def make(tmp_path, cfg=None, port=18080, at="10:00", **kw):
    tmp_path.mkdir(parents=True, exist_ok=True)
    clk = Clock(datetime(2027, 1, 4, int(at[:2]), int(at[3:]), tzinfo=JST))
    fk = Fake(clk, **kw)
    said = []
    ls = LiveShort(tmp_path / "x.db", lambda: fk, cfg or ShortConfig(enabled=True), port=port,
                   notify=lambda *a: said.append(a), clock=clk, sleep=clk.sleep, poll=5, spawn=lambda f, *a: None)
    return ls, fk, clk, said


def test_floor_tick():
    assert floor_tick(950.0) == 950 and floor_tick(3333.3) == 3330 and floor_tick(999.99) == 999


def test_refuses(tmp_path):
    ls, fk, clk, said = make(tmp_path, cfg=ShortConfig(enabled=False))
    assert ls.enter("stop", "1111", "A", 1000, 0.05) is False and not said
    ls, fk, clk, said = make(tmp_path / "b", port=18081)
    assert ls.enter("stop", "1111", "A", 1000, 0.05) is False and "本番用ポート" in said[-1][1]
    ls, fk, clk, said = make(tmp_path / "c")
    assert ls.enter("stop", "1111", "A", 1600, 0.05) is False and "上限" in said[-1][1]       # 100株×1600円＝16万円
    assert ls.rows("2027-01-04")[0]["state"] == "skipped" and "見送り" in said[-1][0]
    ls, fk, clk, said = make(tmp_path / "d", room=50_000)
    assert ls.enter("stop", "1111", "A", 1000, 0.05) is False and "信用新規可能額" in said[-1][1]
    ls, fk, clk, said = make(tmp_path / "e", at="15:26")
    assert ls.enter("stop", "1111", "A", 1000, 0.05) is False
    ls, fk, clk, said = make(tmp_path / "f", cfg=ShortConfig(enabled=True, kinds=["stop"]))
    assert ls.enter("gap3", "1111", "A", 1000, 0.05) is False and not fk.sent


def test_limits_and_duplicates(tmp_path):
    ls, fk, clk, said = make(tmp_path, cfg=ShortConfig(enabled=True, max_positions=2))
    ls0, *_ = make(tmp_path / "q")
    assert ls0.enter("stop", "9", "Q", 300, 0.05) and ls0._row("2027-01-04", "9")["qty"] == 300      # 300円なら300株＝9万円
    assert ls0.enter("stop", "8", "R", 1500, 0.05) and ls0._row("2027-01-04", "8")["qty"] == 100     # 1500円は100株
    assert ls.enter("stop", "1111", "A", 1000, 0.05)
    assert ls.enter("gap3", "1111", "A", 1000, 0.05) is False        # 同じ日に同じ銘柄は1回
    assert ls.enter("gap3", "2222", "B", 1000, 0.05)
    assert ls.enter("gap3", "3333", "C", 1000, 0.05) is False and "同時に持つ上限" in said[-1][1]


def test_flow_take_profit(tmp_path):
    ls, fk, clk, said = make(tmp_path)
    assert ls.enter("stop", "1111", "A", 1000, 0.05)
    tp_fill = clk() + timedelta(minutes=30)
    orig = fk.send_order

    def send(body):
        oid = orig(body)
        if body["CashMargin"] == 3:
            fk.fill(oid, tp_fill, 950.0)
        return oid
    fk.send_order = send
    ls._run("2027-01-04", "1111")
    (o1, short), (o2, cover) = fk.sent
    assert short["Side"] == "1" and short["CashMargin"] == 2 and short["FrontOrderType"] == 10 and short["Qty"] == 100
    assert cover["Side"] == "2" and cover["CashMargin"] == 3 and cover["FrontOrderType"] == 26 and cover["Price"] == 950
    assert cover["ClosePositions"] == [{"HoldID": "EO1", "Qty": 100}]
    r = ls.rows("2027-01-04")[0]
    assert r["state"] == "done" and r["exit_kind"] == "tp" and r["exit_px"] == 950 and r["entry_px"] == 1000
    assert "を売りました" in said[0][0] and "利確 +5,000円" in said[-1][0]


def test_flow_limit_then_close(tmp_path):
    ls, fk, clk, said = make(tmp_path, reject=(26,), at="15:00")
    assert ls.enter("gap3", "1111", "A", 1000, 0.05)
    orig = fk.send_order

    def send(body):
        oid = orig(body)
        if body["FrontOrderType"] == 10 and body["CashMargin"] == 3:
            fk.fill(oid, clk().replace(hour=15, minute=30), 990.0)
        return oid
    fk.send_order = send
    ls._run("2027-01-04", "1111")
    types = [b["FrontOrderType"] for _o, b in fk.sent]
    assert types == [10, 20, 10] and fk.cancelled == ["O2"] and clk().time() >= __import__('datetime').time(15, 25)
    r = ls.rows("2027-01-04")[0]
    assert r["state"] == "done" and r["exit_kind"] == "close" and r["exit_px"] == 990
    assert "引けで買い戻し +1,000円" in said[-1][0]


def test_unfilled_short_is_cancelled(tmp_path):
    ls, fk, clk, said = make(tmp_path)
    orig = fk.send_order

    def send(body):
        oid = orig(body)
        fk.when.pop(oid, None)            # 約定しない
        return oid
    fk.send_order = send
    assert ls.enter("stop", "1111", "A", 1000, 0.05)
    ls._run("2027-01-04", "1111")
    assert fk.cancelled == ["O1"] and ls.rows("2027-01-04")[0]["state"] == "unfilled" and len(fk.sent) == 1


def test_rejected_short(tmp_path):
    ls, fk, clk, said = make(tmp_path, reject=(10,))
    assert ls.enter("stop", "1111", "A", 1000, 0.05)
    ls._run("2027-01-04", "1111")
    assert ls.rows("2027-01-04")[0]["state"] == "rejected" and "受け付けられませんでした" in said[-1][0]


def test_config_parse():
    from candle.config import _short
    c = _short({"enabled": True, "kinds": ["stop"], "per_trade_yen": 200000, "unknown": 1})
    assert c.enabled and c.kinds == ["stop"] and c.per_trade_yen == 200000
    import tomllib
    ex = _short(tomllib.load(open("config.example.toml", "rb"))["live_short"])
    assert (ex.target_yen, ex.per_trade_yen, ex.max_positions, ex.max_total_yen, ex.entry_last, ex.close_at) == \
        (100000, 150000, 15, 1500000, "15:25", "15:25")
    assert _short({}).enabled is False


def test_app_wires_live_short(tmp_path, monkeypatch):
    from candle.app import App
    from candle.config import Config
    from candle.store import Store
    monkeypatch.setenv("KABU_API_PASSWORD", "pw")
    monkeypatch.delenv("CANDLE_NO_HISTORY", raising=False)
    off = App(Config(data_dir=tmp_path), notify=lambda *a: None)
    off.setup(Store(str(tmp_path / "a.db")))
    assert off.liveshort is None and off.stopfwd.live is None and off.gap3fwd.live is None
    on = App(Config(data_dir=tmp_path, live_short=ShortConfig(enabled=True)), notify=lambda *a: None)
    on.setup(Store(str(tmp_path / "b.db")))
    assert on.liveshort is not None and on.stopfwd.live is on.liveshort and on.gap3fwd.live is on.liveshort
