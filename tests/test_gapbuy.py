import math
import random
from types import SimpleNamespace as NS

from candle import gapbuy as G


def test_entries_and_exits():
    b = ([[540 + i, 1000, 1001, 999, 1000] for i in range(5)] + [[545 + i, 975, 976, 969, 970] for i in range(5)]
         + [[550 + i, 1050, 1055, 1049, 1050] for i in range(370)])
    e = G.entries(b, 1000, 1050)
    assert e["open"] == (1, 1000) and b[e["dn2"][0]][0] == 546 and e["dn2"][1] == 975
    assert b[e["rb3"][0]][0] == 551 and b[e["turn"][0]][0] == 551
    xs = G.exits(b, e["dn2"][0], 975, 1040)
    assert xs["tp5"] == (1050, 550)                 # 寄りが指値より上なら、その始値で売れる
    assert xs["tpm3"] == (1050, 551) and xs["close"] == (1040, None) and xs["sl5"] == (1040, None)


def test_stop_first_and_limit_down():
    # 同じ1分で損切りと利確の両方に届いたら損切り
    b = [[540, 1000, 1000, 1000, 1000], [541, 1000, 1100, 900, 1000]]
    assert G._path_exit(b, 1, 1000, 1000, up=0.05, dn=0.03) == (970, 541)
    # ストップ安の近くでは買わない（前の日の終値 999 → 値幅 150・ストップ安 849）
    b = [[540, 860, 860, 852, 852], [541, 851, 851, 851, 851], [542, 853, 860, 853, 860]]
    assert "open" not in G.entries(b, 860, 999)
    b[1][1] = 853
    assert "open" in G.entries(b, 860, 999)


def bars_day(rng, edge, cands, d):
    """窓を開けた株は、寄りから少し下げたあと edge だけ戻る（後半も同じ）。"""
    bars = {}
    for c, gap, op, cl, pc in cands:
        px, m = op, {}
        for t in range(540, 931):
            if t > 690 and t < 750:
                continue
            o = px
            drift = -0.002 if t < 560 else edge / 360
            px = max(1, px * (1 + drift + rng.gauss(0, 0.002)))
            m[t] = (o, max(o, px) * 1.001, min(o, px) * 0.999, px, 1000, px * 1000)
        bars[c] = m
    for c in G.INDEXES:
        bars[c] = {t: (1000, 1000, 1000, 1000, 1, 1) for t in range(540, 931)}
    return bars


def make_loaded(edge=0.03, ndays=60, seed=1):
    rng = random.Random(seed)
    loaded, down = {}, set()
    for k in range(ndays):
        d = f"2025-{1 + k // 28:02d}-{1 + k % 28:02d}"
        if k % 2:
            down.add(d)
        cands = [(f"{1000 + j}", -0.03 - 0.01 * j, 970 - 10 * j, 990, 1000) for j in range(8)]
        bars = bars_day(rng, edge, cands, d)
        # 終値（日足）は分足の最後に合わせる
        cands = [(c, g, op, bars[c][max(bars[c])][3], pc) for c, g, op, _cl, pc in cands]
        rows, info = G.day_rows(bars, cands)
        ix = {c: [[m, bars[c][m][0], bars[c][m][3]] for m in sorted(bars[c])] for c in G.INDEXES}
        loaded[d] = dict(v=G.VERSION, rows=rows, ix=ix, info=info)
    return loaded, down


def test_evaluate_finds_edge():
    loaded, down = make_loaded()
    r = G.evaluate(loaded, down)
    assert "error" not in r
    b = r["best"]
    assert b["c15"]["h1306"]["first"]["t"] > 2 and b["c15"]["h1306"]["second"]["avg"] > 0
    assert set(b["costs"]) == {"0.05", "0.15", "0.25"}
    c = b["costs"]
    assert c["0.05"]["raw"]["second"]["avg"] > c["0.25"]["raw"]["second"]["avg"]
    assert b["money"]["max_open"] == b["n"] and b["money"]["total"] > 0 and b["log"]
    assert len(r["by_n"]) == len(G.NS) and len(r["by_set"]) == 6 and len(r["by_rule"]) == len(G.RULES)
    assert r["pool"]["all_3"]["avg"] == 8 and r["pool"]["down_5"]["days"] == len(down)
    ns = {x["n"]: x["c15"]["raw"]["all"]["trades"] for x in r["by_n"]}
    assert ns[3] <= ns[5] <= ns[10] <= ns[20]


def test_no_edge_is_not_strong():
    loaded, down = make_loaded(edge=0.0, seed=3)
    r = G.evaluate(loaded, down)
    b = r["best"]
    assert (b["costs"]["0.15"]["raw"]["second"].get("avg") or 0) < 1.0


def test_run_end_to_end(monkeypatch, tmp_path):
    loaded, down = make_loaded(ndays=50)
    days = sorted(loaded)
    cal = [f"2024-11-{d:02d}" for d in range(1, 29)]
    for d in days:
        cal += ["x" + d, d]                       # 前の日（終値1000）をはさむ
    codes = [f"{1000 + j}" for j in range(8)]
    n = len(cal)
    data = {}
    for j, c in enumerate(codes):
        o = [1000.0] * n
        cl = [1000.0] * n
        for d in days:
            i = cal.index(d)
            o[i] = 970 - 10 * j
            row = [x for x in loaded[d]["rows"] if x["c"] == c]
            cl[i] = row[0]["cl"] if row else 990
        data[c] = (o, cl, [5e8] * n)
    data["9999"] = ([1000.0] * n, [1000.0] * n, [1e7] * n)          # 売買代金が足りない
    bench = []
    for i, d in enumerate(cal):
        nxt = cal[i + 1] if i + 1 < n else None
        bench.append((d, 0, 0, 0, 99 if nxt in down else 100))        # 前の日に下げた＝その日の終値が前の日より低い
    import candle.mine as M
    import candle.scan as S
    monkeypatch.setattr(M, "daily_tables", lambda dd, p: (cal, data, None, None, [], None, None, bench))
    monkeypatch.setattr(G, "available_days", lambda k: days)
    rng = random.Random(1)

    def read_day(dd, d, uni, slim=False):
        cands = [(c, -0.03 - 0.01 * j, 970 - 10 * j, 990, 1000) for j, c in enumerate(codes)]
        assert "9999" not in uni
        return {}, {}, bars_day(rng, 0.03, cands, d)
    monkeypatch.setattr(S, "read_day", read_day)
    cfg = NS(data_dir=tmp_path)
    r = G.run(cfg, dict(workers=1))
    assert "error" not in r and r["n_days"] == 50 and r["n_down"] == len(down)
    r2 = G.run(cfg, dict(workers=1))                 # 2回目は保存したものを読む
    assert r2["best"]["rule"] == r["best"]["rule"]
    assert math.isfinite(r["best"]["c15"]["raw"]["all"]["avg"])
