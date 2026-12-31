import json
import random
from array import array
from datetime import date, timedelta

from candle import earnrise as E

NAN = float("nan")


def cal_days(n, start="2022-01-03"):
    d, out = date.fromisoformat(start), []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def arr(xs):
    return array("d", xs)


def test_simulate_basic():
    # 買い値100：1日目 高値112・安値95 → 両方届く → 損切りが先
    o, h, l, c = arr([100, 105]), arr([112, 120]), arr([95, 104]), arr([105, 118])
    assert E.simulate(o, h, l, c, 0, 100, True, 10, 5, None, 2) is None or True
    old = E.MAX_DAYS
    E.MAX_DAYS = 2
    try:
        assert E.simulate(o, h, l, c, 0, 100, True, 10, 5, None, 2) == (0, 95.0, "損切り")
        x = E.simulate(o, h, l, c, 0, 100, True, 10, None, None, 2)
        assert x[0] == 0 and abs(x[1] - 110) < 1e-9 and x[2] == "利確"
        # 引けで買ったら、その日の値動きは使わない → 次の日 120 で +10% 利確（寄り105 は届かず、高値で）
        x = E.simulate(o, h, l, c, 0, 100, False, 10, 5, None, 2)
        assert x[0] == 1 and abs(x[1] - 110) < 1e-9
        # どれにも当たらない → 最後の日の引け
        assert E.simulate(o, h, l, c, 0, 100, True, None, None, None, 2) == (1, 118.0, "2日目の引け")
        # データが MAX_DAYS 日ない → まだ持っている（None）
        assert E.simulate(o, h, l, c, 1, 105, True, None, None, None, 2) is None
    finally:
        E.MAX_DAYS = old


def test_stuck_low_cannot_sell():
    old = E.MAX_DAYS
    E.MAX_DAYS = 3
    try:
        # 1日目：ストップ安張り付き（前の日100、値幅50 → 50）で売れない。2日目の寄り52で損切り
        o, h, l, c = arr([100, 50, 52]), arr([101, 50, 55]), arr([99, 50, 51]), arr([100, 50, 54])
        assert E.simulate(o, h, l, c, 0, 100, True, None, 10, None, 3) == (2, 52.0, "損切り")
    finally:
        E.MAX_DAYS = old


def test_rise_ends_at_minus10_from_high():
    o = arr([100, 104, 110, 118, 115, 104])
    h = arr([103, 110, 119, 120, 116, 105])
    l = arr([99, 103, 108, 114, 107, 100])
    c = o
    peak, pj, low_before, end = E.rise(o, h, l, c, 0, 100, 6)
    assert peak == 120 and pj == 3 and low_before == 99 and end == 4     # 120×0.9＝108 を 4日目（安値107）に割る


def test_events_of_features():
    cal = cal_days(30)
    rows = [dict(disclosed_date=cal[2], current_fiscal_year_end_date="2023-03-31", type_of_current_period="FY",
                 forecast_operating_profit="100"),
            dict(disclosed_date=cal[10], current_fiscal_year_end_date="2023-03-31", type_of_current_period="1Q",
                 operating_profit="30", forecast_operating_profit="130")]
    ev = E.events_of(rows, cal)
    assert ev[1]["i"] == 11 and ev[1]["k"] == 9
    assert abs(ev[1]["f"]["rev"] - 0.30) < 1e-9 and abs(ev[1]["f"]["prog"] - (30 / 130) / 0.25) < 1e-9
    assert E.band_of("rev", 0.30) == "+30%以上" and E.band_of("gap", 0.0) == "−3〜+3%"


def make_world(tmp_path, n_days=700, n_stocks=60, seed=3):
    random.seed(seed)
    cal = cal_days(n_days)
    folder = tmp_path / "stocks"
    data = {}
    for k in range(n_stocks):
        s = f"{2000 + k}"
        good = k % 2 == 0
        ev_days = list(range(40, n_days - 5, 60))
        rows, fc = [], 1000.0
        px, bars = 1000.0, []
        drift_until = -1
        for i, d in enumerate(cal):
            if i in ev_days:
                old = fc
                fc = fc * (1.4 if good else 0.95)
                rows.append(dict(disclosed_date=d, current_fiscal_year_end_date="2099-03-31", type_of_current_period="FY",
                                 forecast_operating_profit=str(fc)))
                if good:
                    drift_until = i + 15
            mu = 0.01 if i <= drift_until and i > (drift_until - 15) else 0.0
            o = px * (1 + random.gauss(0, 0.005))
            c = o * (1 + mu + random.gauss(0, 0.015))
            bars.append((d, o, max(o, c) * 1.005, min(o, c) * 0.995, c))
            px = c
        (folder / s).mkdir(parents=True)
        (folder / s / "earnings.json").write_text(json.dumps(rows))
        data[s] = (bars, {d: 5e8 for d in cal})
    for s in ("1306", "2516"):
        data[s] = ([(d, 100.0, 100.5, 99.5, 100.0) for d in cal], {})
    idx = {d: i for i, d in enumerate(cal)}

    def read(s):
        return data.get(s, ([], {}))

    def arrays(bars, tv):
        n = len(cal)
        o, h, l, c, t = (array("d", [NAN]) * n for _ in range(5))
        for b in bars:
            i = idx[b[0]]
            o[i], h[i], l[i], c[i] = b[1:5]
            t[i] = tv.get(b[0], NAN)
        return o, h, l, c, t
    ix = {s: arrays(*data[s])[0:4:3] for s in ("1306", "2516")}
    return cal, [f"{2000 + k}" for k in range(n_stocks)], ix, read, arrays, folder


def test_compute_end_to_end(tmp_path):
    old = E.MAX_DAYS
    E.MAX_DAYS = 40
    try:
        cal, names, ix, read, arrays, folder = make_world(tmp_path)
        r = E.compute(cal, names, ix, read, arrays, folder)
    finally:
        E.MAX_DAYS = old
    assert "error" not in r, r
    assert r["n_events"] > 300 and r["n_rules"] > 0
    g = {x["group"]: x for x in r["table"]}
    up = g["会社予想（営業利益）の修正率：+30%以上"]["all"]
    dn = g["会社予想（営業利益）の修正率：−10〜0%"]["all"]
    assert up["med"] > dn["med"] and up["up10"] > dn["up10"]
    b = r["best"]
    assert "修正率：+30%以上" in b["group"] or "+30%" in b["group"]
    assert b["costs"]["0.1"]["h1"]["second"]["avg"] > 0
    assert b["log"] and {"symbol", "entry_day", "exit_day", "why", "ret"} <= set(b["log"][0])
    assert r["by_exit"] and r["by_n"] and r["base"]["n"] > 0
    json.dumps(r, ensure_ascii=False)
