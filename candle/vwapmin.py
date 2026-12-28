"""⑦ VWAP売りを、S3の分足（約2年半）で確かめる（研究専用）。

⑥（2026年6月の板）で残った「VWAPより+1%以上の小型株を売り、引けで買い戻す」が、6月以外でも勝つかを見る。
板は使わない。VWAP は分足の売買代金÷出来高を朝から足したもの。
- 銘柄：前の20営業日の平均売買代金の順位（その日のことは使わない）で 1〜50位・51〜300位・301〜1000位
- 1分足の終値で VWAP からの離れを見て、初めて +k%（売り）／−k%（買い）になったら、次の1分足の始値で入る
  （1銘柄1日1回・向き・k・時間帯ごと）。その1分に約定が無ければ見ない。ストップ高・安の近くは外す
- 時間帯：9:05〜15:20 と 14:00〜15:20。引け（日足の終値＝引けの板寄せ）で閉じる
- 費用：⑥で測った入るときのスプレッド（成行で全部払う）＋ cost（上乗せ）。売りは貸株料も引く
- 売りは空売りできた株（その週に信用売り残があった株）だけも出す
- 相場：同じ時間のグロース250（2516。1〜50位は TOPIX 1306）の上げ下げを引いた成績も出す
- 損切り：入ってから引けまでの高値（売り）・安値（買い）で、−3%・−5% に届いたらそこで切ったとした場合も出す
- 買い戻し方（売りだけ）：決まった時刻・利益確定・損切り・両方・トレーリングストップ（⑤と同じ決まり）も出す
- 株式分割：日足は分割を直した値段なので、寄りの分足の始値との比で実際の値段に戻す
- 前半で選んで後半で試す。t は日ごと（同じ日の売買は全部同じ引けで閉じるので、日でまとめる）
- 1回ずつの売買（日・銘柄・時刻・値段・高値安値）を日ごとに残す（あとで別の条件を試すときに読み直さない）
"""
from __future__ import annotations

import gzip
import json
import math
import os
import time

from .mine import limit_of
from .s3lab import available_days, s3_dir

VERSION = 2            # 2: 売りの買い戻し方（XRULES）を1回ずつ残す
XRULES = ("close", "t600", "t690", "t780", "t840", "t900", "tp1", "tp2", "tp3", "sl2", "sl3", "sl5",
          "tp2sl3", "tp3sl5", "tr1", "tr2", "tr3")
BANDS = ((0, 50), (50, 300), (300, 1000))
BAND_NAME = ("売買代金の上位1〜50位", "51〜300位", "301〜1000位")
SPREAD = (0.041, 0.070, 0.145)          # ⑥（2026年6月の板）で測った、入るときのスプレッドの平均（%）
INDEX = ("1306", "2516", "2516")
MIN_TV = 1e8
KS = (1, 2, 3)
WINS = (("all", 545, 920), ("pm", 840, 920))    # 9:05〜15:20・14:00〜15:20（分）
WIN_NAME = dict(all="9:05〜15:20", pm="14:00〜15:20")
STOPS = (0.03, 0.05)
LEND = 1.15
WORKERS = 3
PRIMARY = ("s", 1, "pm", 2)             # ⑥で残った形：売り・+1%・14:00〜15:20・301〜1000位


def _ok(x) -> bool:
    return x == x and x > 0


def _work(args) -> str:
    data_dir, d, uni, path = args
    try:
        from .gapmin import exits
        from .scan import read_day
        codes = {u[0] for u in uni} | set(INDEX)
        _v, _l, bars = read_day(data_dir, d, codes, slim=False)
        ix = {}
        for s in set(INDEX):
            bm = bars.get(s)
            if bm:
                ms = sorted(bm)
                ix[s] = dict(o={m: bm[m][0] for m in ms}, c=bm[ms[-1]][3])
        out = []
        for c, band, pa, ca, oa, sh in uni:
            bm = bars.get(c)
            if not bm:
                continue
            ms = sorted(bm)
            f = bm[ms[0]][0] / oa                     # 日足（分割を直した値段）→ 実際の値段
            if not (0.02 < f < 50):
                continue
            pc, cl = pa * f, ca * f
            if abs(bm[ms[-1]][3] / cl - 1) > 0.05:    # 引けと最後の分足が大きく違う＝データがおかしい
                continue
            lim = limit_of(pc)
            cva = cv = 0.0
            seen = set()
            tr = []
            mpath = None
            for j, m in enumerate(ms):
                o, h, lo, cc, v, va = bm[m]
                cva += va
                cv += v
                if m < 545 or m > 920 or v <= 0 or cv <= 0:
                    continue
                dev = cc / (cva / cv) - 1
                nxt = ms[j + 1] if j + 1 < len(ms) else None
                if nxt is None or nxt > m + 2:
                    continue                          # 次の1〜2分に約定が無い＝入れない
                for side in ("s", "b"):
                    if side == "s" and (dev < 0.01 or cc >= pc + lim * 0.98):
                        continue
                    if side == "b" and (dev > -0.01 or cc <= pc - lim * 0.98):
                        continue
                    for k in KS:
                        if abs(dev) < k / 100:
                            continue
                        for w, a, b in WINS:
                            key = (side, k, w)
                            if key in seen or not (a <= m <= b):
                                continue
                            seen.add(key)
                            e = bm[nxt][0]
                            after = [bm[x] for x in ms[j + 1:]]
                            row = [side, k, w, nxt, e, round(dev, 5), max(x[1] for x in after),
                                   min(x[2] for x in after)]
                            if side == "s":
                                if mpath is None:
                                    mpath = [[x] + list(bm[x][:4]) for x in ms]
                                xs = exits(mpath, j + 1, e, cl)
                                flat = []
                                for rr in XRULES:
                                    px, mx = xs.get(rr, (None, None))
                                    flat += [px, -1 if mx is None else mx] if px is not None else [None, None]
                                row.append(flat)
                            tr.append(row)
            if tr:
                out.append(dict(c=c, b=band, sh=sh, cl=cl, tr=tr))
        tmp = path + ".part"
        with gzip.open(tmp, "wt", encoding="utf-8") as fh:
            json.dump(dict(v=VERSION, rows=out, ix=ix), fh)
        os.replace(tmp, path)
        return ""
    except Exception as e:
        return str(e)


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
        run, it = {}, iter(jobs)
        while True:
            while len(run) < workers:
                a = next(it, None)
                if a is None:
                    break
                run[ex.submit(_work, a)] = a[1]
            if not run:
                return
            done, _ = wait(run, return_when=FIRST_COMPLETED)
            for fu in done:
                d = run.pop(fu)
                try:
                    yield d, fu.result()
                except Exception as e:
                    yield d, str(e)


def _stat(days: list) -> dict:
    """days：[その日の各売買の損益]。t は日ごとの平均で。円は1回10万円。"""
    days = [x for x in days if x]
    if not days:
        return dict(days=0, trades=0)
    dm = [sum(x) / len(x) for x in days]
    allx = [r for x in days for r in x]
    n = len(dm)
    m = sum(dm) / n
    sd = math.sqrt(sum((v - m) ** 2 for v in dm) / (n - 1)) if n > 1 else 0
    return dict(days=n, trades=len(allx), up=sum(1 for v in dm if v > 0),
                win=round(sum(1 for r in allx if r > 0) / len(allx) * 100, 1),
                avg=round(sum(allx) / len(allx) * 100, 3), t=round(m / (sd / math.sqrt(n)), 2) if sd else None,
                yen=round(sum(allx) * 100_000), per_day=round(len(allx) / n, 1))


def universe(cal, data, i) -> list:
    """i の日の銘柄（前の20日の平均売買代金の順位）。[(銘柄, 帯, 前の日の終値, その日の終値, 始値)]。順位にその日は使わない。"""
    from .fundamental import _avg_tv
    ranked = []
    for s, (o, c, t) in data.items():
        if len(s) != 4:
            continue
        tv = _avg_tv(t, i)
        if not tv or tv < MIN_TV or not (_ok(c[i - 1]) and _ok(c[i]) and _ok(o[i])):
            continue
        ranked.append((tv, s))
    ranked.sort(reverse=True)
    out = []
    for r, (_tv, s) in enumerate(ranked):
        band = next((b for b, (lo, hi) in enumerate(BANDS) if lo <= r < hi), None)
        if band is None:
            break
        o, c, _t = data[s]
        out.append((s, band, c[i - 1], c[i], o[i]))
    return out


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    from .gapmin import short_table, shortable
    from .mine import daily_tables
    extra = float(p.get("cost", 0.05)) / 100
    workers = max(1, int(p.get("workers", WORKERS)))
    quick = bool(p.get("quick"))
    progress("S3にある分足の日付を調べています")
    mdays = set(available_days("minute"))
    cal, data, _e, _m, notes, _info, _s, _bench = daily_tables(cfg.data_dir, progress)
    idx = {d: i for i, d in enumerate(cal)}
    days = [d for d in sorted(mdays) if idx.get(d, 0) >= 25]
    if quick:
        days = days[::5]
    if len(days) < 20:
        return dict(error=f"分足のある日が足りません（{len(days)}日）")
    cache = s3_dir(cfg.data_dir) / "vwapmin"
    cache.mkdir(parents=True, exist_ok=True)
    unis = {d: universe(cal, data, idx[d]) for d in days}
    progress("信用残（空売りできたか）を読んでいます")
    stab = short_table(cfg.data_dir, {u[0] for us in unis.values() for u in us})
    need = [d for d in days if _load(cache / f"{d}.json.gz") is None]
    progress(f"読み終わっている日：{len(days) - len(need)}/{len(days)}日。残り {len(need)}日を S3 から読みます（1日 約1000銘柄の分足）")
    jobs = ((str(cfg.data_dir), d, [(s, b, pa, ca, oa, shortable(stab, s, d)) for s, b, pa, ca, oa in unis[d]],
             str(cache / f"{d}.json.gz")) for d in need)
    t0, done = time.time(), 0
    for d, err in _parallel(jobs, workers):
        done += 1
        left = (time.time() - t0) / done * (len(need) - done) / 60
        progress(f"{d} を読みました（{done}/{len(need)}日・残り約{left:.0f}分）" if not err else f"{d} を読めませんでした（{err}）")
    progress("まとめています")
    lend = LEND / 100 / 365 * 7 / 5
    used = [d for d in days if _load(cache / f"{d}.json.gz")]
    if len(used) < 20:
        return dict(error=f"分足を読めた日が足りません（{len(used)}日）")
    mid = used[len(used) // 2]
    # (向き, k, 時間帯, 帯, 空売りだけ, 相場を引く, 損切り) → 前半・後半 → [日ごとの損益の並び]
    acc: dict = {}
    xacc: dict = {}                 # 売りの買い戻し方：(k, 時間帯, 帯, 空売りだけ, 決まり, 相場を引く) → 前半・後半
    prim_days: dict = {}            # 主な形の日ごと（月ごと・年ごと用）
    no_ix = 0
    for d in used:
        g = _load(cache / f"{d}.json.gz")
        h = 0 if d < mid else 1
        ixs = g.get("ix", {})
        day: dict = {}
        xday: dict = {}
        for r in g["rows"]:
            band, cl = r["b"], r["cl"]
            sp = SPREAD[band] / 100 + extra
            ixd = ixs.get(INDEX[band]) or ixs.get("1306")
            for t_ in r["tr"]:
                side, k, w, m, e, _dev, hi, lo = t_[:8]
                if not _ok(e):
                    continue
                if side == "s" and len(t_) > 8:
                    fl = t_[8]
                    io0 = next((ixd["o"].get(str(x)) for x in range(m, m + 3) if ixd["o"].get(str(x))), None) if ixd else None
                    for ri, rr in enumerate(XRULES):
                        px, mx = fl[2 * ri], fl[2 * ri + 1]
                        if not px:
                            continue
                        v = -(px / e - 1) - sp - lend
                        ivh = None
                        if io0:
                            i1 = ixd["c"] if mx == -1 else next((ixd["o"].get(str(x)) for x in range(mx, mx + 3)
                                                                if ixd["o"].get(str(x))), None)
                            if i1:
                                ivh = v + (i1 / io0 - 1)
                        for so in (False, True):
                            if so and r["sh"] is not True:
                                continue
                            xday.setdefault((k, w, band, so, rr, False), []).append(v)
                            if ivh is not None:
                                xday.setdefault((k, w, band, so, rr, True), []).append(ivh)
                raw = (e / cl - 1) if side == "s" else (cl / e - 1)
                raw -= sp + (lend if side == "s" else 0)
                ir = None
                if ixd:
                    io = next((ixd["o"].get(str(x)) for x in range(m, m + 3) if ixd["o"].get(str(x))), None)
                    if io:
                        ir = ixd["c"] / io - 1
                hed = None if ir is None else (raw + ir if side == "s" else raw - ir)
                if ir is None:
                    no_ix += 1
                for st in (None,) + STOPS:
                    v = raw
                    if st is not None:
                        hit = hi >= e * (1 + st) if side == "s" else lo <= e * (1 - st)
                        if hit:
                            v = -st - sp - (lend if side == "s" else 0)
                    for so in ((False, True) if side == "s" else (False,)):
                        if so and r["sh"] is not True:
                            continue
                        day.setdefault((side, k, w, band, so, False, st), []).append(v)
                        if st is None and hed is not None:
                            day.setdefault((side, k, w, band, so, True, st), []).append(hed)
        for key, xs in day.items():
            acc.setdefault(key, ([], []))[h].append(xs)
        for key, xs in xday.items():
            xacc.setdefault(key, ([], []))[h].append(xs)
        pk = PRIMARY[:3] + (PRIMARY[3], True, True, None)
        if pk in day:
            prim_days[d] = day[pk]
    # 表：主な形（売り・+1%・14時〜・301〜1000位・空売りできた株・相場を引く）を先頭に、ほかも全部
    table = []
    for key, (a, b) in acc.items():
        side, k, w, band, so, hd, st = key
        table.append(dict(side="売り" if side == "s" else "買い", k=k, win=WIN_NAME[w], band=BAND_NAME[band], short_only=so,
                          hedge=hd, stop=None if st is None else round(st * 100), first=_stat(a), second=_stat(b),
                          all=_stat(a + b), primary=key == PRIMARY[:3] + (PRIMARY[3], True, True, None)))
    table.sort(key=lambda x: (not x["primary"], x["side"], x["band"], x["k"], x["win"], not x["short_only"],
                              not x["hedge"], x["stop"] or 0))
    from .gapmin import RULES
    rname = dict(RULES)
    xtable = []
    for (k, w, band, so, rr, hd), (a, b) in xacc.items():
        if not hd:
            continue
        raw = xacc.get((k, w, band, so, rr, False), ([], []))
        xtable.append(dict(k=k, win=WIN_NAME[w], band=BAND_NAME[band], short_only=so, rule=rr, name=rname.get(rr, rr),
                           first=_stat(raw[0]), second=_stat(raw[1]), first_h=_stat(a), second_h=_stat(b), all_h=_stat(a + b),
                           shape="主な形" if (k, w, band) == (1, "pm", 2) else "+3%の形" if (k, w, band) == (3, "all", 2) else ""))
    xtable.sort(key=lambda x: (x["shape"] == "", x["shape"], x["band"], x["k"], x["win"], not x["short_only"],
                               XRULES.index(x["rule"]) if x["rule"] in XRULES else 99))
    by_month, by_year = {}, {}
    for d, xs in prim_days.items():
        by_month.setdefault(d[:7], []).append(xs)
        by_year.setdefault(d[:4], []).append(xs)
    months = [dict(month=k, **_stat(v)) for k, v in sorted(by_month.items())]
    years = [dict(year=k, **_stat(v)) for k, v in sorted(by_year.items())]
    pos_months = sum(1 for x in months if (x.get("avg") or 0) > 0)
    return dict(title=f"VWAP売りを分足で確かめる{'（速い版：5日に1日）' if quick else ''} {used[0]}〜{used[-1]}（{len(used)}日）",
                days=len(used), half=[used[0], mid, used[-1]], cost=extra * 100, spread=SPREAD, table=table,
                months=months, years=years, xtable=xtable, pos_months=pos_months, no_ix=no_ix, quick=quick,
                notes="　".join(notes))
