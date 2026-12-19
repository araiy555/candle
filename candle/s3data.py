"""S3（stocks-production）のデータを読む。PCの aws コマンド（設定済みの認証）を使う。読み取りだけ。"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

BASE = "s3://m-s3storage/stocks-production"
SYMBOL_FILES = ("chart", "stats", "earnings", "fins", "fiscal", "calendar", "dividend", "supply", "margin",
                "margin_req", "disclosure", "pdf", "edinet", "pairs", "tags")
COMMON_FILES = ("jq_market", "market_indicators", "benchmarks", "daytrade", "ranking")


def aws() -> str | None:
    found = shutil.which("aws")
    if found:
        return found
    for p in (r"C:\Program Files\Amazon\AWSCLIV2\aws.exe",):
        if shutil.os.path.exists(p):
            return p
    return None


def get(path: str, base: str = BASE):
    """S3 の JSON を読む（path は '7203/chart.json' など）。"""
    exe = aws()
    if not exe:
        raise RuntimeError("aws コマンドが見つかりません")
    r = subprocess.run([exe, "s3", "cp", f"{base}/{path}", "-"], capture_output=True, timeout=120,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.decode("utf-8", "replace").strip()[-300:])
    return json.loads(r.stdout.decode("utf-8"))


def shape(v, depth: int = 0):
    """中身の形（キー・型・最初の1件）。数字は例を1つだけ残す。"""
    if isinstance(v, dict):
        if depth >= 3:
            return f"{{{len(v)}個のキー: {', '.join(list(v)[:8])}}}"
        items = list(v.items())
        out = {k: shape(x, depth + 1) for k, x in items[:25]}
        if len(items) > 25:
            out["…"] = f"ほか{len(items) - 25}個"
        return out
    if isinstance(v, list):
        return [f"{len(v)}件", shape(v[0], depth + 1)] if v else ["0件"]
    if isinstance(v, str):
        return v[:40]
    return v


BUCKET = "s3://m-s3storage"
PREFIXES = ("minute_bars/", "tick/tick_trades/", "japan-stocks-5years-chart/stocks/", "research/data/")


def _run(args: list[str], timeout: float = 120) -> bytes:
    r = subprocess.run([aws(), "s3", *args], capture_output=True, timeout=timeout,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.decode("utf-8", "replace").strip()[-300:])
    return r.stdout


def _download_to(key: str, dest) -> None:
    """S3 のファイルを1つ、そのまま保存する。"""
    from pathlib import Path
    Path(dest).parent.mkdir(parents=True, exist_ok=True)
    _run(["cp", f"{BUCKET}/{key}", str(dest)], timeout=300)


def sync(prefix: str, dest) -> None:
    """S3 のフォルダを丸ごと保存する（変わったファイルだけ取り直す）。"""
    from pathlib import Path
    Path(dest).mkdir(parents=True, exist_ok=True)
    _run(["sync", f"{BUCKET}/{prefix}", str(dest), "--no-progress"], timeout=3600)


def ls(prefix: str) -> list[str]:
    return [x for x in _run(["ls", f"{BUCKET}/{prefix}"]).decode("utf-8", "replace").splitlines() if x.strip()]


def head_of(key: str, n: int = 4096) -> str:
    """ファイルの先頭だけ読んで、中身の形がわかるように表示用の文字にする。"""
    import gzip
    import io
    r = subprocess.Popen([aws(), "s3", "cp", f"{BUCKET}/{key}", "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0)
    data = r.stdout.read(65536)
    r.kill()
    if data[:4] == b"PAR1":
        return "（Parquet形式）"
    if data[:2] == b"\x1f\x8b":
        try:
            data = gzip.GzipFile(fileobj=io.BytesIO(data)).read(n)
        except (EOFError, OSError):
            data = data[:0]
    text = data[:n].decode("utf-8", "replace")
    return "\n".join(text.splitlines()[:6])


def peek_prefixes() -> None:
    for prefix in PREFIXES:
        print(f"\n=== {prefix} ===")
        try:
            items = ls(prefix)
            print(f"{len(items)}件  最初: {items[:3]}  最後: {items[-2:]}")
            cur = prefix
            for _ in range(4):                       # 一番新しいフォルダを下りて、最初のファイルを見る
                dirs = [x.split()[-1] for x in items if x.strip().startswith("PRE")]
                files = [x.split()[-1] for x in items if not x.strip().startswith("PRE")]
                if files:
                    print(f"  {cur} のファイル {len(files)}件  例: {files[:3]}  {items[0].strip()}")
                    print("  中身の先頭:\n" + head_of(cur + files[0]))
                    break
                if not dirs:
                    break
                cur = cur + dirs[-1]
                items = ls(cur)
        except Exception as e:
            print(f"読めませんでした: {e}")


def peek(symbol: str = "7203", base: str = BASE) -> int:
    if not aws():
        print("aws コマンドが見つかりません（AWS CLI が入っていないか、PATHにありません）")
        return 1
    peek_prefixes()
    for folder, names in ((symbol, SYMBOL_FILES), ("common", COMMON_FILES)):
        for n in names:
            print(f"\n=== {folder}/{n}.json ===")
            try:
                print(json.dumps(shape(get(f"{folder}/{n}.json", base)), ensure_ascii=False)[:900])
            except Exception as e:
                print(f"読めませんでした: {e}")
    print("\n=== ここまで。この画面をそのまま貼り付けてください ===")
    return 0


def browse(prefix: str = "", depth: int = 2) -> int:
    """S3 の中を見る：prefix の下のフォルダとファイルを並べ、フォルダは depth 段まで下りる。

    名前に future / futures / 先物 / nk225 などを含むフォルダは、一番新しい中身の先頭も表示する。
    """
    if not aws():
        print("aws コマンドが見つかりません")
        return 1
    hints = ("fut", "先物", "nk225", "n225", "nikkei", "index", "topix", "deriv", "option", "osaka", "ose")

    def walk(pre: str, level: int):
        try:
            items = ls(pre)
        except Exception as e:
            print(f"{'  ' * level}読めませんでした {pre}: {e}")
            return
        dirs = [x.split()[-1] for x in items if x.strip().startswith("PRE")]
        files = [x.strip() for x in items if not x.strip().startswith("PRE")]
        dated = [d for d in dirs if d.startswith(("dt=", "date=", "20", "19"))]
        show = dirs if len(dated) < 5 else [d for d in dirs if d not in dated]
        if len(dated) >= 5:
            print(f"{'  ' * level}{pre}  日付のフォルダ {len(dated)}個（{dated[0]} 〜 {dated[-1]}）")
        for d in show[:60]:
            print(f"{'  ' * level}{pre}{d}")
            if level + 1 < depth or any(h in d.lower() for h in hints):
                walk(pre + d, level + 1)
        if len(show) > 60:
            print(f"{'  ' * level}…ほか{len(show) - 60}個のフォルダ")
        for f in files[:8]:
            print(f"{'  ' * level}{pre}{f.split()[-1]}  （{f}）")
        if len(files) > 8:
            print(f"{'  ' * level}…ほか{len(files) - 8}個のファイル")
        target = None
        if dated and any(h in pre.lower() for h in hints):
            target = pre + dated[-1]
        elif files and any(h in pre.lower() for h in hints):
            target = pre
        if target:
            sub = ls(target) if target != pre else items
            fs = [x.split()[-1] for x in sub if not x.strip().startswith("PRE")]
            if fs:
                print(f"{'  ' * level}  中身の先頭（{target}{fs[0]}）:")
                for line in head_of(target + fs[0]).splitlines():
                    print(f"{'  ' * level}    {line}")

    walk(prefix, 0)
    print("\n=== ここまで。この画面をそのまま貼り付けてください ===")
    return 0


PROBES = ("flex/", "research/data/board/", "research/data/ob/", "research/data/ob10/", "research/data/ob12/",
          "tick/futures_raw/", "research/data/fut/", "tick_features/")


def _read_head(key: str, size: int) -> bytes:
    r = subprocess.Popen([aws(), "s3", "cp", f"{BUCKET}/{key}", "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0)
    buf = b""
    while len(buf) < size:
        chunk = r.stdout.read(size - len(buf))
        if not chunk:
            break
        buf += chunk
    r.kill()
    return buf


def _show_bytes(data: bytes, n: int = 1500) -> str:
    """中身を表示用の文字にする。文字なら先頭の行、そうでなければ16進。"""
    text = data[:n].decode("utf-8", "replace")
    if text.count("�") < len(text) * 0.05:
        return "\n".join(text.splitlines()[:8])
    try:
        sj = data[:n].decode("cp932")
        return "\n".join(sj.splitlines()[:8])
    except UnicodeDecodeError:
        pass
    return "（文字ではない）16進: " + data[:96].hex(" ")


def _range(key: str, spec: str) -> bytes:
    """S3 のファイルの一部だけ取る（spec 例: bytes=-65536）。"""
    import tempfile
    fd, tmp = tempfile.mkstemp()
    os.close(fd)
    try:
        subprocess.run([aws(), "s3api", "get-object", "--bucket", BUCKET.replace("s3://", ""), "--key", key,
                        "--range", spec, tmp], capture_output=True, timeout=120,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0)
        with open(tmp, "rb") as f:
            return f.read()
    finally:
        os.remove(tmp)


def _zip_members(key: str) -> str:
    """大きい zip/npz：末尾の目次から中身の一覧を取り、各中身の先頭（npyなら形）を見る。"""
    import struct
    import zlib
    tail = _range(key, "bytes=-131072")
    i = tail.rfind(b"PK\x05\x06")
    if i < 0:
        return "（目次が読めず）"
    n, size, off = struct.unpack("<HII", tail[i + 10:i + 20])
    cd = tail[len(tail) - (len(tail) - i) - size:i] if size <= i else b""
    out, pos = [], 0
    while pos + 46 <= len(cd) and len(out) < 12:
        method = struct.unpack("<H", cd[pos + 10:pos + 12])[0]
        csz, usz = struct.unpack("<II", cd[pos + 20:pos + 28])
        nlen, elen, clen = struct.unpack("<HHH", cd[pos + 28:pos + 34])
        loff = struct.unpack("<I", cd[pos + 42:pos + 46])[0]
        name = cd[pos + 46:pos + 46 + nlen].decode("utf-8", "replace")
        extra = cd[pos + 46 + nlen:pos + 46 + nlen + elen]
        if 0xFFFFFFFF in (csz, usz, loff):            # zip64
            vals, j = [], 4
            while j + 8 <= len(extra):
                vals.append(struct.unpack("<Q", extra[j:j + 8])[0])
                j += 8
            it = iter(vals)
            usz = next(it, usz) if usz == 0xFFFFFFFF else usz
            csz = next(it, csz) if csz == 0xFFFFFFFF else csz
            loff = next(it, loff) if loff == 0xFFFFFFFF else loff
        pos += 46 + nlen + elen + clen
        head = _range(key, f"bytes={loff}-{loff + 4096}")
        if head[:4] == b"PK\x03\x04":
            hn, he = struct.unpack("<HH", head[26:30])
            body = head[30 + hn + he:]
            try:
                body = body if method == 0 else zlib.decompressobj(-15).decompress(body, 4096)
            except zlib.error:
                body = b""
        else:
            body = b""
        if body[:6] == b"\x93NUMPY":
            hl = struct.unpack("<H", body[8:10])[0]
            desc = body[10:10 + hl].decode("latin1").strip()
        else:
            desc = _show_bytes(body, 600).replace("\n", " | ")[:400]
        out.append(f"  {name}（{usz / 1e6:.1f}MB）: {desc}")
    return f"[zip 中身{n}個]\n" + "\n".join(out)


def describe(key: str) -> str:
    """ファイルの先頭を読んで、形式（gz/zip/npz/parquet/文字）と中身の先頭を返す。"""
    import gzip
    import io
    import struct
    import zlib
    data = _read_head(key, 262144)
    if not data:
        return "（空）"
    if data[:4] == b"PAR1":
        return "（Parquet形式）"
    if data[:2] == b"\x1f\x8b":
        try:
            return "[gz] " + _show_bytes(gzip.GzipFile(fileobj=io.BytesIO(data)).read(4096))
        except (EOFError, OSError, zlib.error):
            return "[gz] 読めず"
    if data[:4] == b"PK\x03\x04" and len(data) >= 262144:
        return _zip_members(key)
    if data[:4] == b"PK\x03\x04":                       # zip / npz：先頭のいくつかの中身を見る
        out, pos = [], 0
        while pos + 30 <= len(data) and data[pos:pos + 4] == b"PK\x03\x04" and len(out) < 6:
            method, csize = struct.unpack("<H", data[pos + 8:pos + 10])[0], struct.unpack("<I", data[pos + 18:pos + 22])[0]
            nlen, elen = struct.unpack("<HH", data[pos + 26:pos + 30])
            name = data[pos + 30:pos + 30 + nlen].decode("utf-8", "replace")
            start = pos + 30 + nlen + elen
            raw = data[start:start + (csize if csize not in (0, 0xFFFFFFFF) else 65536)]
            try:
                body = raw if method == 0 else zlib.decompressobj(-15).decompress(raw, 4096)
            except zlib.error:
                body = b""
            if name.endswith(".npy") and body[:6] == b"\x93NUMPY":
                hl = struct.unpack("<H", body[8:10])[0]
                out.append(f"  {name}: {body[10:10 + hl].decode('latin1').strip()}")
            else:
                out.append(f"  {name}:\n    " + _show_bytes(body).replace("\n", "\n    "))
            if csize in (0, 0xFFFFFFFF):
                break
            pos = start + csize
        return "[zip]\n" + "\n".join(out)
    return _show_bytes(data)


def probe(prefixes=None, max_depth: int = 5) -> int:
    """板データの場所を探す：各フォルダを奥まで下り、最初と最後のファイルの中身の先頭を表示する。"""
    if not aws():
        print("aws コマンドが見つかりません")
        return 1

    def walk(pre: str, level: int):
        try:
            items = ls(pre)
        except Exception as e:
            print(f"{'  ' * level}読めませんでした {pre}: {e}")
            return
        dirs = [x.split()[-1] for x in items if x.strip().startswith("PRE")]
        files = [x.strip() for x in items if not x.strip().startswith("PRE")]
        files = [f for f in files if f.split()[-1] != "0"]
        print(f"{'  ' * level}{pre}  フォルダ{len(dirs)}個 ファイル{len(files)}個"
              + (f"（{dirs[0]} 〜 {dirs[-1]}）" if dirs else ""))
        if files:
            sizes = [int(f.split()[2]) for f in files if len(f.split()) >= 4 and f.split()[2].isdigit()]
            print(f"{'  ' * level}  ファイル例: {files[0]}  …  {files[-1]}  合計 {sum(sizes) / 1e9:.2f}GB")
            import re as _re
            groups = {}
            for f in files:
                groups.setdefault(_re.sub(r"\d", "#", f.split()[-1]), []).append(f)
            picks = [g[len(g) // 2] for g in groups.values()][:8]
            if len(groups) > 1:
                print(f"{'  ' * level}  名前の種類: " + "  ".join(f"{k}×{len(v)}" for k, v in list(groups.items())[:12]))
            for f in picks:
                key = pre + f.split()[-1]
                print(f"{'  ' * level}  （{f.split()[2] if len(f.split()) > 2 else '?'}バイト）")
                print(f"{'  ' * level}  ▼ {key}")
                for line in describe(key).splitlines()[:30]:
                    print(f"{'  ' * level}    {line[:300]}")
        if dirs and level + 1 < max_depth:
            for d in ([dirs[0]] if len(dirs) == 1 else [dirs[0], dirs[-1]]):
                walk(pre + d, level + 1)

    for p in (prefixes or PROBES):
        print(f"\n######## {p}")
        walk(p, 0)
    print("\n=== ここまで。この画面をそのまま貼り付けてください ===")
    return 0


def binlook(key: str = "research/data/board/sec2/2026-06-16_001.bin.gz") -> int:
    """板データ（.bin.gz）の並び方を調べる：全部取ってきて、1行の大きさと最初の数行を数字で表示する。"""
    import gzip
    import struct
    if not aws():
        print("aws コマンドが見つかりません")
        return 1
    base = key[:-len(".bin.gz")] if key.endswith(".bin.gz") else key
    raw = subprocess.run([aws(), "s3", "cp", f"{BUCKET}/{key}", "-"], capture_output=True, timeout=600,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0).stdout
    data = gzip.decompress(raw)
    meta, codes = {}, []
    try:
        meta = json.loads(subprocess.run([aws(), "s3", "cp", f"{BUCKET}/{base}.json", "-"], capture_output=True,
                                         timeout=60).stdout or b"{}")
        codes = subprocess.run([aws(), "s3", "cp", f"{BUCKET}/{base}.codes", "-"], capture_output=True,
                               timeout=60).stdout.decode().split()
    except Exception as e:
        print("付属ファイルが読めず:", e)
    rows = int(meta.get("rows") or 0)
    U = len(data)
    print(f"ファイル {key}\n  圧縮 {len(raw)}バイト → 展開 {U}バイト  行数 {rows}  銘柄 {len(codes)}  最初の銘柄 {codes[:5]}")
    if rows:
        for hdr in (0, 4, 8, 16, 32, 64):
            if (U - hdr) % rows == 0:
                print(f"  先頭 {hdr}バイトを除くと 1行 {(U - hdr) // rows}バイト ちょうど")
        print(f"  展開 ÷ 行数 = {U / rows:.3f}")
    print("  先頭 int32:", list(struct.unpack("<16i", data[:64])))
    print("  先頭 hex:")
    for i in range(0, 512, 32):
        print("   ", f"{i:4d}", data[i:i + 32].hex(" "))

    def show(off: int, size: int, label: str):
        rec = data[off:off + size]
        n = size // 4
        f = struct.unpack(f"<{n}f", rec[:n * 4])
        i = struct.unpack(f"<{n}i", rec[:n * 4])
        print(f"  {label} @{off}:")
        print("    float32:", [round(x, 2) if x == x and abs(x) < 1e12 else None for x in f])
        print("    int32  :", list(i))

    size = None
    if rows:
        for hdr in (0, 4, 8, 16, 32, 64):
            if (U - hdr) % rows == 0:
                size = (U - hdr) // rows
                for k in (0, 1, 2, 3, rows // 2, rows // 2 + 1):
                    show(hdr + k * size, size, f"{k}行目（1行{size}バイト・先頭{hdr}）")
                break
    if size is None:
        for k in range(4):
            show(k * 128, 128, f"128バイト区切り {k}")
    print("\n=== ここまで。この画面をそのまま貼り付けてください ===")
    return 0


def bincheck(day: str = "2026-06-16", group: str = "001") -> int:
    """板データの列の意味を確かめる：一番行が多い銘柄の板を、同じ日のS3歩み値と時刻で突き合わせて並べる。"""
    import gzip
    import io
    from array import array
    from collections import Counter
    base = f"research/data/board/sec2/{day}_{group}"
    cf = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    raw = subprocess.run([aws(), "s3", "cp", f"{BUCKET}/{base}.bin.gz", "-"], capture_output=True, timeout=600,
                         creationflags=cf).stdout
    codes = subprocess.run([aws(), "s3", "cp", f"{BUCKET}/{base}.codes", "-"], capture_output=True, timeout=60,
                           creationflags=cf).stdout.decode().split()
    buf = gzip.decompress(raw)
    u, fl = array("I"), array("f")
    u.frombytes(buf)
    fl.frombytes(buf)
    n = len(u) // 20
    ci = [u[i * 20] & 0xFFFF for i in range(n)]
    tt = [u[i * 20] >> 16 for i in range(n)]
    print(f"行 {n}  時刻の値 最小 {min(tt)} 最大 {max(tt)}  時刻0の行 {tt.count(0)}")
    dist = Counter(t // 1000 for t in tt)
    print("時刻の値の分布（1000ごとの行数）:", [dist.get(k, 0) for k in range(max(dist) + 1)])
    print("時刻が前の行より戻る回数:", sum(1 for i in range(1, n) if tt[i] < tt[i - 1]))
    cnt = Counter(ci)
    top = cnt.most_common(1)[0][0]
    code = codes[top] if top < len(codes) else str(top)
    print(f"一番行が多い銘柄: {code}（番号 {top}、{cnt[top]}行）")
    sel = [i for i in range(n) if ci[i] == top]
    trades = []
    tk = f"tick/tick_trades/dt={day}/equities_trades_{day.replace('-', '')}.csv.gz"
    p = subprocess.Popen([aws(), "s3", "cp", f"{BUCKET}/{tk}", "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         creationflags=cf)
    for line in io.TextIOWrapper(gzip.GzipFile(fileobj=p.stdout), encoding="utf-8", errors="replace"):
        if line.startswith(code + ","):
            x = line.split(",")
            hh, mm, ss = x[2].split(":")
            trades.append((int(hh) * 3600 + int(mm) * 60 + float(ss), float(x[4]), float(x[5])))
        elif trades:
            break
    p.kill()
    print(f"同じ日の歩み値 {len(trades)}件  最初 {trades[:3]}")

    def hms(s):
        s = int(s)
        return f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}"
    if trades:
        print("歩み値の最初の時刻", hms(trades[0][0]), "最後", hms(trades[-1][0]))
    import bisect
    tts = [x[0] for x in trades]
    print("\n列: 時刻の値 | f1..f19 || その直前2秒の歩み値（件数・株数・最後の値段）")
    picks = sel[:15] + sel[len(sel) // 3: len(sel) // 3 + 25]
    for i in picks:
        v = [round(x, 1) if x == x else None for x in fl[i * 20 + 1:i * 20 + 20]]
        out = f"{tt[i]:6d} | " + " ".join(str(x) for x in v)
        for base_h in (8, 9):
            s0 = base_h * 3600 + tt[i]
            lo, hi = bisect.bisect_left(tts, s0 - 2), bisect.bisect_left(tts, s0)
            if hi > lo:
                w = trades[lo:hi]
                out += f" || 起点{base_h}時→{hms(s0)} 約定{len(w)}件 {int(sum(x[2] for x in w))}株 最後{w[-1][1]:g}"
        print(out)
    print("\n=== ここまで。この画面をそのまま貼り付けてください ===")
    return 0
