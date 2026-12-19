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


def test_suspicious_jumps_and_run_skips_them(monkeypatch, tmp_path):
    good = bars_from(trend())
    bad = list(good)
    d, o, h, lo, c = bad[400]
    bad[400] = (d, o, h, lo * 0.3, c * 0.4)
    assert turtle.suspicious(good) == [] and turtle.suspicious(bad) == [d, bad[401][0]]
    data = {"1111": good, "2222": bad, turtle.BENCH: good}
    monkeypatch.setattr(turtle, "load_s3_daily", lambda dd, syms, progress: {s: data[s] for s in syms if s in data})
    r = turtle.run(SimpleNamespace(data_dir=tmp_path), dict(symbols=["1111", "2222"], capital=10_000_000))
    assert r["source"] == "s3" and r["symbols"] == ["1111"] and "2222" in r["bad"] and r["bench_bad"] == []
