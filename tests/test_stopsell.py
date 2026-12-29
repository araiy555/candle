import math
import random
from types import SimpleNamespace as NS

from candle import stopsell as X


def test_sell_entries_rules():
    # 前の日の終値 1300（値幅 300）。寄り 1280 → 売る値段が −10% 以下・ストップ高安の近くは売らない
    b = [[540, 1280, 1290, 1270, 1285]] + [[541 + i, 1285, 1300, 1280, 1290] for i in range(10)]
    e = X.sell_entries(b, 1280, 1300)
    assert e["open"] == (0, 1280)
    b2 = [[540, 1160, 1165, 1150, 1160]]
    assert "open" not in X.sell_entries(b2, 1160, 1300)         # 1160 は −10.8%（値段の規制）
    b3 = [[540, 1596, 1598, 1595, 1596]]
    assert "open" not in X.sell_entries(b3, 1596, 1300)         # ストップ高（1600）の近く


def bars_day(rng, edge, cands):
    """前の日にストップ高の株は、寄りから edge だけ下げる。"""
    bars = {}
    for c, _up, op, _cl, _pc, _pc2 in cands:
        px, m = op, {}
        for t in range(540, 931):
            if 690 < t < 750:
                continue
            o = px
            px = max(1, px * (1 - edge / 360 + rng.gauss(0, 0.002)))
            m[t] = (o, max(o, px) * 1.001, min(o, px) * 0.999, px, 1000, px * 1000)
        bars[c] = m
    for c in X.INDEXES:
        bars[c] = {t: (1000, 1000, 1000, 1000, 1, 1) for t in range(540, 931)}
    return bars


def base_cands():
    out = [(f"{1000 + j}", 0.30, 1290 - 5 * j, 1250, 1300, 1000) for j in range(5)]     # ストップ高（1000→1300）
    out.append(("2000", 0.25, 1240, 1230, 1250, 1000))         # 8割以上（250/300）だがストップ高ではない
    out.append(("2001", 0.10, 1090, 1080, 1100, 1000))         # 上げが足りない
    out.append(("2002", 0.30, 1150, 1150, 1300, 1000))         # 寄りが −11.5%：外す
    out.append(("2003", 0.30, 1290, 1250, 1300, 1000))         # 空売りできない
    return out


def make_loaded(edge=0.03, ndays=80, seed=1):
    rng = random.Random(seed)
    loaded = {}
    for k in range(ndays):
        d = f"2025-{1 + k // 28:02d}-{1 + k % 28:02d}"
        cands = base_cands()
        bars = bars_day(rng, edge, cands)
        cands = [(c, u, op, bars[c][max(bars[c])][3], pc, pc2) for c, u, op, _cl, pc, pc2 in cands]
        rows, info = X.day_rows(bars, cands)
        ix = {c: [[m, bars[c][m][0], bars[c][m][3]] for m in sorted(bars[c])] for c in X.INDEXES}
        loaded[d] = dict(v=X.VERSION, rows=rows, ix=ix, info=info)
    return loaded


def can_short(c, d):
    return None if c == "1004" else c != "2003"


def test_day_rows_filters():
    loaded = make_loaded(ndays=1)
    g = next(iter(loaded.values()))
    cs = {r["c"]: r for r in g["rows"]}
    assert "2001" not in cs and "2002" not in cs and g["info"]["skip"] == 1
    assert cs["1000"]["stop"] and not cs["2000"]["stop"]


def test_evaluate_finds_edge():
    loaded = make_loaded()
    r = X.evaluate(loaded, can_short)
    assert "error" not in r, r.get("error")
    b = r["best"]
    assert b["c15"]["h1306"]["first"]["t"] > 2 and b["c15"]["h1306"]["second"]["avg"] > 0
    assert set(b["costs"]) == {"0.05", "0.15", "0.25"}
    assert b["costs"]["0.05"]["raw"]["second"]["avg"] > b["costs"]["0.25"]["raw"]["second"]["avg"]
    assert b["money"]["total"] > 0 and b["log"]
    assert all(x[1] not in ("2003", "1004") for x in b["log"])      # 空売りできない・分からない株は入らない
    assert r["pool"]["stop"]["avg"] == 4 and r["pool"]["near"]["avg"] == 5
    assert r["short"] == dict(yes=80 * 5, no=80, unk=80)
    assert len(r["by_n"]) == len(X.NS) and len(r["by_set"]) == 2 and len(r["by_rule"]) == len(X.RULES)
    ns = {x["n"]: x["c15"]["raw"]["all"]["trades"] for x in r["by_n"]}
    assert ns[1] <= ns[3] <= ns[5] <= ns[10]


def test_no_edge_is_not_strong():
    r = X.evaluate(make_loaded(edge=0.0, seed=3), can_short)
    assert (r["best"]["costs"]["0.15"]["raw"]["second"].get("avg") or 0) < 1.0


def test_run_end_to_end(monkeypatch, tmp_path):
    loaded = make_loaded(ndays=50)
    days = sorted(loaded)
    cal = [f"2024-11-{d:02d}" for d in range(1, 29)]
    for d in days:
        cal += ["y" + d, "x" + d, d]                 # 前の前の日（1000）・前の日（ストップ高）をはさむ
    cands = base_cands()
    n = len(cal)
    data = {}
    for c, _u, op, cl, pc, pc2 in cands:
        o, cc = [1000.0] * n, [1000.0] * n
        for d in days:
            i = cal.index(d)
            cc[i - 2], cc[i - 1] = pc2, pc
            o[i] = op
            row = [x for x in loaded[d]["rows"] if x["c"] == c]
            cc[i] = row[0]["cl"] if row else cl
        data[c] = (o, cc, [5e8] * n)
    data["9999"] = ([1000.0] * n, [1300.0] * n, [1e7] * n)          # 売買代金が足りない
    import candle.gapmin as GM
    import candle.mine as M
    import candle.scan as S
    monkeypatch.setattr(M, "daily_tables", lambda dd, p: (cal, data, None, None, [], None, None, []))
    monkeypatch.setattr(X, "available_days", lambda k: days)
    monkeypatch.setattr(X, "short_table", lambda dd, codes: {})
    monkeypatch.setattr(X, "shortable", lambda tab, c, d: can_short(c, d))
    rng = random.Random(1)

    def read_day(dd, d, uni, slim=False):
        assert "9999" not in uni
        return {}, {}, bars_day(rng, 0.03, base_cands())
    monkeypatch.setattr(S, "read_day", read_day)
    assert GM.short_table is not None
    cfg = NS(data_dir=tmp_path)
    r = X.run(cfg, dict(workers=1))
    assert "error" not in r, r.get("error")
    assert r["n_days"] == 50
    r2 = X.run(cfg, dict(workers=1))                 # 2回目は保存したものを読む
    assert r2["best"]["rule"] == r["best"]["rule"]
    assert math.isfinite(r["best"]["c15"]["raw"]["all"]["avg"])
    r3 = X.run(cfg, dict(workers=1, quick=True))
    assert r3.get("error") or r3["n_days"] == 25
