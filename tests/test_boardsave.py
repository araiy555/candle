import gzip
from datetime import datetime

from candle.bars import JST
from candle.boardsave import BoardSaver, HEADER


def msg(price, n=0):
    m = {"CurrentPrice": price, "TradingVolume": 1000 + n, "VWAP": 100.5}
    for i in range(1, 11):
        m[f"Sell{i}"] = {"Price": price + i, "Qty": 100 * i}
        m[f"Buy{i}"] = {"Price": price - i, "Qty": 200 * i}
    return m


def t(h, mi, s, us=0):
    return datetime(2026, 12, 17, h, mi, s, us, tzinfo=JST)


def test_saves_last_board_of_each_second_and_uploads_after_close(tmp_path):
    sent = []
    sv = BoardSaver(tmp_path, uploader=lambda p: (sent.append(p.read_bytes()) or True, "ok"))
    sv.on_msg("7203", msg(100), t(9, 0, 1, 100))
    sv.on_msg("7203", msg(101), t(9, 0, 1, 900))      # 同じ1秒 → 最後の板だけ・更新2回
    sv.on_msg("6758", msg(50), t(9, 0, 1, 500))
    sv.on_msg("7203", msg(102), t(9, 0, 2, 0))
    sv.on_msg("7203", msg(103), t(7, 59, 0))           # 8:00より前は保存しない
    sv.flush(t(9, 0, 3))
    sv.close()
    lines = gzip.open(tmp_path / "20261217.tsv.gz", "rt", encoding="utf-8").read().splitlines()
    assert lines[0] == HEADER
    rows = [l.split("\t") for l in lines[1:]]
    assert [(r[0], r[1], r[2], r[5]) for r in rows] == [("09:00:01", "7203", "101", "2"), ("09:00:01", "6758", "50", "1"),
                                                         ("09:00:02", "7203", "102", "1")]
    assert len(rows[0]) == len(HEADER.split("\t"))
    assert rows[0][6:10] == ["102", "100", "103", "200"]          # 売り1段目・2段目
    sv.on_clock(t(15, 0, 0))                           # 引け前は今日の分を送らない
    assert not sent
    sv.on_clock(t(15, 36, 0))
    import time
    for _ in range(50):
        if not sv._uploading:
            break
        time.sleep(0.05)
    assert sent and not (tmp_path / "20261217.tsv.gz").exists()


def test_keeps_file_when_upload_fails(tmp_path):
    sv = BoardSaver(tmp_path, uploader=lambda p: (False, "だめ"))
    sv.on_msg("7203", msg(100), t(9, 0, 1))
    sv.flush(t(9, 0, 2))
    sv.on_clock(t(15, 36, 0))
    import time
    for _ in range(50):
        if not sv._uploading:
            break
        time.sleep(0.05)
    assert (tmp_path / "20261217.tsv.gz").exists() and sv.status == "だめ"
