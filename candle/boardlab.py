"""板（最良気配）と約定の記録から、「この形のとき、1分後に上がりやすいか」を調べる。

使うのは、受信した配信をそのまま残した data/raw/YYYYMMDD.jsonl（現在値・最良気配とその数量・出来高・VWAP）。
銘柄ごとに10秒おきの時点を取り、その時点の「形」（特徴）と、その後の値動き（30秒・1分・5分後）を表にする。
1日分ずつ data/lab/board/YYYYMMDD.tsv に保存し、2回目からはそれを使う。

注意：kabuステーションAPIでは BidPrice が最良「売り」気配、AskPrice が最良「買い」気配（一般的な呼び方と逆）。
"""
from __future__ import annotations

import bisect
import json
import math
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

from .bars import JST
from .flow import session_seconds
from .trade import tick_size

STEP = 10                      # 何秒おきに時点を取るか
HORIZONS = (30, 60, 300)
SESSIONS = (("09:00:00", "11:30:00"), ("12:30:00", "15:30:00"))
VERSION = 1

FEATURES = {
    "imb": ("買い気配の厚さの割合（最良の買い数量÷買い＋売り）", "{:.0%}"),
    "spread": ("スプレッド（呼値の何ティック）", "{:.0f}"),
    "mom60": ("直前1分の値動き（%）", "{:+.2f}%"),
    "mom300": ("直前5分の値動き（%）", "{:+.2f}%"),
    "flow60": ("直前1分の買い越し（買い約定−売り約定）÷出来高", "{:+.0%}"),
    "vol60": ("直前1分の出来高（その日の1分平均の何倍）", "{:.1f}倍"),
    "vwap": ("VWAPからの乖離（%）", "{:+.2f}%"),
    "day": ("その日の最初の値からの上げ下げ（%）", "{:+.2f}%"),
    "hour": ("時間帯", "{}"),
}
TARGETS = {30: "30秒後", 60: "1分後", 300: "5分後"}


def _sec(t: str) -> int:
    h, m, s = t.split(":")
    return int(h) * 3600 + int(m) * 60 + int(float(s))


def _session(sec: int) -> int | None:
    for i, (a, b) in enumerate(SESSIONS):
        if _sec(a) <= sec < _sec(b):
            return i
    return None


def _num(v):
    try:
        v = float(v)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def _raw_records(raw_path: Path):
    with open(raw_path, encoding="utf-8") as f:
        for line in f:
            try:
                yield json.loads(line)
            except ValueError:
                continue


def build_day(raw_path: Path) -> list[dict]:
    """1日分の配信の記録から、10秒おきの時点の特徴とその後の値動きを作る。"""
    return build_rows(_raw_records(raw_path))


def build_rows(records, trades_only: bool = False) -> list[dict]:
    """配信（または歩み値）の並びから、10秒おきの時点の特徴とその後の値動きを作る。

    trades_only=True（歩み値。気配が無い）なら、気配の代わりに約定値を使い、約定の向きは値の上げ下げで推定する。
    買って売った場合は、スプレッドを1ティックとみなして（半分ずつ不利に）計算する。
    """
    series: dict = defaultdict(lambda: dict(t=[], price=[], ask=[], bid=[], askq=[], bidq=[], cum=[], buy=[], sell=[], vwap=[]))
    last: dict = {}
    for m in records:
        sym = m.get("Symbol")
        recv = m.get("recv") or ""
        if not sym or len(recv) < 19:
            continue
        sec = _sec(recv[11:19])
        if _session(sec) is None:
            continue
        price, cum = _num(m.get("CurrentPrice")), m.get("TradingVolume")
        if trades_only:
            if price is None or cum is None:
                continue
            ask = bid = price
            askq = bidq = None
        else:
            ask, bid = _num(m.get("BidPrice")), _num(m.get("AskPrice"))      # 逆の呼び方に注意
            askq, bidq = _num(m.get("BidQty")), _num(m.get("AskQty"))
            if price is None or cum is None or ask is None or bid is None or ask < bid:
                continue
        cum = float(cum)
        st = last.setdefault(sym, dict(cum=None, ask=None, bid=None, price=None, buy=0.0, sell=0.0))
        vol = cum - st["cum"] if st["cum"] is not None else 0.0
        if vol > 0 and trades_only:
            side = (1 if price > st["price"] else -1 if price < st["price"] else st.get("side", 0)) if st["price"] else 0
            st["side"] = side
            st["buy" if side > 0 else "sell"] += vol if side else 0
        elif vol > 0:
            if st["ask"] is not None and price >= st["ask"]:
                st["buy"] += vol
            elif st["bid"] is not None and price <= st["bid"]:
                st["sell"] += vol
            elif st["price"] is not None and price > st["price"]:
                st["buy"] += vol
            elif st["price"] is not None and price < st["price"]:
                st["sell"] += vol
        st.update(cum=cum, ask=ask, bid=bid, price=price)
        s = series[sym]
        if s["t"] and s["t"][-1] == sec:          # 同じ秒は最後の値だけ残す
            for k in ("price", "ask", "bid", "askq", "bidq", "cum", "buy", "sell", "vwap"):
                s[k].pop()
            s["t"].pop()
        s["t"].append(sec)
        s["price"].append(price)
        s["ask"].append(ask)
        s["bid"].append(bid)
        s["askq"].append(askq or 0.0)
        s["bidq"].append(bidq or 0.0)
        s["cum"].append(cum)
        s["buy"].append(st["buy"])
        s["sell"].append(st["sell"])
        s["vwap"].append(_num(m.get("VWAP")))
    rows = []
    for sym, s in series.items():
        t = s["t"]
        if len(t) < 30:
            continue
        first_price = s["price"][0]
        g = (t[0] // STEP + 1) * STEP
        while g <= t[-1]:
            ses = _session(g)
            i = bisect.bisect_right(t, g) - 1
            if ses is None or i < 0 or g - t[i] > 60:
                g += STEP
                continue
            price, ask, bid = s["price"][i], s["ask"][i], s["bid"][i]
            mid = (ask + bid) / 2
            tick = tick_size(price)
            row = dict(sym=sym, t=g)
            q = s["askq"][i] + s["bidq"][i]
            row["imb"] = s["bidq"][i] / q if q and not trades_only else None
            row["spread"] = round((ask - bid) / tick) if tick and not trades_only else None
            for w, key in ((60, "mom60"), (300, "mom300")):
                j = bisect.bisect_right(t, g - w) - 1
                row[key] = (price / s["price"][j] - 1) * 100 if j >= 0 and _session(t[j]) == ses else None
            j = bisect.bisect_right(t, g - 60) - 1
            if j >= 0:
                dv = s["cum"][i] - s["cum"][j]
                db = s["buy"][i] - s["buy"][j]
                ds = s["sell"][i] - s["sell"][j]
                row["flow60"] = (db - ds) / dv if dv > 0 else None
                el = session_seconds(datetime(2000, 1, 3, g // 3600, g // 60 % 60, g % 60, tzinfo=JST))
                avg = s["cum"][i] / el * 60 if el > 60 else None
                row["vol60"] = dv / avg if avg else None
            else:
                row["flow60"] = row["vol60"] = None
            vw = s["vwap"][i]
            row["vwap"] = (price / vw - 1) * 100 if vw else None
            row["day"] = (price / first_price - 1) * 100
            row["hour"] = f"{g // 3600:02d}:{(g // 60 % 60) // 30 * 30:02d}"
            ok = False
            for h in HORIZONS:
                k = bisect.bisect_right(t, g + h) - 1
                if g + h > t[-1] or _session(g + h) != ses or t[k] < g + h - 60:
                    row[f"r{h}"] = row[f"x{h}"] = row[f"k{h}"] = None
                    continue
                mid2 = (s["ask"][k] + s["bid"][k]) / 2
                row[f"r{h}"] = (mid2 / mid - 1) * 100                       # 気配の仲値の変化（%）
                row[f"k{h}"] = (mid2 - mid) / tick                          # 同じ（ティック）
                if trades_only:                                             # スプレッド1ティックとみなす
                    row[f"x{h}"] = ((mid2 - tick / 2) / (mid + tick / 2) - 1) * 100
                else:
                    row[f"x{h}"] = (s["bid"][k] / ask - 1) * 100            # 売り気配で買って、買い気配で売った場合（%）
                ok = True
            if ok:
                rows.append(row)
            g += STEP
    return rows


COLS = ["sym", "t", *[k for k in FEATURES if k != "hour"], "hour", *[f"{p}{h}" for h in HORIZONS for p in "rkx"]]


def _cache(data_dir: Path, day: str, raw: Path) -> list[dict]:
    d = Path(data_dir) / "lab" / "board"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{day}.tsv"
    if p.exists() and p.stat().st_mtime >= raw.stat().st_mtime:
        with open(p, encoding="utf-8") as f:
            head = f.readline().rstrip("\n").split("\t")
            if head[:1] == [f"v{VERSION}"]:
                cols = head[1:]
                out = []
                for line in f:
                    v = line.rstrip("\n").split("\t")
                    r = {}
                    for c, x in zip(cols, v):
                        r[c] = x if c in ("sym", "hour") else (None if x == "" else float(x))
                    out.append(r)
                return out
    rows = build_day(raw)
    with open(p, "w", encoding="utf-8") as f:
        f.write("\t".join([f"v{VERSION}", *COLS]) + "\n")
        for r in rows:
            f.write("\t".join("" if r.get(c) is None else (r[c] if isinstance(r[c], str) else f"{r[c]:.6g}") for c in COLS) + "\n")
    return rows


def _cache_s3(data_dir: Path, day: str, top: int) -> list[dict]:
    """S3 の歩み値から作った表（1日分）。無ければ作る（ダウンロードあり）。"""
    from .s3lab import tick_records
    d = Path(data_dir) / "lab" / "board_s3"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{day.replace('-', '')}_top{top}.tsv"
    if p.exists():
        return _read_tsv(p) or []
    rows = build_rows(tick_records(data_dir, day, top), trades_only=True)
    _write_tsv(p, rows)
    return rows


def _read_tsv(p: Path) -> list[dict] | None:
    with open(p, encoding="utf-8") as f:
        head = f.readline().rstrip("\n").split("\t")
        if head[:1] != [f"v{VERSION}"]:
            return None
        cols = head[1:]
        out = []
        for line in f:
            v = line.rstrip("\n").split("\t")
            out.append({c: (x if c in ("sym", "hour") else (None if x == "" else float(x))) for c, x in zip(cols, v)})
        return out


def _write_tsv(p: Path, rows: list[dict]) -> None:
    tmp = p.with_suffix(".part")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\t".join([f"v{VERSION}", *COLS]) + "\n")
        for r in rows:
            f.write("\t".join("" if r.get(c) is None else (r[c] if isinstance(r[c], str) else f"{r[c]:.6g}") for c in COLS) + "\n")
    tmp.replace(p)


def _quantile_edges(vals: list[float], n: int = 5) -> list[float]:
    vals = sorted(vals)
    if not vals:
        return []
    edges = []
    for k in range(1, n):
        e = vals[min(len(vals) - 1, int(len(vals) * k / n))]
        if not edges or e > edges[-1]:
            edges.append(e)
    return edges


def _bin(v, edges):
    if v is None:
        return None
    return bisect.bisect_right(edges, v)


def _label(key: str, edges: list, b: int) -> str:
    if key == "hour":
        return str(b)
    fmt = FEATURES[key][1]
    lo = fmt.format(edges[b - 1]) if b > 0 else ""
    hi = fmt.format(edges[b]) if b < len(edges) else ""
    return f"{lo}〜{hi}" if lo and hi else (f"{hi}未満" if hi else f"{lo}以上")


def _acc():
    return dict(n=0, sr=0.0, sk=0.0, sx=0.0, up=0, dn=0, a=[0, 0.0], b=[0, 0.0])


def _add(a, r, h, first_half: bool):
    v = r.get(f"r{h}")
    if v is None:
        return
    a["n"] += 1
    a["sr"] += v
    a["sk"] += r.get(f"k{h}") or 0.0
    a["sx"] += r.get(f"x{h}") or 0.0
    k = r.get(f"k{h}") or 0.0
    a["up"] += k >= 0.5
    a["dn"] += k <= -0.5
    half = a["a"] if first_half else a["b"]
    half[0] += 1
    half[1] += v


def _out(a) -> dict:
    n = a["n"]
    if not n:
        return dict(n=0)
    return dict(n=n, avg=a["sr"] / n, ticks=a["sk"] / n, exec=a["sx"] / n, up=a["up"] / n, dn=a["dn"] / n,
                first=(a["a"][1] / a["a"][0]) if a["a"][0] else None, second=(a["b"][1] / a["b"][0]) if a["b"][0] else None)


def analyze(data_dir, raw_dir, p: dict, progress=lambda m: None) -> dict:
    raw_dir = Path(raw_dir)
    h = int(p.get("horizon", 60)) if int(p.get("horizon", 60)) in HORIZONS else 60
    d_from, d_to = (p.get("from") or "0000").replace("-", ""), (p.get("to") or "9999").replace("-", "")
    s3 = p.get("source") == "s3"
    rows, days = [], []
    if s3:
        from .s3lab import available_days
        top = max(5, min(100, int(p.get("top", 50))))
        progress("S3にある日付を調べています")
        sel = [d for d in available_days("tick") if d_from <= d.replace("-", "") <= d_to]
        sel = sel[-max(1, min(120, int(p.get("max_days", 20)))):]
        if not sel:
            return dict(title="板の分析", summary=dict(n=0, days=0), error="その期間の歩み値がS3にありません")
        for n, day in enumerate(sel, 1):
            progress(f"S3の歩み値を読んでいます {day}（{n}/{len(sel)}日。初回は1日1〜3分。2回目からは速い）")
            try:
                day_rows = _cache_s3(data_dir, day, top)
            except Exception as e:
                progress(f"{day} を読めませんでした: {e}")
                continue
            key = day.replace("-", "")
            if day_rows:
                days.append(key)
                for r in day_rows:
                    r["d"] = key
                rows.extend(day_rows)
    else:
        files = sorted(x for x in raw_dir.glob("*.jsonl") if d_from <= x.stem <= d_to)
        if not files:
            return dict(title="板の分析", summary=dict(n=0, days=0), error=f"配信の記録（{raw_dir}）がありません")
        for n, f in enumerate(files, 1):
            progress(f"配信の記録を読んでいます {f.stem}（{n}/{len(files)}日。初回は1日数十秒〜数分）")
            day_rows = _cache(data_dir, f.stem, f)
            if day_rows:
                days.append(f.stem)
                for r in day_rows:
                    r["d"] = f.stem
                rows.extend(day_rows)
    sym = [s for s in p.get("symbols", []) if s.isalnum()]
    if sym:
        rows = [r for r in rows if r["sym"] in sym]
    progress(f"集計しています（{len(rows):,}時点）")
    mid_day = days[len(days) // 2] if days else ""
    feats = [k for k in FEATURES if k != "hour"]
    edges = {k: _quantile_edges([r[k] for r in rows if r.get(k) is not None]) for k in feats}
    # spread は整数なので、値そのもので分ける
    sp = sorted({r["spread"] for r in rows if r.get("spread") is not None})
    if len(sp) <= 8:
        edges["spread"] = [x + 0.5 for x in sp[:-1]]

    def key_of(r, k):
        return r.get("hour") if k == "hour" else _bin(r.get(k), edges[k])

    total = _acc()
    single = {k: defaultdict(_acc) for k in FEATURES}
    pair = defaultdict(_acc)
    for r in rows:
        fh = r["d"] < mid_day
        _add(total, r, h, fh)
        bins = {k: key_of(r, k) for k in FEATURES}
        for k, b in bins.items():
            if b is not None:
                _add(single[k][b], r, h, fh)
        ks = [k for k in feats if bins[k] is not None]
        for i in range(len(ks)):
            for j in range(i + 1, len(ks)):
                _add(pair[(ks[i], bins[ks[i]], ks[j], bins[ks[j]])], r, h, fh)

    def name(k, b):
        return f"{FEATURES[k][0].split('（')[0]}：{_label(k, edges.get(k, []), b)}"

    tables = {}
    for k in FEATURES:
        tables[k] = [dict(key=_label(k, edges.get(k, []), b), **_out(a)) for b, a in sorted(single[k].items())]
    min_n = int(p.get("min_n", 300))
    combos = []
    for (k1, b1, k2, b2), a in pair.items():
        o = _out(a)
        if o["n"] >= min_n:
            combos.append(dict(key=f"{name(k1, b1)} ＋ {name(k2, b2)}", **o))
    for k in feats:
        for b, a in single[k].items():
            o = _out(a)
            if o["n"] >= min_n:
                combos.append(dict(key=name(k, b), **o))
    consistent = [c for c in combos if c.get("first") is not None and c.get("second") is not None]
    best = sorted([c for c in consistent if c["first"] > 0 and c["second"] > 0], key=lambda c: -c["avg"])[:25]
    worst = sorted([c for c in consistent if c["first"] < 0 and c["second"] < 0], key=lambda c: c["avg"])[:15]
    grid = None
    x, y = p.get("x"), p.get("y")
    if x in FEATURES and y in FEATURES and x != y:
        cells = defaultdict(_acc)
        for r in rows:
            bx, by = key_of(r, x), key_of(r, y)
            if bx is not None and by is not None:
                _add(cells[(bx, by)], r, h, r["d"] < mid_day)
        xs = sorted({b for b, _ in cells}, key=str)
        ys = sorted({b for _, b in cells}, key=str)
        grid = dict(x=x, y=y, xs=[_label(x, edges.get(x, []), b) for b in xs], ys=[_label(y, edges.get(y, []), b) for b in ys],
                    cells=[[_out(cells[(bx, by)]) for bx in xs] for by in ys])
    s = _out(total)
    half = len(days) // 2
    fmt = lambda d: f"{d[4:6]}/{d[6:]}"
    s.update(days=len(days), symbols=len({r["sym"] for r in rows}), horizon=h,
             first_days=f"{fmt(days[0])}〜{fmt(days[half - 1])}" if half else "なし",
             second_days=f"{fmt(days[half])}〜{fmt(days[-1])}" if days else "なし")
    s.update(source="s3" if s3 else "raw")
    return dict(title=("S3の歩み値：" if s3 else "") + f"値動きの形と{TARGETS[h]}の値動き", summary=s, tables=tables, best=best, worst=worst, grid=grid,
                features={k: v[0] for k, v in FEATURES.items()}, horizon=h)
