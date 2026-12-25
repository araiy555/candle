import random

from candle import gapmin


def test_runs_and_fades(monkeypatch, tmp_path):
    rnd = random.Random(3)
    n, m = 120, 60
    cal = [f"2025-{1 + i // 21:02d}-{1 + i % 21:02d}" for i in range(n)]
    nk = [1000 * (1 + (0.01 if i % 2 else -0.01)) for i in range(n)]
    bench = [(cal[i], 0, 0, 0, nk[i]) for i in range(n)]
    data, mins = {}, {}
    for k in range(m):
        o, c = [], []
        px = 1000.0
        for i in range(n):
            g = rnd.uniform(-0.02, 0.08)
            op = px * (1 + g)
            cl = op * (1 - g / 2)              # 窓の半分が引けまでに戻る
            o.append(op)
            c.append(cl)
            mins.setdefault(cal[i], {})[str(2000 + k)] = {540 + t: (op * (1 - g / 2 * t / 330), 0, 1) for t in range(331)}
            px = cl
        data[str(2000 + k)] = (o, c, [1e9] * n)
    import candle.mine as mine
    import candle.fundamental as fu
    import candle.scan as scan
    monkeypatch.setattr(mine, "daily_tables", lambda d, progress: (cal, data, {}, {}, [], {}, {}, bench))
    monkeypatch.setattr(gapmin, "available_days", lambda k: cal)
    monkeypatch.setattr(gapmin, "s3_dir", lambda d: tmp_path)
    monkeypatch.setattr(fu, "_avg_tv", lambda t, i: 1e9)
    monkeypatch.setattr(scan, "read_day", lambda d, day, uni, slim=True: ({}, {}, {c: mins[day][c] for c in uni}))
    r = gapmin.run(type("C", (), {"data_dir": "x"})(), {"cost": 0.05, "workers": 1})
    assert "error" not in r, r
    row0 = next(x for x in r["table"] if x["delay"] == 0 and x["band"].startswith("300"))
    row30 = next(x for x in r["table"] if x["delay"] == 30 and x["band"].startswith("300"))
    assert row0["second"]["avg"] > row30["second"]["avg"] > 0
    assert r["mismatch"] == 0
