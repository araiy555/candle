import random

from candle import boardmine as bm


def _rows(n=4000, dip=None, stay=False):
    rows = []
    for k in range(n):
        bid = 1000.0
        if dip and (dip <= k < dip + 20 or (stay and k >= dip)):
            bid = 997.0
        rows.append(dict(t=9 * 3600 + k, bid=bid, ask=bid + 1, buy=10.0, sell=500.0 if dip and dip <= k < dip + 20 else 10.0,
                         aq1=1, bq1=1, aq5=1, bq5=1))
    return rows


def test_stop_hunt_false_break_and_real_break():
    assert bm.hunts(_rows(dip=2500), lambda k: 20.0) == [(2520, "hunt_low")]
    assert bm.hunts(_rows(dip=2500, stay=True), lambda k: 20.0) == [(2560, "break_low")]
    assert bm.hunts(_rows(), lambda k: 20.0) == []


def test_roll_window_excludes_recent():
    v = [5, 4, 3, 2, 1, 9]
    assert bm._roll(v, 3, 1)[4] == 2          # k=4 → vals[1:4] の最小
    assert bm._roll(v, 3, 0, mx=True)[5] == 9


def test_evaluate_picks_planted_pattern_and_tests_second_half():
    random.seed(0)
    per = {}
    for d in range(20):
        acc = {}
        for key, edge in (("imb1=4", 0.002), ("imb1=0", 0.0)):
            for _ in range(60):
                rr = []
                for _h in bm.HS:
                    x = edge + random.gauss(0, 0.001)
                    rr.append((x, -x - 0.0005, x))
                bm._add(acc, key, rr)
        per[f"2026-06-{d + 1:02d}"] = acc
    r = bm.evaluate(per, sorted(per))
    keys = {(p["key"], p["side"]) for p in r["picked"]}
    assert ("imb1=4", 1) in keys and ("imb1=0", 1) not in keys and ("imb1=4", -1) not in keys
    top = next(p for p in r["picked"] if p["key"] == "imb1=4")
    assert top["second"]["avg"] > 0.1 and r["book"]["avg"] > 0.1
    assert "1段目の板の偏り" in top["name"]


def test_scan_runs_on_synthetic_board():
    from candle.boardread import CLOSE, OPEN
    random.seed(1)
    board, trades, px = [], [], 1000.0
    for t in range(OPEN - 60, CLOSE):
        if 11 * 3600 + 1800 <= t < 12 * 3600 + 1800:
            continue
        px = max(500, px + random.choice((-1, 0, 0, 0, 1)))
        board.append([t, px + 1, px, 300, 300, 2000, 2000 + random.randint(-800, 800), 4000, 4000])
        if random.random() < 0.3:
            trades.append([t + 0.5, px + random.choice((0, 1)), 100])
    acc, sp = {}, []
    bm.scan(board, trades, acc, sp)
    assert acc and sp and all(v[0] > 0 for v in acc.values())
    assert any("&" in k for k in acc)


def test_rets_skips_no_trade():
    from candle.boardmine import _rets
    rows = [dict(t=36000 + i, ask=101.0, bid=100.0) for i in range(700)]
    live = [True] * 700
    assert _rets(rows, 10, live) is not None
    live[10] = False
    assert _rets(rows, 10, live) is None            # 入る時に約定が無い
    live[10] = True
    live[10 + 1 + 300] = False
    assert _rets(rows, 10, live) is None            # 出る時に約定が無い
