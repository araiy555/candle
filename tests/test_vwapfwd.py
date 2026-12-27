import sqlite3
from datetime import datetime, timedelta

from candle.bars import JST
from candle import vwapfwd as V


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += timedelta(seconds=max(s, 1))


class Client:
    """A は 14:30 に VWAP の+2%、B はずっと VWAP 近く、C は+2%だが約定が古い。引けは A 1000。"""
    def __init__(self, clk):
        self.clk = clk

    def board(self, s):
        now = self.clk()
        t = (now - timedelta(seconds=10)).isoformat()
        if s == V.INDEX:
            return dict(CurrentPrice=1000 if now.time() < V.CLOSE_AT else 990, CurrentPriceTime=t, CurrentPriceStatus=1)
        if now.time() >= V.CLOSE_AT:
            return dict(CurrentPrice=1000, CurrentPriceTime=now.replace(hour=15, minute=30).isoformat())
        if s == "A":
            px = 1020 if now.time() >= datetime(2026, 12, 28, 14, 30).time() else 1000
            return dict(CurrentPrice=px, VWAP=1000, PreviousClose=990, CurrentPriceTime=t, CurrentPriceStatus=1,
                        AskPrice=px - 1, BidPrice=px + 1, SymbolName="えー")
        if s == "C":
            return dict(CurrentPrice=1020, VWAP=1000, PreviousClose=990, CurrentPriceStatus=1,
                        CurrentPriceTime=(now - timedelta(seconds=300)).isoformat())
        return dict(CurrentPrice=1001, VWAP=1000, PreviousClose=990, CurrentPriceTime=t, CurrentPriceStatus=1)

    def symbol_info(self, s):
        return dict(MarginSell=True)


def test_day(tmp_path):
    clk = Clock(datetime(2026, 12, 28, 13, 5, tzinfo=JST))
    db = tmp_path / "x.db"
    f = V.VwapForward(db, lambda: Client(clk), tmp_path, sleep=clk.sleep, clock=clk,
                      uni=lambda d: ([("A", 301, 2e8), ("B", 302, 2e8), ("C", 303, 2e8)], "2026-12-25"))
    f.run_day()
    c = sqlite3.connect(db)
    rows = c.execute("SELECT symbol,time,last,bid,close,ix,ix_close,shortable FROM vwapfwd").fetchall()
    assert [r[0] for r in rows] == ["A"]
    assert rows[0][1] >= "14:30" and rows[0][2] == 1020 and rows[0][3] == 1019 and rows[0][4] == 1000
    assert rows[0][5] == 1000 and rows[0][6] == 990 and rows[0][7] == 1
    s = V.summary(c)
    assert s["days"][0]["status"] == "done" and s["books"]["s_bid"]["trades"] == 1
    r = s["trades"][0]
    assert abs(r["ret_bid"] - (-(1000 / 1019 - 1) - V.COST - V.LEND)) < 1e-9
    assert r["ret_h"] < r["ret_bid"]         # 相場が下げた分を引く


def test_universe_previous_days(monkeypatch, tmp_path):
    nan = float("nan")
    cal = [f"2026-11-{d:02d}" for d in range(1, 26)]
    data = {f"{1000 + k}": ([1.0] * 25, [100.0] * 25, [1e9 - k * 1e5] * 24 + [9e12]) for k in range(1100)}
    data["9999"] = ([1.0] * 25, [100.0] * 25, [nan] * 25)
    import candle.reversal as R
    monkeypatch.setattr(R, "load_all", lambda d, p: (cal, data, [], {}))
    out, basis = V.universe(tmp_path, "2026-11-25")
    assert basis == "2026-11-24" and len(out) == 700 and out[0][0] == "1300" and out[0][1] == 301


def test_yen(tmp_path):
    test_day(tmp_path)
    s = V.summary(sqlite3.connect(tmp_path / "x.db"))
    want = round((-(1000 / 1019 - 1) - V.COST - V.LEND) * V.LOT)
    assert s["books"]["s_bid"]["yen"] == want and s["days"][0]["yen"] == want and s["trades"][0]["yen"] == want
