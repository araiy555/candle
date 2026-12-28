"""窓売りを分足で確かめる（研究専用）。

④の C（前の日に日経が下げた日、窓の一番大きい10銘柄を売り、引けで買い戻す）は、本当の寄り値を見てから銘柄を選び、
その寄り値で売ったことにしていた。実際には寄ってからでないと窓の大きさは分からないので、
寄り値で銘柄を選び（寄りで分かる）、時間ではなく値段の動きで売る・買い戻す。
売り方：寄り値で売る／寄り値から +1・2・3% 上がったら売る／寄りから1%以上下げたあと、安値から +1・2・3% 戻ったら売る／
+1% 以上上がったあと、前の1分の安値を割ったら売る（高値を抜けずに落ちた）。条件はその1分の終値で見て、次の1分の始値で売る。
買い戻し方：引け／利益確定／損切り／両方／トレーリング（どれにも届かなければ引け）。午後まで寄らなかった株は外す。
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
LAST = 15 * 60 + 25           # 15:25 からは引けの板寄せ（分足の売り・買い戻しはその前まで）
ENTRIES = ([("open", "寄り値で売る")]
           + [(f"up{x}", f"寄り値から{x}%上がったら売る") for x in (1, 2, 3)]
           + [(f"rb{x}", f"寄りから1%以上下げたあと、安値から{x}%戻ったら売る") for x in (1, 2, 3)]
           + [("fail", "1%以上上がったあと、前の1分の安値を割ったら売る（高値を抜けずに落ちた）")])
TPM = (3, 5)                  # 利益確定を成行で：終値で見て次の1分の始値で買い戻す（指値を使わない）
RULES = ([("close", "引けで買い戻す")]
         + [(f"tp{x}", f"{x}%下がったら買い戻す（利益確定・下がらなければ引け）") for x in (1, 2, 3, 5)]
         + [(f"sl{y}", f"{y}%上がったら買い戻す（損切り・上がらなければ引け）") for y in (2, 3, 5, 10)]
         + [(f"tp{x}sl{y}", f"{x}%下がったら利益確定・{y}%上がったら損切り（どちらも無ければ引け）")
            for x, y in ((2, 3), (2, 5), (3, 5), (3, 10), (5, 10))]
         + [(f"tr{z}", f"いちばん下がったところから{z}%戻ったら買い戻す（戻らなければ引け）") for z in (1, 2, 3)]
         + [(f"tpm{x}", f"{x}%下がったのを1分足の終値で見て、次の1分に成行で買い戻す（下がらなければ引け）") for x in TPM])
MIN_PX = 300
MIN_FIRST = 100               # 前半で選ぶとき、売買がこの回数より少ないルールは選ばない
MIN_TV = 3e8
DELAYS = (0, 1, 3, 5, 10, 15, 30)   # 保存データ（ent）の形を変えないために残す。集計には使わない
LEND = 1.15
WORKERS = 3
ADOPT = ("up3", 20, "tp5")    # 採用したルール：寄り値から3%上がったら売る・5%下がったら買い戻す（下がらなければ引け）・20銘柄
ADOPT_COSTS = (0.15, 0.25)    # 採用したルールで、1回の費用（手数料・スリッページ・貸株料をまとめて）をこれにした場合も出す
OPEN_MIN = 9 * 60             # 9:00 の1分（分足の時刻は 0 時からの分）
A_GAPS = (0.02, 0.03)         # 寄った順の版：窓がこれ以上で寄った株だけ
A_LAST = 11 * 60 + 30         # 寄った順の版：前場（11:30 まで）に寄った株だけ
X_MAX = 400                   # 寄った順の版で、窓の大きい順 CAND より後ろも読む数（窓が A_GAPS の小さいほう以上の株だけ）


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


def _path_exit(b, i0, e, cl, up=None, dn=None, trail=None, mkt=False):
    """売り（e で売った）を、分足 b[i0:] でどこで買い戻すか。(値段, 分) か引けまで持てば (cl, None)。
    同じ1分の中で損切りと利益確定の両方に届いたら、損切りが先だったとみなす（自分に甘くしない）。
    戻ったら買い戻す（trail）は、その前の分までの一番下から数える。
    mkt：利益確定を、その1分の終値で見て次の1分の始値（成行）で買い戻す（指値で決まった値段で買えたことにしない）。"""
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
        if dn and mkt:
            if _c <= e * (1 - dn):
                if k + 1 < len(b) and b[k + 1][0] < LAST and b[k + 1][1] > 0:
                    return b[k + 1][1], b[k + 1][0]
                return cl, None
        elif dn:
            lv = e * (1 - dn)
            if o <= lv:
                return o, m
            if lo <= lv:
                return lv, m
        low = min(low, lo)
    return cl, None


def exits(b, i0, e, cl) -> dict:
    """RULES ごとの (買い戻しの値段, 分 か None＝引け)。"""
    out = {"close": (cl, None)}
    for x in (1, 2, 3, 5):
        out[f"tp{x}"] = _path_exit(b, i0, e, cl, dn=x / 100)
    for y in (2, 3, 5, 10):
        out[f"sl{y}"] = _path_exit(b, i0, e, cl, up=y / 100)
    for x, y in ((2, 3), (2, 5), (3, 5), (3, 10), (5, 10)):
        out[f"tp{x}sl{y}"] = _path_exit(b, i0, e, cl, up=y / 100, dn=x / 100)
    for z in (1, 2, 3):
        out[f"tr{z}"] = _path_exit(b, i0, e, cl, trail=z / 100)
    for x in TPM:
        out[f"tpm{x}"] = _path_exit(b, i0, e, cl, dn=x / 100, mkt=True)
    return out


def entries(b, m0) -> dict:
    """ENTRIES ごとの (売る分足の位置, 売る値段)。条件に届かなければ入れない。
    b は寄った1分からの分足 [分, 始, 高, 安, 終]。条件はその1分の終値で見て、次の1分の始値で売る（自分に甘くしない）。"""
    out = {"open": (0, b[0][1])} if b and b[0][1] > 0 else {}

    def nxt(k):
        return (k + 1, b[k + 1][1]) if k + 1 < len(b) and b[k + 1][0] < LAST and b[k + 1][1] > 0 else None
    for x in (1, 2, 3):
        k = next((k for k in range(len(b)) if b[k][0] < LAST and b[k][4] >= m0 * (1 + x / 100)), None)
        if k is not None and nxt(k):
            out[f"up{x}"] = nxt(k)
        low = float("inf")
        for k in range(len(b)):
            if b[k][0] >= LAST:
                break
            low = min(low, b[k][3])
            if low <= m0 * 0.99 and b[k][4] >= low * (1 + x / 100):
                if nxt(k):
                    out[f"rb{x}"] = nxt(k)
                break
    hi = 0.0
    for k in range(len(b)):
        if b[k][0] >= LAST:
            break
        hi = max(hi, b[k][2])
        if k and hi >= m0 * 1.01 and b[k][4] < b[k - 1][3]:
            if nxt(k):
                out["fail"] = nxt(k)
            break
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
        return out

    def more_of(d):
        """寄った順の版のため、窓の大きい順で CAND より後ろでも、窓が A_GAPS の小さいほう以上の株。"""
        return [x for x in cands_of(d)[CAND:CAND + X_MAX] if x[1] >= min(A_GAPS) - 0.005]
    need = [d for d in days if _load(cache / f"{d}.json.gz") is None]
    progress(f"読み終わっている日：{len(days) - len(need)}/{len(days)}日。残り {len(need)}日を S3 から読みます")
    t0, done = time.time(), 0
    jobs = ((str(cfg.data_dir), d, cands_of(d)[:CAND], str(cache / f"{d}.json.gz")) for d in need)
    for d, err in _parallel(jobs, workers):
        done += 1
        left = (time.time() - t0) / done * (len(need) - done) / 60
        progress(f"{d} を読みました（{done}/{len(need)}日・残り約{left:.0f}分）" if not err else f"{d} を読めませんでした（{err}）")
    # 寄った順の版：窓の大きい順で CAND より後ろの株も読む（その日に窓が2%以上の株が多い日だけ）
    xjobs = [(d, more_of(d)) for d in days if _load(cache / f"{d}.x.json.gz") is None]
    xjobs = [(d, m) for d, m in xjobs if m]
    progress(f"寄った順の版のために、もっと多くの株を読む日：残り {len(xjobs)}日")
    t0, done = time.time(), 0
    for d, err in _parallel(((str(cfg.data_dir), d, m, str(cache / f"{d}.x.json.gz")) for d, m in xjobs), workers):
        done += 1
        left = (time.time() - t0) / done * (len(xjobs) - done) / 60
        progress(f"{d} の残りの株を読みました（{done}/{len(xjobs)}日・残り約{left:.0f}分）" if not err else f"{d} を読めませんでした（{err}）")
    lend = LEND / 100 / 365 * 7 / 5
    mid = days[len(days) // 2]
    span = [(idx[mid] - idx[days[0]]) / 245, (idx[days[-1]] - idx[mid] + 1) / 245]
    progress("信用残（空売りできたか）を読んでいます")
    codes = set()
    for d in days:
        g = _load(cache / f"{d}.json.gz")
        if g:
            codes |= {r["c"] for r in g["rows"]}
    stab = short_table(cfg.data_dir, codes)
    sh = dict(yes=0, no=0, unk=0)
    check = []
    ex: dict = {}                           # (株, 売り方, 銘柄の数, 買い戻し方, 前半/後半, 0 そのまま・1 1306を引く・2 2516を引く) → [日ごとの並び]
    tr: dict = {}                           # (売り方, 銘柄の数, 買い戻し方) → [(日, [(損益, 銘柄, 売り値, 買い戻し値)])]（空売りできた株だけ）
    trig = {k: [0, 0] for k, _n in ENTRIES}   # 売り方ごと：条件に届いた数・選んだ数
    nmax = max(NS)
    used = bad = 0
    tr9: list = []                          # 採用したルールを、9:00 に寄った株だけで：[(日, [売買], 9:00 に寄った空売りできた株の数)]
    ar0 = ADOPT[2]                          # 寄った順の版は、採用した買い戻し方と、それを成行にしたもの（tp5 → tpm5）の両方を出す
    a_rules = [ar0] + ([f"tpm{ar0[2:]}"] if ar0[:2] == "tp" and ar0[2:].isdigit() and int(ar0[2:]) in TPM else [])
    tra = {(g_, ru): [] for g_ in A_GAPS for ru in a_rules}   # 寄った順に：[(日, [売買], 条件に合って前場に寄った株の数)]
    a_short = 0                             # 寄った順の版で、読んだ株が足りなかったかもしれない日
    for d in days:
        g = _load(cache / f"{d}.json.gz")
        if not g:
            continue
        used += 1
        h = 0 if d < mid else 1
        rows, srows, srows9 = [], [], []
        pool_a = []                         # 寄った順の版：空売りできた・前場に寄った・窓が A_GAPS の小さいほう以上の株（全部）
        gx = _load(cache / f"{d}.x.json.gz")
        more = gx["rows"] if gx else []
        if not gx and more_of(d):
            a_short += 1
        n_main = len(g["rows"])
        for k_r, r in enumerate(g["rows"] + more):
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
            if ok and r.get("t0", 9999) <= A_LAST and r["gap"] >= min(A_GAPS):
                pool_a.append(dict(r, pc=pc, cl=cl, f=f))
            if k_r >= n_main:
                continue
            if len(rows) < nmax:
                if len(rows) < N:
                    sh["yes" if ok else "unk" if ok is None else "no"] += 1
                rows.append(dict(r, pc=pc, cl=cl, f=f))
            if ok and len(srows) < nmax:
                srows.append(dict(r, pc=pc, cl=cl, f=f))
            if ok and r.get("t0") == OPEN_MIN and len(srows9) < ADOPT[1]:
                srows9.append(dict(r, pc=pc, cl=cl, f=f))     # 9:00 の1分に寄った株だけ（本番で 9:00 に注文を置ける株）
        # 売り方（値段の条件）× 買い戻し方 × 銘柄の数・相場を引く
        ixs = g.get("ix", {})
        done_: dict = {}
        pick_a = {}
        for g_ in A_GAPS:                   # 寄った時刻の順（同じ1分なら窓の大きい順）に、上から最大 20 銘柄
            xs_ = sorted((r for r in pool_a if r["gap"] >= g_), key=lambda r: (r["t0"], -r["gap"]))
            pick_a[g_] = (xs_[:ADOPT[1]], len(xs_))
        for r in {id(x): x for x in rows + srows + srows9 + pool_a}.values():
            b = r.get("b") or []
            res_r = {}
            for ent, (i0, e) in entries(b, r["m0"]).items():
                per = {}
                for rule, (px, mx) in exits(b, i0, e, r["cl"]).items():
                    if rule == "close":
                        continue
                    v = -(px / e - 1) - cost - lend
                    hs = [_ix_ret(ixs.get(c), b[i0][0], mx) for c in INDEXES]
                    per[rule] = (v, v + hs[0] if hs[0] is not None else None, v + hs[1] if hs[1] is not None else None, e, px)
                res_r[ent] = per
            done_[id(r)] = res_r
        for sel, lst in (("all", rows), ("s", srows)):
            for ent, _en in ENTRIES:
                if sel == "s":
                    trig[ent][0] += sum(1 for r in lst[:N] if ent in done_[id(r)])
                    trig[ent][1] += len(lst[:N])
                for n in NS:
                    pick_ = [(r["c"], done_[id(r)].get(ent)) for r in lst[:n]]
                    pick_ = [(c, x) for c, x in pick_ if x]
                    for rule, _nm in RULES:
                        if rule == "close":
                            continue
                        for vi in range(3):
                            xs = [x[rule][vi] for _c, x in pick_ if x[rule][vi] is not None]
                            ex.setdefault((sel, ent, n, rule, h, vi), []).append(xs)
                        if sel == "s":
                            tr.setdefault((ent, n, rule), []).append(
                                (d, [(x[rule][0], c, x[rule][3], x[rule][4], x[rule][1], x[rule][2]) for c, x in pick_]))
        ae_, an_, ar_ = ADOPT
        pk9 = [(r["c"], done_[id(r)].get(ae_)) for r in srows9[:an_]]
        tr9.append((d, [(x[ar_][0], c, x[ar_][3], x[ar_][4], x[ar_][1], x[ar_][2]) for c, x in pk9 if x], len(srows9)))
        for g_, (lst_, k_) in pick_a.items():
            pk = [(r["c"], done_[id(r)].get(ae_), r["t0"]) for r in lst_]
            for ru in a_rules:
                tra[(g_, ru)].append((d, [(x[ru][0], c, x[ru][3], x[ru][4], x[ru][1], x[ru][2], t0_) for c, x, t0_ in pk if x], k_))
    if not used:
        return dict(error="分足を読めた日がありません")
    names_e, names_r = dict(ENTRIES), dict(RULES)
    xrules = [k for k, _n in RULES if k != "close"]

    def bk(sel, ent, n, rule, vi):
        f_ = _book(ex.get((sel, ent, n, rule, 0, vi), []), span[0])
        s_ = _book(ex.get((sel, ent, n, rule, 1, vi), []), span[1])
        a_ = _book(ex.get((sel, ent, n, rule, 0, vi), []) + ex.get((sel, ent, n, rule, 1, vi), []), span[0] + span[1])
        return dict(first=f_, second=s_, all=a_)

    def row(ent, n, rule):
        return dict(entry=ent, ename=names_e[ent], n=n, rule=rule, name=names_r[rule],
                    raw=bk("s", ent, n, rule, 0), h1306=bk("s", ent, n, rule, 1), h2516=bk("s", ent, n, rule, 2))
    # 前半だけで選ぶ：空売りできた株・前半の売買が MIN_FIRST 回以上の中で、前半の t がいちばん大きいもの
    cand = []
    for ent, _e in ENTRIES:
        for n in NS:
            for rule in xrules:
                f_ = _book(ex.get(("s", ent, n, rule, 0, 0), []), span[0])
                if f_.get("trades", 0) >= MIN_FIRST and f_.get("t") is not None:
                    cand.append((f_["t"], ent, n, rule))
    if not cand:
        return dict(error="前半に、売買が足りるルールがありません")
    cand.sort(reverse=True)
    _t, be, bn, br = cand[0]
    best = row(be, bn, br)
    combos = sorted((row(ent, N, rule) for ent, _e in ENTRIES for rule in xrules),
                    key=lambda x: -(x["raw"]["first"].get("t") or -99))
    top = [row(ent, n, rule) for _t, ent, n, rule in cand[:20]]
    nsr = [row(be, n, br) for n in NS]
    grid = [dict(sel=sel, entry=ent, ename=names_e[ent], n=n, rule=k, name=names_r[k],
                 first=_book(ex.get((sel, ent, n, k, 0, 0), []), span[0]), second=_book(ex.get((sel, ent, n, k, 1, 0), []), span[1]),
                 second_h=_book(ex.get((sel, ent, n, k, 1, 1), []), span[1]))
            for sel in ("s", "all") for ent, _e in ENTRIES for n in NS for k in xrules]
    # 選んだルールで、どれくらい負けることがあるか
    def risk_of(key, slot=None):
        """slot：1銘柄に入れる割合（None＝100万円をその日に売れた銘柄で等分）。"""
        rd, rt = [], []
        for d, xs, *_k in (tr.get(key, []) if isinstance(key, tuple) else key):
            if xs:
                rd.append((sum(x[0] for x in xs) * slot if slot else sum(x[0] for x in xs) / len(xs), d, len(xs)))
                rt += [(v, d, c, e, px) for v, c, e, px, *_h in xs]
        rd.sort()
        rt.sort()
        dm = [v for v, *_ in rd]
        eq = peak = dd = 0.0
        for v in [v for _d, v in sorted((d, v) for v, d, _n in rd)]:
            eq += v
            peak = max(peak, eq)
            dd = max(dd, peak - eq)
        return dict(days=len(dm), trades=len(rt), per_day=round(len(rt) / len(dm), 1) if dm else None,
                    worst_days=[dict(day=d, n=n, pct=round(v * 100, 2), yen=round(v * 1_000_000)) for v, d, n in rd[:10]],
                    worst_trades=[dict(day=d, code=c, entry=round(e, 1), exit=round(px, 1), pct=round(v * 100, 2), yen=round(v * 100_000))
                                  for v, d, c, e, px in rt[:15]],
                    lose2=sum(1 for v in dm if v <= -0.02), lose5=sum(1 for v in dm if v <= -0.05),
                    trade10=sum(1 for v, *_ in rt if v <= -0.10), trade20=sum(1 for v, *_ in rt if v <= -0.20),
                    best_day=round(max(dm) * 1_000_000) if dm else None, worst_day=round(min(dm) * 1_000_000) if dm else None,
                    max_dd=round(dd * 1_000_000), plus_days=sum(1 for v in dm if v > 0))
    risk = risk_of((be, bn, br))
    # 採用したルール：費用を変えた成績と、負け方（2通りのお金の分け方）
    ae, an, ar = ADOPT
    base_cost = cost + lend

    def adopt_of(trs, how, rule=None):
        rule = rule or ar
        lines = []
        for label, cc in [(f"今の費用（{cost * 100:g}%＋貸株料）", base_cost)] + [(f"1回 {c_:g}%（手数料・スリッページ・貸株料をまとめて）", c_ / 100)
                                                                         for c_ in ADOPT_COSTS]:
            out_ = dict(label=label, cost=round(cc * 100, 4))
            for vi, nm in ((0, "raw"), (4, "h1306"), (5, "h2516")):
                per_h = [[], []]
                for d, xs, *_k in trs:
                    vs = [x[vi] for x in xs]
                    vs = [v + base_cost - cc for v in vs if v is not None]
                    per_h[0 if d < mid else 1].append(vs)
                out_[nm] = dict(first=_book(per_h[0], span[0]), second=_book(per_h[1], span[1]), all=_book(per_h[0] + per_h[1], span[0] + span[1]))
            lines.append(out_)
        return dict(entry=ae, ename=names_e[ae], n=an, rule=rule, name=names_r[rule], costs=lines,
                    risk_split=risk_of(trs), risk_slot=risk_of(trs, 1 / an), how=how)
    base_how = (f"前の20日の平均売買代金が{MIN_TV / 1e8:g}億円以上・前の日の終値が{MIN_PX}円以上・寄りでストップ高でない株を、"
                f"窓（寄り値÷前の日の終値−1）の大きい順に並べ、空売りできた株（その日より前に分かっていた最新の週に信用売り残があった株）")
    adopt = adopt_of(tr.get(ADOPT, []), base_how + f"だけで上から{an}銘柄。その{an}銘柄のうち、「{names_e[ae]}」の条件に届いた株だけを売る"
                                                   f"（届かなかった株は売らない）。午後まで寄らなかった株は外す")
    adopt9 = adopt_of(tr9, base_how + f"のうち、9:00 の1分に寄った株だけで上から{an}銘柄（9:01 より後に寄った株は外す）。"
                                      f"その中で「{names_e[ae]}」の条件に届いた株だけを売る")
    n9 = [k for _d, _x, k in tr9]
    adopt9["pool"] = dict(avg=round(sum(n9) / len(n9), 1) if n9 else None, short=sum(1 for k in n9 if k < an), days=len(n9))
    adopt["alt9"] = adopt9
    alt_a = []
    for g_, ru in tra:
        a_ = adopt_of(tra[(g_, ru)], f"前の20日の平均売買代金が{MIN_TV / 1e8:g}億円以上・前の日の終値が{MIN_PX}円以上・寄りでストップ高でない・"
                               f"空売りできた株のうち、前場（11:30 まで）に窓 +{g_ * 100:g}%以上で寄った株を、寄った時刻の順"
                               f"（同じ1分なら窓の大きい順）に上から最大{an}銘柄。その中で「{names_e[ae]}」の条件に届いた株だけを売る。"
                               f"その時に分かっていることだけで選ぶので、本番でそのまま動かせます", rule=ru)
        ks = [k for _d, _x, k in tra[(g_, ru)]]
        a_["mkt"] = ru.startswith("tpm")
        a_["gap"] = round(g_ * 100, 2)
        a_["log"] = [[d, c, t0_, round(v * 100, 3), round(e, 1), round(px, 1)] for d, xs, _k in tra[(g_, ru)]
                     for v, c, e, px, _h1, _h2, t0_ in xs]          # 1回ずつ：日・銘柄・寄った分・損益%・売り値・買い戻し値
        a_["pool"] = dict(avg=round(sum(ks) / len(ks), 1) if ks else None, short=sum(1 for k in ks if k < an), days=len(ks),
                          missing=a_short)
        alt_a.append(a_)
    adopt["alt_a"] = alt_a
    trg = [dict(entry=k, name=names_e[k], hit=trig[k][0], picked=trig[k][1]) for k, _n in ENTRIES]
    return dict(adopt=adopt, best=best, combos=combos, top=top, ns=nsr, grid=grid, trig=trg, short=sh, risk=risk,
                title=f"窓売りを分足で確かめる {days[0]}〜{days[-1]}", cost=cost * 100, days=len(days), used=used,
                half=[days[0], mid, days[-1]], mismatch=len(check), bad=bad,
                mismatch_ex=[dict(day=a, code=b, daily=c, minute=e) for a, b, c, e in check[:10]],
                notes="　".join(notes))
