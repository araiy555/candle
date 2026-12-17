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
