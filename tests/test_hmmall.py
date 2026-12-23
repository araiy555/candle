import random
import sys

from candle.hmmall import study_symbol

sys.path.insert(0, "tests")
from test_hmmminute import _data  # noqa: E402


def test_patterns_are_picked_in_first_half_and_tested_in_second():
    d = _data()
    stock = {k: v[0] for k, v in d.items()}
    topix = {k: v[1] for k, v in d.items()}
    days = sorted(d)
    pats = study_symbol("7203", stock, topix, days[len(days) // 2], 0.1, iters=5)
    assert len(pats) == 3 * 2 * 2
    assert all(p["sym"] == "7203" and {"first", "second", "picked"} <= set(p) for p in pats)
    assert any(p["picked"] for p in pats)                # 作ったデータには偏りがある
