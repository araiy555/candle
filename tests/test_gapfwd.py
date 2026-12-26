import sqlite3
from datetime import datetime, timedelta

from candle import gapfwd as gf
from candle.bars import JST, Bar


def _daily(closes, end, vol=1e6):
    out = []
    for k, c in enumerate(closes):
        d = end - timedelta(days=len(closes) - k)
        out.append(Bar("x", datetime(d.year, d.month, d.day, 9, tzinfo=JST), 1440, c, c, c, c, vol))
    return out


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += timedelta(seconds=s)


class Client:
    def __init__(self, boards, infos, closes):
        self.boards, self.infos, self.closes, self.clock = boards, infos, closes, None

    def ranking(self, t, ex):
        return [dict(Symbol=s, SymbolName="n" + s) for s in self.boards]

    def board(self, s):
        b = dict(self.boards[s])
        if self.clock().hour >= 15 and self.clock().minute >= 30:
            b.update(CurrentPrice=self.closes[s], CurrentPriceTime="2026-12-28T15:30:00+09:00")
        return b

    def symbol_info(self, s):
        return self.infos.get(s, {})


def _setup(tmp_path, nk):
    today = datetime(2026, 12, 28, 8, 56, tzinfo=JST)
    clock = Clock(today)
    boards, infos, closes = {}, {}, {}
    for k in range(15):
        s = str(1000 + k)
        pc = 1000.0
        op = pc * (1 + 0.01 * (k + 1))
        boards[s] = dict(OpeningPrice=op, PreviousClose=pc, CurrentPrice=op, AskPrice=op - 1, BidPrice=op + 1)
        infos[s] = dict(MarginSell=k % 2 == 0, KCMarginSell=False, TradingUnit=100)
        closes[s] = op * 0.99
    boards["9999"] = dict(OpeningPrice=1300.0, PreviousClose=1000.0, CurrentPrice=1300.0)   # ストップ高
    boards["8888"] = dict(OpeningPrice=250.0, PreviousClose=200.0, CurrentPrice=250.0)      # 300円未満
    cl = Client(boards, infos, closes)
    cl.clock = clock

    def daily(s):
        return _daily(nk if s == "1321" else [1000.0] * 30, today.date())
    g = gf.GapForward(tmp_path / "t.db", lambda: cl, daily=daily, sleep=clock.sleep, clock=clock)
    return g, clock


def test_records_top_gaps_and_close_after_nikkei_down(tmp_path):
    g, clock = _setup(tmp_path, [100.0, 101.0, 100.0])
    g.run_day()
    conn = sqlite3.connect(str(tmp_path / "t.db"))
    r = gf.summary(conn)
    assert r["days"][0]["status"] == "done"
    syms = {t["symbol"] for t in r["trades"]}
    assert "9999" not in syms and "8888" not in syms
    assert r["books"]["last"]["trades"] == 10
    assert r["books"]["last"]["avg"] > 0                 # 引けで1%下げた → 売りはもうけ
    assert r["books"]["s_last"]["trades"] == 8           # 空売りできる株（偶数番）は 8 銘柄
    top = max(r["trades"], key=lambda t: t["gap"])
    assert top["symbol"] == "1014" and top["bid"] == top["last"] - 1


def test_skips_when_nikkei_rose(tmp_path):
    g, _c = _setup(tmp_path, [100.0, 99.0, 100.0])
    g.run_day()
    r = gf.summary(sqlite3.connect(str(tmp_path / "t.db")))
    assert r["days"][0]["status"] == "skip" and not r["trades"]


def test_on_clock_starts_once_per_day_only_in_hours(tmp_path):
    g, _c = _setup(tmp_path, [100.0, 101.0, 100.0])
    started = []
    g._safe_run = lambda: started.append(1)
    assert not g.on_clock(datetime(2026, 12, 28, 8, 0, tzinfo=JST))
    assert not g.on_clock(datetime(2026, 12, 27, 10, 0, tzinfo=JST))     # 日曜
    assert g.on_clock(datetime(2026, 12, 28, 9, 0, tzinfo=JST))
    assert not g.on_clock(datetime(2026, 12, 28, 9, 1, tzinfo=JST))
