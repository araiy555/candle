"""窓売りを分足で確かめる（研究専用）。

④の C（前の日に日経が下げた日、窓の一番大きい10銘柄を売り、引けで買い戻す）は、本当の寄り値を見てから銘柄を選び、
その寄り値で売ったことにしていた。実際には寄ってからでないと窓の大きさは分からないので、
寄り値で銘柄を選び（寄りで分かる）、その株が寄ってから 0・1・3・5・10・15・30 分後の値段で売り、引けで買い戻す。
窓の大きい株は寄りが遅れることが多いので、寄った時刻から数える（午後まで寄らなかった株は外す）。
- 300円より安い株は外す（値段の刻みが粗く、1円で何%も動くため）
- 寄りでストップ高の株は外す（売っても動かない・売れないことが多い）
- 費用（1回ごと）と貸株料を引く。100万円を10銘柄に同じ金額ずつ
- 空売りできたか：S3 の信用残（margin.json・週ごと）で、その日より前に分かっていた最新の週に
  信用売り残があった株を「空売りできた株」とみなす（売り残があれば、制度信用か一般信用で誰かが売れていた）。
  「空売りできた株だけ」は、窓の大きい順に空売りできた株だけで10銘柄を選び直す
"""
from __future__ import annotations

import gzip
import json
import math
import os
import time

from .mine import limit_of
from .s3lab import available_days, s3_dir

VERSION = 3            # 2: 寄りが遅れた株も入れる（売る時刻は、その株が寄った時刻から数える）
#                        3: 分足の高値・安値を残す（買い戻し方を比べる）・相場（1306・2516）・銘柄の数
N = 10
NS = (3, 5, 10, 15, 20)       # 売る銘柄の数をくらべる
CAND = 40                     # 窓の大きい順にこの数だけ分足を読む（分足の無い銘柄があっても20銘柄そろうように）
INDEXES = ("1306", "2516")    # 相場の上げ下げを引く：TOPIX・グロース250
EDELAYS = (0, 3)              # 買い戻し方をくらべる時の売る時刻（寄り値・寄りから3分後＝テスト売買と同じ）
LAST = 15 * 60 + 25           # 15:25 からは引けの板寄せ（分足の買い戻しはその前まで）
TIMES = (570, 600, 630, 690, 780, 840, 900)
RULES = ([("close", "引けで買い戻す（今の決まり）")]
         + [(f"t{t}", f"{t // 60}:{t % 60:02d}に買い戻す") for t in TIMES]
         + [(f"tp{x}", f"{x}%下がったら買い戻す（利益確定・下がらなければ引け）") for x in (1, 2, 3, 5)]
         + [(f"sl{y}", f"{y}%上がったら買い戻す（損切り・上がらなければ引け）") for y in (2, 3, 5, 10)]
         + [(f"tp{x}sl{y}", f"{x}%下がったら利益確定・{y}%上がったら損切り（どちらも無ければ引け）")
            for x, y in ((2, 3), (2, 5), (3, 5), (3, 10), (5, 10))]
         + [(f"tr{z}", f"いちばん下がったところから{z}%戻ったら買い戻す（戻らなければ引け）") for z in (1, 2, 3)])
MIN_PX = 300
MIN_TV = 3e8
DELAYS = (0, 1, 3, 5, 10, 15, 30)
LEND = 1.15
WORKERS = 3


def _ok(x) -> bool:
    return x == x and x > 0


def _entry(bars: dict, t: int):
    """t 分以降で最初の足の始値（t+2 分までに足が無ければ None）。"""
    ms = [m for m in bars if t <= m <= t + 2]
    return bars[min(ms)][0] if ms else None


def _work(args) -> str:
    data_dir, d, cands, path = args
    try:
        from .scan import read_day as read_all
        _v, _l, bars = read_all(data_dir, d, {c for c, *_ in cands} | set(INDEXES), slim=False)
        out = []
        for c, gap, op, cl, pc in cands:
            bm = bars.get(c)
            if not bm:
                continue
            first = min(bm)
            if first > 14 * 60:               # 午後まで寄らなかった株は外す
                continue
            # 窓の大きい株は気配が続いて寄りが遅れることが多い。売る時刻は、その株が寄った時刻から数える
            ent = {}
            for dl in DELAYS:
                e = bm[first][0] if dl == 0 else _entry(bm, first + dl)
                if e and e > 0:
                    ent[str(dl)] = e
            path_ = [[m] + list(bm[m][:4]) for m in sorted(bm) if m < 15 * 60 + 31]
            out.append(dict(c=c, gap=gap, op=op, cl=cl, pc=pc, m0=bm[first][0], t0=first, ent=ent, b=path_))
        ix = {c: [[m, bars[c][m][0], bars[c][m][3]] for m in sorted(bars[c])] for c in INDEXES if bars.get(c)}
        tmp = path + ".part"
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(dict(v=VERSION, rows=out, ix=ix), f)
        os.replace(tmp, path)
        return ""
    except Exception as e:
        return f"{type(e).__name__}: {e}"


def _path_exit(b, i0, e, cl, up=None, dn=None, trail=None):
    """売り（e で売った）を、分足 b[i0:] でどこで買い戻すか。(値段, 分) か引けまで持てば (cl, None)。
    同じ1分の中で損切りと利益確定の両方に届いたら、損切りが先だったとみなす（自分に甘くしない）。
    戻ったら買い戻す（trail）は、その前の分までの一番下から数える。"""
    low = e
    for k in range(i0, len(b)):
        m, o, h, lo, _c = b[k]
        if m >= LAST:
            break
        for lv in ((e * (1 + up)) if up else None, (low * (1 + trail)) if trail else None):
            if lv is not None:
                if o >= lv:
                    return o, m
                if h >= lv:
                    return lv, m
        if dn:
            lv = e * (1 - dn)
            if o <= lv:
                return o, m
            if lo <= lv:
                return lv, m
        low = min(low, lo)
    return cl, None


def exits(b, i0, e, cl) -> dict:
    """RULES ごとの (買い戻しの値段, 分 か None＝引け)。使えない決まり（売る前の時刻など）は入れない。"""
    out = {"close": (cl, None)}
    m0 = b[i0][0]
    for t in TIMES:
        if m0 >= t:
            continue
        j = next((k for k in range(i0 + 1, len(b)) if b[k][0] >= t), None)
        out[f"t{t}"] = (b[j][1], b[j][0]) if j is not None and b[j][0] < LAST else (cl, None)
    for x in (1, 2, 3, 5):
        out[f"tp{x}"] = _path_exit(b, i0, e, cl, dn=x / 100)
    for y in (2, 3, 5, 10):
        out[f"sl{y}"] = _path_exit(b, i0, e, cl, up=y / 100)
    for x, y in ((2, 3), (2, 5), (3, 5), (3, 10), (5, 10)):
        out[f"tp{x}sl{y}"] = _path_exit(b, i0, e, cl, up=y / 100, dn=x / 100)
    for z in (1, 2, 3):
        out[f"tr{z}"] = _path_exit(b, i0, e, cl, trail=z / 100)
    return out


def _ix_ret(ix, m0, m1):
    """相場（[分, 始, 終] の並び）の m0 の分から m1 の分（None＝引け）までの上げ下げ。無ければ None。"""
    if not ix:
        return None

    def at(m):
        for x in ix:
            if x[0] >= m:
                return x[1]
        return None
    a = at(m0)
    b = ix[-1][2] if m1 is None else at(m1)
    return b / a - 1 if a and b else None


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
            fin, _ = wait(run, return_when=FIRST_COMPLETED)
            for fu in fin:
                d = run.pop(fu)
                try:
                    yield d, fu.result()
                except Exception as e:
                    yield d, f"{type(e).__name__}: {e}"


def short_table(data_dir, codes) -> dict:
    """{銘柄: [(使える日, 信用売り残)]}。使える日 = 基準日の7日後（公表は基準日の次の週）。"""
    from datetime import date, timedelta
    from pathlib import Path
    from .fundamental import margin_rows
    base = Path(data_dir) / "s3" / "stocks"
    out = {}
    for c in codes:
        try:
            rows = margin_rows(json.loads((base / c / "margin.json").read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
        out[c] = [((date.fromisoformat(d0) + timedelta(days=7)).isoformat(), sv) for d0, _lv, sv in rows]
    return out


def shortable(tab: dict, c: str, d: str):
    """d の朝に分かっていた最新の週で信用売り残があったか。データが無ければ None。"""
    last = None
    for u, sv in tab.get(c, ()):
        if u < d:
            last = sv
        else:
            break
    return None if last is None else last > 0


def _book(days: list, years: float) -> dict:
    """days：[(その日の各売買の損益の並び)]。1日 = 100万円を売買の数で等分。"""
    days = [x for x in days if x]
    if not days:
        return dict(trades=0)
    dm = [sum(x) / len(x) for x in days]
    allx = [r for x in days for r in x]
    n = len(dm)
    m = sum(dm) / n
    sd = math.sqrt(sum((v - m) ** 2 for v in dm) / (n - 1)) if n > 1 else 0
    eq = peak = dd = 0.0
    for v in dm:
        eq += v
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    return dict(days=n, trades=len(allx), win=round(sum(1 for r in allx if r > 0) / len(allx) * 100, 1),
                avg=round(sum(allx) / len(allx) * 100, 3), t=round(m / (sd / math.sqrt(n)), 2) if sd else None,
                yen_year=round(sum(dm) * 1_000_000 / years) if years else None, max_dd=round(dd * 1_000_000))


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    from .fundamental import _avg_tv
    from .mine import daily_tables
    cost = float(p.get("cost", 0.05)) / 100
    workers = max(1, int(p.get("workers", WORKERS)))
    progress("S3にある分足の日付を調べています")
    mdays = set(available_days("minute"))
    cal, data, _e, _m, notes, _info, _s, bench = daily_tables(cfg.data_dir, progress)
    nk = {b[0]: b[4] for b in bench}
    idx = {d: i for i, d in enumerate(cal)}
    days = []
    for d in sorted(mdays):
        i = idx.get(d)
        if i is None or i < 25:
            continue
        a, b = nk.get(cal[i - 2]), nk.get(cal[i - 1])
        if a and b and b < a:
            days.append(d)
    if len(days) < 40:
        return dict(error=f"前の日に日経が下げた日で、分足のある日が足りません（{len(days)}日）")
    cache = s3_dir(cfg.data_dir) / "gapmin"
    cache.mkdir(parents=True, exist_ok=True)

    def cands_of(d):
        i = idx[d]
        out = []
        for c, (o, cl, tv) in data.items():
            if (_avg_tv(tv, i - 1) or 0) < MIN_TV:
                continue
            pc, op, ce = cl[i - 1], o[i], cl[i]
            if not (_ok(pc) and _ok(op) and _ok(ce)) or pc < MIN_PX:
                continue
            if op >= pc + limit_of(pc) * 0.98:          # 寄りでストップ高
                continue
            out.append((c, op / pc - 1, op, ce, pc))
        out.sort(key=lambda x: -x[1])
        return out[:CAND]
    need = [d for d in days if _load(cache / f"{d}.json.gz") is None]
    progress(f"読み終わっている日：{len(days) - len(need)}/{len(days)}日。残り {len(need)}日を S3 から読みます")
    t0, done = time.time(), 0
    jobs = ((str(cfg.data_dir), d, cands_of(d), str(cache / f"{d}.json.gz")) for d in need)
    for d, err in _parallel(jobs, workers):
        done += 1
        left = (time.time() - t0) / done * (len(need) - done) / 60
        progress(f"{d} を読みました（{done}/{len(need)}日・残り約{left:.0f}分）" if not err else f"{d} を読めませんでした（{err}）")
    lend = LEND / 100 / 365 * 7 / 5
    mid = days[len(days) // 2]
    span = [(idx[mid] - idx[days[0]]) / 245, (idx[days[-1]] - idx[mid] + 1) / 245]
    res = {}           # (帯, 遅れ, 前半/後半) → [その日の損益の並び]
    progress("信用残（空売りできたか）を読んでいます")
    codes = set()
    for d in days:
        g = _load(cache / f"{d}.json.gz")
        if g:
            codes |= {r["c"] for r in g["rows"]}
    stab = short_table(cfg.data_dir, codes)
    sh = dict(yes=0, no=0, unk=0)
    gapband: dict = {}
    openband: dict = {}
    check = []
    risk_days, risk_trades = [], []         # 空売りできた株・寄りから3分後（フォワードテストと同じ）の1日・1回
    ex: dict = {}                           # (株, 売る時刻, 銘柄の数, 決まり, 前半/後半, 0 そのまま・1 1306を引く・2 2516を引く) → [日ごとの並び]
    nmax = max(NS)
    used = bad = 0
    for d in days:
        g = _load(cache / f"{d}.json.gz")
        if not g:
            continue
        used += 1
        h = 0 if d < mid else 1
        rows, srows = [], []
        for r in g["rows"]:
            if "0" not in r["ent"]:
                continue
            # 日足は株式分割を直した値段、分足は実際の値段。寄り値どうしの比で日足を実際の値段に戻す
            f = r["m0"] / r["op"]
            if abs(f - 1) > 0.002:
                check.append((d, r["c"], r["op"], r["m0"]))
            pc, cl = r["pc"] * f, r["cl"] * f
            if pc < MIN_PX or abs(cl / r["m0"] - 1) > 2 * limit_of(pc) / pc:
                bad += len(rows) < N           # 値幅制限より外に動いた＝日足か分足がおかしい
                continue
            ok = shortable(stab, r["c"], d)
            if len(rows) < nmax:
                if len(rows) < N:
                    sh["yes" if ok else "unk" if ok is None else "no"] += 1
                rows.append(dict(r, pc=pc, cl=cl, f=f))
            if ok and len(srows) < nmax:
                srows.append(dict(r, pc=pc, cl=cl, f=f))
            if len(rows) >= nmax and len(srows) >= nmax:
                break
        # 買い戻し方・相場を引く・銘柄の数
        ixs = g.get("ix", {})
        done_: dict = {}
        for r in {id(x): x for x in rows + srows}.values():
            b = r.get("b") or []
            res_r = {}
            for dl in EDELAYS:
                t = r["t0"] + dl
                i0 = next((k for k in range(len(b)) if t <= b[k][0] <= t + 2), None)
                if i0 is None:
                    continue
                e = b[i0][1]
                per = {}
                for rule, (px, mx) in exits(b, i0, e, r["cl"]).items():
                    v = -(px / e - 1) - cost - lend
                    hs = [_ix_ret(ixs.get(c), b[i0][0], mx) for c in INDEXES]
                    per[rule] = (v, v + hs[0] if hs[0] is not None else None, v + hs[1] if hs[1] is not None else None)
                res_r[dl] = per
            done_[r["c"]] = res_r
        for sel, lst in (("all", rows), ("s", srows)):
            for dl in EDELAYS:
                for n in NS:
                    pick_ = [done_[r["c"]].get(dl) for r in lst[:n]]
                    pick_ = [x for x in pick_ if x]
                    for rule, _nm in RULES:
                        for vi in range(3):
                            xs = [x[rule][vi] for x in pick_ if rule in x and x[rule][vi] is not None]
                            ex.setdefault((sel, dl, n, rule, h, vi), []).append(xs)
        rows, srows = rows[:N], srows[:N]
        for band, lo, sel in (("all", MIN_PX, rows), ("k1", 1000, rows), ("k3", 3000, rows),
                              ("s_all", MIN_PX, srows), ("s_k1", 1000, srows)):
            for dl in DELAYS:
                xs = []
                for r in sel:
                    e = r["ent"].get(str(dl))
                    if r["pc"] >= lo and e:
                        xs.append(-(r["cl"] / e - 1) - cost - lend)
                res.setdefault((band, dl, h), []).append(xs)
        rx = []
        for r in srows:
            e = r["ent"].get("3")
            if e:
                v = -(r["cl"] / e - 1) - cost - lend
                rx.append(v)
                risk_trades.append((v, d, r["c"], e, r["cl"]))
        if rx:
            risk_days.append((sum(rx) / len(rx), d, len(rx)))
        for r in rows:
            e = r["ent"].get("5")
            if not e:
                continue
            v = -(r["cl"] / e - 1) - cost - lend
            gb = next(x for x in (3, 6, 10, 15, 99) if r["gap"] * 100 < x)
            gapband.setdefault(gb, []).append(v)
            late = "9:05までに寄った" if r.get("t0", 540) <= 545 else "9:05より後に寄った"
            openband.setdefault(late, []).append(v)
    if not used:
        return dict(error="分足を読めた日がありません")
    names = dict(all="300円以上の株", k1="1000円以上の株", k3="3000円以上の株",
                 s_all="300円以上・空売りできた株だけ", s_k1="1000円以上・空売りできた株だけ")
    table = [dict(band=names[b], delay=dl, first=_book(res.get((b, dl, 0), []), span[0]),
                  second=_book(res.get((b, dl, 1), []), span[1]))
             for b in ("all", "k1", "k3", "s_all", "s_k1") for dl in DELAYS]
    gb = [dict(band=f"〜{x}%" if x < 99 else "15%〜", n=len(v), win=round(sum(1 for r in v if r > 0) / len(v) * 100, 1),
               avg=round(sum(v) / len(v) * 100, 3)) for x, v in sorted(gapband.items())]
    ob = [dict(band=k, n=len(v), win=round(sum(1 for r in v if r > 0) / len(v) * 100, 1),
               avg=round(sum(v) / len(v) * 100, 3)) for k, v in sorted(openband.items())]
    risk_days.sort()
    risk_trades.sort()
    dm = [v for v, *_ in risk_days]
    risk = dict(days=len(dm), trades=len(risk_trades),
                worst_days=[dict(day=d, n=n, pct=round(v * 100, 2), yen=round(v * 1_000_000)) for v, d, n in risk_days[:10]],
                worst_trades=[dict(day=d, code=c, entry=e, close=cl, pct=round(v * 100, 2), yen=round(v * 100_000))
                              for v, d, c, e, cl in risk_trades[:15]],
                lose2=sum(1 for v in dm if v <= -0.02), lose5=sum(1 for v in dm if v <= -0.05),
                trade10=sum(1 for v, *_ in risk_trades if v <= -0.10), trade20=sum(1 for v, *_ in risk_trades if v <= -0.20),
                best_day=round(max(dm) * 1_000_000) if dm else None)
    def bk(sel, dl, n, rule, vi):
        f_ = _book(ex.get((sel, dl, n, rule, 0, vi), []), span[0])
        s_ = _book(ex.get((sel, dl, n, rule, 1, vi), []), span[1])
        a_ = _book(ex.get((sel, dl, n, rule, 0, vi), []) + ex.get((sel, dl, n, rule, 1, vi), []), span[0] + span[1])
        return dict(first=f_, second=s_, all=a_)
    names_r = dict(RULES)
    prim = [dict(rule=k, name=names_r[k], raw=bk("s", 3, N, k, 0), h1306=bk("s", 3, N, k, 1), h2516=bk("s", 3, N, k, 2))
            for k, _n in RULES]
    best = max(prim, key=lambda x: x["raw"]["first"].get("t") or -99)
    nsr = [dict(n=n, raw=bk("s", 3, n, "close", 0), h1306=bk("s", 3, n, "close", 1), h2516=bk("s", 3, n, "close", 2))
           for n in NS]
    grid = [dict(sel=sel, delay=dl, n=n, rule=k, name=names_r[k],
                 first=_book(ex.get((sel, dl, n, k, 0, 0), []), span[0]), second=_book(ex.get((sel, dl, n, k, 1, 0), []), span[1]),
                 second_h=_book(ex.get((sel, dl, n, k, 1, 1), []), span[1]))
            for sel in ("s", "all") for dl in EDELAYS for n in NS for k, _n in RULES]
    return dict(exits=prim, best_rule=best["rule"], ns=nsr, grid=grid, short=sh, openband=ob, risk=risk, title=f"窓売りを分足で確かめる {days[0]}〜{days[-1]}", cost=cost * 100, days=len(days), used=used,
                half=[days[0], mid, days[-1]], table=table, gapband=gb, mismatch=len(check), bad=bad,
                mismatch_ex=[dict(day=a, code=b, daily=c, minute=e) for a, b, c, e in check[:10]],
                notes="　".join(notes))
