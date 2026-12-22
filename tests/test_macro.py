from candle import macro


def test_uses_only_bars_before_the_day():
    data = {"^GSPC": [("2025-01-02", 100.0), ("2025-01-03", 110.0), ("2025-01-06", 99.0)],
            "^TNX": [("2025-01-02", 4.0), ("2025-01-03", 4.25), ("2025-01-06", 4.1)]}
    f = macro.features(["2025-01-06", "2025-01-07"], data)
    assert abs(f["2025-01-06"]["^GSPC"] - 0.10) < 1e-9          # 1/6 の朝に分かっているのは 1/3 の終値まで
    assert abs(f["2025-01-06"]["^TNX"] - 0.25) < 1e-9           # 金利は差
    assert abs(f["2025-01-07"]["^GSPC"] - (99 / 110 - 1)) < 1e-9


def test_calendar():
    days = ["2025-03-13", "2025-03-14", "2025-03-31", "2025-04-01"]
    assert macro.calendar("2025-03-14", days)["cal_bigsq"] == 1.0
    assert macro.calendar("2025-03-31", days)["cal_monthend"] == 1.0
    assert macro.calendar("2025-04-01", days)["cal_monthstart"] == 1.0
