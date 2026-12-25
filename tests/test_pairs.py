import random

from candle import pairs


def _data(revert: bool, n=700):
    rnd = random.Random(3)
    data, sectors = {}, {}
    for g in range(4):
        common = [100.0]
        for _ in range(n - 1):
            common.append(common[-1] * (1 + rnd.gauss(0, 0.01)))
        for j in range(2):
            code = f"{1000 + g * 10 + j}"
            noise, cl = 0.0, []
            for d in range(n):
                noise = (0.7 * noise if revert else noise) + rnd.gauss(0, 0.01)
                cl.append(common[d] * (1 + noise) if revert else common[d] * math_exp(noise))
            op = [cl[d - 1] if d else cl[0] for d in range(n)]
            data[code] = (op, cl, [1e9] * n)
            sectors[code] = f"S{g}"
    return data, sectors


def math_exp(x):
    import math
    return math.exp(x)


def _book(revert):
    data, sectors = _data(revert)
    n = len(next(iter(data.values()))[1])
    pa = {}
    for i in range(pairs.FORM + 1, n, pairs.REFORM):
        pa[i] = pairs.choose_pairs(i, data, list(data), sectors, 1)
    cal = [f"d{i:04d}" for i in range(n)]
    daily, trades = pairs.simulate(cal, data, pa, pairs.FORM + 1, n, 2.0, 0.0, 20, 10, 0.05)
    return pairs.stats(daily, trades, pairs.FORM + 1, n), pa


def test_pairs_are_chosen_within_a_sector():
    _st, pa = _book(True)
    for ps in pa.values():
        assert sorted(ps) == sorted({tuple(sorted(p)) for p in ps})
        assert all(a[:3] == b[:3] for a, b in ps)            # 同じ業種（同じ共通の動き）どうし


def test_mean_reverting_pairs_make_money_and_random_walks_do_not():
    good, _ = _book(True)
    bad, _ = _book(False)
    assert good["trades"] > 20 and good["avg"] > 0.3 and good["t"] > 2
    assert bad["avg"] < good["avg"]


def test_zscore_uses_only_up_to_that_day():
    a = [100.0] * 30
    b = [100.0] * 30
    a[20] = 110.0
    assert pairs.zscore(a, b, 19, 10) is None or abs(pairs.zscore(a, b, 19, 10)) < 1e-9
    assert pairs.zscore(a, b, 20, 10) > 2


def test_run_end_to_end(monkeypatch):
    from candle import mine
    data, sectors = _data(True, n=900)
    n = 900
    cal = [f"20{20 + i // 245:02d}-{1 + (i % 245) // 21:02d}-{1 + i % 21:02d}" for i in range(n)]
    info = {c: dict(sector=s, shares=1e6) for c, s in sectors.items()}
    monkeypatch.setattr(mine, "daily_tables", lambda d, progress: (cal, data, {}, {}, [], info, {}, []))
    import candle.fundamental as fu
    monkeypatch.setattr(fu, "_avg_tv", lambda t, i: 1e9)
    monkeypatch.setattr(pairs, "PER_SECTOR", (1,))
    r = pairs.run(type("C", (), {"data_dir": "x"})(), {"cost": 0.05})
    assert "error" not in r and r["rows"] and r["best"]["first"]["trades"] > 0
