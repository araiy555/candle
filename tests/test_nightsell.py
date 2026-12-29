import math
from types import SimpleNamespace as NS

from candle import nightsell as X

CODES = [f"{1000 + j}" for j in range(6)] + ["2000", "2001"]
GAIN = {c: 0.045 + 0.015 * j for j, c in enumerate(CODES[:6])}      # +4.5%〜+12%
GAIN["2000"] = 0.30                                                  # 15:24 にストップ高の近く
GAIN["2001"] = 0.10                                                  # 空売りできない


def can_short(c, d):
    return c != "2001"


def series(ndays, edge):
    """{銘柄: [(前の日の終値, 寄り, 終値)]}。偶数の日に +g 上げて引け、奇数の日は寄りで edge だけ下げてそのまま引ける。"""
    out = {}
    for c in CODES:
        p, xs = 1000.0, []
        for k in range(ndays):
            if k % 2 == 0:
                xs.append((p, p, p * (1 + GAIN[c])))
            else:
                xs.append((p, p * (1 - edge), p * (1 - edge)))
            p = xs[-1][2]
        out[c] = xs
    return out


def bars_of(row):
    pc, a, z = row
    m = {}
    ts = [t for t in range(540, 931) if not 690 < t < 750]
    for i, t in enumerate(ts):
        p0 = a + (z - a) * i / len(ts)
        p1 = a + (z - a) * (i + 1) / len(ts) if t < 925 else z
        m[t] = (p0, max(p0, p1), min(p0, p1), p1, 100, p1 * 100)
    return m


def ix_bars():
    return {t: (1000, 1000, 1000, 1000, 1, 1) for t in range(540, 931)}


def make_loaded(edge=0.03, ndays=120):
    days = [f"2025-{1 + k // 28:02d}-{1 + k % 28:02d}" for k in range(ndays)]
    ser = series(ndays, edge)
    loaded = {}
    for k, d in enumerate(days):
        bars = {c: bars_of(ser[c][k]) for c in CODES}
        for c in X.INDEXES:
            bars[c] = ix_bars()
        ev = [(c, *ser[c][k]) for c in CODES] if k % 2 == 0 else []
        nx = [(c, ser[c][k][1], ser[c][k][2]) for c in CODES] if k % 2 == 1 else []
        eve, b1 = X.eve_rows(bars, ev)
        nxt, b2 = X.next_rows(bars, nx)
        ix = {c: [[m, bars[c][m][0], bars[c][m][3]] for m in sorted(bars[c])] for c in X.INDEXES}
        loaded[d] = dict(v=X.VERSION, eve=eve, nxt=nxt, ix=ix, bad=b1 + b2)
    pairs = [(days[k], days[k + 1]) for k in range(0, ndays - 1, 2)]
    return loaded, pairs


def test_eve_rows():
    loaded, _p = make_loaded(ndays=2)
    e = {r["c"]: r for r in loaded["2025-01-01"]["eve"]}
    assert e["2000"]["near"] and not e["1005"]["near"]
    assert abs(e["1005"]["gain"] - 0.12) < 0.01 and "1000" in e
    assert set(loaded["2025-01-02"]["nxt"]) == set(CODES)


def test_evaluate_finds_edge():
    loaded, pairs = make_loaded()
    r = X.evaluate(loaded, pairs, can_short)
    assert "error" not in r, r.get("error")
    b = r["best"]
    assert b["c15"]["h1306"]["first"]["t"] > 2 and b["c15"]["h1306"]["second"]["avg"] > 0
    assert b["rule"] == "nopen" or b["c15"]["raw"]["second"]["avg"] > 1
    assert all(x[1] not in ("2000", "2001") for x in b["log"])
    assert r["pool"]["5"] == 5 and r["pool"]["10"] == 2
    assert r["short"]["no"] == 60 and r["near"] == 60
    assert len(r["by_rule"]) == len(X.OUT_RULES) and len(r["by_gain"]) == 3 and len(r["by_n"]) == 4
    ns = {x["n"]: x["c15"]["raw"]["all"]["trades"] for x in r["by_n"]}
    assert ns[1] <= ns[3] <= ns[5] <= ns[10]
    # 週末をまたぐ貸株料：暦の日数ぶん
    assert X._nights("2026-12-25", "2026-12-28") == 3


def test_no_edge():
    loaded, pairs = make_loaded(edge=0.0)
    r = X.evaluate(loaded, pairs, can_short)
    assert (r.get("best") or {}).get("c15", {}).get("raw", {}).get("second", {}).get("avg", 0) < 0.5


def test_run_end_to_end(monkeypatch, tmp_path):
    loaded, pairs = make_loaded(ndays=100)
    days = sorted(loaded)
    cal = [f"2024-11-{d:02d}" for d in range(1, 27)] + days
    n = len(cal)
    ser = series(len(days), 0.03)
    data = {}
    for c in CODES:
        o, cl = [1000.0] * n, [1000.0] * n
        for k, d in enumerate(days):
            i = cal.index(d)
            _pc, o[i], cl[i] = ser[c][k]
        data[c] = (o, cl, [5e8] * n)
    data["9999"] = ([1000.0] * n, [1300.0] * n, [1e7] * n)
    import candle.mine as M
    import candle.scan as S
    monkeypatch.setattr(M, "daily_tables", lambda dd, p: (cal, data, None, None, [], None, None, []))
    monkeypatch.setattr(X, "available_days", lambda k: days)
    monkeypatch.setattr(X, "short_table", lambda dd, codes: {})
    monkeypatch.setattr(X, "shortable", lambda tab, c, d: can_short(c, d))

    def read_day(dd, d, uni, slim=False):
        assert "9999" not in uni
        k = days.index(d)
        bars = {c: bars_of(ser[c][k]) for c in CODES}
        for c in X.INDEXES:
            bars[c] = ix_bars()
        return {}, {}, bars
    monkeypatch.setattr(S, "read_day", read_day)
    cfg = NS(data_dir=tmp_path)
    r = X.run(cfg, dict(workers=1))
    assert "error" not in r, r.get("error")
    assert r["n_pairs"] == 99                     # 続いた2日すべて（上げた日でない組は売る株が無い）
    assert r["best"]["c15"]["h1306"]["second"]["avg"] > 0
    r2 = X.run(cfg, dict(workers=1))
    assert r2["best"]["rule"] == r["best"]["rule"]
    assert math.isfinite(r["best"]["c15"]["raw"]["all"]["avg"])
