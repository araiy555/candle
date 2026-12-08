from candle.disclosure_ai import parse_answer
from candle.lab import _stats, outcome

BARS = [("2026-12-01", 100, 100), ("2026-12-02", 101, 102), ("2026-12-03", 110, 112),
        ("2026-12-04", 113, 115), ("2026-12-07", 114, 116), ("2026-12-08", 117, 118), ("2026-12-09", 119, 121)]


def test_outcome_after_close_uses_same_day_close_and_next_open():
    o = outcome(BARS, "2026-12-02", "15:30")
    assert o["base"] == 102 and o["react_day"] == "2026-12-03"
    assert abs(o["gap"] - (110 / 102 - 1)) < 1e-9
    assert abs(o["d1"] - (112 / 110 - 1)) < 1e-9
    assert abs(o["d5"] - (121 / 110 - 1)) < 1e-9 and "d20" not in o


def test_outcome_during_session_uses_previous_close():
    o = outcome(BARS, "2026-12-03", "12:00")
    assert o["base"] == 102 and o["react_day"] == "2026-12-03"


def test_stats():
    s = _stats([1.0, -0.5, 2.0, None])
    assert s["n"] == 3 and abs(s["win"] - 2 / 3) < 1e-9 and s["pf"] == 6.0


def test_parse_per():
    r = parse_answer('{"verdict":"有望","per_now":"12.34","per_new":null,"rerate":"余地あり"}')
    assert r["per_now"] == 12.3 and r["per_new"] is None and r["rerate"] == "余地あり"
