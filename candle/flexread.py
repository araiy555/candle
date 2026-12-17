"""S3 の FLEX 元データ（flex/YYYY/MM/DD/YYYYMMDD_1_NNN.pcap.gz）を読む（読み取りだけ）。

PCAP の形は JPX総研「FLEX Historical サービス接続仕様書」3.2 のとおり。
  ファイルヘッダ 24バイト（magic 0xA1B23C4D＝ナノ秒の時刻）
  パケットごとに 16バイトのヘッダ（秒4・ナノ秒4・caplen4・len4）＋ パケット
  パケット＝ Ethernet（VLANタグ付きのこともある）＋ IP ＋ UDP/TCP ＋ FLEX電文 ＋ FCS（4バイト）
FLEX電文の中身（業務ヘッダ・ユーザデータ部）の項目は「リアル情報（Standard）編」の仕様書に書いてある。
ここでは、まず電文を取り出して、そのまま見られるようにする。
"""
from __future__ import annotations

import gzip
import struct
import subprocess
import sys
from collections import Counter

FLEX_PREFIX = "flex/"


def packets(stream, limit: int | None = None):
    """PCAP（ほどいたもの）から (秒, ナノ秒, 宛先IP, 宛先ポート, 電文バイト列) を順に返す。"""
    head = stream.read(24)
    if len(head) < 24:
        return
    magic = head[:4]
    if magic == b"\x4d\x3c\xb2\xa1" or magic == b"\xd4\xc3\xb2\xa1":
        end = "<"
    elif magic == b"\xa1\xb2\x3c\x4d" or magic == b"\xa1\xb2\xc3\xd4":
        end = ">"
    else:
        raise ValueError(f"PCAPではありません（先頭 {magic.hex()}）")
    nano = magic in (b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d")
    n = 0
    while limit is None or n < limit:
        ph = stream.read(16)
        if len(ph) < 16:
            return
        sec, frac, caplen, _len = struct.unpack(end + "IIII", ph)
        data = stream.read(caplen)
        if len(data) < caplen:
            return
        n += 1
        ns = frac if nano else frac * 1000
        p = 12
        etype = struct.unpack(">H", data[p:p + 2])[0]
        p += 2
        while etype in (0x8100, 0x88A8):            # VLANタグ
            etype = struct.unpack(">H", data[p + 2:p + 4])[0]
            p += 4
        if etype != 0x0800:                         # IPv4 以外は飛ばす
            continue
        ihl = (data[p] & 0x0F) * 4
        proto = data[p + 9]
        total = struct.unpack(">H", data[p + 2:p + 4])[0]
        dst_ip = ".".join(str(b) for b in data[p + 16:p + 20])
        ip_end = p + total
        p += ihl
        if proto == 17:                              # UDP
            dport = struct.unpack(">H", data[p + 2:p + 4])[0]
            body = data[p + 8:ip_end]
        elif proto == 6:                             # TCP
            dport = struct.unpack(">H", data[p + 2:p + 4])[0]
            off = (data[p + 12] >> 4) * 4
            body = data[p + off:ip_end]
        else:
            continue
        yield sec, ns, dst_ip, dport, body


def show(b: bytes, n: int = 160) -> str:
    """電文を見える形にする：英数字はそのまま、それ以外は \\xNN。"""
    out = []
    for c in b[:n]:
        out.append(chr(c) if 0x20 <= c < 0x7F else f"\\x{c:02x}")
    return "".join(out) + (" …" if len(b) > n else "")


def _open_s3(key: str):
    from .s3data import BUCKET, aws
    exe = aws()
    if not exe:
        raise RuntimeError("aws コマンドが見つかりません")
    proc = subprocess.Popen([exe, "s3", "cp", f"{BUCKET}/{key}", "-"], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0)
    return proc, gzip.GzipFile(fileobj=proc.stdout)


def peek(key: str = "flex/2026/06/16/20260616_1_001.pcap.gz", count: int = 3000, show_n: int = 40) -> int:
    """FLEX元データの先頭を読んで、電文がどう並んでいるかを表示する（読み取りだけ・途中で止める）。"""
    from datetime import datetime, timedelta, timezone
    jst = timezone(timedelta(hours=9))
    proc, f = _open_s3(key)
    lens, dests, heads = Counter(), Counter(), Counter()
    first = last = None
    n = 0
    try:
        print(f"▼ {key}（先頭の {count} パケットだけ読みます）\n")
        for sec, ns, ip, port, body in packets(f, count):
            n += 1
            t = datetime.fromtimestamp(sec, jst).strftime("%H:%M:%S") + f".{ns:09d}"
            first = first or t
            last = t
            lens[len(body) // 50 * 50] += 1
            dests[f"{ip}:{port}"] += 1
            heads[show(body[:12], 12)] += 1
            if n <= show_n:
                print(f"{n:4d} {t} {ip}:{port} {len(body)}バイト")
                print(f"     {show(body, 200)}")
    except Exception as e:
        print(f"読めませんでした：{e}")
        return 1
    finally:
        proc.kill()
    print(f"\n読んだパケット {n}件　時刻 {first} 〜 {last}")
    print("宛先：", "  ".join(f"{k}×{v}" for k, v in dests.most_common(5)))
    print("電文の長さ（50バイトごと）：", "  ".join(f"{k}〜×{v}" for k, v in sorted(lens.items())[:15]))
    print("電文の先頭12バイトの種類（多い順）：")
    for k, v in heads.most_common(15):
        print(f"  {v:5d}  {k}")
    print("\n=== ここまで。この画面をそのまま貼り付けてください ===")
    return 0
