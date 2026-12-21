import math
import random
from types import SimpleNamespace

from candle import reversal, turtle
from test_turtle import days


def write(d, sym, rows, vol=1000):
    lines = ["Date,Open,High,Low,Close,Volume"] + [f"{dd},{o},{max(o, c)},{min(o, c)},{c},{vol}" for dd, o, c in rows]
    (d / f"{sym}.csv").write_text("\n".join(lines), encoding="utf-8")


def series(ds, bounce: bool, seed: int):
    """bounce=True：下げた次の日は戻る。False：でたらめに動く。"""
    rnd = random.Random(seed)
    out, c, prev = [], 1000.0, 0.0
    for dd in ds:
        o = c
        if bounce and prev < -0.03:
            r = 0.03
        else:
            r = rnd.choice((-0.05, 0.0, 0.01, 0.0))
        c = o * (1 + r)
        prev = c / o - 1
        out.append((dd, round(o, 2), round(c, 2)))
    return out


def setup(tmp_path, monkeypatch):
    d = tmp_path / "s3" / "daily"
    d.mkdir(parents=True)
    ds = days(300)
    write(d, "1321", [(x, 100, 100) for x in ds])
    for i in range(10):
        write(d, f"{3000 + i}", series(ds, True, i), vol=1000 + i)
    monkeypatch.setattr(turtle, "sync_s3_daily", lambda dd, progress: d)
    return ds


def test_reversal_finds_bounce(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    r = reversal.run(SimpleNamespace(data_dir=tmp_path), dict(top=10, cost=0))
    row = next(x for x in r["rows"] if x["look"] == 1 and x["k"] == 5 and x["hold"] == 1)
    assert row["n"] > 50 and row["avg"] > 0.3 and row["first"] > 0 and row["second"] > 0
    assert row["total"] > r["market"]["total"]                            # 全部持つより良い
    assert r["market"] is not None and r["bench"] is not None and len(r["rows"]) == 12


def test_cost_is_charged_and_no_lookahead():
    ds = days(40)
    n = len(ds)
    o = turtle_arr([100.0] * n)
    c = turtle_arr([100.0] * n)
    data = {"1111": (o, c, turtle_arr([1e6] * n))}
    ranks = reversal.rank_days(ds, data, 10)
    st = reversal.simulate(ds, data, ranks, 1, 5, 2, 0.002, 25, 1_000_000)
    assert all(abs(x + 0.2) < 1e-6 for x in [st["avg"]])                 # 動かない株なら、コストの分だけ負ける
    c2 = turtle_arr([100.0] * n)
    c2[30] = 90.0                                                          # 30日目の終値だけ下げる
    p = reversal._path(o, c2, 29, 1, n)                                    # 29日に選ぶと、30日の始値で買って30日の終値で売る
    assert abs(p[0] - (-0.1)) < 1e-9


def turtle_arr(v):
    from array import array
    return array("d", v)


def test_universe_is_chosen_each_day_by_turnover():
    ds = days(60)
    n = len(ds)
    a = turtle_arr([100.0] * n)
    early = turtle_arr([1e9 if i < 30 else 1.0 for i in range(n)])
    late = turtle_arr([1.0 if i < 30 else 1e9 for i in range(n)])
    data = {"1111": (a, a, early), "2222": (a, a, late)}
    ranks = reversal.rank_days(ds, data, 1)
    assert ranks["uni"][25] == ["1111"] and ranks["uni"][55] == ["2222"]
