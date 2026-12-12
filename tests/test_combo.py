import random

from candle import combo
from candle.boardsim import LUNCH, OPEN


def day(seed, signal=True):
    """前場・後場。30秒ごとに買いか売りの約定が続き、signal なら、その後の30秒で値段がその向きに動く。"""
    rnd = random.Random(seed)
    board, trades = [], []
    bid = 1000.0
    for a, b in ((OPEN, LUNCH[0]), (LUNCH[1], 15 * 3600 + 30 * 60)):
        side, prev = 0, 0
        for s in range(a - 2, b):
            k = s - a
            if k % 30 == 0:
                prev, side = side, rnd.choice((1, -1))
            if k % 30 == 15:
                bid += (prev if signal else rnd.choice((1, -1))) * 1.0   # 前の30秒の約定の向きに動く
            px = bid + 1 if side > 0 else bid
            if s >= a:
                trades.append([s + 0.5, px, 100])
            board.append([s, bid + 1, bid, 500, 500, 5000, 5000, 10000, 10000])
    return board, trades


def test_features_use_only_the_past():
    b, t = day(1)
    base = combo.samples({"1111": combo.compact(b, t)}, [])
    cut = base[100][1]                                    # この時刻より後を変えても、それまでの特徴は同じ
    b2 = [r if r[0] <= cut else [r[0], r[1] + 50, r[2] + 50] + r[3:] for r in b]
    t2 = [x if x[0] <= cut + 1 else [x[0], x[1] + 50, 900] for x in t]
    other = combo.samples({"1111": combo.compact(b2, t2)}, [])
    for (c, ta, xa, _, _), (_, tb, xb, _, _) in zip(base, other):
        if ta > cut:
            break
        assert ta == tb and xa == xb


def test_learns_and_checks_on_later_days(monkeypatch, tmp_path):
    data = {f"2026-06-{d:02d}": {"1111": day(d), "2222": day(100 + d)} for d in range(1, 5)}
    monkeypatch.setattr(combo, "board_days", lambda _d: list(data))
    monkeypatch.setattr(combo, "load_board", lambda _d, day, codes, _p=None: {c: data[day][c][0] for c in codes})
    monkeypatch.setattr(combo, "load_trades", lambda _d, day, codes, _p=None: {c: data[day][c][1] for c in codes})
    monkeypatch.setattr(combo, "load_futures", lambda _d, day, _p=None: [])

    class Cfg:
        data_dir = tmp_path

    r = combo.run(Cfg(), dict(ndays=4, symbols=["1111", "2222"]))
    assert r["train_days"] == ["2026-06-01", "2026-06-02"] and r["test_days"] == ["2026-06-03", "2026-06-04"]
    assert r["summary"]["train"] > 0 and r["summary"]["test"] > 0
    h10 = next(h for h in r["horizons"] if h["h"] == 60)
    assert h10["all"]["hit"] > h10["all"]["base"] + 0.1          # 約定の向きで次の動きが決まるので、当たる
    w = {x["name"]: x for x in r["weights"]}
    assert w["約定の買い割合（30秒。買いが多いと＋）"]["w60"] > 0
    assert r["combos"][0]["board"] == "全部"


def test_no_signal_is_not_better_than_usual(monkeypatch, tmp_path):
    data = {f"2026-06-{d:02d}": {"1111": day(d, False), "2222": day(100 + d, False)} for d in range(1, 5)}
    monkeypatch.setattr(combo, "board_days", lambda _d: list(data))
    monkeypatch.setattr(combo, "load_board", lambda _d, day, codes, _p=None: {c: data[day][c][0] for c in codes})
    monkeypatch.setattr(combo, "load_trades", lambda _d, day, codes, _p=None: {c: data[day][c][1] for c in codes})
    monkeypatch.setattr(combo, "load_futures", lambda _d, day, _p=None: [])

    class Cfg:
        data_dir = tmp_path

    r = combo.run(Cfg(), dict(ndays=4, symbols=["1111", "2222"]))
    h60 = next(h for h in r["horizons"] if h["h"] == 60)
    assert abs(h60["all"]["hit"] - h60["all"]["base"]) < 0.1


def test_solve():
    assert [round(v, 6) for v in combo._solve([[2.0, 1.0], [1.0, 3.0]], [3.0, 5.0])] == [0.8, 1.4]
