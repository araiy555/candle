import random

from candle import minecombo


def _fake(edge: float):
    rnd = random.Random(1)
    n_days, codes = 400, [str(1000 + k) for k in range(200)]
    cal = [f"2024-{1 + d // 28:02d}-{1 + d % 28:02d}" if d < 336 else f"2025-{1 + (d - 336) // 28:02d}-{1 + d % 28:02d}"
           for d in range(n_days)]
    gaps = {c: [rnd.gauss(0, 0.02) for _ in range(n_days)] for c in codes}
    data = {}
    for c in codes:
        o, cl = [], []
        for d in range(n_days):
            a = 1000.0
            r = rnd.gauss(0, 0.01) - edge * (1 if gaps[c][d] > 0.017 else 0)
            o.append(a)
            cl.append(a * (1 + r))
        data[c] = (o, cl, [1e9] * n_days)

    def prepare(i):
        return codes, {c: {"gap": gaps[c][i]} for c in codes}, ["all"]
    return cal, data, list(range(50, n_days)), 225, prepare, []


def _run(monkeypatch, edge):
    monkeypatch.setattr(minecombo, "setup", lambda cfg, progress: _fake(edge))
    return minecombo.run(None, {"cost": 0.05})


def test_planted_edge_is_found_and_traded(monkeypatch):
    r = _run(monkeypatch, 0.01)
    assert r["used"] >= 1 and r["spread"]["avg"] > 0.3 and r["spread"]["t"] > 3
    b = r["long_short"]["5"]
    assert b["net"] > 0.2 and b["t"] > 3 and b["per_day"] == 10


def test_no_edge_no_profit(monkeypatch):
    r = _run(monkeypatch, 0.0)
    if "error" in r:
        return
    assert r["long_short"]["10"]["net"] < 0.05
