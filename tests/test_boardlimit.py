import random

from candle import boardlimit as bl
from tests.test_boardmine import _day


def _rows(n=400, bid=100.0, ask=101.0, bq1=1000.0, aq1=1000.0):
    return [dict(t=36000 + i, ask=ask, bid=bid, aq1=aq1, bq1=bq1, aq5=5 * aq1, bq5=5 * bq1, buy=0.0, sell=0.0)
            for i in range(n)]


def test_fill_needs_queue_ahead_to_trade_first():
    rows = _rows()
    live = [True] * len(rows)
    # 買い気配 100 に 1000株並んでいる。自分は 1000株（10万円÷100円）。合わせて 2000株の約定が要る
    prints = {rows[5]["t"]: [(100.0, 1500)]}
    assert bl.simulate(rows, 0, prints, live, 102.0, None, True)[0] is False
    prints = {rows[5]["t"]: [(100.0, 1500)], rows[8]["t"]: [(100.0, 600)]}
    ok, rr = bl.simulate(rows, 0, prints, live, 102.0, None, True)
    assert ok
    assert abs(rr[-1][0] - 0.02) < 1e-9                       # 引けまで：100 で買って 102
    assert abs(rr[0][0] - 0.0) < 1e-9                         # 1分後に成行：買い気配 100 で売る
    # 置いた1秒の中の約定は数えない
    prints = {rows[1]["t"]: [(99.0, 10)]}
    assert bl.simulate(rows, 0, prints, live, 102.0, None, True)[0] is False
    # 自分より下で約定したら、すぐ約定
    prints = {rows[3]["t"]: [(99.0, 10)]}
    assert bl.simulate(rows, 0, prints, live, 102.0, None, True)[0] is True


def test_passive_exit_and_short_lending():
    rows = _rows()
    live = [True] * len(rows)
    prints = {rows[3]["t"]: [(99.0, 10)], rows[20]["t"]: [(102.0, 10)]}    # 売り気配 101 より上で約定 → 指値で売れた
    ok, rr = bl.simulate(rows, 0, prints, live, 100.0, None, True)
    assert abs(rr[0][2] - 0.01) < 1e-9 and abs(rr[0][0]) < 1e-9          # 指値で出る +1%・成行で出る 0%
    prints = {rows[3]["t"]: [(102.0, 10)]}                                 # 売り：売り気配 101 より上で約定
    ok, rr = bl.simulate(rows, 0, prints, live, 100.0, None, False)
    assert ok and abs(rr[-1][0] - ((101 - 100) / 101 - bl.LEND)) < 1e-9


def test_near_limit_and_no_trade_skipped():
    rows = _rows()
    live = [True] * len(rows)
    assert bl.simulate(rows, 0, {}, live, 100.0, None, True, lim=(70.0, 101.0)) is None
    live[62] = False                                             # 約定(2秒目)から60秒後
    ok, rr = bl.simulate(rows, 0, {rows[0 + 2]["t"]: [(99.0, 1)]}, live, 100.0, None, True)
    assert rr[0] is None                                         # 出る時に約定が無い


def test_spoof_feature():
    rows = _rows(n=40, bq1=100.0)
    for r in rows:
        r["bq5"] = 500.0
    for j in range(20, 30):
        rows[j]["bq1"] = 2000.0                                  # 大きい買い注文
        rows[j]["bq5"] = 2400.0
    cb, cs = [0.0] * 41, [0.0] * 41
    f = bl._extra(rows, 31, cb, cs)
    assert f["spoof"] == 1                                       # 約定せずに消えた
    cs = [0.0] * 30 + [1500.0] * 11                              # 売られて約定して消えた → 見せ板ではない
    assert bl._extra(rows, 31, cb, cs)["spoof"] == 0
    assert bl._extra(rows, 25, cb, [0.0] * 41)["wall"] == 1


def test_scan_and_evaluate_on_synthetic_days():
    per = {}
    for d in range(8):
        random.seed(d)
        board, trades = _day()
        acc, recs = {}, []
        n = bl.scan(board, trades, acc, dict(prev=1000.0, band=2, short=True), None, recs, "1111")
        assert n > 0
        per[f"2026-06-{d + 1:02d}"] = acc
    assert "b2|all" in per["2026-06-01"] and any("spoof=" in k for k in per["2026-06-01"])
    r = bl.evaluate(per, sorted(per), "b2|", min_n=10)
    base = [x for x in r["fixed"] if x["key"] == "b2|all"]
    assert base and base[0]["fill1"] is not None
    assert {x["exit"] for x in base} == {"成行", "指値", "指値＋損切り"}
    assert "条件なし" in base[0]["name"]
    assert "見せ板" in bl.name_of("b2|spoof=1&vwap=2")


def test_inside_tick_is_first_in_queue():
    rows = _rows(ask=103.0)                                      # スプレッド 3ティック
    live = [True] * len(rows)
    prints = {rows[4]["t"]: [(101.0, 100)]}                      # 内側 101 で少しだけ約定
    ok, rr = bl.simulate(rows, 0, prints, live, 102.0, None, True, inside=True)
    assert ok is False                                           # 自分の1000株にはまだ足りない
    prints = {rows[4]["t"]: [(101.0, 1000)]}
    ok, rr = bl.simulate(rows, 0, prints, live, 102.0, None, True, inside=True)
    assert ok and abs(rr[-1][0] - (102 / 101 - 1)) < 1e-9
    assert bl.simulate(_rows(), 0, prints, live, 102.0, None, True, inside=True) is None   # 1ティックしかない


def test_run_end_to_end(tmp_path, monkeypatch):
    import candle.boardsim as bs
    import candle.boardmine as bm
    import candle.reversal as rv
    import candle.s3lab as s3
    from types import SimpleNamespace
    days = [f"2026-06-{d:02d}" for d in range(1, 9)]
    monkeypatch.setattr(bs, "days", lambda d: days)
    monkeypatch.setattr(rv, "load_all", lambda d, p: ([], {}, None, None))
    monkeypatch.setattr(bm, "universe", lambda cal, data, d, disc: {"1111": dict(band=2, prev=1000.0, tv=1e9, short=True)})
    monkeypatch.setattr(s3, "s3_dir", lambda d: tmp_path)
    monkeypatch.setattr(bl, "_trades_day", lambda dd, d, want: {"1111": _day()[1]})
    monkeypatch.setattr(bl, "_boards_day", lambda dd, d, want: iter([("1111", _day()[0])]))
    r = bl.run(SimpleNamespace(data_dir=tmp_path), dict(workers=1))
    assert "error" not in r and len(r["sections"]) == 15 and r["placed"] > 0
    assert r["sections"][10]["fixed"]                      # 301〜1000位・気配に並ぶの「条件なし」
    assert any(x["key"] == "b2m|all" for x in r["sections"][12]["fixed"])   # 板が消えたら成行の「条件なし」


def test_passive_exit_with_stop():
    rows = _rows()
    live = [True] * len(rows)
    for r in rows[10:]:
        r["bid"], r["ask"] = 99.0, 100.0                         # 買ったあと −1% に下がる
    ok, rr = bl.simulate(rows, 0, {rows[3]["t"]: [(99.5, 10)]}, live, 99.0, None, True)
    assert ok
    m, p_, s_ = rr[1][0], rr[1][2], rr[1][4]                      # 5分持つ
    assert abs(m - (-0.01)) < 1e-9 and abs(p_ - (-0.01)) < 1e-9   # 指値で売れず、5分後に成行
    assert abs(s_ - (-0.01)) < 1e-9                               # 損切り：−0.3% を割った時の気配 99 で成行


def test_events_and_waits_are_counted():
    random.seed(0)
    board, trades = _day(jump_at=10 * 3600 + 600)
    acc = {}
    bl.scan(board, trades, acc, dict(prev=1000.0, band=1, short=True), None, [], "1111")
    assert "b1|ev:jump_up" in acc
    assert "b1w10|all" in acc and "b1w300|all" in acc
    assert acc["b1w300|all"][1] >= acc["b1w10|all"][1]           # 長く待つほど約定が多い


def test_vanish_market_entry():
    rows = _rows()
    live = [True] * len(rows)
    for r in rows:
        r["bq5"], r["aq5"] = 5000.0, 5000.0
    rows[1]["bq5"] = 1000.0                                       # 1秒で買い板が8割消えた（約定なし）
    cb = [0.0] * (len(rows) + 1)
    assert "vanish_bid_1s_cancel" in bl._vanish(rows, 1, cb, cb)
    for r in rows[5:]:
        r["bid"], r["ask"] = 99.0, 99.5                           # そのあと下がる
    ok, rr = bl.simulate_mkt(rows, 1, live, 99.0, None, False)    # 売り：次の1秒の買い気配 99.5 で売る
    assert ok
    m = rr[1][0]                                                  # 5分後に売り気配 99.5 で買い戻す
    assert abs(m - (-(99.5 / rows[2]["bid"] - 1) - bl.LEND)) < 1e-9
