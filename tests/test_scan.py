import gzip
import random
from pathlib import Path

from candle import scan


def _write(path: Path, day: str, seed: int):
    rnd = random.Random(seed)
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write("Date,Code,Time,O,H,L,C,Vo,Va\n")
        for k in range(80):
            code = f"{3000 + k}0"
            px = 1000.0
            for m in list(range(540, 691)) + list(range(750, 931)):
                # 直前5分に上げた銘柄ほど、その後も上げる（わざと入れた規則性）
                step = rnd.gauss(0, 1)
                px = max(1.0, px + step)
                f.write(f"{day},{code},{m // 60:02d}:{m % 60:02d},{px},{px + 1},{px - 1},{px},100000,{px * 100000}\n")
        for m in range(540, 931):
            f.write(f"{day},13210,{m // 60:02d}:{m % 60:02d},40000,40000,40000,40000,10,400000\n")


def test_scan_runs_end_to_end(tmp_path, monkeypatch):
    days = [f"2025-01-{d:02d}" for d in range(1, 26)]
    monkeypatch.setattr(scan, "available_days", lambda kind="minute": days)

    def fake_files(d, day):
        p = Path(d) / "tmp" / f"{day}.csv.gz"
        p.parent.mkdir(parents=True, exist_ok=True)
        _write(p, day, days.index(day))
        return [p]
    monkeypatch.setattr(scan, "day_files", fake_files)

    from candle import macro
    import random as _r
    rr = _r.Random(5)
    fake = {"^GSPC": [(f"2024-12-{d:02d}", 100.0) for d in range(20, 32)] + [(dd, 100 + rr.random()) for dd in days],
            "JPY=X": [(dd, 150 + rr.random()) for dd in ["2024-12-30", "2024-12-31"] + days]}
    monkeypatch.setattr(macro, "load_all", lambda d, progress=None: (fake, ["銅"]))

    from candle import hmm
    monkeypatch.setattr(hmm, "load", lambda d, progress=None: ({}, {}))

    class C:
        data_dir = tmp_path
    out = scan.run(C(), {})
    assert "macro_error" not in out, out.get("macro_error")
    assert out["macro"] and out["macro_failed"] == ["銅"] and isinstance(out["macro_inter"], list)
    assert {m["target"] for m in out["macro"]} >= {"gap", "oc", "mkt"}
    assert "error" not in out, out
    assert out["days"] == 24 and out["stocks"] == 80
    names = {r["feature"] for r in out["rows"]}
    assert {"r5", "r30", "gap", "prev", "vwap"} <= names
    assert out["diag"] and out["diag"][0]["reasons"] and {c["name"] for c in out["diag"][0]["conds"]} >= {"前場だけ", "後場だけ"}
    assert isinstance(out["conditional"], list)
    r = out["rows"][0]
    assert len(r["quint"]) == 5 and r["spread"]["n"] >= 20
    # 2回目はダウンロードしない
    monkeypatch.setattr(scan, "day_files", lambda d, day: (_ for _ in ()).throw(AssertionError("downloaded")))
    again = scan.run(C(), {})
    assert again["rows"] == out["rows"]


def test_features_when_the_stock_opened_late():
    """寄りが遅く、直前30分に値段の無い分が多い銘柄でも止まらない（0で割らない）。"""
    sess = scan._session(930)
    c = [None] * 40 + [100.0] * (len(sess) - 40)
    s = (c, [0.0] * len(sess), [0.0] * len(sess), list(c), list(c), [x is not None for x in c])
    f = scan.features_at(45, s, 100.0, None)
    assert "vola" not in f and f["price"] > 0
