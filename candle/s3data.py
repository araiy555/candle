"""S3（stocks-production）のデータを読む。PCの aws コマンド（設定済みの認証）を使う。読み取りだけ。"""
from __future__ import annotations

import json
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
