import gzip

from candle import boardlab, s3lab


def _fake_download(tmp_path):
    def dl(key, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(dest, "wt", encoding="utf-8") as f:
            if key.startswith("minute_bars"):
                f.write("Date,Code,Time,O,H,L,C,Vo,Va\n")
                for code, va in (("7203", 9e9), ("1306", 9e10), ("1321", 1e9), ("9984", 5e9)):
                    for m in range(5):
                        f.write(f"2026-11-20,{code},09:0{m},100,101,99,100,10,{va}\n")
            else:
                p = 1000
                for k in range(3000):
                    s = 9 * 3600 + k * 3
                    p += 1 if k % 4 else -1
                    f.write(f"7203,2026-11-20,{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}.000001,01,{p},100,{k}\n")
    return dl


def test_minute_day_keeps_top_by_value_without_etf(tmp_path, monkeypatch):
    monkeypatch.setattr(s3lab, "_download", _fake_download(tmp_path))
    bars = s3lab.minute_day(tmp_path, "2026-11-20", 1)
    assert set(bars) == {"7203", "1321", "1306"} and len(bars["7203"]) == 5
    assert s3lab.top_symbols(tmp_path, "2026-11-20")[:2] == ["7203", "9984"]
    assert len(s3lab.five_minute(bars["7203"])) == 1
    assert s3lab.cached_minute_bars(tmp_path, "7203", "2026-11-20")[0][0] == "09:00"


def test_board_from_s3_ticks(tmp_path, monkeypatch):
    monkeypatch.setattr(s3lab, "_download", _fake_download(tmp_path))
    rows = boardlab._cache_s3(tmp_path, "2026-11-20", 50)
    assert rows and rows[0]["imb"] is None and rows[0]["spread"] is None
    assert any((r["flow60"] or 0) > 0.3 for r in rows) and any(r["x60"] is not None for r in rows)
    assert boardlab._cache_s3(tmp_path, "2026-11-20", 50) == boardlab._read_tsv(
        tmp_path / "lab" / "board_s3" / "20261120_top50.tsv")


def test_minute_day_skips_preferred_share_with_same_4digits(tmp_path, monkeypatch):
    def dl(key, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(dest, "wt", encoding="utf-8") as f:
            f.write("Date,Code,Time,O,H,L,C,Vo,Va\n")
            for code, px in (("25930", 100), ("25935", 50)):     # 普通株と優先株（4桁にすると同じ 2593）
                for m in range(3):
                    f.write(f"2026-11-20,{code},09:0{m},{px},{px},{px},{px},10,1e9\n")
    monkeypatch.setattr(s3lab, "_download", dl)
    bars = s3lab.minute_day(tmp_path, "2026-11-20", 5)["2593"]
    assert len(bars) == 3 and {b.close for b in bars} == {100}
    # 前に保存した分（優先株が混ざったもの）でも、同じ時刻は1本だけにする
    cache = tmp_path / "lab" / "s3" / "minute" / "2026-11-20.csv.gz"
    if not cache.exists():
        cache = next(tmp_path.rglob("minute/2026-11-20.csv.gz"))
    with gzip.open(cache, "at", encoding="utf-8") as f:
        f.write("2593,09:00,50,50,50,50,1\n")
    assert len(s3lab.minute_day(tmp_path, "2026-11-20", 5)["2593"]) == 3
