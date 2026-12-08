import json
from datetime import datetime, timedelta

from candle.boardlab import analyze, build_day


def _write(path, day, up_when_thick=True):
    t = datetime(2026, 12, day, 9, 0, 1)
    p, cum, k = 1000.0, 0, 0
    with open(path, "w", encoding="utf-8") as f:
        while t.hour < 11:
            thick = (k // 20) % 2 == 0
            p += 1 if (thick == up_when_thick) and k % 3 == 0 else 0
            cum += 100
            f.write(json.dumps(dict(recv=t.isoformat() + "+09:00", Symbol="1111", CurrentPrice=p, TradingVolume=cum,
                                    VWAP=1000, BidPrice=p + 1, AskPrice=p, BidQty=100 if thick else 900,
                                    AskQty=900 if thick else 100)) + "\n")
            t += timedelta(seconds=3)
            k += 1


def test_build_day_reads_kabu_quote_names(tmp_path):
    f = tmp_path / "20261201.jsonl"
    _write(f, 1)
    rows = build_day(f)
    assert rows and all(r["spread"] == 1 for r in rows)
    assert {round(r["imb"], 1) for r in rows} == {0.1, 0.9}     # AskQty が買い気配の数量


def test_analyze_finds_thick_bid_goes_up(tmp_path):
    (tmp_path / "raw").mkdir()
    for d in (1, 2, 3, 4):
        _write(tmp_path / "raw" / f"2026120{d}.jsonl", d)
    r = analyze(tmp_path, tmp_path / "raw", dict(horizon=30, min_n=10))
    t = r["tables"]["imb"]
    assert r["summary"]["days"] == 4 and t[-1]["avg"] > t[0]["avg"]
    assert (tmp_path / "lab" / "board" / "20261201.tsv").exists()
    r2 = analyze(tmp_path, tmp_path / "raw", dict(horizon=30, min_n=10))      # 2回目は保存した表から
    assert r2["summary"]["n"] == r["summary"]["n"]
