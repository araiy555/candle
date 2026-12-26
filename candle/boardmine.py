"""板の小さな偏りさがし（研究専用）。⑥

S3 の板（2026年6月・1秒ごと）と歩み値で、①〜⑤と同じやり方をする。
  - 30秒おきに、その時点までの板・歩み値・値段から条件を作る（1つ、または2つの組み合わせ）
  - アルゴの予想の形（分・継・支・周・撤・往・終・抜・鈍・底）と、ストップ狩りの形も条件にする
      狩 下抜けのダマシ：直前30分の安値を、売りの大商いで割ったのに、60秒以内に安値の上へ戻った（→ 買い）
      狩 上抜けのダマシ：直前30分の高値を、買いの大商いで抜いたのに、60秒以内に高値の下へ戻った（→ 売り）
      割 下抜け（戻らない）／抜 上抜け（戻らない）：割ったまま・抜けたまま60秒たった
  - 条件ごとに、買い・売り × 1分・5分・10分持つ、の成績を出す
  - 売買の値段は、次の1秒の気配で成行（買いは売り気配で買い、買い気配で売る。売りはその逆）。スプレッドは全部払う
  - 前半の日だけで選び（費用を引いてプラス・t 2.5以上）、後半の日でそのまま試す。t は日ごとにまとめて出す
"""
from __future__ import annotations

import gzip
import json
import math
import os
import time

from .boardread import AUCTION, END, _mid, series
from .trade import tick_size

VERSION = 2          # 2: 直前60秒に約定が無い時（特別気配・売買停止など、気配で売買できない時）は入らない・出られない売買は数えない
STEP = 30
HS = (60, 300, 600)
WARM = 300
TOP = 50
WORKERS = 2
MIN_N, MIN_T = 300, 2.5

FEATS = {
    "imb1": "1段目の板の偏り（買い板÷合計）",
    "imb5": "5段目までの板の偏り（買い板÷合計）",
    "flow": "直前1分の約定のうち買いの割合",
    "vol": "直前1分の出来高（その日のそれまでの平均とくらべ）",
    "r60": "直前1分の値動き",
    "r300": "直前5分の値動き",
    "spr": "スプレッド",
    "vwap": "VWAPからの離れ",
    "pos": "直前30分の高値・安値の中の位置",
    "tod": "時間帯",
    "dbid": "買い板（5段目まで）の30秒の増減",
    "dask": "売り板（5段目まで）の30秒の増減",
}
BINS = {
    "imb1": ["〜20%", "20〜40%", "40〜60%", "60〜80%", "80%〜"],
    "imb5": ["〜20%", "20〜40%", "40〜60%", "60〜80%", "80%〜"],
    "flow": ["〜20%", "20〜40%", "40〜60%", "60〜80%", "80%〜", "約定なし"],
    "vol": ["半分未満", "半分〜1倍", "1〜2倍", "2〜4倍", "4倍以上"],
    "r60": ["3ティック以上下げ", "1〜2ティック下げ", "動かず", "1〜2ティック上げ", "3ティック以上上げ"],
    "r300": ["6ティック以上下げ", "2〜5ティック下げ", "±1ティック", "2〜5ティック上げ", "6ティック以上上げ"],
    "spr": ["1ティック", "2ティック", "3ティック以上"],
    "vwap": ["−1%より下", "−1〜−0.3%", "±0.3%", "+0.3〜+1%", "+1%より上"],
    "pos": ["下の2割", "2〜4割", "4〜6割", "6〜8割", "上の2割"],
    "tod": ["9:05〜9:30", "9:30〜10:30", "10:30〜11:30", "12:30〜14:00", "14:00〜15:20"],
    "dbid": ["3割以上減った", "変わらず", "3割以上増えた"],
    "dask": ["3割以上減った", "変わらず", "3割以上増えた"],
}
EVENTS = {
    "split": "分 分割執行", "refill": "継 売りの継続補充", "hold": "支 大口の買いが値段を守る（隠れた買い）",
    "period": "周 一定間隔の執行", "pull": "撤 板が急に消えた", "mm": "往 狭い範囲の往復",
    "c_support_end": "終 支えの終わり", "c_cap_end": "抜 重しの終わり", "c_buy_stop": "鈍 買いの勢いが止まった",
    "c_sell_stop": "底 売りの勢いが止まった",
    "hunt_low": "狩 下抜けのダマシ（安値を割ってすぐ戻った）", "hunt_high": "狩 上抜けのダマシ（高値を抜いてすぐ戻った）",
    "break_low": "割 下抜け（戻らない）", "break_high": "抜 上抜け（戻らない）",
}


def _cut(v, edges):
    for i, e in enumerate(edges):
        if v < e:
            return i
    return len(edges)


def _features(rows, k, ctx) -> dict:
    r = rows[k]
    m = _mid(r)
    tick = tick_size(m)
    f = {}
    if r["bq1"] + r["aq1"] > 0:
        f["imb1"] = _cut(r["bq1"] / (r["bq1"] + r["aq1"]), (0.2, 0.4, 0.6, 0.8))
    if r["bq5"] + r["aq5"] > 0:
        f["imb5"] = _cut(r["bq5"] / (r["bq5"] + r["aq5"]), (0.2, 0.4, 0.6, 0.8))
    b60, s60 = ctx["buy60"], ctx["sell60"]
    f["flow"] = 5 if b60 + s60 == 0 else _cut(b60 / (b60 + s60), (0.2, 0.4, 0.6, 0.8))
    if ctx["avg60"] > 0:
        f["vol"] = _cut((b60 + s60) / ctx["avg60"], (0.5, 1, 2, 4))
    m60, m300 = _mid(rows[k - 60]), _mid(rows[k - 300])
    if m60:
        d = round((m - m60) / tick)
        f["r60"] = 0 if d <= -3 else 1 if d < 0 else 2 if d == 0 else 3 if d < 3 else 4
    if m300:
        d = round((m - m300) / tick)
        f["r300"] = 0 if d <= -6 else 1 if d <= -2 else 2 if d <= 1 else 3 if d <= 5 else 4
    sp = round((r["ask"] - r["bid"]) / tick)
    f["spr"] = 0 if sp <= 1 else 1 if sp == 2 else 2
    if ctx["vwap"]:
        f["vwap"] = _cut(m / ctx["vwap"] - 1, (-0.01, -0.003, 0.003, 0.01))
    lo, hi = ctx["lo30"], ctx["hi30"]
    if lo and hi and hi > lo:
        f["pos"] = min(4, _cut((m - lo) / (hi - lo), (0.2, 0.4, 0.6, 0.8)))
    t = r["t"]
    f["tod"] = _cut(t, (9 * 3600 + 1800, 10 * 3600 + 1800, 11 * 3600 + 1800, 14 * 3600))
    r30 = rows[k - 30]
    for key, now, was in (("dbid", r["bq5"], r30["bq5"]), ("dask", r["aq5"], r30["aq5"])):
        if was > 0:
            x = now / was
            f[key] = 0 if x < 0.7 else 2 if x > 1.3 else 1
    return f


def _rets(rows, k, live=None):
    """次の1秒の気配で入り、h 秒後の気配で出る。[(買いで, 売りで, 仲値で) × HS]。どれか取れなければ None。
    live（秒ごとに、直前60秒に約定があったか）を渡すと、入る時・出る時に約定が無い売買は数えない
    （特別気配・売買停止の気配は、そこで売買できないため）。"""
    if live is not None and not live[k]:
        return None
    e = rows[k + 1] if k + 1 < len(rows) else None
    if not e or not (e["ask"] > 0 and e["bid"] > 0 and e["ask"] >= e["bid"]):
        return None
    me = (e["ask"] + e["bid"]) / 2
    out = []
    for h in HS:
        j = k + 1 + h
        if j >= len(rows) or rows[j]["t"] >= AUCTION:
            return None
        x = rows[j]
        if not (x["ask"] > 0 and x["bid"] > 0 and x["ask"] >= x["bid"]):
            return None
        if live is not None and not live[j]:
            return None
        out.append(((x["bid"] - e["ask"]) / e["ask"], (e["bid"] - x["ask"]) / e["bid"], (x["ask"] + x["bid"]) / 2 / me - 1))
    return out


def _roll(vals, a, b, mx=False):
    """k ごとに vals[k-a : k-b] の（0より大きい値の）最小（mx=True なら最大）。無ければ None。"""
    from collections import deque
    dq, out = deque(), []
    for k in range(len(vals)):
        j = k - b
        if j >= 0 and vals[j] > 0:
            v = vals[j]
            while dq and (vals[dq[-1]] <= v if mx else vals[dq[-1]] >= v):
                dq.pop()
            dq.append(j)
        while dq and dq[0] < k - a:
            dq.popleft()
        out.append(vals[dq[0]] if dq else None)
    return out


def hunts(rows, avg60_at) -> list[tuple[int, str]]:
    """ストップ狩りの形。[(k, kind)]。その時点までのデータだけで決める。"""
    out, last = [], {}
    n = len(rows)
    los = _roll([x["bid"] for x in rows], 1800, 61)
    his = _roll([x["ask"] for x in rows], 1800, 61, mx=True)
    for k in range(1800, n):
        if rows[k]["t"] > END or k % 5:
            continue
        r = rows[k]
        if not (r["bid"] > 0 and r["ask"] > 0):
            continue
        lo, hi = los[k], his[k]
        if not lo or not hi:
            continue
        tick = tick_size(r["bid"])
        rec = rows[k - 60:k + 1]
        a60 = avg60_at(k)
        if a60 <= 0:
            continue
        sell60, buy60 = sum(x["sell"] for x in rec), sum(x["buy"] for x in rec)
        broke_lo = any(0 < x["bid"] <= lo - tick for x in rec[:-1])
        broke_hi = any(x["ask"] >= hi + tick for x in rec[:-1])
        found = []
        if broke_lo and sell60 >= 3 * a60 and rows[k - 60]["bid"] >= lo:
            found.append("hunt_low" if r["bid"] >= lo else None)
        if broke_hi and buy60 >= 3 * a60 and 0 < rows[k - 60]["ask"] <= hi:
            found.append("hunt_high" if r["ask"] <= hi else None)
        # 60秒前に割った（抜けた）ばかりで、いまも割れたまま（抜けたまま）
        r60 = rows[k - 60]
        if 0 < r60["bid"] <= lo - tick and rows[k - 61]["bid"] > lo - tick and all(0 < x["bid"] < lo for x in rec):
            found.append("break_low")
        if r60["ask"] >= hi + tick and 0 < rows[k - 61]["ask"] < hi + tick and all(x["ask"] > hi for x in rec):
            found.append("break_high")
        for kind in found:
            if kind and k - last.get(kind, -10 ** 9) >= 300:
                last[kind] = k
                out.append((k, kind))
    return out


def _add(acc, key, rr):
    a = acc.get(key)
    if a is None:
        a = acc[key] = [0] + [0.0] * (3 * len(HS))
    a[0] += 1
    for i, (lg, sh, md) in enumerate(rr):
        a[1 + 3 * i] += lg
        a[2 + 3 * i] += sh
        a[3 + 3 * i] += md


def scan(board, trades, acc: dict, spread: list) -> None:
    """1銘柄・1日。acc（条件 → 合計）に足す。spread には入るときのスプレッド（%）を足す。"""
    from .algoread import detect
    sess = series(board, trades)
    cum = cum_pv = cum_v = 0.0
    elapsed = 0
    avg = []                # 全体の通し番号ごとの、それまでの1分あたりの出来高
    for rows in sess:
        for x in rows:
            cum += x["buy"] + x["sell"]
            elapsed += 1
            avg.append(cum / elapsed * 60)
    # アルゴの予想の形（algoread と同じ判定）。その時刻の秒 → 形
    evs: dict = {}
    for e in detect(board, trades):
        evs.setdefault(int(e["t"]), set()).add(e["kind"])
    base = 0
    for rows in sess:
        n = len(rows)
        cb, cs = [0.0], [0.0]
        for x in rows:
            cb.append(cb[-1] + x["buy"])
            cs.append(cs[-1] + x["sell"])
        hk = {}
        for k, kind in hunts(rows, lambda k, b=base: avg[b + k]):
            hk.setdefault(k, set()).add(kind)
        live = [cb[k + 1] - cb[max(0, k - 59)] + cs[k + 1] - cs[max(0, k - 59)] > 0 for k in range(n)]
        mids = [_mid(x) or 0.0 for x in rows]
        lo30s, hi30s = _roll(mids, 1800, 0), _roll(mids, 1800, 0, mx=True)
        for k in range(n):
            x = rows[k]
            cum_pv += x["pv"]
            cum_v += x["vol"]
            r = x
            tagged = evs.get(r["t"], set()) | hk.get(k, set())
            sample = k >= WARM and r["t"] <= END and r["t"] % STEP == 0
            if not tagged and not sample:
                continue
            if k < 60 or r["t"] > END or not _mid(r):
                continue
            rr = _rets(rows, k, live)
            if rr is None:
                continue
            for kind in tagged:
                _add(acc, "ev:" + kind, rr)
            if not sample:
                continue
            m = _mid(r)
            lo30, hi30 = lo30s[k], hi30s[k]
            ctx = dict(buy60=cb[k + 1] - cb[k - 59], sell60=cs[k + 1] - cs[k - 59], avg60=avg[base + k],
                       vwap=cum_pv / cum_v if cum_v else None, lo30=lo30, hi30=hi30)
            f = _features(rows, k, ctx)
            spread.append((r["ask"] - r["bid"]) / m * 100)
            items = sorted(f.items())
            for i, (a, va) in enumerate(items):
                _add(acc, f"{a}={va}", rr)
                for b, vb in items[i + 1:]:
                    _add(acc, f"{a}={va}&{b}={vb}", rr)
        base += n


def name_of(key: str) -> str:
    if key.startswith("ev:"):
        return EVENTS.get(key[3:], key[3:])
    parts = []
    for c in key.split("&"):
        a, v = c.split("=")
        parts.append(f"{FEATS[a]}が{BINS[a][int(v)]}")
    return "・".join(parts)


def _work(args) -> str:
    data_dir, day, top, path = args
    try:
        from .boardsim import load_board, load_trades
        from .s3lab import top_symbols
        codes = [c for c in top_symbols(data_dir, day) if len(c) == 4][:top]
        boards = load_board(data_dir, day, codes)
        trades = load_trades(data_dir, day, [c for c in codes if boards.get(c)])
        acc, spread, used = {}, [], 0
        for c in codes:
            b, t = boards.pop(c, None), trades.pop(c, None)
            if not b or not t:
                continue
            scan(b, t, acc, spread)
            used += 1
        tmp = path + ".part"
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(dict(v=VERSION, top=top, used=used, acc=acc,
                           spread=sum(spread) / len(spread) if spread else None), f)
        os.replace(tmp, path)
        return ""
    except Exception as e:
        return f"{type(e).__name__}: {e}"


def _load(path, top):
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            g = json.load(f)
        return g if g.get("v") == VERSION and g.get("top") == top else None
    except (OSError, ValueError, EOFError):
        return None


def _stat(daymeans: list[tuple[float, int]]) -> dict:
    """日ごとの (平均, 件数) から。t は日ごとの平均のばらつきで出す。"""
    xs = [m for m, n in daymeans if n]
    nn = sum(n for _m, n in daymeans)
    if not xs:
        return dict(n=0, days=0)
    tot = sum(m * n for m, n in daymeans) / nn
    mu = sum(xs) / len(xs)
    sd = math.sqrt(sum((v - mu) ** 2 for v in xs) / (len(xs) - 1)) if len(xs) > 1 else 0
    return dict(n=nn, days=len(xs), avg=round(tot * 100, 4), t=round(mu / (sd / math.sqrt(len(xs))), 2) if sd else None,
                up=sum(1 for v in xs if v > 0))


def evaluate(per_day: dict, days: list[str]) -> dict:
    """per_day：日 → acc。前半で選び、後半で試す。"""
    mid = len(days) // 2
    halves = (days[:mid], days[mid:])
    keys = set()
    for d in days:
        keys |= set(per_day[d])

    def series_of(key, side, hi, ds, mid_px=False):
        col = 1 + 3 * hi + (2 if mid_px else 0 if side > 0 else 1)
        out = []
        for d in ds:
            a = per_day[d].get(key)
            if a and a[0]:
                v = a[col] / a[0]
                out.append((v * (side if mid_px else 1), a[0]))
        return out
    picked, events = [], []
    for key in keys:
        for side in (1, -1):
            for hi, h in enumerate(HS):
                s1 = _stat(series_of(key, side, hi, halves[0]))
                ev = key.startswith("ev:")
                if not ev and (s1.get("n", 0) < MIN_N or (s1.get("avg") or 0) <= 0 or (s1.get("t") or 0) < MIN_T
                               or s1["days"] < max(3, len(halves[0]) * 0.6)):
                    continue
                row = dict(key=key, name=name_of(key), side=side, hold=h, first=s1,
                           second=_stat(series_of(key, side, hi, halves[1])),
                           first_mid=_stat(series_of(key, side, hi, halves[0], True)),
                           second_mid=_stat(series_of(key, side, hi, halves[1], True)))
                if ev:
                    events.append(row)
                ok = s1.get("n", 0) >= (30 if ev else MIN_N) and (s1.get("avg") or 0) > 0 and (s1.get("t") or 0) >= MIN_T \
                    and s1["days"] >= max(3, len(halves[0]) * 0.6)
                if ok:
                    picked.append(row)
    picked.sort(key=lambda r: -(r["first"].get("t") or 0))
    # 選んだものを全部まとめて後半に回す（日ごと：選んだパターンのその日の平均の平均）
    book = []
    for d in halves[1]:
        vs = []
        for r in picked:
            s = series_of(r["key"], r["side"], HS.index(r["hold"]), [d])
            if s:
                vs.append(s[0][0])
        if vs:
            book.append((sum(vs) / len(vs), len(vs)))
    second_pos = sum(1 for r in picked if (r["second"].get("avg") or 0) > 0)
    events.sort(key=lambda r: (r["key"], -r["side"], r["hold"]))
    n_tested = len(keys) * 2 * len(HS)
    return dict(picked=picked[:80], n_picked=len(picked), n_tested=n_tested,
                second_pos=second_pos, book=_stat(book), book_days=len(book), events=events, half=[days[0], days[mid], days[-1]])


def _parallel(jobs, workers):
    if workers <= 1:
        for a in jobs:
            yield a[1], _work(a)
        return
    from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
    with ProcessPoolExecutor(max_workers=workers) as ex:
        run_, it = {}, iter(jobs)
        while True:
            while len(run_) < workers:
                a = next(it, None)
                if a is None:
                    break
                run_[ex.submit(_work, a)] = a[1]
            if not run_:
                return
            fin, _ = wait(run_, return_when=FIRST_COMPLETED)
            for fu in fin:
                d = run_.pop(fu)
                try:
                    yield d, fu.result()
                except Exception as e:
                    yield d, f"{type(e).__name__}: {e}"


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    from .boardsim import days as board_days
    from .s3lab import s3_dir
    top = max(5, min(100, int(p.get("top", TOP) or TOP)))
    workers = max(1, int(p.get("workers", WORKERS)))
    progress("板データのある日を確かめています")
    days = sorted(board_days(cfg.data_dir))
    if len(days) < 6:
        return dict(error=f"板データの日が足りません（{len(days)}日）")
    cache = s3_dir(cfg.data_dir) / "boardmine"
    cache.mkdir(parents=True, exist_ok=True)
    need = [d for d in days if _load(str(cache / f"{d}.json.gz"), top) is None]
    progress(f"読み終わっている日：{len(days) - len(need)}/{len(days)}日。残り {len(need)}日を S3 から読みます（1日 数分〜十数分）")
    t0, done = time.time(), 0
    jobs = ((str(cfg.data_dir), d, top, str(cache / f"{d}.json.gz")) for d in need)
    for d, err in _parallel(jobs, workers):
        done += 1
        left = (time.time() - t0) / done * (len(need) - done) / 60
        progress(f"{d} を調べました（{done}/{len(need)}日・残り約{left:.0f}分）" if not err else f"{d} を読めませんでした（{err}）")
    per_day, used, spreads = {}, 0, []
    for d in days:
        g = _load(str(cache / f"{d}.json.gz"), top)
        if g:
            per_day[d] = g["acc"]
            used = max(used, g.get("used", 0))
            if g.get("spread"):
                spreads.append(g["spread"])
    ds = sorted(per_day)
    if len(ds) < 6:
        return dict(error=f"読めた日が足りません（{len(ds)}日）")
    progress("前半で選んで、後半で試しています")
    res = evaluate(per_day, ds)
    return dict(res, title=f"板の小さな偏りさがし {ds[0]}〜{ds[-1]}（{len(ds)}日・1日 上位{top}銘柄）", days=len(ds), top=top,
                spread=round(sum(spreads) / len(spreads), 4) if spreads else None, step=STEP, holds=list(HS))
