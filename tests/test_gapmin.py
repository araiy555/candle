import random

from candle import gapmin


def _run(monkeypatch, tmp_path, scale, late=False):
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
            mins.setdefault(cal[i], {})[str(2000 + k)] = {540 + t: (op * (1 - g / 2 * t / 330), 0, 1) for t in range(20 if late and k % 3 == 0 else 0, 331)}
            px = cl
        data[str(2000 + k)] = ([x * scale for x in o], [x * scale for x in c], [1e9] * n)   # 日足は分割を直した値段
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
    return r


def _avg(r, dl):
    return next(x for x in r["table"] if x["delay"] == dl and x["band"].startswith("300"))["second"]["avg"]


def test_runs_and_fades(monkeypatch, tmp_path):
    r = _run(monkeypatch, tmp_path, 1.0)
    row0 = next(x for x in r["table"] if x["delay"] == 0 and x["band"].startswith("300"))
    row30 = next(x for x in r["table"] if x["delay"] == 30 and x["band"].startswith("300"))
    assert row0["second"]["avg"] > row30["second"]["avg"] > 0
    assert r["mismatch"] == 0


def test_split_adjusted_daily_matches_raw_minutes(monkeypatch, tmp_path):
    a = _run(monkeypatch, tmp_path / "a", 1.0)
    b = _run(monkeypatch, tmp_path / "b", 0.2)          # 日足が分割で 1/5 に直されていても、結果は同じ
    assert abs(_avg(a, 0) - _avg(b, 0)) < 1e-6 and abs(_avg(a, 30) - _avg(b, 30)) < 1e-6
    assert b["mismatch"] > 0 and b["bad"] == 0


def test_late_openers_are_kept_and_timed_from_their_open(monkeypatch, tmp_path):
    r = _run(monkeypatch, tmp_path, 1.0, late=True)
    bands = {x["band"]: x["n"] for x in r["openband"]}
    assert bands.get("9:05より後に寄った", 0) > 0 and bands.get("9:05までに寄った", 0) > 0


def test_shortable_only_reselects_from_short_sellable(monkeypatch, tmp_path):
    monkeypatch.setattr(gapmin, "short_table",
                        lambda dd, codes: {c: [("2000-01-01", 100.0 if int(c) % 2 else 0.0)] for c in codes})
    r = _run(monkeypatch, tmp_path, 1.0)
    assert r["short"]["yes"] > 0 and r["short"]["no"] > 0
    row = next(x for x in r["table"] if x["band"].startswith("300円以上・空売り") and x["delay"] == 5)
    assert row["second"]["trades"] > 0


def test_shortable_uses_only_weeks_known_before_the_day():
    tab = {"1": [("2025-01-08", 0.0), ("2025-01-15", 50.0)]}
    assert gapmin.shortable(tab, "1", "2025-01-10") is False
    assert gapmin.shortable(tab, "1", "2025-01-16") is True
    assert gapmin.shortable(tab, "1", "2025-01-01") is None and gapmin.shortable(tab, "2", "2025-01-16") is None


def test_risk_section(monkeypatch, tmp_path):
    monkeypatch.setattr(gapmin, "short_table", lambda dd, codes: {c: [("2000-01-01", 100.0)] for c in codes})
    r = _run(monkeypatch, tmp_path, 1.0)
    k = r["risk"]
    assert k["days"] > 0 and k["trades"] > 0 and k["worst_days"] and k["worst_trades"]
    assert k["worst_days"][0]["yen"] <= k["worst_days"][-1]["yen"]
    assert k["worst_trades"][0]["pct"] <= k["worst_trades"][-1]["pct"]
