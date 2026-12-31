import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

from candle.bars import JST
from candle import gap3fwd as G


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += timedelta(seconds=max(s, 1))


def at(h, m):
    return datetime(2026, 12, 29, h, m, tzinfo=JST).time()


# 銘柄：(前の日の終値, 寄り値, 寄った時刻, 値段の動き [(から, 値段)])
STOCKS = {
    "A": (1000, 1040, (9, 0), [((9, 0), 1040), ((9, 20), 1075), ((10, 0), 1015)]),   # 売って利確
    "B": (1000, 1050, (9, 0), [((9, 0), 1050), ((9, 30), 1085), ((11, 0), 1080)]),   # 売って引け
    "C": (1000, 1060, (9, 0), [((9, 0), 1060), ((9, 10), 1100)]),                    # kabu で空売りできない
    "D": (1000, 1020, (9, 0), [((9, 0), 1020), ((9, 10), 1100)]),                    # 窓 +2%
    "E": (1000, 1035, (9, 5), [((9, 5), 1035), ((9, 30), 1040)]),                    # 売る条件に届かない
    "F": (250, 260, (9, 0), [((9, 0), 260), ((9, 10), 300)]),                         # 300円未満
}


class Client:
    def __init__(self, clk):
        self.clk = clk

    def ranking(self, t, div):
        return [dict(Symbol="B"), dict(Symbol="ZZZ")] if div == "TG" else []

    def symbol_info(self, s):
        return dict(MarginSell=s != "C", KCMarginSell=False)

    def board(self, s):
        now = self.clk()
        t = (now - timedelta(seconds=10)).isoformat()
        if s in G.INDEXES:
            return dict(CurrentPrice=2000 if now.time() < at(15, 0) else 1980, CurrentPriceTime=t, CurrentPriceStatus=1)
        pc, op, (oh, om), path = STOCKS[s]
        if now.time() < at(oh, om):
            return dict(PreviousClose=pc, SymbolName=s)
        px = [p for (h, m), p in path if now.time() >= at(h, m)][-1]
        if now.time() >= at(15, 31):
            t = now.replace(hour=15, minute=30, second=0).isoformat()
        return dict(PreviousClose=pc, OpeningPrice=op, OpeningPriceTime=now.replace(hour=oh, minute=om, second=0).isoformat(),
                    CurrentPrice=px, CurrentPriceTime=t, CurrentPriceStatus=1, AskPrice=px - 1, BidPrice=px + 1,
                    SymbolName=s)


def daily(_s):
    mk = lambda d, c: NS(start=datetime(2026, 12, d, 0, tzinfo=JST), close=c, volume=1)
    return [mk(25, 1010), mk(28, 1000)]


def run(tmp_path, monkeypatch=None, n=None):
    if n is not None:
        monkeypatch.setattr(G, "N", n)
    clk = Clock(datetime(2026, 12, 29, 8, 35, tzinfo=JST))
    db = tmp_path / "x.db"
    said = []
    uni = {"A": (5e8, True), "B": (5e8, True), "C": (5e8, None), "D": (5e8, True), "E": (5e8, True), "F": (5e8, True)}
    f = G.Gap3Forward(db, lambda: Client(clk), tmp_path, daily=daily, sleep=clk.sleep, clock=clk,
                      uni=lambda d: (uni, "2026-12-28"), notify=lambda t, b, s: said.append((t, b, s)))
    f.run_day()
    return sqlite3.connect(db), said


def test_day(tmp_path):
    c, said = run(tmp_path)
    rows = {r[0]: r for r in c.execute("SELECT symbol,entry_time,entry_bid,exit_kind,exit_px,close,e1,x1 FROM gap3fwd")}
    assert set(rows) == {"A", "B", "E"}                     # C は空売りできない・D は窓+2%・F は300円未満
    a, b, e = rows["A"], rows["B"], rows["E"]
    assert a[1] >= "09:20" and a[2] == 1074 and a[3] == "tp" and abs(a[4] - 1074 * 0.95) < 1e-9
    assert b[1] >= "09:30" and b[2] == 1084 and b[3] == "close" and b[5] == 1080 and b[6] == 2000 and b[7] == 1980
    assert e[1] is None
    s = G.summary(c)
    assert s["days"][0]["status"] == "done" and s["days"][0]["sold"] == 2 and s["days"][0]["tp"] == 1
    assert s["books"]["main"]["trades"] == 2
    want = round((-(0.95 - 1) - G.COST - G.LEND) * G.LOT) + round((-(1080 / 1084 - 1) - G.COST - G.LEND) * G.LOT)
    assert abs(s["books"]["main"]["yen"] - want) <= 1
    tb = {t["symbol"]: t for t in s["trades"]}
    assert tb["B"]["ret_h"] < tb["B"]["ret"]                # 相場が下げた分を引く
    titles = [t for t, _b, _s in said]
    assert any("今日やります" in t for t in titles)
    assert any("A" in t and "を売り" in t for t in titles) and any("A" in t and "利確" in t for t in titles)
    assert any("B" in t and "を売り" in t for t in titles) and any("結果" in t for t in titles)
    assert [s_ for t, _b, s_ in said if "を売り" in t] == ["A", "B"]


def test_top_n(tmp_path, monkeypatch):
    c, _said = run(tmp_path, monkeypatch, n=1)               # 9:00 に寄った A・B のうち、窓の大きい B が先
    sold = [r[0] for r in c.execute("SELECT symbol FROM gap3fwd WHERE entry_time IS NOT NULL")]
    assert sold == ["B"]


def test_skip_when_nikkei_up(tmp_path):
    clk = Clock(datetime(2026, 12, 29, 8, 35, tzinfo=JST))
    said = []
    up = lambda s: [NS(start=datetime(2026, 12, 25, tzinfo=JST), close=1000, volume=1),
                    NS(start=datetime(2026, 12, 28, tzinfo=JST), close=1010, volume=1)]
    f = G.Gap3Forward(tmp_path / "x.db", lambda: Client(clk), tmp_path, daily=up, sleep=clk.sleep, clock=clk,
                      uni=lambda d: ({}, ""), notify=lambda t, b, s: said.append(t))
    f.run_day()
    s = G.summary(sqlite3.connect(tmp_path / "x.db"))
    assert s["days"][0]["status"] == "skip" and "休み" in said[0]


def test_shortpaper(tmp_path):
    from candle.shortpaper import rows
    run(tmp_path)
    r = rows(tmp_path / "x.db", {})
    xs = [x for x in r["rows"] if x["kind"] == "窓+3%"]
    assert {x["symbol"] for x in xs} == {"A", "B"} and all(x["pnl"] is not None for x in xs)
    assert r["total"]["窓+3%"]["n"] == 2 and r["status"]["窓+3%"]["status"] == "done"


def test_universe(monkeypatch, tmp_path):
    cal = [f"2026-11-{d:02d}" for d in range(1, 27)]
    data = {"1001": ([1.0] * 26, [500.0] * 26, [5e8] * 26), "1002": ([1.0] * 26, [500.0] * 26, [1e8] * 26),
            "1003": ([1.0] * 26, [500.0] * 26, [5e8] * 26), "1004": ([1.0] * 26, [500.0] * 26, [5e8] * 26)}
    import candle.reversal as R
    import candle.gapmin as GM
    monkeypatch.setattr(R, "load_all", lambda d, p: (cal, data, [], {}))
    monkeypatch.setattr(GM, "short_table", lambda d, codes: {"1001": [("2026-11-20", 100)], "1003": [("2026-11-20", 0)]})
    out, basis = G.universe(tmp_path, "2026-11-27")
    assert basis == "2026-11-26" and out == {"1001": (5e8, True), "1004": (5e8, None)}


def test_live_hook_called(tmp_path, monkeypatch):
    calls = []

    class L:
        def enter(self, *a):
            calls.append(a)
            return True
    orig = G.Gap3Forward.__init__

    def init(self, *a, **kw):
        orig(self, *a, **kw)
        self.live = L()
    monkeypatch.setattr(G.Gap3Forward, "__init__", init)
    run(tmp_path)
    assert [(k, s, px, tp) for k, s, _n, px, tp in calls] == [("gap3", "A", 1074, 0.05), ("gap3", "B", 1084, 0.05)]
