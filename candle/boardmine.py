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

VERSION = 4          # 3: 前の日までの売買代金で銘柄を選ぶ・小型株・寄り前の板・急変・30分と引けまで持つ
#                      4: 相場（TOPIX・小型株はグロース250）の上げ下げを引いた成績・売りは空売りできた株だけ
STEP = 30
HS = (60, 300, 600, 1800, 0)           # 持つ秒数。0 は引けまで（引けの板寄せの値段で閉じる）
WARM = 300
WORKERS = 2
MIN_T = 2.5
BANDS = ((0, 50, "売買代金の上位1〜50位"), (50, 300, "売買代金の上位51〜300位"), (300, 1000, "売買代金の上位301〜1000位"))
MIN_TV = 1e8                          # 前の20日の平均売買代金が1億円以上
MIN_N = dict(b=300, p=200, j=100)
W = 7                                 # 持ち方ごと：[件数, 買い, 仲値, 買い−相場, 売りの件数, 売り, 売り＋相場]
INDEX = ("1306", "2516")              # 相場：TOPIX（1306）・小型株はグロース250（2516）
JUMP_VOL, JUMP_MOVE, JUMP_GAP = 10, 0.02, 1800    # 急変：直前1分の出来高がその日の平均の10倍以上・1分で2%以上動いた・同じ向きは30分あける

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


PFEATS = {
    "gap": "寄り前の気配の窓（前の日の終値から）",
    "imb": "寄り前の板の偏り（10段目まで・買い板÷合計）",
    "mkt": "寄り前の成行の偏り（成行の買い÷合計）",
    "net": "寄り前の成行の差（買い−売り・前の20日の1日の売買代金とくらべ）",
    "dimb": "寄り前の板の偏りの10分の変化（8:50→8:59:50）",
    "dbook": "寄り前の板の厚さの10分の変化",
    "band": "銘柄の大きさ",
    "disc": "開示",
}
PBINS = {
    "gap": ["−3%より下", "−3〜−1%", "±1%", "+1〜+3%", "+3〜+6%", "+6%より上"],
    "imb": ["〜20%", "20〜40%", "40〜60%", "60〜80%", "80%〜"],
    "mkt": ["〜20%", "20〜40%", "40〜60%", "60〜80%", "80%〜", "成行なし"],
    "net": ["−1%より売り", "−1〜−0.2%", "±0.2%", "+0.2〜+1%", "+1%より買い"],
    "dimb": ["買いが減った（10ポイント以上）", "変わらず", "買いが増えた（10ポイント以上）"],
    "dbook": ["3割以上減った", "変わらず", "3割以上増えた"],
    "band": [x[2] for x in BANDS],
    "disc": ["開示なし", "前の日に良い開示", "前の日に悪い開示", "前の日にその他の開示", "その日に開示（時刻は不明）"],
}
JFEATS = {
    "d": "急変の向き",
    "size": "1分の動きの大きさ",
    "first": "その日の急変",
    "imb5": "急変のときの板の偏り（5段目まで）",
    "flow": "急変のときの直前10秒の約定の買いの割合",
    "tod": "時間帯",
    "day": "その日の値動き（前の日の終値から）",
    "lim": "値幅制限（ストップ高・安）まで",
    "band": "銘柄の大きさ",
    "disc": "開示",
}
JBINS = {
    "d": ["急に上げた", "急に下げた"],
    "size": ["2〜4%", "4〜7%", "7%以上"],
    "first": ["その日はじめて", "2回目より後"],
    "imb5": ["売り板が厚い（買い40%未満）", "40〜60%", "買い板が厚い（買い60%以上）"],
    "flow": ["売りが多い（買い40%未満）", "40〜60%", "買いが多い（買い60%以上）", "約定なし"],
    "tod": BINS["tod"],
    "day": ["−5%より下", "−5〜0%", "0〜+5%", "+5〜+10%", "+10%より上"],
    "lim": ["3%より近い", "3%より遠い"],
    "band": PBINS["band"],
    "disc": PBINS["disc"],
}


def _ok(x) -> bool:
    return x["ask"] > 0 and x["bid"] > 0 and x["ask"] >= x["bid"]


def _rets(rows, k, live=None, close=None, hedge=None):
    """次の1秒の気配で入り、h 秒後の気配で出る。HS ごとに (買いで, 売りで, 仲値で)。取れない持ち方は None。
    h=0 は引けまで（引けの値段 close で閉じる）。入れなければ None。
    live（秒ごとに、直前60秒に約定があったか）を渡すと、入る時・出る時に約定が無い売買は数えない
    （特別気配・売買停止の気配は、そこで売買できないため）。
    hedge(入った秒, 出た秒 か None＝引け) は同じ間の相場の上げ下げ。持ち方ごとに (買いで, 売りで, 仲値で, 相場)。"""
    if live is not None and not live[k]:
        return None
    e = rows[k + 1] if k + 1 < len(rows) else None
    if not e or not _ok(e):
        return None
    me = (e["ask"] + e["bid"]) / 2
    out = []
    for h in HS:
        if h == 0:
            out.append(((close - e["ask"]) / e["ask"], (e["bid"] - close) / e["bid"], close / me - 1,
                        hedge(e["t"], None) if hedge else 0.0) if close else None)
            continue
        j = k + 1 + h
        if j >= len(rows) or rows[j]["t"] >= AUCTION:
            out.append(None)
            continue
        x = rows[j]
        if not _ok(x) or (live is not None and not live[j]):
            out.append(None)
            continue
        out.append(((x["bid"] - e["ask"]) / e["ask"], (e["bid"] - x["ask"]) / e["bid"], (x["ask"] + x["bid"]) / 2 / me - 1,
                    hedge(e["t"], x["t"]) if hedge else 0.0))
    return out if any(out) else None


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


def _add(acc, key, rr, short_ok=True):
    """acc[key] = 持ち方ごとに W 個の合計（W の説明のとおり）。short_ok が False なら売りは数えない（空売りできない株）。"""
    a = acc.get(key)
    if a is None:
        a = acc[key] = [0.0] * (W * len(HS))
    for i, x in enumerate(rr):
        if x is None:
            continue
        lg, sh, md, ir = x
        j = W * i
        a[j] += 1
        a[j + 1] += lg
        a[j + 2] += md
        a[j + 3] += lg - ir
        if short_ok:
            a[j + 4] += 1
            a[j + 5] += sh
            a[j + 6] += sh + ir


def _combos(acc, prefix, f, rr, base=None, short_ok=True):
    """1つ、2つの組み合わせ（base を渡すと、base は必ず入れて、残りの1つ・2つ）。"""
    items = sorted(f.items())
    if base:
        b = f"{base[0]}={base[1]}"
        _add(acc, prefix + b, rr, short_ok)
        items = [x for x in items if x[0] != base[0]]
        for i, (a, va) in enumerate(items):
            _add(acc, f"{prefix}{b}&{a}={va}", rr, short_ok)
            for c, vc in items[i + 1:]:
                _add(acc, f"{prefix}{b}&{a}={va}&{c}={vc}", rr, short_ok)
        return
    for i, (a, va) in enumerate(items):
        _add(acc, f"{prefix}{a}={va}", rr, short_ok)
        for c, vc in items[i + 1:]:
            _add(acc, f"{prefix}{a}={va}&{c}={vc}", rr, short_ok)


def close_price(trades) -> float | None:
    """引けの板寄せの値段（15:25より後の最後の約定）。"""
    for t, px, _q in reversed(trades):
        if t >= AUCTION:
            return px
        break
    return None


def scan(board, trades, acc: dict, spread: list, prefix: str = "b0|", meta: dict | None = None, hedge=None,
         full: bool = True) -> None:
    """1銘柄・1日。acc（条件 → 合計）に足す。spread には入るときのスプレッド（%）を足す。
    meta（前の日の終値 prev・銘柄の大きさ band・開示 disc）を渡すと、急変（j|）も調べる。"""
    from .algoread import detect
    from .mine import limit_of
    sess = series(board, trades)
    close = close_price(trades)
    cum = cum_pv = cum_v = 0.0
    elapsed = 0
    avg = []                # 全体の通し番号ごとの、それまでの1分あたりの出来高
    for rows in sess:
        for x in rows:
            cum += x["buy"] + x["sell"]
            elapsed += 1
            avg.append(cum / elapsed * 60)
    evs: dict = {}
    for e in (detect(board, trades) if full else ()):
        evs.setdefault(int(e["t"]), set()).add(e["kind"])
    prev = (meta or {}).get("prev")
    sok = meta is None or meta.get("short") is True       # 空売りできた株（その週に信用売り残があった）だけ、売りを数える
    lim = limit_of(prev) if prev else None
    jlast, jcount = {}, 0
    base = 0
    for rows in sess:
        n = len(rows)
        cb, cs = [0.0], [0.0]
        for x in rows:
            cb.append(cb[-1] + x["buy"])
            cs.append(cs[-1] + x["sell"])
        hk = {}
        for k, kind in (hunts(rows, lambda k, b=base: avg[b + k]) if full else ()):
            hk.setdefault(k, set()).add(kind)
        live = [cb[k + 1] - cb[max(0, k - 59)] + cs[k + 1] - cs[max(0, k - 59)] > 0 for k in range(n)]
        mids = [_mid(x) or 0.0 for x in rows]
        lo30s, hi30s = _roll(mids, 1800, 0), _roll(mids, 1800, 0, mx=True)
        for k in range(n):
            x = rows[k]
            cum_pv += x["pv"]
            cum_v += x["vol"]
            r = x
            if k < 60 or r["t"] > END or not mids[k]:
                continue
            # 急変（材料が出たらしい動き）：直前1分の出来高がその日の平均の10倍以上で、1分で2%以上動いた
            jump = None
            if full and meta is not None and base + k >= WARM and mids[k - 60] and avg[base + k] > 0:
                v60 = cb[k + 1] - cb[k - 59] + cs[k + 1] - cs[k - 59]
                mv = mids[k] / mids[k - 60] - 1
                if v60 >= JUMP_VOL * avg[base + k] and abs(mv) >= JUMP_MOVE:
                    d = 0 if mv > 0 else 1
                    if r["t"] - jlast.get(d, -10 ** 9) >= JUMP_GAP:
                        jlast[d] = r["t"]
                        jump = (d, mv)
            tagged = evs.get(r["t"], set()) | hk.get(k, set())
            sample = k >= WARM and r["t"] % STEP == 0
            if not tagged and not sample and not jump:
                continue
            rr = _rets(rows, k, live, close, hedge)
            if rr is None:
                continue
            for kind in tagged:
                _add(acc, prefix + "ev:" + kind, rr, sok)
            if jump:
                d, mv = jump
                m = mids[k]
                b10, s10 = cb[k + 1] - cb[k - 9], cs[k + 1] - cs[k - 9]
                f = dict(d=d, size=0 if abs(mv) < 0.04 else 1 if abs(mv) < 0.07 else 2, first=0 if jcount == 0 else 1,
                         flow=3 if b10 + s10 == 0 else _cut(b10 / (b10 + s10), (0.4, 0.6)),
                         tod=_cut(r["t"], (9 * 3600 + 1800, 10 * 3600 + 1800, 11 * 3600 + 1800, 14 * 3600)),
                         band=meta.get("band", 0), disc=meta.get("disc", 0))
                if r["bq5"] + r["aq5"] > 0:
                    f["imb5"] = _cut(r["bq5"] / (r["bq5"] + r["aq5"]), (0.4, 0.6))
                if prev:
                    f["day"] = _cut(m / prev - 1, (-0.05, 0, 0.05, 0.10))
                    edge = prev + lim if d == 0 else prev - lim
                    f["lim"] = 0 if abs(edge - m) / m < 0.03 else 1
                jcount += 1
                _combos(acc, "j|", f, rr, base=("d", d), short_ok=sok)
            if not sample:
                continue
            m = mids[k]
            ctx = dict(buy60=cb[k + 1] - cb[k - 59], sell60=cs[k + 1] - cs[k - 59], avg60=avg[base + k],
                       vwap=cum_pv / cum_v if cum_v else None, lo30=lo30s[k], hi30=hi30s[k])
            f = _features(rows, k, ctx)
            spread.append((r["ask"] - r["bid"]) / m * 100)
            if full:
                _combos(acc, prefix, f, rr, short_ok=sok)
            else:                                   # 速い版：VWAPからの離れと、それとの組み合わせだけ
                for a, va in f.items():
                    _add(acc, f"{prefix}{a}={va}", rr, sok)
                    if a != "vwap" and "vwap" in f:
                        x, y = sorted(((a, va), ("vwap", f["vwap"])))
                        _add(acc, f"{prefix}{x[0]}={x[1]}&{y[0]}={y[1]}", rr, sok)
        base += n


def preopen(board, trades, acc: dict, meta: dict, hedge=None) -> bool:
    """寄り前の板（8:59:50 の時点）で条件を作り、寄り付き（板寄せ）で成行で入る。出るのは寄ってから h 秒後の気配か引け。"""
    OPEN = 9 * 3600
    pre = [r for r in board if r[0] < OPEN]
    prev = meta.get("prev")
    if not pre or not prev or len(pre[-1]) < 11:
        return False
    s = next((r for r in reversed(pre) if r[0] <= OPEN - 10), None)
    s0 = next((r for r in reversed(pre) if r[0] <= OPEN - 600), None)
    first = next(((t, px) for t, px, _q in trades if t >= OPEN), None)
    if not s or not first or first[0] >= 11 * 3600 + 1800:
        return False
    t0, px0 = first
    sess = series(board, trades)
    rows = sess[0]
    cb = [0.0]
    for x in rows:
        cb.append(cb[-1] + x["buy"] + x["sell"])
    close = close_price(trades)
    rr = []
    for h in HS:
        if h == 0:
            rr.append(((close - px0) / px0, (px0 - close) / px0, close / px0 - 1,
                       hedge(t0, None) if hedge else 0.0) if close else None)
            continue
        j = int(t0) + h - OPEN
        if j >= len(rows) or rows[j]["t"] > END:
            rr.append(None)
            continue
        x = rows[j]
        if not _ok(x) or cb[j + 1] - cb[max(0, j - 59)] <= 0:
            rr.append(None)
            continue
        rr.append(((x["bid"] - px0) / px0, (px0 - x["ask"]) / px0, (x["ask"] + x["bid"]) / 2 / px0 - 1,
                   hedge(t0, x["t"]) if hedge else 0.0))
    if not any(rr):
        return False
    ask, bid = s[1], s[2]
    ind = (ask + bid) / 2 if ask > 0 and bid > 0 else ask or bid
    f = dict(band=meta.get("band", 0), disc=meta.get("disc", 0))
    if ind:
        g = ind / prev - 1
        if abs(g) < 0.5:
            f["gap"] = _cut(g, (-0.03, -0.01, 0.01, 0.03, 0.06))
    aq, bq, ms, mb = s[7], s[8], s[9], s[10]
    if aq + bq > 0:
        f["imb"] = _cut(bq / (aq + bq), (0.2, 0.4, 0.6, 0.8))
    f["mkt"] = 5 if ms + mb <= 0 else _cut(mb / (mb + ms), (0.2, 0.4, 0.6, 0.8))
    if meta.get("tv"):
        f["net"] = _cut((mb - ms) * prev / meta["tv"], (-0.01, -0.002, 0.002, 0.01))
    if s0 and s0[7] + s0[8] > 0 and aq + bq > 0:
        di = bq / (aq + bq) - s0[8] / (s0[7] + s0[8])
        f["dimb"] = 0 if di < -0.1 else 2 if di > 0.1 else 1
        x = (aq + bq) / (s0[7] + s0[8])
        f["dbook"] = 0 if x < 0.7 else 2 if x > 1.3 else 1
    _combos(acc, "p|", f, rr, short_ok=meta.get("short") is True)
    return True


def name_of(key: str) -> str:
    sec, _, rest = key.partition("|")
    if not rest:
        sec, rest = "b", key
    if rest.startswith("ev:"):
        return EVENTS.get(rest[3:], rest[3:])
    names, bins = (PFEATS, PBINS) if sec == "p" else (JFEATS, JBINS) if sec == "j" else (FEATS, BINS)
    parts = []
    for c in rest.split("&"):
        a, v = c.split("=")
        parts.append(JBINS["d"][int(v)] if sec == "j" and a == "d" else f"{names[a]}が{bins[a][int(v)]}")
    return "・".join(parts)


# --- 1日分を読む：その日の全部のグループの板と、全銘柄の歩み値を、銘柄ごとに取り出す（手元には残さない） ---------------

def _trades_day(data_dir, day: str, want: set) -> dict:
    """歩み値 {銘柄: 数字の並び（秒, 値段, 株数, 秒, …）}。_rows_of で1銘柄ずつ並びにする。"""
    from array import array
    from .boardsim import _download, _sec, sim_dir
    tmp = sim_dir(data_dir) / f"tick_{day}_wide.csv.gz"
    _download(f"tick/tick_trades/dt={day}/equities_trades_{day.replace('-', '')}.csv.gz", tmp)
    got: dict = {}
    try:
        with gzip.open(tmp, "rt", encoding="utf-8", newline="") as f:
            for line in f:
                c = line[:4]
                if c not in want or line[4:5] != ",":
                    continue
                p = line.split(",")
                try:
                    a = got.get(c)
                    if a is None:
                        a = got[c] = array("d")
                    a.extend((_sec(p[2]), float(p[4]), float(p[5])))
                except (ValueError, IndexError):
                    continue
    finally:
        tmp.unlink(missing_ok=True)
    return got


def _rows_of(a) -> list:
    """_trades_day の1銘柄分（数字の並び）を [[秒, 値段, 株数]…] に（使う時に1銘柄ずつ。メモリを食わないため）。"""
    if a is None or isinstance(a, list):
        return a
    rows = [[a[i], a[i + 1], a[i + 2]] for i in range(0, len(a), 3)]
    rows.sort(key=lambda x: x[0])
    return rows


def _boards_day(data_dir, day: str, want: set):
    """グループごとに板を取って、欲しい銘柄の板（[秒, 売り, 買い, 数量×6, 寄り前の成行売り, 成行買い]）を1つずつ返す。"""
    from .boardsim import PREFIX, _download, groups, sim_dir
    d = sim_dir(data_dir)
    gmap = groups(data_dir, day)
    by: dict = {}
    for c in want:
        if c in gmap:
            by.setdefault(gmap[c], []).append(c)
    for grp, cs in sorted(by.items()):
        tmp, cf = d / f"{day}_{grp}.wide.bin.gz", d / f"{day}_{grp}.codes"
        _download(f"{PREFIX}{day}_{grp}.bin.gz", tmp)
        if not cf.exists():
            _download(f"{PREFIX}{day}_{grp}.codes", cf)
        try:
            buf = gzip.decompress(tmp.read_bytes())
        finally:
            tmp.unlink(missing_ok=True)
        yield from decode(buf, cf.read_text(encoding="utf-8").split(), set(cs))
        del buf


def decode(buf: bytes, codes: list[str], want: set):
    """板のファイルの中身から、欲しい銘柄の板を1銘柄ずつ返す（全部を一度に持たない）。"""
    from array import array
    idx_of = {i: c for i, c in enumerate(codes) if c in want}
    u, f = memoryview(buf).cast("I"), memoryview(buf).cast("f")
    rows_of: dict = {}
    for r in range(len(u) // 20):
        c = idx_of.get(u[r * 20] & 0xFFFF)
        if c is not None:
            a = rows_of.get(c)
            if a is None:
                a = rows_of[c] = array("I")
            a.append(r)
    for c, ix in rows_of.items():
        out = []
        for r in ix:
            b = r * 20
            row = [8 * 3600 + (u[b] >> 16)] + [f[b + j] for j in range(1, 11)]
            if row[1] != row[1] or row[2] != row[2]:
                row[1] = row[2] = 0.0
            out.append([0.0 if v != v else v for v in row])
        out.sort(key=lambda x: x[0])
        yield c, out
    u.release()
    f.release()


def _work(args) -> str:
    data_dir, day, meta, path, full = args
    try:
        want = set(meta)
        trades = _trades_day(data_dir, day, want | set(INDEX))
        idx = {c: make_hedge(_rows_of(trades.pop(c, None))) for c in INDEX}
        idx = {c: h for c, h in idx.items() if h}
        acc, spread, used, npre = {}, {}, {}, 0
        for c, board in _boards_day(data_dir, day, want):
            t = _rows_of(trades.pop(c, None))
            if not board or not t:
                continue
            m = dict(meta[c])
            cp = close_price(t)
            if cp and m.get("close_adj") and m.get("prev"):
                k = cp / m["close_adj"]                  # 日足は株式分割を直した値段なので、実際の値段に合わせる
                if abs(k - 1) > 0.01:
                    m["prev"] *= k
            b = m["band"]
            sp = spread.setdefault(str(b), [])
            hg = (idx.get(INDEX[0]) if b == 0 else idx.get(INDEX[1])) or idx.get(INDEX[0])
            scan(board, t, acc, sp, prefix=f"b{b}|", meta=m, hedge=hg, full=full)
            npre += preopen(board, t, acc, m, hg)
            used[str(b)] = used.get(str(b), 0) + 1
        tmp = path + ".part"
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(dict(v=VERSION, used=used, pre=npre, acc=acc, index=sorted(idx),
                           spread={b: sum(v) / len(v) for b, v in spread.items() if v}), f)
        os.replace(tmp, path)
        return ""
    except Exception as e:
        return f"{type(e).__name__}: {e}"


def make_hedge(trades):
    """相場の歩み値から、(入った秒, 出た秒 か None＝引け) → その間の上げ下げ。歩み値が無ければ None。"""
    import bisect
    if not trades:
        return None
    ts, px = [x[0] for x in trades], [x[1] for x in trades]
    close = px[-1]

    def at(t):
        i = bisect.bisect_right(ts, t) - 1
        return px[i] if i >= 0 else None

    def f(t0, t1):
        p0 = at(t0)
        p1 = close if t1 is None else at(t1)
        return p1 / p0 - 1 if p0 and p1 else 0.0
    return f


def _load(path):
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            g = json.load(f)
        return g if g.get("v") == VERSION else None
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
    return dict(n=int(nn), days=len(xs), avg=round(tot * 100, 4), t=round(mu / (sd / math.sqrt(len(xs))), 2) if sd else None,
                up=sum(1 for v in xs if v > 0))


def evaluate(per_day: dict, days: list[str], prefix: str = "", min_n: int = 300) -> dict:
    """per_day：日 → acc。prefix の付いた条件だけ。前半で選び、後半で試す。"""
    mid = len(days) // 2
    halves = (days[:mid], days[mid:])
    keys = set()
    for d in days:
        keys |= {k for k in per_day[d] if k.startswith(prefix)}

    def series_of(key, side, hi, ds, mode="raw"):
        """日ごとの (平均, 件数)。mode：raw 成行・mid 仲値・hedge 相場の上げ下げを引いて。売りは空売りできた株だけ。"""
        j = W * hi
        out = []
        for d in ds:
            a = per_day[d].get(key)
            if not a:
                continue
            if side > 0:
                n = a[j]
                v = a[j + (1 if mode == "raw" else 2 if mode == "mid" else 3)] / n if n else None
            else:
                n = a[j + 4]
                v = (a[j + 5] if mode == "raw" else a[j + 6]) / n if n and mode != "mid" else (
                    -a[j + 2] / a[j] if n and a[j] else None)
            if n and v is not None:
                out.append((v, n))
        return out
    picked, events = [], []
    need_days = max(3, len(halves[0]) * 0.6)
    for key in keys:
        ev = key[len(prefix):].startswith("ev:")
        for side in (1, -1):
            for hi, h in enumerate(HS):
                s1 = _stat(series_of(key, side, hi, halves[0]))
                ok = s1.get("n", 0) >= (30 if ev else min_n) and (s1.get("avg") or 0) > 0 \
                    and (s1.get("t") or 0) >= MIN_T and s1["days"] >= need_days
                if not ev and not ok:
                    continue
                row = dict(key=key, name=name_of(key), side=side, hold=h, first=s1,
                           second=_stat(series_of(key, side, hi, halves[1])),
                           second_mid=_stat(series_of(key, side, hi, halves[1], "mid")),
                           first_h=_stat(series_of(key, side, hi, halves[0], "hedge")),
                           second_h=_stat(series_of(key, side, hi, halves[1], "hedge")))
                if ev:
                    events.append(row)
                if ok:
                    picked.append(row)
    picked.sort(key=lambda r: -(r["first"].get("t") or 0))
    def book_of(mode):
        out = []
        for d in halves[1]:
            vs = []
            for r in picked:
                s = series_of(r["key"], r["side"], HS.index(r["hold"]), [d], mode)
                if s:
                    vs.append(s[0][0])
            if vs:
                out.append((sum(vs) / len(vs), len(vs)))
        return out
    book = book_of("raw")
    second_pos = sum(1 for r in picked if (r["second"].get("avg") or 0) > 0)
    events.sort(key=lambda r: (r["key"], -r["side"], HS.index(r["hold"])))
    return dict(picked=picked[:60], n_picked=len(picked), n_tested=len(keys) * 2 * len(HS),
                second_pos=second_pos, second_pos_h=sum(1 for r in picked if (r["second_h"].get("avg") or 0) > 0),
                book=_stat(book), book_h=_stat(book_of("hedge")), book_days=len(book), events=events,
                half=[days[0], days[mid], days[-1]])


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


def universe(cal: list[str], data: dict, day: str, disc: dict) -> dict:
    """その日の銘柄（前の20日の平均売買代金の多い順）。{銘柄: {band, prev, tv, disc}}。その日のことは使わない。"""
    if day not in cal:
        return {}
    i = cal.index(day)
    if i < 21:
        return {}
    ranked = []
    for s, (_o, c, t) in data.items():
        if len(s) != 4:
            continue
        vs = [v for v in t[i - 20:i] if v == v]
        if len(vs) < 15 or not (c[i - 1] == c[i - 1] and c[i - 1] > 0):
            continue
        tv = sum(vs) / len(vs)
        if tv >= MIN_TV:
            ranked.append((tv, s, c[i - 1]))
    ranked.sort(reverse=True)
    out = {}
    for r, (tv, s, prev) in enumerate(ranked):
        band = next((b for b, (lo, hi, _n) in enumerate(BANDS) if lo <= r < hi), None)
        if band is None:
            break
        ca = data[s][1][i]
        out[s] = dict(band=band, prev=prev, tv=tv, disc=disc.get(s, {}).get(day, 0), close_adj=ca if ca == ca else None)
    return out


def disclosures(data_dir, cal: list[str], days: list[str], codes, progress) -> tuple[dict, str]:
    """{銘柄: {板の日: 0〜4}}。1 前の日に良い開示・2 悪い開示・3 その他・4 その日に開示（時刻は不明）。"""
    from .minedaily import disclosure_events
    raw, _revs, note = disclosure_events(data_dir, cal, codes, progress)
    out: dict = {}
    for s, per in raw.items():
        for day in days:
            if day not in cal:
                continue
            i = cal.index(day)
            v = 0
            if per.get(i):
                labs = per[i]
                v = 1 if "良い開示" in labs else 2 if "悪い開示" in labs else 3
            elif per.get(i + 1):
                v = 4
            if v:
                out.setdefault(s, {})[day] = v
    return out, note


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    from .boardsim import days as board_days
    from .reversal import load_all
    from .s3lab import s3_dir
    workers = max(1, int(p.get("workers", WORKERS)))
    full = not p.get("quick")
    name = "" if full else ".quick"
    progress("板データのある日を確かめています")
    days = sorted(board_days(cfg.data_dir))
    if len(days) < 6:
        return dict(error=f"板データの日が足りません（{len(days)}日）")
    cache = s3_dir(cfg.data_dir) / "boardmine"
    cache.mkdir(parents=True, exist_ok=True)
    need = [d for d in days if _load(str(cache / f"{d}{name}.json.gz")) is None]
    notes = []
    if need:
        progress("日足（前の日の終値・売買代金）を読んでいます")
        cal, data, _bench, _fixed = load_all(cfg.data_dir, progress)
        disc, note = disclosures(cfg.data_dir, cal, days, list(data), progress)
        notes.append(note)
        metas = {d: universe(cal, data, d, disc) for d in need}
        del data
        try:
            from .fundamental import sync_files
            from .gapmin import short_table, shortable
            sync_files(cfg.data_dir, progress)
            tab = short_table(cfg.data_dir, sorted({c for m in metas.values() for c in m}))
            for d, m in metas.items():
                for c, x in m.items():
                    x["short"] = shortable(tab, c, d)
        except Exception as e:
            notes.append(f"信用残を取れませんでした（{e}）。売りは数えていません")
        progress(f"読み終わっている日：{len(days) - len(need)}/{len(days)}日。残り {len(need)}日を S3 から読みます"
                 f"（1日 約{sum(len(m) for m in metas.values()) // max(1, len(need))}銘柄・全部の板と歩み値。1日 十数分〜数十分）")
        t0, done = time.time(), 0
        jobs = [(str(cfg.data_dir), d, metas[d], str(cache / f"{d}{name}.json.gz"), full) for d in need if metas[d]]
        for d, err in _parallel(jobs, workers):
            done += 1
            left = (time.time() - t0) / done * (len(jobs) - done) / 60
            progress(f"{d} を調べました（{done}/{len(jobs)}日・残り約{left:.0f}分）" if not err else f"{d} を読めませんでした（{err}）")
    per_day, used, spreads, pre, miss = {}, {}, {}, 0, set()
    for d in days:
        g = _load(str(cache / f"{d}{name}.json.gz"))
        if g:
            per_day[d] = g["acc"]
            if len(g.get("index", [])) < len(INDEX):
                miss.add(d)
            pre += g.get("pre", 0)
            for b, n in g.get("used", {}).items():
                used.setdefault(b, []).append(n)
            for b, v in g.get("spread", {}).items():
                spreads.setdefault(b, []).append(v)
    ds = sorted(per_day)
    if len(ds) < 6:
        return dict(error=f"読めた日が足りません（{len(ds)}日）")
    if miss:
        notes.append(f"相場の歩み値（1306・2516）が足りない日 {len(miss)}日（足りない方は 1306 で引きました。どちらも無い日は引いていません）")
    progress("前半で選んで、後半で試しています")
    sections = []
    for b, (_lo, _hi, label) in enumerate(BANDS):
        u = used.get(str(b), [])
        sp = spreads.get(str(b), [])
        sections.append(dict(evaluate(per_day, ds, f"b{b}|", MIN_N["b"]), id=f"b{b}", title=f"板の形（{label}）",
                             symbols=round(sum(u) / len(u)) if u else 0,
                             spread=round(sum(sp) / len(sp), 4) if sp else None))
    sections.append(dict(evaluate(per_day, ds, "p|", MIN_N["p"]), id="p", title="寄り前の板（8:59:50 に読んで、寄り付きで成行）",
                         count=pre))
    sections.append(dict(evaluate(per_day, ds, "j|", MIN_N["j"]), id="j",
                         title="急変の直後（直前1分の出来高がその日の平均の10倍以上・1分で2%以上動いた）"))
    for s in sections:
        if s["id"] != "j":
            continue
        tot = 0
        for d in ds:
            for k, a in per_day[d].items():
                if k.startswith("j|d=") and "&" not in k:
                    tot += a[0]
        s["count"] = int(tot)
    return dict(title=f"板の小さな偏りさがし{'' if full else '（速い版：VWAPと寄り前の板だけ）'} {ds[0]}〜{ds[-1]}（{len(ds)}日）", days=len(ds), half=[ds[0], ds[len(ds) // 2], ds[-1]],
                sections=sections, holds=list(HS), step=STEP, notes=[n for n in notes if n])
