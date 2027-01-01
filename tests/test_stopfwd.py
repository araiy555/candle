import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

from candle.bars import JST
from candle import stopfwd as F


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += timedelta(seconds=max(s, 1))


def at(h, m):
    return datetime(2026, 12, 29, h, m, tzinfo=JST).time()


# 銘柄：(前の前の日の終値, 前の日の終値, 寄り値, 寄った時刻, 値段の動き)
STOCKS = {
    "A": (1000, 1300, 1290, (9, 0), [((9, 0), 1290), ((9, 20), 1330), ((10, 0), 1255)]),   # 売って利確
    "B": (1000, 1300, 1300, (9, 5), [((9, 5), 1300), ((9, 30), 1340), ((11, 0), 1335)]),   # 売って引け
    "C": (1000, 1300, 1150, (9, 0), [((9, 0), 1150), ((9, 10), 1200)]),                    # 寄りが −11.5%
    "D": (1000, 1300, 1290, (9, 0), [((9, 0), 1290), ((9, 10), 1340)]),                    # 空売りできない
    "E": (1000, 1250, 1240, (9, 0), [((9, 0), 1240), ((9, 10), 1300)]),                    # ストップ高ではない
    "F": (1000, 1300, 1280, (9, 10), [((9, 10), 1280)]),                                     # 上がらない
    "G": (1000, 1300, 1280, (9, 15), [((9, 15), 1280), ((9, 30), 1330)]),                   # 4番目に寄った（3銘柄まで）
}


class Client:
    def __init__(self, clk):
        self.clk = clk

    def ranking(self, t, div):
        return [dict(Symbol="A", ChangePercentage=30), dict(Symbol="E", ChangePercentage=25),
                dict(Symbol="Z", ChangePercentage=3)] if div == "TP" else []

    def symbol_info(self, s):
        return dict(MarginSell=s != "D", KCMarginSell=False, DisplayName="名" + s)

    def regulations(self, s):
        return [dict(Level=2, Side="1", Product="2", Reason="新規売り停止")] if s == "B" else []

    def board(self, s):
        now = self.clk()
        t = (now - timedelta(seconds=10)).isoformat()
        if s in F.INDEXES:
            return dict(CurrentPrice=2000 if now.time() < at(15, 0) else 1980, CurrentPriceTime=t, CurrentPriceStatus=1)
        p2, pc, op, (oh, om), path = STOCKS[s]
        if now.time() < at(oh, om):
            return dict(PreviousClose=pc, SymbolName=s)
        px = [p for (h, m), p in path if now.time() >= at(h, m)][-1]
        if now.time() >= at(15, 31):
            t = now.replace(hour=15, minute=30, second=0).isoformat()
        return dict(PreviousClose=pc, OpeningPrice=op, OpeningPriceTime=now.replace(hour=oh, minute=om, second=0).isoformat(),
                    CurrentPrice=px, CurrentPriceTime=t, CurrentPriceStatus=1, AskPrice=px - 1, BidPrice=px + 1, SymbolName=s)


def daily(_s):
    mk = lambda d: NS(start=datetime(2026, 12, d, 0, tzinfo=JST), close=1000, volume=1)
    return [mk(25), mk(28)]


def uni_of(basis_fresh=True):
    out = {}
    for s, (p2, pc, *_r) in STOCKS.items():
        cc = (p2, pc) if basis_fresh else (900, p2)
        out[s] = (5e8, None if s == "D" else True, cc)
    return out


import pytest


@pytest.fixture(autouse=True)
def _n3(monkeypatch, request):
    if "n10" not in request.node.name:
        monkeypatch.setattr(F, "N", 3)          # 下の合成データは3銘柄で作ってある


def make(tmp_path, basis, fresh=True, start=(8, 35)):
    clk = Clock(datetime(2026, 12, 29, *start, tzinfo=JST))
    said = []
    f = F.StopForward(tmp_path / "x.db", lambda: Client(clk), tmp_path, daily=daily, sleep=clk.sleep, clock=clk,
                      uni=lambda d: (uni_of(fresh), basis, []), notify=lambda t, b, s: said.append((t, b, s)))
    return f, clk, said


def test_day_with_s3(tmp_path):
    f, _clk, said = make(tmp_path, "2026-12-28")
    f.run_day()
    c = sqlite3.connect(tmp_path / "x.db")
    rows = {r[0]: r for r in c.execute("SELECT symbol,entry_time,entry_bid,exit_kind,exit_px,close,skip,kreg,src FROM stopfwd")}
    assert set(rows) == {"A", "B", "C", "F", "G"}                 # D は空売りできない・E はストップ高ではない
    a, b = rows["A"], rows["B"]
    assert a[1] >= "09:20" and a[2] == 1329 and a[3] == "tp" and abs(a[4] - 1329 * 0.95) < 1e-9
    assert b[1] >= "09:30" and b[3] == "close" and b[5] == 1335 and b[7] == 1
    assert rows["C"][6] == "寄りが −10%以下" and rows["F"][1] is None and rows["G"][1] is None
    assert a[8] == "S3の日足"
    s = F.summary(c)
    assert s["days"][0]["status"] == "done" and s["days"][0]["sold"] == 2 and s["books"]["main"]["trades"] == 2
    assert s["short"]["reg"] == 1
    titles = [t for t, _b, _s in said]
    assert any("今日見るストップ高銘柄" in t for t in titles)
    assert [s_ for t, _b, s_ in said if "を売り" in t] == ["A", "B"] and any("結果" in t for t in titles)


def test_evening_then_morning(tmp_path):
    f, clk, said = make(tmp_path, "2026-12-25", fresh=False)
    clk.t = datetime(2026, 12, 28, 15, 40, tzinfo=JST)
    real = Client.board

    def board(self, s):                                     # 12/28 の引けのあと：A はストップ高・E は違う
        if s == "A":
            return dict(PreviousClose=1000, CurrentPrice=1300, CurrentPriceTime=self.clk().isoformat(), SymbolName="A")
        if s == "E":
            return dict(PreviousClose=1000, CurrentPrice=1250, CurrentPriceTime=self.clk().isoformat(), SymbolName="E")
        return real(self, s)
    Client.board = board
    try:
        f.evening()
    finally:
        Client.board = real
    assert "明日見る" in said[-1][0] and "A" in said[-1][1] and "E " not in said[-1][1]
    clk.t = datetime(2026, 12, 29, 8, 35, tzinfo=JST)
    f.run_day()
    c = sqlite3.connect(tmp_path / "x.db")
    rows = {r[0]: r for r in c.execute("SELECT symbol,src,exit_kind FROM stopfwd")}
    assert set(rows) == {"A"} and rows["A"][1] == "夕方のランキング" and rows["A"][2] == "tp"


def test_board_scan_when_s3_old(tmp_path):
    f, _clk, _said = make(tmp_path, "2026-12-25", fresh=False)
    f.uni = lambda d: ({s: (5e8, None if s == "D" else True, (900, p2)) for s, (p2, *_r) in STOCKS.items()}, "2026-12-25", [])
    f.run_day()
    rows = {r[0]: r[1] for r in sqlite3.connect(tmp_path / "x.db").execute("SELECT symbol,src FROM stopfwd")}
    assert set(rows) == {"A", "B", "C", "F", "G"} and rows["A"].startswith("板")


def test_none(tmp_path):
    f, _clk, said = make(tmp_path, "2026-12-28")
    f.uni = lambda d: ({"E": (5e8, True, (1000, 1250))}, "2026-12-28", [])
    f.run_day()
    s = F.summary(sqlite3.connect(tmp_path / "x.db"))
    assert s["days"][0]["status"] == "none" and "対象なし" in said[-1][0]


def test_regs():
    assert F.regs_of([dict(Level=2, Side="1", Product="2", Reason="x")])[0] == 1
    assert F.regs_of([dict(Level=2, Side="2", Product="2", Reason="x")])[0] == 0
    assert F.regs_of([])[0] == 0
    assert F.is_stop(1300, 1000) and not F.is_stop(1290, 1000)


def test_shortpaper(tmp_path):
    from candle.shortpaper import rows
    f, _clk, _said = make(tmp_path, "2026-12-28")
    f.run_day()
    r = rows(tmp_path / "x.db", {})
    xs = [x for x in r["rows"] if x["kind"] == "ストップ高の翌日"]
    assert {x["symbol"] for x in xs} == {"A", "B", "C", "F", "G"}
    a = [x for x in xs if x["symbol"] == "A"][0]
    assert a["pnl"] is not None and a["entry"] == 1329
    g = [x for x in xs if x["symbol"] == "G"][0]
    assert g["entry"] is None and g["note"] == "売る条件に届かず"
    assert r["total"]["ストップ高の翌日"]["n"] == 2 and r["status"]["ストップ高の翌日"]["status"] == "done"


def test_live_hook_called(tmp_path):
    f, _clk, said = make(tmp_path, "2026-12-28")
    calls = []

    class L:
        def enter(self, *a):
            calls.append(a)
            return True
    f.live = L()
    f.run_day()
    assert [(k, s, round(px), tp) for k, s, _n, px, tp in calls] == [("stop", "A", 1329, 0.05), ("stop", "B", calls[1][3] and round(calls[1][3]), 0.05)]


def test_n10_sees_more(tmp_path):
    assert F.N == 10
    f, _clk, said = make(tmp_path, "2026-12-28")
    f.run_day()
    c = sqlite3.connect(tmp_path / "x.db")
    sold = {r[0] for r in c.execute("SELECT symbol FROM stopfwd WHERE entry_time IS NOT NULL")}
    assert {"A", "B"} <= sold and len(sold) > 2           # 3銘柄では見なかった株も売る
