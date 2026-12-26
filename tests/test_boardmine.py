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
                    rr.append((x, -x - 0.0005, x, 0.0))
                bm._add(acc, key, rr)
        per[f"2026-06-{d + 1:02d}"] = acc
    r = bm.evaluate(per, sorted(per))
    keys = {(p["key"], p["side"]) for p in r["picked"]}
    assert ("imb1=4", 1) in keys and ("imb1=0", 1) not in keys and ("imb1=4", -1) not in keys
    top = next(p for p in r["picked"] if p["key"] == "imb1=4")
    assert top["second"]["avg"] > 0.1 and r["book"]["avg"] > 0.1
    assert "1段目の板の偏り" in top["name"]


def _day(jump_at=None, pre=True):
    from candle.boardread import CLOSE, OPEN
    random.seed(1)
    board, trades, px = [], [], 1000.0
    if pre:
        for t in range(OPEN - 900, OPEN):
            board.append([t, 1001.0, 999.0, 300, 300, 2000, 2000, 4000, 7000 if t > OPEN - 300 else 4000, 500.0, 900.0])
    for t in range(OPEN, CLOSE):
        if 11 * 3600 + 1800 <= t < 12 * 3600 + 1800:
            continue
        if jump_at and jump_at <= t < jump_at + 40:
            px += 1.5
        else:
            px = max(500, px + random.choice((-1, 0, 0, 0, 1)))
        board.append([t, px + 1, px, 300, 300, 2000, 2000 + random.randint(-800, 800), 4000, 4000, 0.0, 0.0])
        if random.random() < 0.3 or (jump_at and jump_at <= t < jump_at + 60):
            q = 5000 if jump_at and jump_at <= t < jump_at + 60 else 100
            trades.append([t + 0.5, px + random.choice((0, 1)), q])
    trades.append([15 * 3600 + 1800, px, 1000])     # 引けの板寄せ
    return board, trades


def test_scan_runs_on_synthetic_board():
    board, trades = _day()
    acc, sp = {}, []
    bm.scan(board, trades, acc, sp, prefix="b1|")
    assert acc and sp and all(k.startswith("b1|") for k in acc)
    assert any("&" in k for k in acc)
    # 引けまで持つ（HS の最後）も数えている
    assert any(v[bm.W * (len(bm.HS) - 1)] > 0 for v in acc.values())


def test_jump_is_found():
    board, trades = _day(jump_at=10 * 3600 + 600)
    acc = {}
    bm.scan(board, trades, acc, [], prefix="b0|", meta=dict(prev=1000.0, band=0, disc=1))
    assert "j|d=0" in acc and acc["j|d=0"][0] >= 1
    assert any(k.startswith("j|d=0&disc=1") for k in acc)
    assert "急に上げた" in bm.name_of("j|d=0&size=0")


def test_preopen():
    board, trades = _day()
    acc = {}
    assert bm.preopen(board, trades, acc, dict(prev=995.0, band=2, disc=0, tv=1e9))
    assert "p|imb=3" in acc            # 買い板 7000 ÷ 11000 = 64%
    assert "p|mkt=3" in acc            # 成行の買い 900 ÷ 1400 = 64%
    assert "p|dimb=2" in acc           # 10分前より買いが増えた
    assert "p|gap=2" in acc            # 1000 ÷ 995 = +0.5%
    assert "寄り前の板の偏り" in bm.name_of("p|imb=3")


def test_decode_board_file():
    import struct
    rows = []
    for t, code_i, ask in ((3600, 1, 101.0), (3601, 0, 50.0), (3602, 1, 102.0)):
        vals = [(t << 16) | code_i] + [ask, ask - 1, 1, 2, 3, 4, 5, 6, 7, 8] + [0.0] * 9
        rows.append(struct.pack("I" + "f" * 19, *vals))
    got = dict(bm.decode(b"".join(rows), ["1111", "2222"], {"2222"}))
    assert list(got) == ["2222"] and [r[0] for r in got["2222"]] == [8 * 3600 + 3600, 8 * 3600 + 3602]
    assert got["2222"][0][1] == 101.0 and got["2222"][0][10] == 8.0


def test_universe_uses_previous_days_only():
    from array import array
    cal = [f"2026-05-{d:02d}" for d in range(1, 31)]
    n = len(cal)
    big = (array("d", [1.0] * n), array("d", [100.0] * n), array("d", [5e9] * n))
    tv = [2e8] * n
    tv[-1] = 9e12                               # その日だけ大きい（使ってはいけない）
    small = (array("d", [1.0] * n), array("d", [50.0] * n), array("d", tv))
    u = bm.universe(cal, {"1111": big, "2222": small}, cal[-1], {"2222": {cal[-1]: 2}})
    assert u["1111"]["band"] == 0 and u["2222"]["band"] == 0
    assert u["1111"]["tv"] > u["2222"]["tv"] and u["2222"]["disc"] == 2 and u["2222"]["prev"] == 50.0


def test_rets_skips_no_trade():
    from candle.boardmine import _rets
    rows = [dict(t=36000 + i, ask=101.0, bid=100.0) for i in range(700)]
    live = [True] * 700
    assert _rets(rows, 10, live) is not None
    live[10] = False
    assert _rets(rows, 10, live) is None            # 入る時に約定が無い
    live[10] = True
    live[10 + 1 + 300] = False
    r = _rets(rows, 10, live, close=103.0)
    assert r[1] is None and r[0] is not None        # 出る時に約定が無い持ち方だけ数えない
    assert abs(r[-1][0] - (103 / 101 - 1)) < 1e-9   # 引けまで：売り気配で買って引けの値段で閉じる


def test_hedge_and_short_only_when_shortable():
    acc = {}
    rr = [(0.01, -0.012, 0.011, 0.004)] + [None] * (len(bm.HS) - 1)
    bm._add(acc, "k", rr, short_ok=False)
    a = acc["k"]
    assert a[0] == 1 and abs(a[3] - 0.006) < 1e-12        # 買い − 相場
    assert a[4] == 0 and a[5] == 0                         # 空売りできない株の売りは数えない
    bm._add(acc, "k", rr, short_ok=True)
    assert a[4] == 1 and abs(a[6] - (-0.008)) < 1e-12     # 売り ＋ 相場
    h = bm.make_hedge([[36000.0, 100.0, 1], [36060.0, 101.0, 1], [55800.0, 99.0, 1]])
    assert abs(h(36030, 36070) - 0.01) < 1e-12 and abs(h(36030, None) - (-0.01)) < 1e-12
