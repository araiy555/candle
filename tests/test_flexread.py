import io
import struct

from candle.flexread import packets, show


def _pkt(body, vlan=False, sec=1781571600, ns=123456789):
    udp = struct.pack(">HHHH", 1234, 50001, 8 + len(body), 0) + body
    ip = bytes([0x45, 0]) + struct.pack(">H", 20 + len(udp)) + bytes(5) + bytes([17]) + bytes(2) + bytes([10, 0, 0, 1]) + bytes([239, 1, 2, 3])
    eth = bytes(12) + ((b"\x81\x00\x00\x01") if vlan else b"") + b"\x08\x00"
    frame = eth + ip + udp + b"FCS!"
    return struct.pack("<IIII", sec, ns, len(frame), len(frame)) + frame


def test_reads_nanosecond_pcap_with_and_without_vlan():
    head = struct.pack("<IHHiIII", 0xA1B23C4D, 2, 4, 0, 0, 0x40000, 1)
    data = head + _pkt(b"\x02ABC123\x03") + _pkt(b"XYZ", vlan=True, ns=5)
    got = list(packets(io.BytesIO(data)))
    assert [(g[1], g[2], g[3], g[4]) for g in got] == [(123456789, "239.1.2.3", 50001, b"\x02ABC123\x03"),
                                                       (5, "239.1.2.3", 50001, b"XYZ")]
    assert show(b"\x02AB") == "\\x02AB"


def test_parse_tags_reads_no_quotes_and_volume():
    from candle.flexread import parse_tags, find_user_data

    def side(price, qty):
        return b"1" + b"0" + f"{price:014d}".encode() + b"+" + b"090001123456" + b"1" + b"0" + f"{qty:014d}".encode() + b"+"
    q1 = b"Q1  " + side(5991, 300) + side(5990, 1200)
    vl = b"VL  " + b" 0" + f"{123456:014d}".encode() + b"090001" + b" "
    body = b"\x02HEADER7203\x1f" + b"NO00000042" + q1 + vl + b"\x03"
    st = find_user_data(body)
    tags, end = parse_tags(body, st[0])
    assert tags["NO"] == 42 and tags["Q1"]["sell"]["price"] == 5991 and tags["Q1"]["buy"]["qty"] == 1200
    assert tags["VL"]["value"] == 123456 and body[end:end + 1] == b"\x03"


def test_messages_split_by_control_codes_and_scale_units():
    from candle.flexread import messages, price_yen, qty_n

    def side(price, qty, qunit="0"):
        return b"1" + b"0" + f"{price:014d}".encode() + b"+" + b"090001123456" + b"1" + qunit.encode() + f"{qty:014d}".encode() + b"+"
    head = f"{'':>6}{'00100000001':11}1001010111{'7203':>12}".encode()
    assert len(head) == 39
    q1 = b"Q1  " + side(59910000, 3) + side(59900000, 12, "2")
    m1 = b"\x11" + head + b"\x12" + b"NO00000042" + b"\x13" + q1 + b"\x13" + b"ZZ123" + b"\x11"
    head2 = f"{'':>6}{'00100000002':11}1001010111{'6758':>12}".encode()
    m2 = b"\x11" + head2 + b"\x12" + b"NO00000043" + b"\x11"
    got = list(messages(m1 + m2))
    assert [g["code"] for g in got] == ["7203", "6758"]
    a = got[0]
    assert a["type"] == "100" and a["session"] == "01" and a["kind"] == "0111" and a["tags"]["NO"] == 42
    s, b = a["tags"]["Q1"]["sell"], a["tags"]["Q1"]["buy"]
    assert price_yen(s["unit"], s["price"]) == 5991.0 and qty_n(b["qunit"], b["qty"]) == 1200
    assert a["unknown"] == ["ZZ"]


def test_flex_seconds_builds_board_per_second():
    from candle.flexread import flex_seconds

    def side(price, qty):
        return b"1" + b"0" + f"{price * 10000:014d}".encode() + b"+" + b"090001123456" + b"1" + b"0" + f"{qty:014d}".encode() + b"+"

    def msg(no, code, tags):
        head = f"{'':>6}{'00100000001':11}1001010111{' ' + code:12}".encode()   # 空白＋コード＋予備（空白）
        return b"\x11" + head + b"\x12" + b"\x13".join([f"NO{no:08d}".encode()] + tags) + b"\x11"
    q1 = b"Q1  " + side(5991, 300) + side(5990, 1200)
    q2 = b"Q2  " + side(5992, 100) + side(5989, 50)
    q1b = b"Q1  " + side(5991, 200) + side(5990, 1200)
    head = struct.pack("<IHHiIII", 0xA1B23C4D, 2, 4, 0, 0, 0x40000, 1)
    t0 = 1781571600   # 2026-06-16 10:00:00 JST
    data = (head + _pkt(msg(1, "9984", [q1, q2]), sec=t0) + _pkt(msg(1, "7203", [q1]), sec=t0)
            + _pkt(msg(3, "9984", [q1b]), sec=t0 + 1) + _pkt(msg(2, "9984", [q1]), sec=t0 + 1))
    got = flex_seconds(io.BytesIO(data), "9984")
    s = got["secs"]
    assert s[36000] == [5991.0, 5990.0, 300, 1200, 400, 1250, 400, 1250]
    assert s[36001][2] == 200 and got["old"] == 1 and got["msgs"] == 3


def test_find_messages_handles_chunk_boundaries():
    from candle.flexread import find_messages

    def msg(code, no):
        head = f"{'':>6}{'00100000001':11}1001010111{' ' + code:12}".encode()
        return b"\x11" + head + b"\x12" + f"NO{no:08d}".encode() + b"\x11"
    head = struct.pack("<IHHiIII", 0xA1B23C4D, 2, 4, 0, 0, 0x40000, 1)
    data = head
    for k in range(30):
        data += _pkt(msg("9984" if k % 3 == 0 else "7203", k) + msg("6758", k), sec=1781571600 + k, ns=k)
    for size in (37, 200, 1 << 20):
        st = {}
        got = list(find_messages(io.BytesIO(data), ["9984", "6758"], chunk=size, stats=st))
        assert [g[0] for g in got[:3]] == ["9984", "6758", "6758"]
        assert len(got) == 40 and st["packets"] == 30
        assert got[0][3].startswith(b"\x11") and got[0][3].endswith(b"\x11") and got[-1][2] == 29
