from types import SimpleNamespace

from candle import algorule as ar
from tests.test_boardmine import _day


def _board(n=200, ask=101.0, bid=100.0, aq1=100.0):
    return [[36000 + i, ask, bid, aq1, 1000.0, 5000.0, 5000.0] for i in range(n)]


def test_iceberg_absorbed_then_buy_next_second_and_exits():
    b = _board(400)
    trades = [[35990.0, 100.5, 100.0]]
    for i in range(20):                      # 101 の売り板（見えているのは100株）に、買いが12回・合計1200株
        if i < 12:
            trades.append([36030.0 + i, 101.0, 100.0])
    for r in b[45:]:                         # 食い切って売り気配が上がった
        r[1], r[2] = 102.0, 101.0
    for r in b[60:]:                         # +5ティック
        r[1], r[2] = 108.0, 107.0
    for i in range(45, 400, 3):
        trades.append([36000.0 + i, b[i][1], 100.0])
    recs = ar.scan(b, trades, dict(prev=100.0, tv=1e9, short=True, groups=["large"]), None)
    a = [r for r in recs if r[0] == "A_buy"]
    assert a, recs
    r = a[0]
    assert r[2] == 36046 and r[3] == 102.0                  # 見つけた次の秒の売り気配で買う
    assert r[5]["s2"][2].startswith("利確") and r[5]["s2"][1] == 107.0


def test_stop_and_take_only_no_broken_exit():
    ps = ar._Pos("A_buy", 1, 36000, 102.0, 101.0, 1.0, 30)
    rows = [dict(t=36000 + i, ask=102.0, bid=101.0) for i in range(30)]
    rows[5]["bid"], rows[5]["ask"] = 99.0, 100.0             # 抜けた値段 101 を割った（崩れた）が、−3ティック
    rows[6]["bid"], rows[6]["ask"] = 99.0, 100.0
    cnt = list(range(31))
    live = [True] * 30
    for k in range(1, 7):
        ar._exit_step(ps, k, rows[k], live, cnt)
    assert ps.out["s1"][2].startswith("損切り（−3") and ps.out["s1"][0] == 36006   # 決めた次の秒に出る
    assert all(ps.out.get(m) is None for m in ("s2", "s3", "s4"))                 # 崩れただけでは出ない


def test_hot_group_only_after_turnover_exceeds():
    board, trades = _day(jump_at=10 * 3600 + 600)
    recs = ar.scan(board, trades, dict(prev=1000.0, tv=1e18, short=True, groups=["small", "hot_cand"]), None)
    assert all("hot" not in r[4] for r in recs)
    recs = ar.scan(board, trades, dict(prev=1000.0, tv=1.0, short=True, groups=["small", "hot_cand"]), None)
    assert recs and all("hot" in r[4] for r in recs)


def test_no_short_when_not_shortable():
    board, trades = _day(jump_at=10 * 3600 + 600)
    recs = ar.scan(board, trades, dict(prev=1000.0, tv=1.0, short=False, groups=["small"]), None)
    assert all(r[1] > 0 for r in recs)


def test_groups_of_by_past_rank():
    m = {f"{1000 + i}": dict(tv=1e9 - i) for i in range(400)}
    g = ar.groups_of(m)
    assert "large_cand" in g["1000"]["groups"] and "small" in g["1350"]["groups"] and "1100" not in g


def test_run_end_to_end(monkeypatch, tmp_path):
    import candle.boardlimit as bl
    import candle.boardmine as bm
    import candle.boardsim as bs
    import candle.reversal as rv
    import candle.s3lab as s3
    days = [f"2026-06-{d:02d}" for d in range(1, 9)]
    monkeypatch.setattr(bs, "days", lambda d: days)
    monkeypatch.setattr(rv, "load_all", lambda d, p: ([], {}, None, None))
    uni = {f"{2000 + i}": dict(band=2, prev=1000.0, tv=1e9 - i, short=True) for i in range(301)}
    monkeypatch.setattr(bm, "universe", lambda cal, data, d, disc: uni)
    monkeypatch.setattr(s3, "s3_dir", lambda d: tmp_path)
    monkeypatch.setattr(bl, "_trades_day", lambda dd, d, want: {"2300": _day(jump_at=10 * 3600 + 600)[1]})
    monkeypatch.setattr(bl, "_boards_day", lambda dd, d, want: iter([("2300", _day(jump_at=10 * 3600 + 600)[0])]))
    r = ar.run(SimpleNamespace(data_dir=tmp_path), dict(workers=1, cost=0.05))
    assert "error" not in r, r
    assert [s["id"] for s in r["sections"]] == ["large", "hot", "small"] and r["n_trades"] > 0
    assert r["sections"][2]["rows"] and r["trades"] and len(r["trades"][0]) == 8
