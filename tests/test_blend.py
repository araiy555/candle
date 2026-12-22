import json
import random
from array import array
from datetime import date, timedelta

from candle import blend


def test_blend_runs_and_sets_thresholds_from_first_half(tmp_path, monkeypatch):
    rnd = random.Random(7)
    cal, d = [], date(2023, 1, 2)
    while len(cal) < 260:
        if d.weekday() < 5:
            cal.append(d.isoformat())
        d += timedelta(days=1)
    n = len(cal)
    data, folder = {}, tmp_path / "stocks"
    for k in range(60):
        s = str(4000 + k)
        o, c, t = array("d"), array("d"), array("d")
        px = 1000.0
        for i in range(n):
            op = px * (1 + rnd.gauss(0, 0.01))
            px = op * (1 + rnd.gauss(0, 0.01))
            o.append(op); c.append(px); t.append(5e8)
        data[s] = (o, c, t)
        (folder / s).mkdir(parents=True)
        ev = [dict(disclosed_date=cal[i], type_of_current_period="1Q", current_fiscal_year_end_date="2024-03-31",
                   operating_profit=1, forecast_operating_profit=4) for i in range(20 + k % 30, 250, 61)]
        (folder / s / "earnings.json").write_text(json.dumps(ev), encoding="utf-8")
        hist = [dict(date=cal[i], long_margin_trade_volume=1000 + rnd.random() * 3e5, short_margin_trade_volume=100)
                for i in range(25, 250, 5)]
        (folder / s / "margin.json").write_text(json.dumps(dict(history=hist)), encoding="utf-8")
    bench = [(day, 100.0, 100.0, 100.0, 100.0 + i * 0.1) for i, day in enumerate(cal)]
    monkeypatch.setattr(blend, "load_all", lambda dd, progress=None: (cal, data, bench, {}))
    monkeypatch.setattr(blend, "sync_files", lambda dd, progress=None: folder)

    class C:
        data_dir = tmp_path
    out = blend.run(C(), {})
    assert "error" not in out, out
    keys = [r["key"] for r in out["rows"]]
    assert keys == ["earn", "margin", "rev", "all"]
    for r in out["rows"]:
        assert r["plain"]["from_"] and r["hedged"]["dd"] <= 0
    assert out["rows"][2]["trades"]["all"]["n"] > 1000          # 反転は毎日20銘柄
    assert out["bench"]


def test_path_includes_cost_and_open_to_close_first_day():
    o = [100.0, 110.0, 0, 0]
    c = [100.0, 121.0, 133.1, 0]
    p = blend._path(o, c, 1, 2, 0.002)
    assert abs(p[0] - (0.1 - 0.001)) < 1e-9 and abs(p[1] - (0.1 - 0.001)) < 1e-9
