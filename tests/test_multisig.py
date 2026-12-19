import random

from candle import multisig
from candle.boardsim import OPEN
from tests.test_boardread import make_day


def test_samples_use_only_data_up_to_that_moment():
    board, trades = make_day({1200: "sweep", 2000: "askpull"})
    a = multisig.samples(board, trades, None, [])
    cut = OPEN + 2400
    board2 = [r if r[0] <= cut else [r[0], r[1] + 50, r[2] + 50] + r[3:] for r in board]
    b = multisig.samples(board2, trades, None, [])
    assert a and len(a[0][0]) == multisig.NF
    fa = {t: f for f, _y, _tr, t in a}
    fb = {t: f for f, _y, _tr, t in b}
    early = [t for t in fa if t <= cut]
    assert early and all(fa[t] == fb[t] for t in early)                 # 先のデータを変えても、それまでの材料は同じ
    assert any(ya != yb for (_f, ya, _a, ta), (_g, yb, _b, tb) in zip(a, b) if ta + 300 > cut and ta <= cut)


def test_flags_mark_patterns_seen_just_before():
    board, trades = make_day({})
    found = [dict(t=OPEN + 1000, kind="askpull")]
    s = {t: f for f, _y, _tr, t in multisig.samples(board, trades, None, found)}
    i = [k for k, _n in multisig.FEATURES].index("k_askpull")
    assert s[OPEN + 1000][i] == 1.0 and s[OPEN + 1060][i] == 1.0 and s[OPEN + 1070][i] == 0.0 and s[OPEN + 990][i] == 0.0


def test_fit_recovers_known_weights():
    rnd = random.Random(1)
    sm = multisig._Sums()
    for _ in range(5000):
        f = [rnd.gauss(0, 1) for _ in range(multisig.NF)]
        f[-1] = 0.0                                                      # ずっと0の材料があっても大丈夫
        sm.add(f, 0.5 * f[0] - 0.2 * f[2] + 0.01)
    mean, sd, w, my = sm.fit()
    assert abs(w[0] / sd[0] - 0.5) < 0.01 and abs(w[2] / sd[2] + 0.2) < 0.01 and abs(w[1]) < 0.01
    assert w[-1] == 0.0 and abs(multisig._score((mean, sd, w, my), [1.0] + [0.0] * (multisig.NF - 1)) - 0.51) < 0.02


def test_collector_learns_on_first_half_and_checks_second_half():
    days = ["2026-06-01", "2026-06-02", "2026-06-03", "2026-06-04"]
    col = multisig.Collector(days)
    for i, d in enumerate(days):
        board, trades = make_day({1000 + 100 * i: "sweep", 2500: "askpull"})
        col.add(d, board, trades, None, [])
    r = col.out()
    assert r and r["half"] == ["2026-06-01", "2026-06-02"] and r["second_half"] == ["2026-06-03", "2026-06-04"]
    allrow = r["rows"][0]
    assert allrow["first"]["n"] > 0 and allrow["second"]["n"] > 0
    assert allrow["first"]["n"] <= 2 * (6 * 3600 // 301 + 2)            # 同じ銘柄は5分売るまで次を買わない
    assert allrow["first"]["n"] < sum(1 for w in col.which if w == 0) / 20
    assert len(r["rows"]) == 1 + len(multisig.PICKS) and len(r["weights"]) == multisig.NF
    assert all(x["first"]["n"] <= allrow["first"]["n"] for x in r["rows"])


def test_collector_with_too_little_data_returns_none():
    col = multisig.Collector(["2026-06-01", "2026-06-02"])
    assert col.out() is None
