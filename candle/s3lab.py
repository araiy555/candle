"""S3（m-s3storage）の1分足・歩み値を、検証で使える形にして手元に保存する。

- 1分足  minute_bars/dt=YYYY-MM-DD/equities_bars_minute_YYYYMMDD.csv.gz（全銘柄）
- 歩み値 tick/tick_trades/dt=YYYY-MM-DD/equities_trades_YYYYMMDD.csv.gz（全銘柄の全約定）

全銘柄は多すぎるので、その日の売買代金の上位 N 銘柄（candle が実際に監視するのと同じ考え方）だけを
data/s3/ に保存する。2回目からはダウンロードしない。日経平均の代わりに 1321（日経225連動型ETF）も残す。
"""
from __future__ import annotations

import csv
import gzip
import io
import os
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from .bars import JST, Bar

INDEX_PROXY = "1321"          # 日経平均の代わり（地合いの判定用）。下げ率だけ使うので値の違いは問題ない
TOPIX_PROXY = "1306"          # TOPIXの代わり（TOPIX連動型ETF）


def _is_etf(code: str) -> bool:
    return code[:1] == "1" and "1300" <= code[:4] <= "1699" or code[:2] == "20" or code[:3] == "25" and code[:4] < "2600"


def s3_dir(data_dir) -> Path:
    p = Path(data_dir) / "s3"
    p.mkdir(parents=True, exist_ok=True)
    return p


def available_days(kind: str = "minute") -> list[str]:
    """S3 にある日付（YYYY-MM-DD）。"""
    from .s3data import ls
    prefix = "minute_bars/" if kind == "minute" else "tick/tick_trades/"
    return sorted(x.split("dt=")[-1].strip("/ ") for x in ls(prefix) if "dt=" in x)


def _download(key: str, dest: Path) -> None:
    from .s3data import _run, BUCKET
    dest.parent.mkdir(parents=True, exist_ok=True)
    _run(["cp", f"{BUCKET}/{key}", str(dest)], timeout=900)


OLD_TOP = 500                  # 前の版は上位500銘柄までしか保存していなかった


def top_symbols(data_dir, day: str, need: int = 0) -> list[str]:
    """その日の売買代金の上位（多い順。ETFは除く。全銘柄）。1分足のファイルから計算して保存しておく。
    前の版で上位500までしか保存していない日に、それより多く欲しいときは作り直す。"""
    p = s3_dir(data_dir) / "top" / f"{day}.txt"
    if p.exists():
        got = p.read_text(encoding="utf-8").split()
        if not (need > len(got) == OLD_TOP):
            return got
        p.unlink()
    minute_day(data_dir, day, 0)
    return p.read_text(encoding="utf-8").split() if p.exists() else []


def minute_day(data_dir, day: str, top: int = 50) -> dict[str, list[Bar]]:
    """その日の1分足（売買代金の上位 top 銘柄＋1321）。銘柄 → 足の並び。"""
    d = s3_dir(data_dir)
    keep_n = max(top, 100)                    # 保存は上位100銘柄まで（上限を変えても取り直さない）
    cache = d / "minute" / f"{day}.csv.gz"
    top_path = d / "top" / f"{day}.txt"
    if not cache.exists() or not top_path.exists():
        tmp = d / "tmp" / f"minute_{day}.csv.gz"
        _download(f"minute_bars/dt={day}/equities_bars_minute_{day.replace('-', '')}.csv.gz", tmp)
        rows: dict = defaultdict(list)
        value: dict = defaultdict(float)
        with gzip.open(tmp, "rt", encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                if len(r["Code"]) == 5 and r["Code"][4] != "0":
                    continue          # 優先株など（5桁目が0でないもの）は、4桁にすると普通株と重なるので使わない
                code = r["Code"][:4]
                rows[code].append(r)
                try:
                    value[code] += float(r["Va"] or 0)
                except ValueError:
                    pass
        ranked = [c for c, _ in sorted(value.items(), key=lambda x: -x[1]) if not _is_etf(c)]
        top_path.parent.mkdir(parents=True, exist_ok=True)
        top_path.write_text("\n".join(ranked), encoding="utf-8")
        keep = set(ranked[:keep_n]) | {INDEX_PROXY, TOPIX_PROXY}
        cache.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(cache, "wt", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["Code", "Time", "O", "H", "L", "C", "Vo"])
            for code in sorted(keep):
                for r in rows.get(code, []):
                    w.writerow([code, r["Time"], r["O"], r["H"], r["L"], r["C"], r["Vo"]])
        os.remove(tmp)
    want = set(top_symbols(data_dir, day)[:top]) | {INDEX_PROXY, TOPIX_PROXY} if top else None
    out: dict = defaultdict(list)
    y, m, dd = (int(x) for x in day.split("-"))
    with gzip.open(cache, "rt", encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            code = r["Code"]
            if want is not None and code not in want:
                continue
            try:
                hh, mm = (int(x) for x in r["Time"][:5].split(":"))
                o, h, l, c, v = (float(r[k]) for k in ("O", "H", "L", "C", "Vo"))
            except (ValueError, TypeError):
                continue
            out[code].append(Bar(code, datetime(y, m, dd, hh, mm, tzinfo=JST), 1, o, h, l, c, v, 0, True))
    for code, bars in out.items():
        # 前に保存した分には、同じ4桁の別の株（優先株など）が混ざっていることがある。同じ時刻は出来高の多いほうだけ残す
        best: dict = {}
        for x in bars:
            if x.start not in best or x.volume > best[x.start].volume:
                best[x.start] = x
        out[code] = sorted(best.values(), key=lambda b: b.start)
    return dict(out)


def five_minute(bars: list[Bar]) -> list[Bar]:
    """1分足を5分足にまとめる。"""
    out: list[Bar] = []
    for b in bars:
        st = b.start.replace(minute=b.start.minute // 5 * 5)
        if out and out[-1].start == st:
            x = out[-1]
            out[-1] = Bar(x.symbol, st, 5, x.open, max(x.high, b.high), min(x.low, b.low), b.close, x.volume + b.volume, 0, True)
        else:
            out.append(Bar(b.symbol, st, 5, b.open, b.high, b.low, b.close, b.volume, 0, True))
    return out


def tick_records(data_dir, day: str, top: int = 50):
    """その日の歩み値（売買代金の上位 top 銘柄）を、1約定ずつ配信の記録と同じ形の dict で返す（気配は無い）。"""
    syms = set(top_symbols(data_dir, day)[:top])
    tmp = s3_dir(data_dir) / "tmp" / f"tick_{day}.csv.gz"
    _download(f"tick/tick_trades/dt={day}/equities_trades_{day.replace('-', '')}.csv.gz", tmp)
    cum: dict = defaultdict(float)
    val: dict = defaultdict(float)
    try:
        with gzip.open(tmp, "rt", encoding="utf-8", newline="") as f:
            for line in f:
                p = line.rstrip("\n").split(",")
                if len(p) < 6 or p[0][:4] not in syms:
                    continue
                try:
                    price, qty = float(p[4]), float(p[5])
                except ValueError:
                    continue
                code = p[0][:4]
                cum[code] += qty
                val[code] += price * qty
                yield dict(recv=f"{p[1]}T{p[2]}", Symbol=code, CurrentPrice=price, TradingVolume=cum[code],
                           VWAP=val[code] / cum[code])
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def cached_minute_bars(data_dir, symbol: str, day: str) -> list:
    """チャート表示用：保存してある S3 の1分足。"""
    cache = s3_dir(data_dir) / "minute" / f"{day}.csv.gz"
    if not cache.exists():
        return []
    out = []
    with gzip.open(cache, "rt", encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            if r["Code"] == symbol:
                out.append([r["Time"][:5], float(r["O"]), float(r["H"]), float(r["L"]), float(r["C"]), float(r["Vo"])])
    return out


def _is_stock_code(code: str) -> bool:
    c = code.strip()
    return len(c) in (4, 5) and c[:4].isalnum() and c[:1].isdigit() and (len(c) == 4 or c[4] == "0")


def scan_codes(data_dir, day: str, kind: str = "minute") -> list[dict]:
    """株価のファイルの中で、株（4桁の銘柄コード）以外の番号を探す（先物などを見つけるため）。"""
    import tempfile
    key = (f"minute_bars/dt={day}/equities_bars_minute_{day.replace('-', '')}.csv.gz" if kind == "minute"
           else f"tick/tick_trades/dt={day}/equities_trades_{day.replace('-', '')}.csv.gz")
    tmp = s3_dir(data_dir) / "tmp" / f"scan_{kind}_{day}.csv.gz"
    _download(key, tmp)
    stats: dict = {}
    try:
        with gzip.open(tmp, "rt", encoding="utf-8", newline="") as f:
            first = f.readline()
            has_head = not first[:1].isdigit() and "Code" in first
            if not has_head:
                f.seek(0)
            for line in f:
                p = line.rstrip("\n").split(",")
                if kind == "minute":
                    if len(p) < 9:
                        continue
                    code, t, price, vol = p[1], p[2], p[6], p[7]
                else:
                    if len(p) < 6:
                        continue
                    code, t, price, vol = p[0], p[2], p[4], p[5]
                if _is_stock_code(code):
                    continue
                st = stats.setdefault(code, dict(code=code, n=0, vol=0.0, lo=None, hi=None, first=t, last=t))
                try:
                    px, v = float(price), float(vol or 0)
                except ValueError:
                    continue
                st["n"] += 1
                st["vol"] += v
                st["lo"] = px if st["lo"] is None else min(st["lo"], px)
                st["hi"] = px if st["hi"] is None else max(st["hi"], px)
                st["first"], st["last"] = min(st["first"], t), max(st["last"], t)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    return sorted(stats.values(), key=lambda x: -x["n"])
