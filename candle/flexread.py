"""S3 の FLEX 元データ（flex/YYYY/MM/DD/YYYYMMDD_1_NNN.pcap.gz）を読む（読み取りだけ）。

PCAP の形は JPX総研「FLEX Historical サービス接続仕様書」3.2 のとおり。
  ファイルヘッダ 24バイト（magic 0xA1B23C4D＝ナノ秒の時刻）
  パケットごとに 16バイトのヘッダ（秒4・ナノ秒4・caplen4・len4）＋ パケット
  パケット＝ Ethernet（VLANタグ付きのこともある）＋ IP ＋ UDP/TCP ＋ FLEX電文 ＋ FCS（4バイト）
FLEX電文の中身（業務ヘッダ・ユーザデータ部）の項目は「リアル情報（Standard）編」の仕様書に書いてある。
ここでは、まず電文を取り出して、そのまま見られるようにする。
"""
from __future__ import annotations

import bisect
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


def find_messages(stream, codes, chunk: int = 64 << 20, stats: dict | None = None):
    """速い読み方：パケットを1件ずつ分解せず、欲しい銘柄コードの電文だけを直接探す。
    (銘柄コード, 秒, ナノ秒, 電文バイト列) を、ファイルの並び順（届いた順）に返す。統計は stats に入る。"""
    head = stream.read(24)
    if len(head) < 24:
        return
    magic = head[:4]
    if magic in (b"\x4d\x3c\xb2\xa1", b"\xd4\xc3\xb2\xa1"):
        fmt = "<III"
    elif magic in (b"\xa1\xb2\x3c\x4d", b"\xa1\xb2\xc3\xd4"):
        fmt = ">III"
    else:
        raise ValueError(f"PCAPではありません（先頭 {magic.hex()}）")
    nano = magic in (b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d")
    unpack = struct.Struct(fmt).unpack_from
    progress_every = 1_000_000 if stats is not None and stats.get("show") else 0
    pats = [(c, c.encode()) for c in codes]
    buf = b""
    while True:
        more = stream.read(chunk)
        buf += more
        starts, secs, fracs = [], [], []
        pos = 0
        n = len(buf)
        while pos + 16 <= n:
            sec, frac, caplen = unpack(buf, pos)
            if pos + 16 + caplen > n:
                break
            starts.append(pos + 16)
            secs.append(sec)
            fracs.append(frac)
            pos += 16 + caplen
        if stats is not None:
            stats["packets"] = stats.get("packets", 0) + len(starts)
            if progress_every and stats["packets"] // progress_every != (stats["packets"] - len(starts)) // progress_every:
                print(f"    {stats['packets']:,}パケット", flush=True)
        hits = []
        for c, pat in pats:
            i = buf.find(pat, 0, pos)
            while i >= 0:
                # 業務ヘッダ：DC1(1) 電文長6 通番11 種別3 取引所1 場2 区分4 銘柄コード12 DC2 → コードは DC1 の28〜39バイト後
                for st in range(i - 36, i - 27):
                    if st >= 0 and buf[st] == 0x11 and st + 40 < pos and buf[st + 40] == 0x12 \
                            and buf[st + 28:st + 40].strip() == pat:
                        hits.append((st, c))
                        break
                i = buf.find(pat, i + 1, pos)
        hits.sort()
        for st, c in hits:
            k = bisect.bisect_right(starts, st) - 1
            end = buf.find(b"\x11", st + 41, pos)
            if end < 0:
                end = pos
            ns = fracs[k] if nano else fracs[k] * 1000
            yield c, secs[k], ns, buf[st:end + 1]
        if not more:
            return
        buf = buf[pos:]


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


def peek(key: str = "flex/2026/06/16/20260616_1_001.pcap.gz", count: int = 3000, show_n: int = 40,
         code: str | None = None) -> int:
    """FLEX元データの先頭を読んで、電文がどう並んでいるかを表示する（読み取りだけ・途中で止める）。"""
    from datetime import datetime, timedelta, timezone
    jst = timezone(timedelta(hours=9))
    proc, f = _open_s3(key)
    lens, dests, heads = Counter(), Counter(), Counter()
    types, codes, tagc = Counter(), Counter(), Counter()
    shown_msg = 0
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
            for m in messages(body):
                types[m["type"]] += 1
                codes[m["code"]] += 1
                for k in m["tags"]:
                    tagc[k] += 1
                for k in m["unknown"]:
                    tagc["?" + k] += 1
                if code and m["code"] == code and shown_msg < show_n:
                    shown_msg += 1
                    print(f"{t} 種別{m['type']} 場{m['session']} {m['code']} {_brief(m['tags'])}")
            if not code and n <= show_n:
                print(f"{n:4d} {t} {ip}:{port} {len(body)}バイト")
                print(f"     {show(body, 200)}")
                for m in list(messages(body))[:3]:
                    print(f"     電文: 通番{m['seq']} 種別{m['type']} 取引所{m['exch']} 場{m['session']} "
                          f"区分{m['kind']} 銘柄[{m['code']}] {_brief(m['tags'])}"[:600])
                    if m["unknown"]:
                        print(f"     読めないタグ: {m['unknown']}")
    except Exception as e:
        print(f"読めませんでした：{e}")
        return 1
    finally:
        proc.kill()
    print(f"\n読んだパケット {n}件　時刻 {first} 〜 {last}")
    print("宛先：", "  ".join(f"{k}×{v}" for k, v in dests.most_common(5)))
    print("電文の長さ（50バイトごと）：", "  ".join(f"{k}〜×{v}" for k, v in sorted(lens.items())[:15]))
    print("電文の先頭12バイトの種類（多い順）：")
    for k, v in heads.most_common(8):
        print(f"  {v:5d}  {k}")
    print("電文種別：", "  ".join(f"{k or '空'}×{v}" for k, v in types.most_common()))
    print("銘柄（多い順）：", "  ".join(f"{k or '空'}×{v}" for k, v in codes.most_common(15)))
    print("タグ（?は読めなかったもの）：", "  ".join(f"{k}×{v}" for k, v in tagc.most_common(30)))
    print("\n=== ここまで。この画面をそのまま貼り付けてください ===")
    return 0


def _brief(tags: dict) -> str:
    """タグを短く：現在値・売買高・1本目の売り買い。"""
    out = []
    if "4P" in tags:
        p = tags["4P"]
        out.append(f"現在値{price_yen(p['unit'], p['price'])}@{p['time']}")
    if "VL" in tags:
        out.append(f"出来高{qty_n(tags['VL']['unit'], tags['VL']['value'])}")
    for q in ("Q1", "Q2"):
        if q in tags:
            s, b = tags[q]["sell"], tags[q]["buy"]
            out.append(f"{q} 売{price_yen(s['unit'], s['price'])}×{qty_n(s['qunit'], s['qty'])}"
                       f" 買{price_yen(b['unit'], b['price'])}×{qty_n(b['qunit'], b['qty'])}")
    rest = [k for k in tags if k not in ("4P", "VL", "Q1", "Q2")]
    if rest:
        out.append("他:" + ",".join(rest))
    return " ".join(out)


# --- ユーザデータ部（タグ）の読み方（リアル情報（Standard）編 2.2〜2.4） ---------------------------
# タグは「NO」〜「YI」の順に、決まった長さで並ぶ。
TAG_LEN = {"NO": 10, "ST": 26, "4P": 107, "QM": 62, "QO": 62, "VL": 27, "VA": 27, "VW": 52,
           **{f"Q{c}": 96 for c in "123456789A"}}


def _num(b: bytes):
    s = b.decode("ascii", "replace").strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        return s


def _quote(b: bytes) -> dict:
    """気配の片側（46バイト）：変化フラグ・単位フラグ・値段・符号・時刻・気配フラグ・数量の単位フラグ・数量・符号。"""
    return dict(chg=b[0:1].decode().strip(), unit=b[1:2].decode().strip(), price=_num(b[2:16]),
                time=b[17:29].decode().strip(), flag=b[29:30].decode().strip(), qunit=b[30:31].decode().strip(),
                qty=_num(b[31:45]))


def parse_tags(buf: bytes, pos: int = 0) -> tuple[dict, int]:
    """pos から並んでいるタグを読む。知らないタグが来たらそこで止める。(タグ→中身, 止まった位置) を返す。"""
    out = {}
    while pos + 2 <= len(buf):
        tag = buf[pos:pos + 2].decode("ascii", "replace")
        n = TAG_LEN.get(tag)
        if n is None or pos + n > len(buf):
            break
        b = buf[pos:pos + n]
        if tag == "NO":
            out[tag] = _num(b[2:10])
        elif tag[0] == "Q" and tag[1] in "123456789A":
            out[tag] = dict(sell=_quote(b[4:50]), buy=_quote(b[50:96]))
        elif tag == "4P":
            out[tag] = dict(unit=b[75:76].decode().strip(), price=_num(b[76:90]), time=b[91:103].decode().strip(),
                            chg=b[103:104].decode().strip())
        elif tag in ("VL", "VA"):
            out[tag] = dict(unit=b[5:6].decode().strip(), value=_num(b[6:20]), time=b[20:26].decode().strip())
        elif tag == "VW":
            out[tag] = dict(unit=b[5:6].decode().strip(), value=_num(b[6:20]))
        elif tag == "QM":
            out[tag] = dict(sell=_num(b[18:32]), buy=_num(b[47:61]))
        elif tag == "QO":
            out[tag] = dict(over=_num(b[18:32]), under=_num(b[47:61]))
        elif tag == "ST":
            out[tag] = dict(status=b[5:7].decode().strip(), flag=b[7:9].decode().strip())
        pos += n
    return out, pos


# --- 電文の区切り方（共通編 5.3.1〜5.3.5） ------------------------------------------------------
# <DC1>[業務ヘッダ 39バイト]<DC2>[タグ1]<DC3>[タグ2]<DC3>…<DC1>
# 業務ヘッダ：電文長6・電文通番11・電文種別3・取引所コード1・場区分2・銘柄区分4・銘柄コード12（右寄せ）
DC1, DC2, DC3 = 0x11, 0x12, 0x13
HEAD_LEN = 39


def price_yen(unit: str, v):
    """値段（整数10桁＋小数4桁）を円にする。単位フラグは「小数のどこまで意味があるか」だけなので割るのは常に1万。"""
    return None if not isinstance(v, int) else v / 10000


def qty_n(unit: str, v):
    """数量・売買高：単位フラグ k なら 数値×10^k。"""
    if not isinstance(v, int):
        return None
    return v * 10 ** int(unit) if unit.isdigit() else v


def parse_tag(b: bytes):
    """タグ1つ（IDから始まる）を読む。知らないタグは None。"""
    tag = b[:2].decode("ascii", "replace")
    if tag == "NO":
        return tag, _num(b[2:10])
    if tag[:1] == "Q" and tag[1:] in tuple("123456789A") and len(b) >= 96:
        return tag, dict(sell=_quote(b[4:50]), buy=_quote(b[50:96]))
    if tag == "4P" and len(b) >= 104:
        return tag, dict(unit=b[75:76].decode().strip(), price=_num(b[76:90]), time=b[91:103].decode().strip(),
                         chg=b[103:104].decode().strip())
    if tag in ("VL", "VA") and len(b) >= 26:
        return tag, dict(unit=b[5:6].decode().strip(), value=_num(b[6:20]), time=b[20:26].decode().strip())
    if tag == "VW" and len(b) >= 20:
        return tag, dict(unit=b[5:6].decode().strip(), value=_num(b[6:20]))
    if tag == "QM" and len(b) >= 61:
        return tag, dict(sell_unit=b[17:18].decode().strip(), sell=_num(b[18:32]),
                         buy_unit=b[46:47].decode().strip(), buy=_num(b[47:61]))
    if tag == "QO" and len(b) >= 61:
        return tag, dict(over_unit=b[17:18].decode().strip(), over=_num(b[18:32]),
                         under_unit=b[46:47].decode().strip(), under=_num(b[47:61]))
    if tag == "ST" and len(b) >= 9:
        return tag, dict(status=b[5:7].decode().strip(), flag=b[7:9].decode().strip())
    return tag, None


def messages(body: bytes):
    """パケットの中の電文を全部取り出す。1つずつ dict（通番・種別・場・銘柄区分・銘柄コード・タグ）で返す。"""
    i = body.find(bytes([DC1]))
    while 0 <= i < len(body):
        h = body[i + 1:i + 1 + HEAD_LEN]
        if len(h) < HEAD_LEN or body[i + 1 + HEAD_LEN:i + 2 + HEAD_LEN] != bytes([DC2]):
            i = body.find(bytes([DC1]), i + 1)
            continue
        st = i + 2 + HEAD_LEN
        end = body.find(bytes([DC1]), st)
        if end < 0:
            end = len(body)
        tags, unknown = {}, []
        for part in body[st:end].split(bytes([DC3])):
            if len(part) < 2:
                continue
            k, v = parse_tag(part)
            if v is None:
                unknown.append(k)
            else:
                tags[k] = v
        d = lambda a, b: h[a:b].decode("ascii", "replace").strip()
        yield dict(length=_num(h[0:6]), seq=d(6, 17), type=d(17, 20), exch=d(20, 21), session=d(21, 23),
                   kind=d(23, 27), code=d(27, 39), tags=tags, unknown=unknown)
        # 次の電文：終わりの DC1 から探す（開始の DC1 と兼ねていても、別に並んでいても読める）
        i = end if end < len(body) else -1


def find_user_data(body: bytes) -> list[int]:
    """電文の中で「NO」タグ（NO＋数字8桁）が始まる位置を全部返す（業務ヘッダの後ろ）。"""
    out, i = [], body.find(b"NO")
    while i >= 0:
        if body[i + 2:i + 10].strip().isdigit():
            out.append(i)
        i = body.find(b"NO", i + 1)
    return out


# --- 1銘柄・1日の読み取り確認：FLEXから作った1秒ごとの板を、今まで使ってきた6月の板（sec2）と比べる ---------------
def _side_sum(state: dict, side: str, n: int):
    tot = 0
    for q in ("Q1", "Q2", "Q3", "Q4", "Q5", "Q6", "Q7", "Q8", "Q9", "QA")[:n]:
        v = state.get(q)
        if v:
            tot += qty_n(v[side]["qunit"], v[side]["qty"]) or 0
    return tot


def _snap(state: dict) -> list:
    """今の板 → [売り1, 買い1, 売り1数量, 買い1数量, 売り5本合計, 買い5本合計, 売り10本合計, 買い10本合計]。"""
    q1 = state.get("Q1")
    if not q1:
        return [0.0, 0.0, 0, 0, 0, 0, 0, 0]
    s, b = q1["sell"], q1["buy"]
    return [price_yen(s["unit"], s["price"]) or 0.0, price_yen(b["unit"], b["price"]) or 0.0,
            qty_n(s["qunit"], s["qty"]) or 0, qty_n(b["qunit"], b["qty"]) or 0,
            _side_sum(state, "sell", 5), _side_sum(state, "buy", 5),
            _side_sum(state, "sell", 10), _side_sum(state, "buy", 10)]


def flex_seconds(stream, code: str, progress=lambda m: None) -> dict:
    """FLEXの1ファイル（ほどいたもの）から、1銘柄の板を1秒ごと（その秒の最後の状態）にまとめる。"""
    from datetime import datetime, timedelta, timezone
    jst = timezone(timedelta(hours=9))
    pad = code.encode()          # 銘柄コード欄は「空白＋コード＋予備コード（空白）」。まず含むかだけ見て、正しくは見出しで確かめる
    state, secs = {}, {}
    trades, last_price, volume, last_no = 0, None, None, -1
    n_msg = n_old = n_pkt = 0
    for sec, ns, _ip, _port, body in packets(stream):
        n_pkt += 1
        if n_pkt % 500000 == 0:
            progress(f"  {n_pkt:,}パケット読みました")
        if pad not in body:
            continue
        t = datetime.fromtimestamp(sec, jst)
        tsec = t.hour * 3600 + t.minute * 60 + t.second
        for m in messages(body):
            if m["code"] != code or m["type"] != "100":
                continue
            n_msg += 1
            no = m["tags"].get("NO")
            if isinstance(no, int):
                if no <= last_no:
                    n_old += 1          # 追い越し・重複（新しい状態を古いもので上書きしない）
                    continue
                last_no = no
            for k, v in m["tags"].items():
                if k[0] == "Q" and k[1:] in tuple("123456789A"):
                    state[k] = v
            if "4P" in m["tags"]:
                p = m["tags"]["4P"]
                if isinstance(p["price"], int):
                    trades += 1
                    last_price = price_yen(p["unit"], p["price"])
            if "VL" in m["tags"]:
                volume = qty_n(m["tags"]["VL"]["unit"], m["tags"]["VL"]["value"])
            secs[tsec] = _snap(state)
    return dict(secs=secs, msgs=n_msg, old=n_old, packets=n_pkt, trades=trades, last=last_price, volume=volume)


def _hms(t: int) -> str:
    return f"{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}"


def day_check(data_dir, day: str = "2026-06-16", code: str = "9984") -> int:
    """1銘柄・1日：FLEX元データから板を作り、今まで使ってきた板（sec2）と1秒ずつ比べる（読み取りだけ）。"""
    from .boardsim import groups, load_board
    gmap = groups(data_dir, day)
    grp = gmap.get(code)
    if not grp:
        print(f"{day} の板データに {code} がありません")
        return 1
    ymd = day.replace("-", "")
    key = f"{FLEX_PREFIX}{ymd[:4]}/{ymd[4:6]}/{ymd[6:]}/{ymd}_1_{grp}.pcap.gz"
    print(f"▼ {code}（{day}）FLEX {key} を最後まで読みます（数分かかります）")
    proc, f = _open_s3(key)
    try:
        got = flex_seconds(f, code, progress=print)
    except Exception as e:
        print(f"読めませんでした：{e}")
        return 1
    finally:
        proc.kill()
    secs = got["secs"]
    print(f"\nパケット {got['packets']:,}件／{code}の電文 {got['msgs']:,}件（順番が前後して飛ばした {got['old']}件）")
    print(f"約定の回数（現在値が変わった電文）{got['trades']:,}回／最後の値段 {got['last']}円／出来高 {got['volume']}株")
    if not secs:
        print(f"このファイルに {code} の電文がありませんでした（グループ {grp}）")
        return 1
    print(f"FLEXの板：{_hms(min(secs))} 〜 {_hms(max(secs))}　{len(secs):,}秒分")

    board = load_board(data_dir, day, [code], progress=print).get(code, [])
    print(f"今までの板（sec2）：{len(board):,}秒分\n")
    # FLEX の状態を「その秒までの最新」で引けるようにする
    keys = sorted(secs)
    import bisect

    def at(t):
        i = bisect.bisect_right(keys, t) - 1
        return secs[keys[i]] if i >= 0 else None

    names = ["売り1値段", "買い1値段", "売り1数量", "買い1数量", "売り5本", "買い5本", "売り10本", "買い10本"]
    same = [0] * 8
    n = 0
    diff_rows = []
    for r in board:
        t = int(r[0])
        if not (9 * 3600 <= t < 15 * 3600 + 25 * 60) or (11 * 3600 + 30 * 60 <= t < 12 * 3600 + 30 * 60):
            continue
        fx = at(t)
        if fx is None:
            continue
        n += 1
        ok_all = True
        for j in range(8):
            a, b = float(r[1 + j]), float(fx[j])
            ok = abs(a - b) <= max(0.01, abs(a) * 1e-6)
            same[j] += ok
            ok_all &= ok
        if not ok_all and len(diff_rows) < 8:
            diff_rows.append((t, r[1:9], fx))
    if not n:
        print("比べられる秒がありませんでした")
        return 1
    print(f"ザラ場 {n:,}秒で、同じ値だった割合：")
    for j in range(8):
        print(f"  {names[j]:6s} {same[j] / n * 100:6.1f}%")
    if diff_rows:
        print("\n違った秒の例（上：今までの板／下：FLEX）：")
        for t, a, b in diff_rows:
            print(f"  {_hms(t)}  {[round(x, 1) for x in a]}")
            print(f"            {[round(x, 1) for x in b]}")
    print("\n=== ここまで。この画面をそのまま貼り付けてください ===")
    return 0
