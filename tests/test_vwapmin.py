import random

from candle import vwapmin as V


def _run(monkeypatch, tmp_path, scale=1.0, quick=False):
    rnd = random.Random(5)
    n, m = 50, 110
    cal = [f"2025-{1 + i // 21:02d}-{1 + i % 21:02d}" for i in range(n)]
    data, mins = {}, {}
    for k in range(m):
        s = str(2000 + k) if k < 100 else str(5000 + k)
        o, c = [], []
        for i in range(n):
            base = 1000.0
            bars = {}
            pump = k >= 30 and k % 2 == 0            # 3番目の帯の半分：14時台に+3%上げて、引けで戻る
            for t in range(540, 931):
                px = base * (1 + (0.03 if pump and 845 <= t < 900 else 0.0))
                px *= 1 + rnd.uniform(-0.0005, 0.0005)
                bars[t] = (px, px * 1.001, px * 0.999, px, 100.0, px * 100)
            mins.setdefault(cal[i], {})[s] = bars
            o.append(bars[540][0])
            c.append(bars[930][3])
        tv = [1e10 - k * 1e6] * n
        data[s] = ([x * scale for x in o], [x * scale for x in c], tv)
    for ixs in ("1306", "2516"):
        for i in range(n):
            mins[cal[i]][ixs] = {t: (100.0, 100.0, 100.0, 100.0, 1.0, 100.0) for t in range(540, 931)}
    monkeypatch.setattr(V, "BANDS", ((0, 5), (5, 30), (30, 100)))
    import candle.mine as mine
    import candle.scan as scan
    import candle.gapmin as gm
    monkeypatch.setattr(mine, "daily_tables", lambda d, progress: (cal, data, {}, {}, [], {}, {}, []))
    monkeypatch.setattr(V, "available_days", lambda k: cal)
    monkeypatch.setattr(V, "s3_dir", lambda d: tmp_path)
    monkeypatch.setattr(gm, "short_table", lambda dd, codes: {c: [("2000-01-01", 100.0 if int(c) % 4 == 0 else 0.0)] for c in codes})
    monkeypatch.setattr(scan, "read_day", lambda d, day, uni, slim=False: ({}, {}, {c: mins[day][c] for c in uni if c in mins[day]}))
    r = V.run(type("C", (), {"data_dir": "x"})(), {"cost": 0.05, "workers": 1, "quick": quick})
    assert "error" not in r, r
    return r


def test_primary_finds_planted_fade(monkeypatch, tmp_path):
    r = _run(monkeypatch, tmp_path)
    p = next(x for x in r["table"] if x["primary"])
    assert r["table"][0]["primary"]
    assert p["second"]["trades"] > 0 and p["second"]["avg"] > 2.0     # +3%上げて戻る − 費用
    assert not [x for x in r["table"] if x["band"] == V.BAND_NAME[0] and x["all"]["trades"]]   # 動かない帯は売買なし
    assert r["months"] and r["years"]


def test_split_adjusted_daily_same_result(monkeypatch, tmp_path):
    a = _run(monkeypatch, tmp_path / "a", 1.0)
    b = _run(monkeypatch, tmp_path / "b", 0.25)
    pa = next(x for x in a["table"] if x["primary"])["all"]
    pb = next(x for x in b["table"] if x["primary"])["all"]
    assert pa == pb


def test_stop_cuts_loss(monkeypatch, tmp_path):
    r = _run(monkeypatch, tmp_path)
    s3 = next(x for x in r["table"] if x["side"] == "売り" and x["k"] == 1 and x["win"] == "14:00〜15:20"
              and x["band"] == V.BAND_NAME[2] and x["stop"] == 3 and not x["short_only"])
    assert s3["all"]["trades"] > 0


def test_universe_uses_previous_days_only():
    nan = float("nan")
    data = {"1000": ([1.0] * 30, [1.0] * 30, [5e8] * 29 + [9e15]), "1001": ([1.0] * 30, [1.0] * 30, [6e8] * 30)}
    u = V.universe([str(i) for i in range(30)], data, 29)
    assert [x[0] for x in u] == ["1001", "1000"]          # 当日の 9e15 は順位に使わない


def test_exit_rules_for_shorts(monkeypatch, tmp_path):
    r = _run(monkeypatch, tmp_path)
    xt = [x for x in r["xtable"] if x["shape"] == "主な形" and not x["short_only"]]
    rules = {x["rule"] for x in xt}
    assert {"close", "tp2", "sl3", "tr1", "t900"} <= rules
    close = next(x for x in xt if x["rule"] == "close")
    assert close["second_h"]["trades"] > 0
