import random

from candle import probtable
from candle.boardsim import LUNCH, OPEN


def day(seed):
    """30秒ごとに1段目の板が偏り、その5秒後に値段が偏った向きに動く（同じくらいなら動かない）。"""
    rnd = random.Random(seed)
    board, trades = [], []
    bid = 1000.0
    for a, b in ((OPEN, LUNCH[0]), (LUNCH[1], 15 * 3600 + 30 * 60)):
        side = 0
        for s in range(a - 2, b):
            k = s - a
            if k % 30 == 0:
                side = rnd.choice((1, -1, 0))
            if k % 30 == 5:
                bid += side
            aq1, bq1 = (100, 900) if side > 0 else (900, 100) if side < 0 else (500, 500)
            if s >= a:
                trades.append([s + 0.5, bid + (s % 2), 100])
            board.append([s, bid + 1, bid, aq1, bq1, 5000, 5000, 10000, 10000])
    return board, trades


def test_table_from_first_half_applied_to_second_half(monkeypatch, tmp_path):
    data = {f"2026-06-{d:02d}": {"1111": day(d), "2222": day(100 + d)} for d in range(1, 5)}
    monkeypatch.setattr(probtable, "board_days", lambda _d: list(data))
    monkeypatch.setattr(probtable, "load_board", lambda _d, day, codes, _p=None: {c: data[day][c][0] for c in codes})
    monkeypatch.setattr(probtable, "load_trades", lambda _d, day, codes, _p=None: {c: data[day][c][1] for c in codes})
    monkeypatch.setattr(probtable, "load_futures", lambda _d, day, _p=None: [])

    class Cfg:
        data_dir = tmp_path

    r = probtable.run(Cfg(), dict(ndays=4, symbols=["1111", "2222"]))
    assert r["train_days"] == ["2026-06-01", "2026-06-02"] and r["test_days"] == ["2026-06-03", "2026-06-04"]
    f = {x["key"]: x for x in r["factors"]}
    h10 = f["imb1"]["h"]["10"]
    assert h10["acc"] > 0.95 and h10["usual"] < 0.5 and h10["days"] == h10["ndays"] == 2
    rows = {x["state"]: x for x in h10["rows"]}
    assert rows["買い板がとても厚い"]["guess"] == "up" and rows["買い板がとても厚い"]["p"]["up"] > 0.95
    assert rows["売り板がとても厚い"]["guess"] == "down"
    assert rows["同じくらい"]["guess"] == "flat"
    assert abs(rows["買い板がとても厚い"]["actual"]["up"] - rows["買い板がとても厚い"]["p"]["up"]) < 0.05   # 確率どおり
    assert f["imb5"]["h"]["10"]["acc"] < 0.6                                    # 5段目は偏っていないので当たらない
    cal = h10["calib"]
    assert cal and all(abs(c["p"] - c["actual"]) < 0.1 for c in cal if c["n"] > 50)
    s = r["scenes"][0]
    assert s["day"] == "2026-06-04" and set(s["p"]["10"]) == {"up", "down", "flat"} and s["actual"]["10"] in probtable.OUT
