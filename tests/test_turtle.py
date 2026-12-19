import math
import random
from datetime import date, timedelta
from types import SimpleNamespace

from candle import turtle


def days(n, start=date(2015, 1, 5)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def bars_from(closes, spread=0.01):
    ds = days(len(closes))
    out, prev = [], closes[0]
    for d, c in zip(ds, closes):
        o = prev
        out.append((d, o, max(o, c) * (1 + spread), min(o, c) * (1 - spread), c))
        prev = c
    return out


def trend(n=600):          # 300日横ばい（小さく上下）→ そのあと毎日0.5%ずつ上がる
    return [1000 * (1 + 0.02 * math.sin(i / 3)) if i < 300 else 1000 * 1.005 ** (i - 300) for i in range(n)]


def chop(n=800):           # ずっとレンジ（1000円のまわりを行ったり来たり）
    rnd, v, out = random.Random(3), 1000.0, []
    for _ in range(n):
        v = v + 0.3 * (1000 - v) + rnd.gauss(0, 15)
        out.append(v)
    return out


def test_indicators_basic():
    b = bars_from(trend())
    x = turtle.indicators(b)
    assert x["atr"][18] is None and x["atr"][19] > 0
    assert x["sma200"][198] is None and x["sma200"][199] > 0
    assert x["adx"][-1] > 25                                    # 強い上昇トレンドは ADX が高い


def test_breakout_buys_trend_and_profits():
    data = {"1111": bars_from(trend())}
    r = turtle.simulate(data, 10_000_000, 20, 10, "none", False)
    assert r["trades"] or r["open"]
    assert r["curve"][-1][1] > 10_000_000                       # 上昇トレンドで増える
    assert all(c[0] >= data["1111"][turtle.WARMUP][0] for c in r["curve"])


def test_range_filter_trades_less_in_chop():
    data = {"2222": bars_from(chop(), 0.003)}
    a = turtle.simulate(data, 10_000_000, 20, 10, "none", False)
    b = turtle.simulate(data, 10_000_000, 20, 10, "adx", False)
    m = turtle.simulate(data, 10_000_000, 20, 10, "ma", False)
    assert len(a["trades"]) > 0
    assert len(b["trades"]) < len(a["trades"]) and len(m["trades"]) <= len(a["trades"])


def test_no_lookahead_entry_uses_previous_days_only():
    b = bars_from(trend())
    data = {"1111": b}
    r1 = turtle.simulate(data, 10_000_000, 20, 10, "none", False)
    cut = 450
    b2 = b[:cut] + [(d, o * 0.5, h * 0.5, lo * 0.5, c * 0.5) for d, o, h, lo, c in b[cut:]]
    r2 = turtle.simulate({"1111": b2}, 10_000_000, 20, 10, "none", False)
    day = b[cut - 1][0]
    v1 = next(v for d, v in r1["curve"] if d == day)
    v2 = next(v for d, v in r2["curve"] if d == day)
    assert v1 == v2                                              # 先のデータを変えても、それまでの資産は同じ


def test_cash_limit_and_size_skip():
    data = {"3333": bars_from(trend())}
    r = turtle.simulate(data, 100_000, 20, 10, "none", False)   # 元手が小さすぎると100株にならない
    assert r["skip_size"] > 0 and not r["trades"]


def test_stats_and_run(monkeypatch, tmp_path):
    data = {"1111": bars_from(trend()), "2222": bars_from(chop()), turtle.BENCH: bars_from(trend())}
    monkeypatch.setattr(turtle, "load_daily", lambda d, syms, y, progress: {s: data[s] for s in syms if s in data})
    r = turtle.run(SimpleNamespace(data_dir=tmp_path), dict(symbols=["1111", "2222"], capital=10_000_000, years=3, source="yahoo"))
    assert len(r["rows"]) == len(turtle.SYSTEMS) * len(turtle.FILTERS) * len(turtle.SIDES)
    x = r["rows"][0]
    assert abs(x["first"] + x["second"] - x["total"]) <= 1 and x["dd"] <= 0 and r["bench"]["total"] > 0
    assert sum(x["years"].values()) == x["total"] or abs(sum(x["years"].values()) - x["total"]) <= len(x["years"])


def test_parse_daily():
    p = {"chart": {"result": [{"timestamp": [1700000000, 1700086400], "indicators": {"quote": [
        {"open": [1, None], "high": [2, 3], "low": [0.5, 1], "close": [1.5, 2], "volume": [100, 100]}]}}]}}
    assert turtle.parse_daily(p) == [("2023-11-15", 1.0, 2.0, 0.5, 1.5)]


def test_parse_csv_prefers_adjusted_columns():
    t = ("Date,Code,Open,High,Low,Close,Volume,AdjustmentFactor,AdjustmentOpen,AdjustmentHigh,AdjustmentLow,AdjustmentClose\n"
         "2024-01-05,72030,2000,2100,1990,2050,100,1,400,420,398,410\n"
         "2024-01-04,72030,1900,2000,1890,1950,100,1,380,400,378,390\n")
    assert turtle.parse_csv(t) == [("2024-01-04", 380.0, 400.0, 378.0, 390.0), ("2024-01-05", 400.0, 420.0, 398.0, 410.0)]
    assert turtle.parse_csv("date,open,high,low,close\n20240104,1,2,0.5,1.5\n") == [("2024-01-04", 1.0, 2.0, 0.5, 1.5)]


def test_parse_csv_unknown_columns_tells_header():
    import pytest
    with pytest.raises(ValueError, match="foo,bar"):
        turtle.parse_csv("foo,bar\n1,2\n")


def test_suspicious_jumps_and_run_cleans_them(monkeypatch, tmp_path):
    good = bars_from(trend())
    bad = list(good)
    d, o, h, lo, c = bad[400]
    bad[400] = (d, o, h, lo * 0.3, c * 0.4)
    assert turtle.suspicious(good) == [] and turtle.suspicious(bad) == [d, bad[401][0]]
    data = {"1111": good, "2222": bad, turtle.BENCH: bad}
    monkeypatch.setattr(turtle, "load_s3_daily", lambda dd, syms, progress: {s: data[s] for s in syms if s in data})
    r = turtle.run(SimpleNamespace(data_dir=tmp_path), dict(symbols=["1111", "2222"], capital=10_000_000))
    assert r["source"] == "s3" and r["symbols"] == ["1111", "2222"]          # 消さずに直して使う
    assert list(r["fixed"]) == ["2222"] and r["bench_fixed"] and r["bench_bad"] == []
    assert r["bench"]["dd"] > -50
    row = r["rows"][0]
    assert row["ex_top3"] == row["total"] - row["by_sym"]["top3"]


def test_clean_glitch_and_split():
    b = [(f"d{i:02d}", 100.0, 101.0, 99.0, 100.0) for i in range(10)]
    g = list(b)
    g[4] = ("d04", 30.0, 31.0, 29.0, 30.0)
    g[5] = ("d05", 31.0, 32.0, 30.0, 31.0)
    out, notes = turtle.clean(g)
    assert [x[0] for x in out] == [x[0] for x in b if x[0] not in ("d04", "d05")] and len(notes) == 1
    sp = b[:5] + [(x[0], 50.0, 50.5, 49.5, 50.0) for x in b[5:]]       # 2分割の直し漏れ
    out, notes = turtle.clean(sp)
    assert len(out) == 10 and all(abs(x[4] - 50.0) < 1e-9 for x in out) and "倍" in notes[0]
    assert turtle.suspicious(out) == []


def test_turnover_and_universe_at_start():
    t = ("Date,Open,High,Low,Close,Volume,AdjustmentOpen,AdjustmentHigh,AdjustmentLow,AdjustmentClose\n"
         "2024-01-04,10,10,10,10,7,5,5,5,5\n")
    bars, tv = turtle.parse_csv_tv(t)
    assert bars == [("2024-01-04", 5.0, 5.0, 5.0, 5.0)] and tv == {"2024-01-04": 70.0}
    ds = days(turtle.WARMUP + 50)
    mk = lambda f: ([], {d: f(i) for i, d in enumerate(ds)})
    files = {"1111": mk(lambda i: 100 if i < turtle.WARMUP else 1),     # 最初は大きく、あとで小さい
             "2222": mk(lambda i: 1 if i < turtle.WARMUP else 1000),    # 今は大きいが最初は小さい
             "1321": mk(lambda i: 10 ** 9)}                              # ETFは入れない
    got, start, win = turtle.pick_universe(ds, ((s, b, tv) for s, (b, tv) in files.items()), 1)
    assert got == ["1111"] and start == ds[turtle.WARMUP] and win.endswith(ds[turtle.WARMUP - 1])


def test_by_symbol():
    tr = [dict(sym="A", pnl=100), dict(sym="A", pnl=50), dict(sym="B", pnl=-30), dict(sym="C", pnl=10), dict(sym="D", pnl=5)]
    b = turtle.by_symbol(tr)
    assert b["best"][0] == ["A", 2, 150] and b["worst"][0] == ["B", 1, -30] and b["top3"] == 165 and b["count"] == 4


def test_run_universe_from_all_files(monkeypatch, tmp_path):
    d = tmp_path / "s3" / "daily"
    d.mkdir(parents=True)
    b = bars_from(trend())

    def write(sym, vol_early, vol_late):
        lines = ["Date,Open,High,Low,Close,Volume"]
        for i, (dd, o, h, lo, c) in enumerate(b):
            lines.append(f"{dd},{o},{h},{lo},{c},{vol_early if i < turtle.WARMUP else vol_late}")
        (d / f"{sym}.csv").write_text("\n".join(lines), encoding="utf-8")
    write("1321", 1, 1)
    write("1111", 1000, 1)
    write("2222", 1, 1000)
    write("3333", 500, 500)
    monkeypatch.setattr(turtle, "sync_s3_daily", lambda dd, progress: d)
    r = turtle.run(SimpleNamespace(data_dir=tmp_path), dict(top=2, capital=10_000_000))
    assert r["symbols"] == ["1111", "3333"] and "上位2銘柄" in r["universe"] and r["bench"]
