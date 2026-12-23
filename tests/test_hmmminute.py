import random
from datetime import date, timedelta

from candle.hmmminute import build, study


def _data():
    random.seed(5)
    out, d, pa, pb = {}, date(2025, 1, 6), 100.0, 100.0
    st = 0
    for _ in range(80):
        a, b = {}, {}
        for k in range(66):
            if random.random() < 0.05:
                st = 1 - st
            r = random.gauss(0.0004 if st == 0 else -0.0004, 0.0005 if st == 0 else 0.002)
            pa *= 1 + r
            pb *= 1 + r + random.gauss(0, 0.0002)
            v = 1000 if st == 0 else 5000
            a[k], b[k] = (pa, v), (pb, v)
        out[d.isoformat()] = (a, b)
        d += timedelta(days=1)
    return out


def test_minute_hmm_runs_on_both_halves():
    obs, info = build(_data())
    assert obs and len(obs) == len(info) and len(obs[0]) == 3
    r = study(obs, info, 2, 0.1, iters=10)
    assert r["half"][0] < r["half"][1] <= r["half"][2]
    assert len(r["rows"]) == 2 and {s["key"] for s in r["strat"]} == {"f5", "f30", "fc"}
    assert r["rows"][0]["f5"]["first"]["t"] is not None
