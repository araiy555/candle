"""板・指値で待つ（研究専用）。⑧

⑥は「次の1秒の気配で成行」（スプレッドを全部払う）だけだった。ここでは同じ6月の板と歩み値で、
**指値で待って、スプレッドをもらう側に回る**やり方を、⑥と同じ条件（板の形・ストップ狩り）に
**見せ板らしい動き**と**1段目の壁**を足して調べる。

入り方（自分に甘くならないように）。気配に並ぶ版と、スプレッドが2ティック以上の時に1ティック内側に置いて先頭になる版
  - 30秒おきに、その時点までの板・歩み値から条件を作り、買いなら買い気配、売りなら売り気配に指値を置く（1回 10万円・100株単位）
  - 置いた時に同じ値段に並んでいた株数（1段目の数量）が先に約定する。その値段で「並んでいた株数＋自分の株数」より多く
    約定したら自分も約定。自分の値段より不利な値段（買いなら下・売りなら上）で約定があったら、すぐ約定
  - 前に並んでいた人の取り消しで順番が早まることは考えない（約定は少なめに出る）。置いた1秒の中の約定は数えない
  - 60秒で約定しなければ取り消す（売買なし）。約定した時だけ成績に入れる（約定したあとに逆へ動く損＝「狙われた」分も入る）
出方（約定した時刻から数える）
  - 成行：1分・5分・10分・30分後の気配で成行（スプレッドを払う）、または引けの板寄せ
  - 指値：約定した時の反対側の気配（買ったなら売り気配）に指値を置き、上の時間まで待つ。売れなければその時に成行
条件
  - ⑥と同じ12種類（板の偏り・約定の向き・出来高・値動き・スプレッド・VWAP・高値安値の中の位置・時間帯・板の増減）
  - 1段目の壁：1段目の数量が2〜5段目の平均の3倍以上
  - 見せ板らしい動き：直前15秒に、1段目に大きい注文（2〜5段目の平均の3倍以上）があったのに、値段が変わらないまま
    半分以上が消え、その間の約定が消えた量の3割未満（約定せずに取り消された）
  - ストップ狩り（⑥と同じ）、条件なし（いつでも置く）
直前60秒に約定が無い時・ストップ高安の1ティック手前は置かない／出ない。売りは空売りできた株だけで、貸株料（年1.15%）を引く。
相場（1306・小型株は2516）の同じ時間の上げ下げを引いた成績も出す。前半の日で選び、後半の日でそのまま試す。t は日ごと。
"""
from __future__ import annotations

import gzip
import json
import os
import time

from .boardmine import (BANDS, FEATS, BINS, EVENTS, INDEX, JUMP_GAP, JUMP_MOVE, JUMP_VOL, MIN_T, STEP, WARM, _boards_day, _cut, _features, _roll,
                        _rows_of, _stat, _trades_day, close_price, hunts, make_hedge)
from .boardread import AUCTION, END, _mid, series
from .trade import tick_size

VERSION = 2
HS = (60, 300, 600, 1800, 0)          # 約定してから持つ秒数。0 は引けまで
WAIT = 60                             # 指値を置いておく秒数
WAITS = (10, 300)                     # 置いておく秒数を変えた版（条件なしと1つの条件だけ）
VTP, VSL, VTR = 0.005, 0.003, 0.003   # 板が消えた時の成行：利益確定 +0.5%・損切り −0.3%・トレーリング 0.3%
VGAP = 30                             # 同じ消え方は30秒に1回だけ
STOP = 0.003                          # 指値＋損切り：買った値段から −0.3% の気配になったら成行
LOT = 100_000                         # 1回のお金
LEND = 0.0115 / 365                   # 売りの貸株料（1日分）
WORKERS = 2
MIN_N = 200
HEAD = 4                              # [買いを置いた回数, 買いが約定, 売りを置いた回数, 売りが約定]
WH = 14                               # 持ち方ごと：[買いの件数, 成行で出る, 同じ−相場, 指値で出る, 同じ−相場,
#                                     指値＋損切り, 同じ−相場] と 売りも同じ7つ
XFEATS = {**FEATS, "wall": "1段目の壁（2〜5段目の平均の3倍以上）",
          "spoof": "見せ板らしい動き（直前15秒に1段目の大きい注文が約定せずに消えた）"}
XEVENTS = {**EVENTS, "jump_up": "急変の直後（急に上げた：1分の出来高がその日の平均の10倍以上・2%以上）",
           "jump_down": "急変の直後（急に下げた：1分の出来高がその日の平均の10倍以上・2%以上）"}
for _sd, _nm in (("bid", "買い板"), ("ask", "売り板")):
    for _w in (1, 3):
        for _how, _hn in (("cancel", "取り消しで（約定は少ない）"), ("trade", "約定で食われて")):
            XEVENTS[f"vanish_{_sd}_{_w}s_{_how}"] = f"{_nm}（5段目まで）が{_w}秒で半分以上消えた・{_hn}"
XBINS = {**BINS, "wall": ["壁なし", "買い板に壁", "売り板に壁", "両方に壁"],
         "spoof": ["なし", "買い板の大きい注文が消えた", "売り板の大きい注文が消えた", "両方で消えた"]}


def _extra(rows, k, cb, cs) -> dict:
    """1段目の壁・見せ板らしい動き。その時点までのデータだけ。"""
    r = rows[k]
    rb, ra = (r["bq5"] - r["bq1"]) / 4, (r["aq5"] - r["aq1"]) / 4
    f = dict(wall=(1 if rb > 0 and r["bq1"] >= 3 * rb else 0) + (2 if ra > 0 and r["aq1"] >= 3 * ra else 0))
    sp = 0
    for side, px, q1, rest, flow in (("b", "bid", "bq1", rb, cs), ("a", "ask", "aq1", ra, cb)):
        top, at = 0.0, None
        for j in range(max(0, k - 15), k):
            x = rows[j]
            if x[px] == r[px] and x[q1] > top:
                top, at = x[q1], j
        if at is None or rest <= 0 or top < 3 * rest:
            continue
        drop = top - r[q1]
        traded = flow[k + 1] - flow[at + 1]
        if drop >= 0.5 * top and traded < 0.3 * drop:
            sp += 1 if side == "b" else 2
    f["spoof"] = sp
    return f


def _shares(px: float) -> int:
    return max(100, int(LOT / px / 100) * 100)


def _wait_fill(rows, prints, j0, j1, px, need, buy):
    """rows[j0..j1] の秒の約定で、指値 px が約定した行。need＝前に並んでいた株数＋自分の株数。"""
    vol = 0.0
    for j in range(j0, min(j1 + 1, len(rows))):
        for p, q in prints.get(rows[j]["t"], ()):
            if (buy and p < px) or (not buy and p > px):
                return j
            if p == px:
                vol += q
                if vol >= need:
                    return j
    return None


def _passive_exit(rows, prints, live, j0, j1, tgt, need, buy_back, stop=None):
    """指値 tgt で出るのを rows[j0..j1] で待つ。buy_back＝買い戻し（売りから出る）。stop を渡すと、
    気配がそこまで不利になったら（約定がある時）、その気配で成行。(行, 値段) か None。"""
    vol = 0.0
    for j in range(j0, min(j1 + 1, len(rows))):
        for p, q in prints.get(rows[j]["t"], ()):
            if (buy_back and p < tgt) or (not buy_back and p > tgt):
                return j, tgt
            if p == tgt:
                vol += q
                if vol >= need:
                    return j, tgt
        if stop is not None and live[j]:
            x = rows[j]
            if not buy_back and 0 < x["bid"] <= stop:
                return j, x["bid"]
            if buy_back and x["ask"] >= stop > 0:
                return j, x["ask"]
    return None


def simulate(rows, k, prints, live, close, hedge, buy: bool, lim=None, inside=False, wait=WAIT):
    """k の時点で指値を置く。(約定したか, 持ち方ごとに (成行で出る, 相場込み, 指値で出る, 相場込み,
    指値＋損切りで出る, 相場込み) か None)。約定しなければ (False, None)。置けなければ None。
    inside=True：スプレッドが2ティック以上ある時だけ、1ティック内側（買いなら買い気配＋1ティック）に置く（先頭になる）。
    wait：指値を置いておく秒数。"""
    n = len(rows)
    if k + 1 >= n:
        return None
    e = rows[k + 1]
    px = e["bid"] if buy else e["ask"]
    if not (e["ask"] > 0 and e["bid"] > 0 and e["ask"] > e["bid"]):
        return None
    tick = tick_size(px)
    if lim and (e["ask"] >= lim[1] - tick or e["bid"] <= lim[0] + tick):
        return None                                             # ストップ高安の近く
    queue = e["bq1"] if buy else e["aq1"]
    if inside:
        if e["ask"] - e["bid"] < 2 * tick - 1e-9:
            return None
        px, queue = (px + tick, 0.0) if buy else (px - tick, 0.0)
    sh = _shares(px)
    jf = _wait_fill(rows, prints, k + 2, k + 1 + wait, px, queue + sh, buy)
    if jf is None:
        return False, None
    tf = rows[jf]["t"]
    sign = 1 if buy else -1
    lend = 0 if buy else LEND
    y = rows[jf]
    tgt = y["ask"] if buy else y["bid"]
    if (buy and tgt <= px) or (not buy and (tgt >= px or tgt <= 0)):
        tgt = px + tick if buy else px - tick
    q0 = (y["aq1"] if buy else y["bq1"]) if tgt == (y["ask"] if buy else y["bid"]) else 0.0
    stop = px * (1 - STOP) if buy else px * (1 + STOP)
    out = []
    for h in HS:
        if h == 0:
            if not close:
                out.append(None)
                continue
            r = sign * (close / px - 1) - lend
            ir = hedge(tf, None) if hedge else 0.0
            out.append((r, r - sign * ir) * 3)
            continue
        j2 = jf + h
        if j2 >= n or rows[j2]["t"] >= AUCTION:
            out.append(None)
            continue
        x = rows[j2]
        if not (x["ask"] > 0 and x["bid"] > 0 and x["ask"] >= x["bid"]) or not live[j2]:
            out.append(None)
            continue
        mk = x["bid"] if buy else x["ask"]
        rm = sign * (mk / px - 1) - lend
        irm = hedge(tf, x["t"]) if hedge else 0.0
        res = [rm, rm - sign * irm]
        for st in (None, stop):                 # 指値で出る（売れなければ成行）・それに損切りを足す
            got = _passive_exit(rows, prints, live, jf + 1, j2, tgt, q0 + sh, not buy, st)
            if got is None:
                res += [rm, rm - sign * irm]
            else:
                je, pe = got
                rp = sign * (pe / px - 1) - lend
                irp = hedge(tf, rows[je]["t"]) if hedge else 0.0
                res += [rp, rp - sign * irp]
        out.append(tuple(res))
    return True, out


def simulate_mkt(rows, k, live, close, hedge, buy: bool, lim=None):
    """k の時点で見て、次の1秒に成行で入る（スプレッドを全部払う）。(True, 持ち方ごとに (成行で出る, 相場込み,
    利益確定・損切り, 相場込み, トレーリング, 相場込み)) か None。出るのはどれも反対側の気配（成行）。"""
    n = len(rows)
    if k + 1 >= n or not live[k + 1]:
        return None
    e = rows[k + 1]
    if not (e["ask"] > 0 and e["bid"] > 0 and e["ask"] > e["bid"]):
        return None
    tick = tick_size(e["bid"])
    if lim and (e["ask"] >= lim[1] - tick or e["bid"] <= lim[0] + tick):
        return None
    px = e["ask"] if buy else e["bid"]
    te = e["t"]
    sign = 1 if buy else -1
    lend = 0 if buy else LEND

    def ret(q):
        return sign * (q / px - 1) - lend
    out = []
    for h in HS:
        if h == 0:
            if not close:
                out.append(None)
                continue
            r = ret(close)
            ir = hedge(te, None) if hedge else 0.0
            out.append((r, r - sign * ir) * 3)
            continue
        j2 = k + 1 + h
        if j2 >= n or rows[j2]["t"] >= AUCTION:
            out.append(None)
            continue
        x = rows[j2]
        if not (x["ask"] > 0 and x["bid"] > 0 and x["ask"] >= x["bid"]) or not live[j2]:
            out.append(None)
            continue
        mk = x["bid"] if buy else x["ask"]
        res = [ret(mk), ret(mk) - sign * (hedge(te, x["t"]) if hedge else 0.0)]
        for mode in ("tpsl", "trail"):
            got = None
            best = px
            for j in range(k + 2, j2):
                y = rows[j]
                if not live[j] or not (y["ask"] > 0 and y["bid"] > 0):
                    continue
                q = y["bid"] if buy else y["ask"]
                if mode == "tpsl":
                    if sign * (q / px - 1) >= VTP or sign * (q / px - 1) <= -VSL:
                        got = (j, q)
                        break
                else:
                    best = max(best, q) if buy else min(best, q)
                    if sign * (q / best - 1) <= -VTR:
                        got = (j, q)
                        break
            if got is None:
                res += res[:2]
            else:
                j, q = got
                res += [ret(q), ret(q) - sign * (hedge(te, rows[j]["t"]) if hedge else 0.0)]
        out.append(tuple(res))
    return True, out


def _vanish(rows, k, cb, cs) -> set:
    """板（5段目まで）が1秒・3秒で半分以上消えたか。約定で食われた（取り消しでない）かも分ける。"""
    out = set()
    r = rows[k]
    for w in (1, 3):
        if k - w < 0:
            continue
        p = rows[k - w]
        for side, q, flow in (("bid", "bq5", cs), ("ask", "aq5", cb)):
            if p[q] <= 0 or r[q] > 0.5 * p[q]:
                continue
            drop = p[q] - r[q]
            traded = flow[k + 1] - flow[k - w + 1]
            out.add(f"vanish_{side}_{w}s_{'trade' if traded >= 0.3 * drop else 'cancel'}")
    return out


def _blank():
    return [0.0] * (HEAD + WH * len(HS))


def _add(acc, key, side_res, short_ok):
    """side_res = {1: 買いの結果, -1: 売りの結果}（simulate の戻り値）。"""
    a = acc.get(key)
    if a is None:
        a = acc[key] = _blank()
    for side, res in side_res.items():
        if res is None or (side < 0 and not short_ok):
            continue
        filled, rr = res
        o = 0 if side > 0 else 2
        a[o] += 1
        if not filled:
            continue
        a[o + 1] += 1
        for i, x in enumerate(rr):
            if x is None:
                continue
            j = HEAD + WH * i + (0 if side > 0 else 7)
            a[j] += 1
            for c in range(6):
                a[j + 1 + c] += x[c]


def scan(board, trades, acc: dict, meta: dict, hedge=None, recs: list | None = None, code: str = "") -> int:
    """1銘柄・1日。acc（条件 → 合計）に足す。置いた回数を返す。recs には見せ板・アルゴの形・ストップ狩り・急変の1回ずつを残す。"""
    from .algoread import detect
    from .mine import limit_of
    evs: dict = {}
    for e in detect(board, trades):                      # アルゴの予想の形（⑥と同じ）
        evs.setdefault(int(e["t"]), set()).add(e["kind"])
    jlast: dict = {}
    vlast: dict = {}
    prints: dict = {}
    for t, px, q in trades:
        prints.setdefault(int(t), []).append((px, q))
    sess = series(board, trades)
    close = close_price(trades)
    prev = meta.get("prev")
    lim = (prev - limit_of(prev), prev + limit_of(prev)) if prev else None
    sok = meta.get("short") is True
    p = f"b{meta.get('band', 0)}|"
    cum = cum_pv = cum_v = 0.0
    elapsed, base, placed = 0, 0, 0
    avg = []
    for rows in sess:
        for x in rows:
            cum += x["buy"] + x["sell"]
            elapsed += 1
            avg.append(cum / elapsed * 60)
    for rows in sess:
        n = len(rows)
        cb, cs = [0.0], [0.0]
        for x in rows:
            cb.append(cb[-1] + x["buy"])
            cs.append(cs[-1] + x["sell"])
        hk: dict = {}
        for k, kind in hunts(rows, lambda k, b=base: avg[b + k]):
            hk.setdefault(k, set()).add(kind)
        live = [cb[k + 1] - cb[max(0, k - 59)] + cs[k + 1] - cs[max(0, k - 59)] > 0 for k in range(n)]
        mids = [_mid(x) or 0.0 for x in rows]
        lo30s, hi30s = _roll(mids, 1800, 0), _roll(mids, 1800, 0, mx=True)
        for k in range(n):
            x = rows[k]
            cum_pv += x["pv"]
            cum_v += x["vol"]
            if k < 60 or x["t"] > END or not mids[k] or not live[k]:
                continue
            ev = set(hk.get(k, ())) | evs.get(x["t"], set())
            if base + k >= WARM and mids[k - 60] and avg[base + k] > 0:     # 急変（⑥と同じ決め方）
                v60 = cb[k + 1] - cb[k - 59] + cs[k + 1] - cs[k - 59]
                mv = mids[k] / mids[k - 60] - 1
                if v60 >= JUMP_VOL * avg[base + k] and abs(mv) >= JUMP_MOVE:
                    kind = "jump_up" if mv > 0 else "jump_down"
                    if x["t"] - jlast.get(kind, -10 ** 9) >= JUMP_GAP:
                        jlast[kind] = x["t"]
                        ev.add(kind)
            sample = k >= WARM and x["t"] % STEP == 0
            vk = {v for v in _vanish(rows, k, cb, cs) if x["t"] - vlast.get(v, -10 ** 9) >= VGAP}
            if vk or sample:                                 # 板が急に消えたら、次の1秒に成行
                rm = {1: simulate_mkt(rows, k, live, close, hedge, True, lim),
                      -1: simulate_mkt(rows, k, live, close, hedge, False, lim) if sok else None}
                if rm[1] is not None or rm[-1] is not None:
                    pm = p[:-1] + "m|"
                    for v in vk:
                        vlast[v] = x["t"]
                        _add(acc, pm + "ev:" + v, rm, sok)
                    if sample:
                        _add(acc, pm + "all", rm, sok)
            if not ev and not sample:
                continue
            res = {1: simulate(rows, k, prints, live, close, hedge, True, lim),
                   -1: simulate(rows, k, prints, live, close, hedge, False, lim) if sok else None}
            if res[1] is None and res[-1] is None:
                continue
            placed += 1
            for kind in ev:
                _add(acc, p + "ev:" + kind, res, sok)
            sp_now = _extra(rows, k, cb, cs)["spoof"] if recs is not None else 0
            if recs is not None and (sp_now or ev):
                for side, rr in res.items():
                    if rr and rr[0]:
                        x5, xc = rr[1][1], rr[1][4]
                        recs.append([code, int(x["t"]), side, sp_now, ",".join(sorted(ev)),
                                     round(x5[0] * 100, 4) if x5 else None, round(xc[0] * 100, 4) if xc else None])
            if not sample:
                continue
            ctx = dict(buy60=cb[k + 1] - cb[k - 59], sell60=cs[k + 1] - cs[k - 59], avg60=avg[base + k],
                       vwap=cum_pv / cum_v if cum_v else None, lo30=lo30s[k], hi30=hi30s[k])
            f = _features(rows, k, ctx)
            f.update(_extra(rows, k, cb, cs))
            _add(acc, p + "all", res, sok)
            ins = {1: simulate(rows, k, prints, live, close, hedge, True, lim, True),
                   -1: simulate(rows, k, prints, live, close, hedge, False, lim, True) if sok else None}
            if ins[1] is not None or ins[-1] is not None:      # 1ティック内側に置く：条件なしと1つの条件だけ
                pi = p[:-1] + "i|"
                _add(acc, pi + "all", ins, sok)
                for a, va in f.items():
                    _add(acc, f"{pi}{a}={va}", ins, sok)
            for w in WAITS:                                     # 置いておく秒数を変える：条件なしと1つの条件だけ
                rw = {1: simulate(rows, k, prints, live, close, hedge, True, lim, wait=w),
                      -1: simulate(rows, k, prints, live, close, hedge, False, lim, wait=w) if sok else None}
                pw = p[:-1] + f"w{w}|"
                _add(acc, pw + "all", rw, sok)
                for a, va in f.items():
                    _add(acc, f"{pw}{a}={va}", rw, sok)
            items = sorted(f.items())
            for i, (a, va) in enumerate(items):
                _add(acc, f"{p}{a}={va}", res, sok)
                for c, vc in items[i + 1:]:
                    _add(acc, f"{p}{a}={va}&{c}={vc}", res, sok)
        base += n
    return placed


def _work(args) -> str:
    data_dir, day, meta, path = args
    try:
        want = set(meta)
        trades = _trades_day(data_dir, day, want | set(INDEX))
        idx = {c: make_hedge(_rows_of(trades.pop(c, None))) for c in INDEX}
        idx = {c: h for c, h in idx.items() if h}
        acc, recs, used, placed = {}, [], {}, 0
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
            hg = (idx.get(INDEX[0]) if b == 0 else idx.get(INDEX[1])) or idx.get(INDEX[0])
            placed += scan(board, t, acc, m, hg, recs, c)
            used[str(b)] = used.get(str(b), 0) + 1
        tmp = path + ".part"
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(dict(v=VERSION, used=used, placed=placed, acc=acc, recs=recs, index=sorted(idx)), f)
        os.replace(tmp, path)
        return ""
    except Exception as e:
        return f"{type(e).__name__}: {e}"


def _load(path):
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            g = json.load(f)
        return g if g.get("v") == VERSION else None
    except (OSError, ValueError, EOFError):
        return None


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


def name_of(key: str) -> str:
    rest = key.partition("|")[2] or key
    if rest == "all":
        return "条件なし（30秒ごとにいつでも置く）"
    if rest.startswith("ev:"):
        return XEVENTS.get(rest[3:], rest[3:])
    parts = []
    for c in rest.split("&"):
        a, v = c.split("=")
        parts.append(f"{XFEATS[a]}が{XBINS[a][int(v)]}")
    return "・".join(parts)


def evaluate(per_day: dict, days: list[str], prefix: str, min_n: int = MIN_N,
             labels=("成行", "指値", "指値＋損切り")) -> dict:
    """前半の日で選び（プラス・t 2.5以上）、後半で試す。出方（成行・指値）ごとに別に数える。"""
    mid = len(days) // 2
    halves = (days[:mid], days[mid:])
    keys = set()
    for d in days:
        keys |= {k for k in per_day[d] if k.startswith(prefix)}

    def ser(key, side, hi, ds, col):
        """col：0 成行で出る・2 指値で出る・4 指値＋損切り（+1 は相場を引く）。日ごとの (平均, 件数)。"""
        j = HEAD + WH * hi + (0 if side > 0 else 7)
        out = []
        for d in ds:
            a = per_day[d].get(key)
            if a and a[j]:
                out.append((a[j + 1 + col] / a[j], int(a[j])))
        return out

    def fill(key, side, ds):
        o = 0 if side > 0 else 2
        pl = fi = 0.0
        for d in ds:
            a = per_day[d].get(key)
            if a:
                pl += a[o]
                fi += a[o + 1]
        return round(fi / pl * 100, 1) if pl else None

    picked, fixed = [], []
    need_days = max(3, len(halves[0]) * 0.6)
    for key in keys:
        rest = key[len(prefix):]
        always = rest == "all" or rest.startswith("ev:")
        for side in (1, -1):
            for hi, h in enumerate(HS):
                for ex in ((0,) if h == 0 else (0, 2, 4)):
                    s1 = _stat(ser(key, side, hi, halves[0], ex))
                    ok = s1.get("n", 0) >= min_n and (s1.get("avg") or 0) > 0 and (s1.get("t") or 0) >= MIN_T \
                        and s1["days"] >= need_days
                    if not ok and not always:
                        continue
                    row = dict(key=key, name=name_of(key), side=side, hold=h, exit=labels[ex // 2],
                               first=s1, second=_stat(ser(key, side, hi, halves[1], ex)),
                               second_h=_stat(ser(key, side, hi, halves[1], ex + 1)),
                               fill1=fill(key, side, halves[0]), fill2=fill(key, side, halves[1]))
                    if always:
                        fixed.append(row)
                    if ok:
                        picked.append((row, hi, ex))
    picked.sort(key=lambda r: -(r[0]["first"].get("t") or 0))

    def book(col_add):
        out = []
        for d in halves[1]:
            vs = []
            for r, hi, ex in picked:
                s = ser(r["key"], r["side"], hi, [d], ex + col_add)
                if s:
                    vs.append(s[0][0])
            if vs:
                out.append((sum(vs) / len(vs), len(vs)))
        return _stat(out)
    fixed.sort(key=lambda r: (r["key"] != prefix + "all", r["key"], -r["side"], HS.index(r["hold"]), r["exit"]))
    return dict(picked=[r for r, _h, _e in picked[:60]], n_picked=len(picked),
                n_tested=sum(1 for k in keys for _s in (1, -1) for h in HS for _e in ((0,) if h == 0 else (0, 2, 4))),
                second_pos=sum(1 for r, _h, _e in picked if (r["second"].get("avg") or 0) > 0),
                second_pos_h=sum(1 for r, _h, _e in picked if (r["second_h"].get("avg") or 0) > 0),
                book=book(0), book_h=book(1), fixed=fixed, half=[days[0], days[mid], days[-1]])


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    from .boardmine import universe
    from .boardsim import days as board_days
    from .reversal import load_all
    from .s3lab import s3_dir
    workers = max(1, int(p.get("workers", WORKERS)))
    quick = bool(p.get("quick"))
    progress("板データのある日を確かめています")
    days = sorted(board_days(cfg.data_dir))
    if quick:
        days = days[::2]                       # 速い版：1日おき
    if len(days) < 6:
        return dict(error=f"板データの日が足りません（{len(days)}日）")
    cache = s3_dir(cfg.data_dir) / "boardlimit"
    cache.mkdir(parents=True, exist_ok=True)
    need = [d for d in days if _load(str(cache / f"{d}.json.gz")) is None]
    notes = []
    if need:
        progress("日足（前の日の終値・売買代金）を読んでいます")
        cal, data, _bench, _fixed = load_all(cfg.data_dir, progress)
        metas = {d: universe(cal, data, d, {}) for d in need}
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
        progress(f"読み終わっている日：{len(days) - len(need)}/{len(days)}日。残り {len(need)}日を S3 から読みます")
        t0, done = time.time(), 0
        jobs = [(str(cfg.data_dir), d, metas[d], str(cache / f"{d}.json.gz")) for d in need if metas[d]]
        for d, err in _parallel(jobs, workers):
            done += 1
            left = (time.time() - t0) / done * (len(jobs) - done) / 60
            progress(f"{d} を調べました（{done}/{len(jobs)}日・残り約{left:.0f}分）" if not err else f"{d} を読めませんでした（{err}）")
    per_day, used, placed, recs, miss = {}, {}, 0, [], 0
    for d in days:
        g = _load(str(cache / f"{d}.json.gz"))
        if g:
            per_day[d] = g["acc"]
            placed += g.get("placed", 0)
            miss += len(g.get("index", [])) < len(INDEX)
            recs += [[d] + r for r in g.get("recs", [])]
            for b, n in g.get("used", {}).items():
                used.setdefault(b, []).append(n)
    ds = sorted(per_day)
    if len(ds) < 6:
        return dict(error=f"読めた日が足りません（{len(ds)}日）")
    if miss:
        notes.append(f"相場の歩み値（1306・2516）が足りない日 {miss}日（足りない方は 1306 で引きました）")
    progress("前半で選んで、後半で試しています")
    sections = []
    for b, (_lo, _hi, label) in enumerate(BANDS):
        u = used.get(str(b), [])
        sections.append(dict(evaluate(per_day, ds, f"b{b}|"), id=f"b{b}", title=f"気配に指値で並ぶ（{label}）",
                             symbols=round(sum(u) / len(u)) if u else 0))
        sections.append(dict(evaluate(per_day, ds, f"b{b}i|"), id=f"b{b}i",
                             title=f"1ティック内側に指値（スプレッドが2ティック以上の時・先頭になる）（{label}）",
                             symbols=round(sum(u) / len(u)) if u else 0))
        sections.append(dict(evaluate(per_day, ds, f"b{b}m|", labels=("成行で出る", "利益確定+0.5%・損切り−0.3%", "トレーリング0.3%")),
                             id=f"b{b}m", title=f"板が急に消えたら、次の1秒に成行で入る（{label}）",
                             symbols=round(sum(u) / len(u)) if u else 0))
        for w in WAITS:
            sections.append(dict(evaluate(per_day, ds, f"b{b}w{w}|"), id=f"b{b}w{w}",
                                 title=f"気配に指値で並ぶ・{w}秒待つ（{label}）", symbols=round(sum(u) / len(u)) if u else 0))
    spoof = [r for r in recs if r[4]]
    return dict(title=f"板・指値で待つ{'（速い版：1日おき）' if quick else ''} {ds[0]}〜{ds[-1]}（{len(ds)}日）", days=len(ds),
                half=[ds[0], ds[len(ds) // 2], ds[-1]], sections=sections, holds=list(HS), placed=placed,
                recs=recs[:3000], n_recs=len(recs), n_spoof=len(spoof), notes=[n for n in notes if n])
