import json
import sqlite3
from datetime import datetime, timedelta

from candle.aifwd import AiForward, entry_index, evaluate, known_at, pick, simulate, summary
from candle.bars import JST, Bar


def days(n, start="2026-12-01"):
    d = datetime.fromisoformat(start).replace(tzinfo=JST, hour=9)
    out = []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def bars(sym, ohlc, start="2026-12-01"):
    return [Bar(sym, t, 1440, o, h, l, c, 1000) for t, (o, h, l, c) in zip(days(len(ohlc), start), ohlc)]


def flat(sym, n, px=100.0, start="2026-12-01"):
    return bars(sym, [(px, px, px, px)] * n, start)


def test_known_and_entry():
    b = flat("A", 5)
    # 12/1(火) 15:30 の開示を 16:10 に読んだ → 12/2 の寄り
    k = known_at(dict(day="2026-12-01", time="15:30", analyzed_at="2026-12-01 16:10"))
    assert k == "2026-12-01 16:10"
    assert entry_index(b, k) == 1
    # 場中（12/2 10:00）に分かった → 12/3 の寄り。寄る前（12/2 8:00）なら 12/2 の寄り
    assert entry_index(b, "2026-12-02 10:00") == 2
    assert entry_index(b, "2026-12-02 08:00") == 1
    assert entry_index(b, "2026-12-07 16:00") is None


def test_simulate_rules():
    # 買い値100。1日目に高値112・安値95 → +10%利確と−5%損切りの両方 → 損切りが先
    b = bars("A", [(100, 112, 95, 105), (105, 120, 104, 118)])
    assert simulate(b, 0, 0.10, 0.05, None) == (b[0].start.date().isoformat(), 95.0, "損切り")
    # 利確だけなら1日目に110
    x = simulate(b, 0, 0.10, None, None)
    assert abs(x[1] - 110) < 1e-9 and x[2] == "利確"
    # 2日目に窓を開けて利確の値段を飛び越えた → 寄り値で売れた
    b = bars("A", [(100, 105, 99, 104), (125, 130, 120, 128)])
    assert simulate(b, 0, 0.20, 0.10, None)[1:] == (125.0, "利確")
    # トレーリング：高値130から−10%＝117
    b = bars("A", [(100, 130, 99, 128), (128, 129, 110, 112)])
    assert simulate(b, 0, None, None, 0.10)[1:] == (117.0, "トレーリング")
    # どれにも当たらない → まだ持っている。日数が来たら引け
    b = flat("A", 3)
    assert simulate(b, 0, 0.2, 0.1, None) is None
    assert simulate(b, 0, None, None, None, max_days=3)[1:] == (100.0, "3日目の引け")


def test_evaluate_and_limit_skip():
    ix = {"1306": flat("1306", 6), "2516": flat("2516", 6)}
    b = bars("A", [(100, 100, 100, 100), (100, 100, 100, 100), (101, 125, 100, 120), (120, 121, 119, 120)])
    rec = dict(day="2026-12-02", time="15:30", analyzed_at="2026-12-02 15:40", symbol="A", verdict="有望", score=4)
    r = evaluate(rec, b, ix)
    assert r["entry_day"] == "2026-12-03" and r["entry"] == 101
    e = r["exits"]["tp20_sl10"]
    assert e["why"] == "利確" and abs(e["px"] - 121.2) < 1e-6 and not e["open"]
    assert abs(e["ret"] - (121.2 / 101 - 1 - 0.001)) < 1e-9 and abs(e["h1"] - e["ret"]) < 1e-9
    assert r["exits"]["hold"]["open"] and r["done"] == 0
    # 寄りでストップ高（100円の値幅制限は50円）→ 買えない
    b = bars("A", [(100, 100, 100, 100), (100, 100, 100, 100), (150, 150, 150, 150)])
    r = evaluate(rec, b, ix)
    assert r["skip"].startswith("寄りでストップ高") and r["done"] == 1


def test_pick_dedupes():
    rs = [dict(day="d", symbol="A", verdict="様子見", score=3), dict(day="d", symbol="A", verdict="有望", score=5),
          dict(day="d", symbol="B", error="x"), dict(day="e", symbol="A", verdict="見送り", score=1)]
    out = pick(rs)
    assert len(out) == 2 and {(r["day"], r["verdict"]) for r in out} == {("d", "有望"), ("e", "見送り")}


def test_update_notify_and_summary(tmp_path):
    db = tmp_path / "x.db"
    recs = [dict(day="2026-12-02", time="15:30", analyzed_at="2026-12-02 15:45", symbol="A", name="名A", title="上方修正",
                 verdict="有望", score=5),
            dict(day="2026-12-02", time="15:00", analyzed_at="2026-12-02 15:20", symbol="B", name="名B", title="t",
                 verdict="見送り", score=1),
            dict(day="2026-12-02", time="15:00", analyzed_at="2026-12-02 15:20", symbol="C", name="名C", title="t",
                 verdict="有望", score=4)]
    data = {"A": bars("A", [(100, 100, 100, 100), (100, 100, 100, 100), (101, 103, 100, 102)]),
            "B": bars("B", [(50, 50, 50, 50), (50, 50, 50, 50), (50, 51, 40, 41)]),
            "C": bars("C", [(100, 100, 100, 100), (100, 100, 100, 100), (150, 150, 150, 150)]),
            "1306": flat("1306", 3), "2516": flat("2516", 3)}
    calls, said = [], []

    def daily(s):
        calls.append(s)
        return data[s]
    now = datetime(2026, 12, 3, 16, 40, tzinfo=JST)
    f = AiForward(db, tmp_path, daily=daily, records=lambda: recs, notify=lambda *a: said.append(a), clock=lambda: now)
    assert f.on_clock(now) is True
    import time
    for _ in range(50):
        if said:
            break
        time.sleep(0.05)
    assert said and "買い A 名A 寄り 101円" in said[0][1]
    assert f.on_clock(now) is False
    # C は寄りでストップ高で買えなかった（もう決まった）→ 次は取り直さない
    calls.clear()
    f.update()
    assert "C" not in calls and "A" in calls and "B" in calls
    with sqlite3.connect(db) as c:
        s = summary(c)
    assert s["counts"]["有望"] == 2 and s["bought"] == 2
    row = next(x for x in s["table"] if x["group"] == "見送り" and x["exit"] == "tp20_sl10")
    assert row["n"] == 1 and row["holding"] == 0 and row["all"]["avg"] == round((45 / 50 - 1 - 0.001) * 100, 2)
    ta = next(t for t in s["trades"] if t["symbol"] == "A")
    assert ta["holding"] and next(t for t in s["trades"] if t["symbol"] == "C")["skip"]
    pf = s["portfolio"]["有望"]
    assert pf["n"] == 1 and pf["holding"] == 1 and pf["paid"] == 100_000 and pf["max_open"] == 1
    assert pf["pnl"] == round(100_000 * (102 / 101 - 1 - 0.001)) and pf["topix_pnl"] == 0
    json.dumps(s, ensure_ascii=False)
