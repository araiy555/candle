import json
import random
from array import array
from datetime import date, timedelta

from candle import fundamental


def test_runs_with_margin_and_earnings(tmp_path, monkeypatch):
    rnd = random.Random(3)
    cal, d = [], date(2023, 1, 2)
    while len(cal) < 300:
        if d.weekday() < 5:
            cal.append(d.isoformat())
        d += timedelta(days=1)
    n = len(cal)
    data = {}
    folder = tmp_path / "stocks"
    for k in range(80):
        s = str(3000 + k)
        o, c, t = array("d"), array("d"), array("d")
        px = 1000.0
        for i in range(n):
            op = px * (1 + rnd.gauss(0, 0.005))
            px = op * (1 + rnd.gauss(0, 0.01))
            o.append(op); c.append(px); t.append(5e8)
        data[s] = (o, c, t)
        (folder / s).mkdir(parents=True)
        ev = []
        for q, day in enumerate(cal[20 + k * 3 % 55:280:60]):
            ev.append(dict(disclosed_date=day, type_of_current_period=["1Q", "2Q", "3Q", "FY", "1Q"][q],
                           current_fiscal_year_end_date="2024-03-31" if q < 4 else "2025-03-31",
                           operating_profit=100 + rnd.random() * 50, forecast_operating_profit=400 + rnd.random() * 100))
        (folder / s / "earnings.json").write_text(json.dumps(ev), encoding="utf-8")
        hist = [dict(date=cal[i], long_margin_trade_volume=1000 + rnd.random() * 500,
                     short_margin_trade_volume=200 + rnd.random() * 100) for i in range(25, 290, 5)]
        (folder / s / "margin.json").write_text(json.dumps(dict(history=hist)), encoding="utf-8")
    monkeypatch.setattr(fundamental, "load_all", lambda dd, progress=None: (cal, data, [], {}))
    monkeypatch.setattr(fundamental, "sync_files", lambda dd, progress=None: folder)

    from candle import hmm
    monkeypatch.setattr(hmm, "load", lambda d, progress=None: ({}, {}))

    class C:
        data_dir = tmp_path
    out = fundamental.run(C(), {})
    assert "error" not in out, out
    assert out["files"] == 80 and out["events"] > 0 and out["weeks"] > 0
    assert {r["feature"] for r in out["margin"]} >= {"ratio", "longdays", "dlong"}
    assert out["earnings"] and len(out["earnings"][0]["quint"]) == 5


def test_earnings_use_next_trading_day_and_revision():
    cal = ["2025-05-08", "2025-05-09", "2025-05-12"]
    rows = [dict(disclosed_date="2025-02-05", type_of_current_period="3Q", current_fiscal_year_end_date="2025-03-31",
                 operating_profit=90, forecast_operating_profit=100),
            dict(disclosed_date="2025-05-09", type_of_current_period="FY", current_fiscal_year_end_date="2025-03-31",
                 operating_profit=120, forecast_operating_profit=110)]
    ev = fundamental.earnings_events(rows, cal)
    assert ev[-1]["day"] == "2025-05-12"                       # 発表日の次の取引日
    assert abs(ev[-1]["f"]["rev"] - 0.10) < 1e-9
