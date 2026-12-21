import gzip
from pathlib import Path

from candle import s3lab


def test_old_file_with_other_name_and_columns(tmp_path, monkeypatch):
    """いつもの名前のファイルが無い日は、フォルダの中のファイルを読む。列の名前・時刻の形・世界標準時も揃える。"""
    def fake_download(key, dest):
        if key.endswith("equities_bars_minute_20240725.csv.gz"):
            raise RuntimeError("An error occurred (404) when calling the HeadObject operation")
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(dest, "wt", encoding="utf-8") as f:
            f.write("date,code,datetime,open,high,low,close,volume\n")
            f.write("2024-07-25,72030,2024-07-25 00:00:00,100,101,99,100,1000\n")
            f.write("2024-07-25,72030,2024-07-25 00:01:00,100,102,99,101,500\n")
            f.write("2024-07-25,13210,2024-07-25 00:00:00,40000,40010,39990,40000,10\n")
            f.write("2024-07-25,99840,2024-07-25 06:30:00,5,5,5,5,1\n")
    monkeypatch.setattr(s3lab, "_download", fake_download)
    monkeypatch.setattr(s3lab, "_day_keys", lambda day: [f"minute_bars/dt={day}/part-0000.csv.gz"])
    got = s3lab.minute_day(tmp_path, "2024-07-25", 50)
    assert [b.start.strftime("%H:%M") for b in got["7203"]] == ["09:00", "09:01"]
    assert got["7203"][1].close == 101 and got["7203"][1].volume == 500
    assert "1321" in got
    assert s3lab.top_symbols(tmp_path, "2024-07-25")[0] == "7203"


def test_norm_time():
    assert s3lab._norm_time("0905") == "09:05"
    assert s3lab._norm_time("09:05:00") == "09:05"
    assert s3lab._norm_time("2024-07-25T09:05:00+09:00") == "09:05"
