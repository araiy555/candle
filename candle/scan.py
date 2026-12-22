"""規則性さがし（研究専用）：全銘柄の1分足で、小さな規則性をまとめて調べる。

考え方（ルネサンス式）：1つの手法を作るのではなく、「どういう場面のあと、5分後・30分後・引けにどうなりやすいか」を
多くの特徴で一度に数え、前半・後半の両方で同じ向きに出て、偶然では出にくいものだけを残す。

- 銘柄：前の日の売買代金が MIN_VALUE 以上の株（ETFは除く。その日に動いた銘柄を後から選ばない）
- 判定の時刻：9:15〜14:45 の15分ごと
- 各時刻で、特徴の大きさ順に銘柄を5つに分け、それぞれの「その後の値動き − 全銘柄の平均」を出す
  （地合いの上げ下げを引くので、特徴そのものの効き目が見える）
- 日ごとに平均し、日を1回として t値を出す（同じ日の中の重なりで t値が大きく出すぎないように）
- 1日分の結果は data/s3/scan/ に保存し、2回目からはダウンロードしない
"""
from __future__ import annotations

import csv
import json
import math
from pathlib import Path

from .s3lab import INDEX_PROXY, _is_etf, available_days, day_files, open_text, s3_dir

VERSION = 1
MIN_VALUE = 3e8                    # 前の日の売買代金 3億円以上
TIMES = [h * 60 + m for h, m in [(9, 15), (9, 30), (9, 45), (10, 0), (10, 15), (10, 30), (10, 45), (11, 0), (11, 15),
                                 (12, 45), (13, 0), (13, 15), (13, 30), (13, 45), (14, 0), (14, 15), (14, 30), (14, 45)]]
HORIZONS = (("f5", "5分後"), ("f30", "30分後"), ("fc", "引け"))
FEATURES = (
    ("r5", "直前5分の値動き"),
    ("r30", "直前30分の値動き"),
    ("r60", "直前60分の値動き"),
    ("ropen", "寄り付きからの値動き"),
    ("gap", "朝の窓（前日終値→始値）"),
    ("prev", "前の日の値動き"),
    ("vol5", "直前5分の出来高の多さ（その日の平均と比べて）"),
    ("pos", "その日の高値・安値の中の位置（0=安値 1=高値）"),
    ("vwap", "VWAPからの離れ"),
    ("vola", "直前30分の値動きの荒さ"),
    ("up30", "直前30分で上がった分の割合"),
    ("size", "前の日の売買代金の大きさ"),
    ("price", "株価の高さ"),
)
Q = 5


def _session(last: int) -> list[int]:
    """その日の場の時刻（分）。前場 9:00〜11:30、後場 12:30〜大引け。"""
    return list(range(540, 691)) + list(range(750, last + 1))


def read_day(data_dir, day: str, universe: set | None):
    """その日の全銘柄：売買代金（全部）と、universe の銘柄＋1321の1分足 {分: (始,高,安,終,出来高,売買代金)}。"""
    d = s3_dir(data_dir)
    files = day_files(d, day)
    value: dict = {}
    lastc: dict = {}
    bars: dict = {}
    try:
        for path in files:
            with open_text(path, day) as f:
                rd = csv.reader(f)
                head = [h.strip().lower() for h in next(rd)]
                ix = {k: head.index(k) for k in ("code", "time", "o", "h", "l", "c", "vo") if k in head}
                iva = head.index("va") if "va" in head else None
                if len(ix) < 7:
                    raise RuntimeError(f"{day} の列が足りません：{head}")
                ic, it, io, ih, il, icl, iv = (ix[k] for k in ("code", "time", "o", "h", "l", "c", "vo"))
                for r in rd:
                    try:
                        code = r[ic].strip()
                        if len(code) == 5:
                            if code[4] != "0":
                                continue
                            code = code[:4]
                        c, v = float(r[icl]), float(r[iv])
                        va = float(r[iva]) if iva is not None and r[iva] else c * v
                    except (ValueError, IndexError):
                        continue
                    value[code] = value.get(code, 0.0) + va
                    t = r[it]
                    if t >= lastc.get(code, ("", 0))[0]:
                        lastc[code] = (t, c)
                    if universe is not None and code not in universe and code != INDEX_PROXY:
                        continue
                    try:
                        m = int(t[:2]) * 60 + int(t[3:5])
                        bars.setdefault(code, {})[m] = (float(r[io]), float(r[ih]), float(r[il]), c, v, va)
                    except (ValueError, IndexError):
                        continue
    finally:
        for p in files:
            try:
                p.unlink()
            except OSError:
                pass
    return value, {k: x[1] for k, x in lastc.items()}, bars


def _series(bm: dict, sess: list[int]):
    """1分足を場の時刻に並べる（取引の無い分は前の終値で埋める）。traded は、その分に取引があったか。"""
    c, v, va, hi, lo, traded = [], [], [], [], [], []
    last = None
    for m in sess:
        b = bm.get(m)
        if b:
            last = b[3]
            c.append(b[3]); v.append(b[4]); va.append(b[5]); hi.append(b[1]); lo.append(b[2]); traded.append(True)
        else:
            c.append(last); v.append(0.0); va.append(0.0); hi.append(last); lo.append(last); traded.append(False)
    return c, v, va, hi, lo, traded


def features_at(i: int, s, open_px: float, prev: dict | None) -> dict:
    c, v, va, hi, lo, traded = s
    px = c[i]
    f: dict = {}

    def ret(k):
        j = i - k
        return px / c[j] - 1 if j >= 0 and c[j] else None
    f["r5"], f["r30"], f["r60"] = ret(5), ret(30), ret(60)
    f["ropen"] = px / open_px - 1
    if prev and prev.get("close"):
        f["gap"] = open_px / prev["close"] - 1
        f["prev"] = prev.get("ret")
        f["size"] = math.log(prev["value"]) if prev.get("value") else None
    tv = sum(v[:i + 1])
    f["vol5"] = sum(v[i - 4:i + 1]) / (tv / (i + 1) * 5) if i >= 4 and tv > 0 else None
    h = max(x for x in hi[:i + 1] if x is not None)
    low = min(x for x in lo[:i + 1] if x is not None)
    f["pos"] = (px - low) / (h - low) if h > low else None
    tva = sum(va[:i + 1])
    f["vwap"] = px / (tva / tv) - 1 if tv > 0 else None
    if i >= 30:
        rs = [c[k] / c[k - 1] - 1 for k in range(i - 29, i + 1) if c[k - 1]]
        mu = sum(rs) / len(rs)
        f["vola"] = math.sqrt(sum((x - mu) ** 2 for x in rs) / len(rs))
        f["up30"] = sum(1 for x in rs if x > 0) / len(rs)
    f["price"] = math.log(px)
    return f


def day_stats(value: dict, lastc: dict, bars: dict, prev_state: dict) -> tuple[dict, dict]:
    """1日分：各特徴・各先の時間について、5つの組ごとの「平均との差」（%）を、判定の時刻で平均したもの。"""
    stocks = {k: b for k, b in bars.items() if k != INDEX_PROXY and k in prev_state}
    last = max((max(b) for b in bars.values() if b), default=930)
    last = 930 if last > 900 else 900            # 2024年11月4日までは15:00が大引け
    sess = _session(last)
    pos_of = {m: k for k, m in enumerate(sess)}
    acc = {fk: {hk: [[0.0] * Q, 0] for hk, _ in HORIZONS} for fk, _ in FEATURES}
    tod = {}
    ser, opens, closes = {}, {}, {}
    for code, bm in stocks.items():
        s = _series(bm, sess)
        first = next((k for k, x in enumerate(s[0]) if x is not None), None)
        if first is None:
            continue
        ser[code] = s
        b0 = bm[sess[first]]
        opens[code] = b0[0]
        closes[code] = next(x for x in reversed(s[0]) if x is not None)
    for t in TIMES:
        i = pos_of.get(t)
        if i is None:
            continue
        rows = []
        for code, s in ser.items():
            c, traded = s[0], s[5]
            if c[i] is None or not any(traded[max(0, i - 4):i + 1]):
                continue                       # 直前5分に取引の無い銘柄は、値段が古いので使わない
            fut = {"f5": c[i + 5] / c[i] - 1 if i + 5 < len(c) and c[i + 5] else None,
                   "f30": c[i + 30] / c[i] - 1 if i + 30 < len(c) and c[i + 30] else None,
                   "fc": closes[code] / c[i] - 1}
            rows.append((features_at(i, s, opens[code], prev_state.get(code)), fut))
        if len(rows) < 50:
            continue
        for hk, _ in HORIZONS:
            vals = [r[1][hk] for r in rows if r[1][hk] is not None]
            if vals:
                tod.setdefault(str(t), {})[hk] = sum(vals) / len(vals) * 100
        for fk, _ in FEATURES:
            for hk, _ in HORIZONS:
                pts = [(r[0].get(fk), r[1][hk]) for r in rows if r[0].get(fk) is not None and r[1][hk] is not None]
                if len(pts) < 50:
                    continue
                pts.sort(key=lambda x: x[0])
                mean = sum(y for _, y in pts) / len(pts)
                n = len(pts)
                a = acc[fk][hk]
                for q in range(Q):
                    part = pts[q * n // Q:(q + 1) * n // Q]
                    a[0][q] += (sum(y for _, y in part) / len(part) - mean) * 100
                a[1] += 1
    stats = {fk: {hk: [x / a[1] for x in a[0]] for hk, a in hs.items() if a[1]} for fk, hs in acc.items()}
    prev_close = {k: v["close"] for k, v in prev_state.items()}
    state = {}
    for code, vv in value.items():
        if _is_etf(code) or vv < MIN_VALUE:
            continue
        cl = lastc.get(code)
        state[code] = dict(value=vv, close=cl,
                           ret=cl / prev_close[code] - 1 if cl and prev_close.get(code) else None)
    return dict(stats=stats, tod=tod, n=len(ser)), state


def _stat(xs: list[float]) -> dict:
    n = len(xs)
    if n < 2:
        return dict(n=n, avg=None, t=None)
    mu = sum(xs) / n
    sd = math.sqrt(sum((x - mu) ** 2 for x in xs) / (n - 1))
    return dict(n=n, avg=round(mu, 4), t=round(mu / (sd / math.sqrt(n)), 2) if sd > 0 else None)


def analyze(days: dict, cost: float = 0.1) -> dict:
    """日ごとの結果をまとめる。days = {日付: day_stats の結果}"""
    order = sorted(days)
    mid = order[len(order) // 2] if order else ""
    rows = []
    for fk, fname in FEATURES:
        for hk, hname in HORIZONS:
            per = [(d, days[d]["stats"].get(fk, {}).get(hk)) for d in order]
            per = [(d, x) for d, x in per if x]
            if len(per) < 20:
                continue
            spread = [x[Q - 1] - x[0] for _, x in per]
            a = _stat(spread)
            first = _stat([x[Q - 1] - x[0] for d, x in per if d < mid])
            second = _stat([x[Q - 1] - x[0] for d, x in per if d >= mid])
            quint = [round(sum(x[q] for _, x in per) / len(per), 4) for q in range(Q)]
            best = max(range(Q), key=lambda q: quint[q])
            best_s = _stat([x[best] for _, x in per])
            same = first["avg"] is not None and second["avg"] is not None and first["avg"] * second["avg"] > 0
            strong = same and a["t"] is not None and abs(a["t"]) >= 3
            rows.append(dict(feature=fk, name=fname, horizon=hk, hname=hname, quint=quint, spread=a, first=first,
                             second=second, best=best + 1, best_avg=best_s, same=same, strong=strong,
                             over_cost=strong and quint[best] > cost))
    rows.sort(key=lambda r: -abs(r["spread"]["t"] or 0))
    tod = []
    for t in TIMES:
        for hk, hname in HORIZONS:
            xs = [days[d]["tod"].get(str(t), {}).get(hk) for d in order]
            pts = [(d, x) for d, x in zip(order, xs) if x is not None]
            if len(pts) < 20:
                continue
            a = _stat([x for _, x in pts])
            f1 = _stat([x for d, x in pts if d < mid])
            f2 = _stat([x for d, x in pts if d >= mid])
            tod.append(dict(time=f"{t // 60}:{t % 60:02d}", horizon=hk, hname=hname, all=a, first=f1, second=f2,
                            same=f1["avg"] is not None and f2["avg"] is not None and f1["avg"] * f2["avg"] > 0))
    return dict(rows=rows, tod=tod, half=[order[0] if order else "", mid, order[-1] if order else ""],
                days=len(order), tests=len(rows))


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    d_from, d_to = p.get("from") or "0000", p.get("to") or "9999"
    cost = float(p.get("cost", 0.1))
    progress("S3にある日付を調べています")
    every = available_days("minute")
    sel = [d for d in every if d_from <= d <= d_to]
    if len(sel) < 21:
        return dict(title="規則性さがし", error="日数が足りません（21日以上にしてください）")
    cache = s3_dir(cfg.data_dir) / "scan"
    cache.mkdir(parents=True, exist_ok=True)
    pos = {d: k for k, d in enumerate(every)}
    start = max(0, pos[sel[0]] - 1)              # 前の日の売買代金で銘柄を選ぶので、1日前から
    state, out, failed = None, {}, []
    for k, day in enumerate(every[start:pos[sel[-1]] + 1]):
        path = cache / f"{day}.json"
        got = None
        if path.exists():
            try:
                got = json.loads(path.read_text(encoding="utf-8"))
                if got.get("v") != VERSION or (state is not None and got.get("stats") is None):
                    got = None
            except (OSError, ValueError):
                got = None
        if got is None:
            progress(f"{day} を読んでいます（{k + 1}/{pos[sel[-1]] - start + 1}日。初めての日は1日1〜2分。"
                     f"途中で止めても、読んだ日は次から速い）")
            try:
                value, lastc, bars = read_day(cfg.data_dir, day, set(state) if state is not None else set())
            except Exception as e:
                failed.append(f"{day}（{e}）")
                state = None
                continue
            if state is None:
                st = {c: dict(value=v, close=lastc.get(c), ret=None) for c, v in value.items()
                      if not _is_etf(c) and v >= MIN_VALUE}
                got = dict(v=VERSION, stats=None, state=st)        # 最初の日は、次の日の銘柄を選ぶためだけに使う
            else:
                res, st = day_stats(value, lastc, bars, state)
                got = dict(v=VERSION, state=st, **res)
            path.write_text(json.dumps(got, separators=(",", ":")), encoding="utf-8")
        if got.get("stats") is not None and day in sel:
            out[day] = got
        state = got["state"]
    if len(out) < 20:
        return dict(title="規則性さがし", error="計算できた日が足りません：" + "／".join(failed[:5]))
    res = analyze(out, cost)
    res.update(title=f"規則性さがし {min(out)}〜{max(out)}（{len(out)}日）", failed=failed[:20], cost=cost,
               min_value=MIN_VALUE, stocks=round(sum(x.get("n", 0) for x in out.values()) / len(out)))
    return res
