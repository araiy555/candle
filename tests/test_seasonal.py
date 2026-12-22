import random
from datetime import date, timedelta

from candle import seasonal


def make(years=40, monday=0.0, jan=0.0, seed=1):
    rnd = random.Random(seed)
    out, c, d = [], 1000.0, date(1970, 1, 1)
    while d.year < 1970 + years:
        if d.weekday() < 5:
            r = rnd.gauss(0.0002, 0.01) + (monday if d.weekday() == 0 else 0) + (jan if d.month == 1 else 0)
            c *= 1 + r
            out.append((d.isoformat(), c, 1000.0 * (0.5 if d.month in (2, 8) else 1)))
        d += timedelta(days=1)
    return out


def test_finds_planted_effects_and_not_random_ones():
    r = seasonal.analyze(make(monday=0.004, jan=0.003))
    row = {x["key"]: x for x in r["rows"]}
    assert row["monday"]["same"] and row["monday"]["strong"]
    assert row["jan"]["same"] and row["jan"]["all"]["diff"] > 3
    assert row["nippachi"]["same"] and abs(row["nippachi"]["all"]["avg"] - 0.5) < 0.05     # 2月・8月の売買高は半分
    assert row["midterm"]["all"]["n"] >= 9 and row["preelect"]["all"]["n"] >= 9
    assert len(r["weekdays"]) == 5 and len(r["months"]) == 12
    plain = {x["key"]: x for x in seasonal.analyze(make(seed=3))["rows"]}
    assert not plain["monday"]["strong"]


def test_parse_keeps_index_without_volume_and_clean_drops_glitch():
    p = {"chart": {"result": [{"timestamp": [0, 86400, 172800], "indicators": {"quote": [
        {"close": [100.0, None, 101.0], "volume": [None, None, 0]}]}}]}}
    got = seasonal.parse(p)
    assert [x[1] for x in got] == [100.0, 101.0] and got[0][2] is None
    bars = [("a", 100.0, None), ("b", 1.0, None), ("c", 101.0, None), ("d", 102.0, None)]
    out, notes = seasonal.clean(bars)
    assert [x[0] for x in out] == ["a", "c", "d"] and notes


def test_quarterly_bars_are_not_daily():
    from candle.seasonal import daily
    q = [(f"{1965 + k // 4}-{(k % 4) * 3 + 1:02d}-01", 1000.0) for k in range(169)]
    assert not daily(q)
    d = [(f"2025-01-{k:02d}", 1.0) for k in range(1, 31)] + [(f"2025-02-{k:02d}", 1.0) for k in range(1, 28)]
    assert daily(d)
