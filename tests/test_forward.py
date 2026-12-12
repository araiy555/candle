from datetime import datetime, timedelta

from candle import algoread
from candle.bars import JST
from candle.boardsim import OPEN
from candle.forward import ForwardLog, summary
from candle.store import Store
from test_algoread import day

D0 = datetime(2026, 12, 14, tzinfo=JST)


def feed(log, pattern):
    """検証（algoread）と同じ作り物の1日を、配信の形にして1秒ずつ流す。"""
    board, trades = day(pattern)
    by_sec: dict[int, list] = {}
    for t, px, q in trades:
        by_sec.setdefault(int(t), []).append((px, q))
    cum, last_px, out = 0.0, None, []
    for row in board:
        s = int(row[0])
        for px, q in by_sec.get(s, []):
            cum += q
            last_px = px
        msg = {"CurrentPrice": last_px or row[2], "TradingVolume": cum,
               "Sell1": {"Price": row[1], "Qty": row[3]}, "Buy1": {"Price": row[2], "Qty": row[4]}}
        ev = log.update("7203", msg, D0 + timedelta(seconds=s))
        if ev:
            out.append((s - OPEN, ev))
    return out


def test_finds_buy_stop_like_june_check_and_records_result():
    store = Store(":memory:")
    log = ForwardLog(store)
    found = feed(log, "buy_stop")
    june = [e["t"] - OPEN for e in algoread.detect(*day("buy_stop"), {}) if e["kind"] == "c_buy_stop"]
    assert [t for t, _ in found] == june                                # 6月の検証と同じ時刻に見つかる（条件が同じ）
    assert "細った" in found[0][1]["text"]
    s = summary(store.conn)
    assert s["n"] == 2 and s["hit"] == 1 and s["m300"] > 0              # 5分後に下がっていた（当たり）
    assert s["base"] is not None and s["days"][0]["day"] == "2026-12-14"
    assert s["verdict"].startswith("まだ2件")


def test_quiet_day_finds_nothing_and_restart_marks_incomplete():
    store = Store(":memory:")
    assert feed(ForwardLog(store), "mm") == []
    store.conn.execute("INSERT INTO forward_events (kind,symbol,time,price,text) VALUES ('c_buy_stop','1','2026-12-14T10:00:00',1,'')")
    ForwardLog(store)                                                   # 起動し直すと、結果待ちは「結果なし」
    assert summary(store.conn)["no_result"] == 1
