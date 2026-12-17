import io
import struct

from candle.flexren import _features, scan, summarize


def _side(price, qty):
    return b"1" + b"0" + f"{price * 10000:014d}".encode() + b"+" + b"090001123456" + b"1" + b"0" + f"{qty:014d}".encode() + b"+"


def _msg(no, tags, code="9984"):
    head = f"{'':>6}{'00100000001':11}1001010111{' ' + code:12}".encode()
    return b"\x11" + head + b"\x12" + b"\x13".join([f"NO{no:08d}".encode()] + tags) + b"\x11"


def _pkt(body, sec, ns=0):
    udp = struct.pack(">HHHH", 1234, 50001, 8 + len(body), 0) + body
    ip = bytes([0x45, 0]) + struct.pack(">H", 20 + len(udp)) + bytes(5) + bytes([17]) + bytes(2) + bytes([10, 0, 0, 1]) + bytes([239, 1, 2, 3])
    frame = bytes(12) + b"\x08\x00" + ip + udp + b"FCS!"
    return struct.pack("<IIII", sec, ns, len(frame), len(frame)) + frame


def _vl(v):
    return b"VL  " + b" 0" + f"{v:014d}".encode() + b"090001" + b" "


def _4p(px):
    b = bytearray(b" " * 107)
    b[0:2] = b"4P"
    b[75:76] = b"0"
    b[76:90] = f"{px * 10000:014d}".encode()
    b[91:103] = b"100000000000"
    b[103:104] = b"1"
    return bytes(b)


def test_scan_splits_exec_cancel_add_and_ask_up():
    t0 = 1781571600   # 10:00:00 JST
    head = struct.pack("<IHHiIII", 0xA1B23C4D, 2, 4, 0, 0, 0x40000, 1)
    m1 = _msg(1, [b"Q1  " + _side(100, 300) + _side(99, 500), b"Q2  " + _side(101, 200) + _side(98, 100), _vl(1000)])
    # 買いが100で300株約定し、売り気配が101へ（食べた）
    m2 = _msg(2, [_4p(100), b"Q1  " + _side(101, 200) + _side(99, 500), b"Q2  " + _side(102, 0) + _side(98, 100), _vl(1300)])
    # 買い板が99で200株消えた（約定なし＝取消）、101に売り50株追加
    m3 = _msg(3, [b"Q1  " + _side(101, 250) + _side(99, 300)])
    data = head + _pkt(m1, t0) + _pkt(m2, t0, 5_000_000) + _pkt(m3, t0, 8_000_000)
    rows = scan(io.BytesIO(data), "9984", {36000})
    assert len(rows) == 3
    r2 = rows[1]
    assert r2[1] == 300 and r2[2] == 1 and r2[4] == 0 and r2[7] == 1     # 約定300・買い・取消0・食べて上がった
    r3 = rows[2]
    assert r3[6] == 200 and r3[3] == 50 and r3[8] == 50
    f = _features(rows, 36000, 36001)
    assert f["trades"] == 1 and f["buy_qty"] == 300 and f["ask_up_eat"] == 1 and f["refill"] == 50 and f["buy_cancel"] == 200


def test_summarize_compares_groups_and_halves():
    def ev(g, q):
        w = {k: dict(trade_qty=q, msgs=1) for k in ("before", "during", "after")}
        return dict(t=36000, group=g, w=w)
    res = [dict(day="2026-06-01", events=[ev("up", 10), ev("flat", 4), ev("base", 1)], check=[[10, 10]]),
           dict(day="2026-06-02", events=[ev("up", 8), ev("flat", 6), ev("base", 1)], check=[[500, 900]])]
    s = summarize(res)
    row = next(r for r in s["tables"][1]["rows"] if r["key"] == "trade_qty")
    assert row["up"] == 9 and row["flat"] == 5 and row["base"] == 1 and row["halves"] == [6, 2] and row["same"]
    assert s["check"] == (1, 2)
