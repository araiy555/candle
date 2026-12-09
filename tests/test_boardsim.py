import gzip
import io
import json
import struct
import zipfile
from types import SimpleNamespace

from candle import boardsim

DAY = "2026-06-16"


def _row(sec, ci, ask, bid, aq, bq):
    vals = [0.0] * 20
    vals[1:9] = [ask, bid, aq, bq, aq * 5, bq * 5, aq * 10, bq * 10]
    vals[19] = 3.0
    return struct.pack("<I", (sec << 16) | ci) + struct.pack("<19f", *vals[1:])


def _fake_s3():
    """9984（番号1）の板と歩み値。10:00 から売り板を買い上がる流れ（スクイーズ）を作る。"""
    board, trades = [], []
    px = 2000.0
    for s in range(3600 - 5, 4 * 3600):              # 8:59:55 から 12:00 まで（8:00 からの秒）
        t = 8 * 3600 + s
        if 10 * 3600 + 1800 <= t < 10 * 3600 + 1860:   # 10:30 から1分、買い上がる
            px += 1 if t % 10 == 0 else 0
        board.append(_row(s, 1, px + 1, px, 300, 900))
        board.append(_row(s, 0, 500, 499, 100, 100))   # 別の銘柄（使わない）
        if t >= 9 * 3600 and t % 3 == 0:
            hot = 10 * 3600 + 1800 <= t < 10 * 3600 + 1860
            trades.append(f"9984,{DAY},{t // 3600:02d}:{t // 60 % 60:02d}:{t % 60:02d}.100000,01,"
                          f"{px + 1 if hot else px + (5 if (t // 3) % 2 else -5)},{2000 if hot else 100},{len(trades)}\n")
    fut = io.BytesIO()
    with zipfile.ZipFile(fut, "w") as z:
        lines = ["trade_date,execution_date,index_type,security_code,time,trade_price,price_type,trade_volume,no,contract_month,sco_category"]
        for k in range(200):
            t = 9 * 3600 + k * 30
            hhmmss = f"{t // 3600:02d}{t // 60 % 60:02d}{t % 60:02d}000"
            lines.append(f"20260616,20260616,19,1,{hhmmss},{50000 + k},N,1,{k},202606,0")
            lines.append(f"20260616,20260616,19,2,{hhmmss},{49000 + k},N,1,{k},202609,0")
        lines.append("20260616,20260615,19,1,170000000,1,N,999,1,202606,0")   # 夜間は使わない
        z.writestr("future_tick_19_202606.csv", "\n".join(lines) + "\n")
    files = {
        "research/data/board/days.txt": b"2026-06-15 2026-06-16",
        f"{boardsim.PREFIX}{DAY}.done": json.dumps({"groups": {"001": ["7203", "9984"]}}).encode(),
        f"{boardsim.PREFIX}{DAY}_001.codes": b"7203\n9984\n",
        f"{boardsim.PREFIX}{DAY}_001.bin.gz": gzip.compress(b"".join(board)),
        f"tick/tick_trades/dt={DAY}/equities_trades_20260616.csv.gz": gzip.compress(
            ("1306,x,09:00:00.1,01,3000,10,1\n" + "".join(trades)).encode()),
        boardsim.FUT_KEY: fut.getvalue(),
    }

    def dl(key, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(files[key])
    return dl


def test_parse_board_reads_time_and_quotes():
    buf = _row(8453, 1, 7090, 7088, 1000, 200) + _row(10, 0, 1, 1, 1, 1) + _row(8452, 1, 7091, 7089, 5, 6)
    rows = boardsim.parse_board(buf, ["7203", "9984"], {"9984"})["9984"]
    assert [r[0] for r in rows] == [8 * 3600 + 8452, 8 * 3600 + 8453]
    assert rows[1][1:5] == [7090, 7088, 1000, 200] and rows[1][7] == 10000


def test_futures_front_month_day_session_only():
    f = io.BytesIO(_fake_s3_bytes())
    with zipfile.ZipFile(f) as z:
        data = boardsim.parse_futures(z.open(z.namelist()[0]))
    assert list(data) == [DAY] and data[DAY][0] == [9 * 3600, 50000.0]


def _fake_s3_bytes():
    out = {}
    dl = _fake_s3()

    class P:
        def __init__(self, k):
            self.k = k
            self.parent = SimpleNamespace(mkdir=lambda **kw: None)

        def write_bytes(self, b):
            out[self.k] = b
    dl(boardsim.FUT_KEY, P(boardsim.FUT_KEY))
    return out[boardsim.FUT_KEY]


def test_tape_side_from_previous_board():
    board = [[100, 101.0, 100.0], [101, 102.0, 101.0]]
    t = boardsim.tape(board, [[101.2, 101.0, 100], [101.5, 101.0, 50], [102.1, 101.0, 10]])
    assert t[0][:4] == [101.2, 101.0, 150, 1]          # 直前の板（売り101）で買い、同じ秒はまとめる
    assert t[1][3] == -1                                 # 次の秒は買い気配101で売り


def test_run_streams_into_paper_engine(tmp_path, monkeypatch):
    monkeypatch.setattr(boardsim, "_download", _fake_s3())
    cfg = SimpleNamespace(data_dir=tmp_path, exit_after="11:00", slippage=0.0)
    out = boardsim.run(cfg, dict(day=DAY, symbols=["9984"]))
    assert out["trades"][0]["exit_sec"] <= "11:00:59"
    assert out["codes"] == ["9984"] and out["summary"]["fut"] is True
    d = out["data"]["9984"]
    assert d["board"][0][0] < 9 * 3600 and d["bars"][0][0] == "09:00" and d["tape"]
    assert out["fut"][0] == ["09:00", 50001.0]
    assert out["signals"], "買い上がりでスクイーズの合図が出る"
    assert out["signals"][0]["time"] >= "10:30"
    assert out["trades"] and out["trades"][0]["entry_sec"] >= "10:30:00" and out["summary"]["n"] >= 1
    # 2回目は手元に残した分を使う（ダウンロードしない）
    monkeypatch.setattr(boardsim, "_download", lambda k, d: (_ for _ in ()).throw(AssertionError(k)))
    assert boardsim.run(cfg, dict(day=DAY, symbols=["9984"]))["summary"]["signals"] == out["summary"]["signals"]


def test_run_unknown_day(tmp_path, monkeypatch):
    monkeypatch.setattr(boardsim, "_download", _fake_s3())
    out = boardsim.run(SimpleNamespace(data_dir=tmp_path), dict(day="2026-07-01", symbols=["9984"]))
    assert "ありません" in out["error"]
