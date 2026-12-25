import random

from candle import hmmfilter


def _fake(n=900, m=80):
    rnd = random.Random(5)
    cal = [f"{2020 + i // 245}-{1 + (i % 245) // 21:02d}-{1 + i % 21:02d}" for i in range(n)]
    nk, px = [], 1000.0
    vols = []
    for i in range(n):
        v = 0.005 if (i // 150) % 2 == 0 else 0.025          # 落ち着いた時期と荒れた時期が交互
        vols.append(v)
        px *= 1 + rnd.gauss(0, v)
        nk.append(px)
    bench = [(cal[i], nk[i], nk[i], nk[i], nk[i]) for i in range(n)]
    data, info = {}, {}
    for k in range(m):
        c, cl, op = 1000.0, [], []
        for i in range(n):
            o = c * (1 + rnd.gauss(0, 0.003))
            c = o * (1 + rnd.gauss(0, 0.01) + (nk[i] / nk[i - 1] - 1 if i else 0))
            op.append(o)
            cl.append(c)
        code = str(2000 + k)
        data[code] = (op, cl, [1e9] * n)
        info[code] = dict(sector=f"S{k % 8}", shares=1e6)
    return cal, data, {}, {}, [], info, {}, bench


def test_runs_and_finds_calm_and_storm(monkeypatch):
    from candle import mine
    import candle.fundamental as fu
    monkeypatch.setattr(mine, "daily_tables", lambda d, progress: _fake())
    monkeypatch.setattr(fu, "_avg_tv", lambda t, i: 1e9)
    r = hmmfilter.run(type("C", (), {"data_dir": "x"})(), {"cost": 0.05})
    assert "error" not in r, r
    w = r["weather"]
    assert w["calm"]["vol"] < w["storm"]["vol"]
    assert {x["rule"] for x in r["rules"]} == {"dip", "pair", "gap"}
    allb = r["rules"][0]["filters"][0]["second"]
    calm = r["rules"][0]["filters"][1]["second"]
    assert allb["days"] >= calm["days"] > 0


def test_state_uses_only_the_past():
    idx = list(range(300))
    rnd = random.Random(2)
    xs = [[rnd.gauss(0, 1) * (1 if j < 150 else 3), 0.0, 0.0, 0.0] for j in idx]
    a, _ = hmmfilter.weather(idx, xs, 200)
    xs2 = [x[:] for x in xs]
    xs2[250] = [10.0, 0.0, 0.0, 0.0]                    # あとの日を変えても、前の日の状態は変わらない
    b, _ = hmmfilter.weather(idx, xs2, 200)
    assert all(a[j] == b[j] for j in range(250))
