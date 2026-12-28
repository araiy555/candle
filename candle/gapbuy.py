"""窓買いを分足で確かめる（研究専用）。⑤（窓売り）の逆。売買はしない。

下に窓を開けて寄った株（寄り値 ÷ 前の日の終値 − 1 が −2%・−3%・−5% 以下）を、前場（11:30 まで）に寄った順
（同じ1分なら窓の大きい順）に上から 3・5・10・20 銘柄。時間ではなく値段の動きで買い、値段の動きで売る。
  - 買い方：寄りを見てすぐ（寄った次の1分）／寄り値からさらに −1・2・3% 下げたら／寄りから1%以上下げたあと、
    安値から +1・2・3% 戻ったら／1%以上下げたあと、前の1分の高値を超えたら。
    条件はその1分の終値で見て、次の1分の始値で買う（次の1〜2分に約定が無ければ買わない）
  - 売り方：引け／利益確定（指値）／利益確定を成行で（終値で見て次の1分）／損切り／両方／トレーリング
    （どれにも届かなければ引け。15:25 からは引けの板寄せなので、そこからは引け）。同じ1分で損切りと利確の両方に
    届いたら、損切りが先だったとする（自分に甘くしない）
  - 対象日：前の日に日経（1321）が下げた日だけ／毎日
  - 銘柄：前の20日の平均売買代金が3億円以上（前の日までの日足）・前の日の終値が300円以上・寄りでストップ安でない。
    買う値段がストップ安・ストップ高の近く（値幅制限の98%）なら買えないとして外す
  - 日足は株式分割を直した値段なので、分足（実際の値段）に寄り値どうしの比で合わせる
  - 費用は 0.05%・0.15%・0.25%（1回の往復。成行のスプレッド・手数料・すべりをまとめて）。買いなので貸株料は無い
  - 相場（1306 TOPIX・2516 グロース250）の同じ時間の上げ下げを引いた成績も出す
  - 前半の日で、費用0.15%・TOPIXを引いた t がいちばん大きいルールを1つ選び、後半で試す。t は日ごとにまとめる
"""
from __future__ import annotations

import gzip
import json
import math
import os
import time
from collections import defaultdict

from .gapmin import INDEXES, LAST
from .mine import limit_of
from .s3lab import available_days, s3_dir

VERSION = 1
GAPS = (0.02, 0.03, 0.05)
NS = (3, 5, 10, 20)
COSTS = (0.05, 0.15, 0.25)
PICK_COST = 0.15
MIN_PX = 300
MIN_TV = 3e8
MIN_FIRST = 100               # 前半で選ぶとき、売買がこの回数より少ないルールは選ばない
A_LAST = 11 * 60 + 30         # 前場（11:30 まで）に寄った株だけ
CAP = 300                     # 1日に分足を読む株の数の上限（窓の大きい順）
LOT = 50_000                  # 1銘柄 5万円
WORKERS = 3
DAYSETS = (("down", "前の日に日経が下げた日だけ"), ("all", "毎日"))
ENTRIES = ([("open", "寄りを見てすぐ買う（寄った次の1分）")]
           + [(f"dn{x}", f"寄り値からさらに{x}%下げたら買う") for x in (1, 2, 3)]
           + [(f"rb{x}", f"寄りから1%以上下げたあと、安値から{x}%戻ったら買う") for x in (1, 2, 3)]
           + [("turn", "1%以上下げたあと、前の1分の高値を超えたら買う（下げ止まり）")])
TPM = (3, 5)
RULES = ([("close", "引けで売る")]
         + [(f"tp{x}", f"{x}%上がったら売る（利益確定の指値・上がらなければ引け）") for x in (1, 2, 3, 5)]
         + [(f"tpm{x}", f"{x}%上がったのを1分足の終値で見て、次の1分に成行で売る（上がらなければ引け）") for x in TPM]
         + [(f"sl{y}", f"{y}%下がったら売る（損切り・下がらなければ引け）") for y in (2, 3, 5)]
         + [(f"tp{x}sl{y}", f"{x}%上がったら利益確定・{y}%下がったら損切り（どちらも無ければ引け）")
            for x, y in ((2, 3), (3, 3), (3, 5), (5, 3), (5, 5))]
         + [(f"tr{z}", f"いちばん上がったところから{z}%下げたら売る（トレーリング・下げなければ引け）") for z in (1, 2, 3)])


def _ok(x) -> bool:
    return x == x and x > 0


def entries(b: list, m0: float, pc: float) -> dict:
    """{買い方: (買う分足の位置, 買う値段)}。b は寄った1分からの分足 [分, 始, 高, 安, 終]。"""
    lim = limit_of(pc)
    out = {}

    def nxt(k):
        if k + 1 < len(b) and b[k + 1][0] < LAST and b[k + 1][0] <= b[k][0] + 2 and b[k + 1][1] > 0:
            e = b[k + 1][1]
            if pc - lim * 0.98 < e < pc + lim * 0.98:          # ストップ安・ストップ高の近くは買えない
                return (k + 1, e)
            return False
        return None

    def first(cond):
        for k in range(len(b)):
            if b[k][0] >= LAST:
                return None
            if cond(k):
                return nxt(k)
        return None
    r = nxt(0)
    if r:
        out["open"] = r
    for x in (1, 2, 3):
        r = first(lambda k, x=x: b[k][4] <= m0 * (1 - x / 100))
        if r:
            out[f"dn{x}"] = r
        low = [float("inf")]

        def rb(k, x=x):
            low[0] = min(low[0], b[k][3])
            return low[0] <= m0 * 0.99 and b[k][4] >= low[0] * (1 + x / 100)
        r = first(rb)
        if r:
            out[f"rb{x}"] = r
    lo = [float("inf")]

    def turn(k):
        lo[0] = min(lo[0], b[k][3])
        return k > 0 and lo[0] <= m0 * 0.99 and b[k][4] > b[k - 1][2]
    r = first(turn)
    if r:
        out["turn"] = r
    return out


def _path_exit(b, i0, e, cl, up=None, dn=None, trail=None, mkt=False):
    """買い（e で買った）を、分足 b[i0:] でどこで売るか。(値段, 分) か引けまで持てば (cl, None)。
    同じ1分の中で損切りと利益確定の両方に届いたら、損切りが先だったとする。トレーリングは、その前の分までの一番上から数える。"""
    high = e
    for k in range(i0, len(b)):
        m, o, h, lo, c = b[k]
        if m >= LAST:
            break
        for lv in ((e * (1 - dn)) if dn else None, (high * (1 - trail)) if trail else None):
            if lv is not None:
                if o <= lv:
                    return o, m
                if lo <= lv:
                    return lv, m
        if up and mkt:
            if c >= e * (1 + up):
                if k + 1 < len(b) and b[k + 1][0] < LAST and b[k + 1][1] > 0:
                    return b[k + 1][1], b[k + 1][0]
                return cl, None
        elif up:
            lv = e * (1 + up)
            if o >= lv:
                return o, m
            if h >= lv:
                return lv, m
        high = max(high, h)
    return cl, None


def exits(b, i0, e, cl) -> dict:
    out = {"close": (cl, None)}
    for x in (1, 2, 3, 5):
        out[f"tp{x}"] = _path_exit(b, i0, e, cl, up=x / 100)
    for x in TPM:
        out[f"tpm{x}"] = _path_exit(b, i0, e, cl, up=x / 100, mkt=True)
    for y in (2, 3, 5):
        out[f"sl{y}"] = _path_exit(b, i0, e, cl, dn=y / 100)
    for x, y in ((2, 3), (3, 3), (3, 5), (5, 3), (5, 5)):
        out[f"tp{x}sl{y}"] = _path_exit(b, i0, e, cl, up=x / 100, dn=y / 100)
    for z in (1, 2, 3):
        out[f"tr{z}"] = _path_exit(b, i0, e, cl, trail=z / 100)
    return out


def day_rows(bars: dict, cands: list) -> tuple[list, dict]:
    """分足から、候補ごとの売買を作る。cands：[(銘柄, 窓, 寄り値, 引け, 前の日の終値)]（日足＝分割を直した値段）。"""
    out = []
    bad = 0
    for c, gap, op, cl, pc in cands:
        bm = bars.get(c)
        if not bm:
            continue
        ms = sorted(bm)
        first = ms[0]
        if first > A_LAST:
            continue
        m0 = bm[first][0]
        if not m0 or m0 <= 0:
            continue
        f = m0 / op                                   # 日足（分割を直した値段）→ 実際の値段
        if not (0.02 < f < 50):
            bad += 1
            continue
        pc_, cl_ = pc * f, cl * f
        if pc_ < MIN_PX:
            continue
        if abs(bm[ms[-1]][3] / cl_ - 1) > 0.05 or abs(cl_ / m0 - 1) > 2 * limit_of(pc_) / pc_:
            bad += 1                                  # 日足と分足が合わない＝データがおかしい
            continue
        b = [[m] + list(bm[m][:4]) for m in ms if m < 15 * 60 + 31]
        tr = {}
        for ent, (i0, e) in entries(b, m0, pc_).items():
            xs = exits(b, i0, e, cl_)
            tr[ent] = [b[i0][0], round(e, 4), {k: [round(px, 4), -1 if mx is None else mx] for k, (px, mx) in xs.items()}]
        out.append(dict(c=c, gap=round(gap, 5), t0=first, m0=m0, pc=round(pc_, 4), cl=round(cl_, 4), tr=tr))
    return out, dict(bad=bad)


def _work(args) -> str:
    data_dir, d, cands, path = args
    try:
        from .scan import read_day
        _v, _l, bars = read_day(data_dir, d, {c for c, *_ in cands} | set(INDEXES), slim=False)
        rows, info = day_rows(bars, cands)
        ix = {c: [[m, bars[c][m][0], bars[c][m][3]] for m in sorted(bars[c])] for c in INDEXES if bars.get(c)}
        tmp = path + ".part"
        with gzip.open(tmp, "wt", encoding="utf-8") as fh:
            json.dump(dict(v=VERSION, rows=rows, ix=ix, info=info), fh)
        os.replace(tmp, path)
        return ""
    except Exception as e:
        return f"{type(e).__name__}: {e}"


def _load(path):
    try:
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            g = json.load(fh)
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
            done, _ = wait(run_, return_when=FIRST_COMPLETED)
            for fu in done:
                d = run_.pop(fu)
                try:
                    yield d, fu.result()
                except Exception as e:
                    yield d, str(e)


def _stat(days: list) -> dict:
    """days：[その日の売買の損益の並び]。t は日ごとの平均でまとめる。"""
    days = [x for x in days if x]
    if not days:
        return dict(trades=0, days=0)
    dm = [sum(x) / len(x) for x in days]
    allx = [v for x in days for v in x]
    n = len(dm)
    m = sum(dm) / n
    sd = math.sqrt(sum((v - m) ** 2 for v in dm) / (n - 1)) if n > 1 else 0
    return dict(days=n, trades=len(allx), win=round(sum(1 for v in allx if v > 0) / len(allx) * 100, 1),
                avg=round(sum(allx) / len(allx) * 100, 4), t=round(m / (sd / math.sqrt(n)), 2) if sd and n >= 5 else None)


def money(days: list, n: int) -> dict:
    """1銘柄 LOT 円。days：[(日, [損益…])]。"""
    eq = peak = dd = 0.0
    worst = []
    yearly: dict = defaultdict(float)
    tot = 0.0
    for d, xs in days:
        if not xs:
            continue
        y = sum(xs) * LOT
        tot += y
        yearly[d[:4]] += y
        eq += y
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
        worst.append((y, d, len(xs)))
    worst.sort()
    return dict(total=round(tot), worst_day=round(worst[0][0]) if worst else None,
                worst_days=[dict(day=d, yen=round(y), n=k) for y, d, k in worst[:10]], max_dd=round(-dd),
                yearly={k: round(v) for k, v in sorted(yearly.items())}, max_open=n, capital=n * LOT,
                plus_days=sum(1 for y, *_ in worst if y > 0), days=len(worst))


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    from .fundamental import _avg_tv
    from .mine import daily_tables
    workers = max(1, int(p.get("workers", WORKERS)))
    step = 2 if p.get("quick") else max(1, int(p.get("step", 1)))     # 速い版は1日おき
    progress("S3にある分足の日付を調べています")
    mdays = set(available_days("minute"))
    cal, data, _e, _m, notes, _info, _s, bench = daily_tables(cfg.data_dir, progress)
    nk = {b[0]: b[4] for b in bench}
    idx = {d: i for i, d in enumerate(cal)}
    days, down = [], set()
    for d in sorted(mdays):
        i = idx.get(d)
        if i is None or i < 25:
            continue
        days.append(d)
        a, b = nk.get(cal[i - 2]), nk.get(cal[i - 1])
        if a and b and b < a:
            down.add(d)
    days = days[::step]
    if len(days) < 40:
        return dict(error=f"分足のある日が足りません（{len(days)}日）")
    cache = s3_dir(cfg.data_dir) / "gapbuy"
    cache.mkdir(parents=True, exist_ok=True)

    def cands_of(d):
        i = idx[d]
        out = []
        for c, (o, cl, tv) in data.items():
            pc, op, ce = cl[i - 1], o[i], cl[i]
            if not (_ok(pc) and _ok(op) and _ok(ce)) or pc < MIN_PX * 0.5:
                continue
            gap = op / pc - 1
            if gap > -min(GAPS) + 0.005:
                continue
            if op <= pc - limit_of(pc) * 0.98:            # 寄りでストップ安
                continue
            if (_avg_tv(tv, i - 1) or 0) < MIN_TV:          # ⑤と同じ数え方（前の日までの日足）
                continue
            out.append((c, gap, op, ce, pc))
        out.sort(key=lambda x: x[1])
        return out[:CAP]
    need = [d for d in days if _load(cache / f"{d}.json.gz") is None]
    progress(f"読み終わっている日：{len(days) - len(need)}/{len(days)}日。残り {len(need)}日を S3 から読みます")
    t0, done = time.time(), 0
    jobs = ((str(cfg.data_dir), d, cands_of(d), str(cache / f"{d}.json.gz")) for d in need)
    for d, err in _parallel(jobs, workers):
        done += 1
        left = (time.time() - t0) / done * (len(need) - done) / 60
        progress(f"{d} を読みました（{done}/{len(need)}日・残り約{left:.0f}分）" if not err else f"{d} を読めませんでした（{err}）")
    progress("ルールごとに数えています")
    return evaluate({d: _load(cache / f"{d}.json.gz") for d in days}, down, notes)


def _ix_table(ix: list | None):
    """相場の分足 [分, 始, 終] から、{分: その分以降で最初の足の始値} と引け。"""
    if not ix:
        return None
    at, j = {}, len(ix) - 1
    for m in range(15 * 60 + 31, 8 * 60 + 59, -1):
        while j >= 0 and ix[j][0] >= m:
            j -= 1
        if j + 1 < len(ix):
            at[m] = ix[j + 1][1]
    return at, ix[-1][2]


def _ixr(tab, m0, m1):
    if not tab:
        return None
    at, cl = tab
    a = at.get(m0)
    b = cl if m1 is None or m1 < 0 else at.get(m1)
    return b / a - 1 if a and b else None


def _sel(g_: dict, gp: float) -> list:
    """窓が gp 以上の下げで、前場に寄った株を、寄った順（同じ1分なら窓の大きい順）に。"""
    return sorted((r for r in g_["rows"] if r["gap"] <= -gp and r["t0"] <= A_LAST), key=lambda r: (r["t0"], r["gap"]))


def _trades(lst: list, tabs: list, ent: str, k: str, n: int, detail: bool = False) -> list:
    """寄った順の上から n 銘柄の、ある買い方・売り方の売買。[(損益, 1306を引く, 2516を引く[, 銘柄, 買った分, 売った分, 買値, 売値])]"""
    lst = lst[:n]
    out = []
    for r in lst:
        t = r["tr"].get(ent)
        if not t:
            continue
        m1, e, xs = t
        px, mx = xs[k]
        v = px / e - 1
        h1, h2 = (_ixr(tb, m1, mx) for tb in tabs)
        x = (v, v - h1 if h1 is not None else None, v - h2 if h2 is not None else None)
        out.append(x + ((r["c"], m1, mx, e, px) if detail else ()))
    return out


def evaluate(loaded: dict, down: set, notes=()) -> dict:
    """loaded：{日: 保存した中身}。ここからは S3 を読まない。"""
    days = [d for d in sorted(loaded) if loaded[d]]
    if len(days) < 10:
        return dict(error="分足を読めた日がありません")
    mid = days[len(days) // 2]
    tabs = {d: [_ix_table(loaded[d].get("ix", {}).get(c)) for c in INDEXES] for d in days}
    ex: dict = defaultdict(list)      # (日の種類, 窓, 買い方, 銘柄の数, 売り方) → [(日, [(損益, 1306を引く, 2516を引く)])]
    pool = {(ds, g): [] for ds, _n in DAYSETS for g in GAPS}
    bad = 0
    nmax = max(NS)
    for d in days:
        g_ = loaded[d]
        bad += (g_.get("info") or {}).get("bad", 0)
        sets = [ds for ds, _n in DAYSETS if ds == "all" or d in down]
        for gp in GAPS:
            lst = _sel(g_, gp)
            for ds in sets:
                pool[(ds, gp)].append(len(lst))
            for ent, _e in ENTRIES:
                # 銘柄の数は、寄った順に上から n 銘柄（買う条件に届かなかった株も1つと数える）
                flags = [bool(r["tr"].get(ent)) for r in lst[:nmax]]
                cnts = {n: sum(flags[:n]) for n in NS}
                for k, _r in RULES:
                    per = _trades(lst, tabs[d], ent, k, nmax)
                    for n in NS:
                        for ds in sets:
                            ex[(ds, gp, ent, n, k)].append((d, per[:cnts[n]]))
    names_e, names_r = dict(ENTRIES), dict(RULES)

    def stats(key, cost, vi):
        tr = ex.get(key, [])
        f_ = [[x[vi] - cost / 100 for x in xs if x[vi] is not None] for d, xs in tr if d < mid]
        s_ = [[x[vi] - cost / 100 for x in xs if x[vi] is not None] for d, xs in tr if d >= mid]
        return dict(first=_stat(f_), second=_stat(s_), all=_stat(f_ + s_))

    def row(key, full=False):
        ds, gp, ent, n, k = key
        out = dict(days=ds, dname=dict(DAYSETS)[ds], gap=round(gp * 100, 1), entry=ent, ename=names_e[ent], n=n, rule=k,
                   name=names_r[k], c15={nm: stats(key, PICK_COST, vi) for vi, nm in ((0, "raw"), (1, "h1306"), (2, "h2516"))})
        if full:
            out["costs"] = {str(c): {nm: stats(key, c, vi) for vi, nm in ((0, "raw"), (1, "h1306"), (2, "h2516"))} for c in COSTS}
            tr = ex.get(key, [])
            out["money"] = money([(d, [x[0] - PICK_COST / 100 for x in xs]) for d, xs in tr], n)
            out["money_h"] = money([(d, [x[1] - PICK_COST / 100 for x in xs if x[1] is not None]) for d, xs in tr], n)
            out["log"] = [[d, x[3], x[4], x[5], round(x[6], 1), round(x[7], 1), round((x[0] - PICK_COST / 100) * 100, 3)]
                          for d, _xs in tr for x in _trades(_sel(loaded[d], gp), tabs[d], ent, k, n, detail=True)]
        return out
    # 前半だけで選ぶ：費用0.15%・TOPIXを引いた前半の t がいちばん大きいもの（前半の売買が MIN_FIRST 回以上）
    cand = []
    for key in ex:
        st = stats(key, PICK_COST, 1)["first"]
        if st.get("trades", 0) >= MIN_FIRST and st.get("t") is not None:
            cand.append((st["t"], key))
    if not cand:
        return dict(error="前半に、売買が足りるルールがありません")
    cand.sort(key=lambda x: -x[0])
    bkey = cand[0][1]
    ds, gp, be, bn, br = bkey
    best = row(bkey, full=True)
    top = [row(k) for _t, k in cand[:30]]
    by_rule = sorted((row((ds, gp, be, bn, k)) for k, _r in RULES),
                     key=lambda x: -(x["c15"]["h1306"]["first"].get("t") or -99))
    by_entry = sorted((row((ds, gp, e, bn, br)) for e, _n in ENTRIES),
                      key=lambda x: -(x["c15"]["h1306"]["first"].get("t") or -99))
    by_n = [row((ds, gp, be, n, br)) for n in NS]
    by_set = [row((d_, g2, be, bn, br)) for d_, _n in DAYSETS for g2 in GAPS]
    # 前半でルールを1つ選んだとき、偏りが全く無くても、どれくらい良く見えるか（選んだ数の目安）
    passed = sum(1 for t, _k in cand if t >= 2)
    pl = {f"{ds_}_{int(g * 100)}": dict(avg=round(sum(v) / len(v), 1) if v else None, days=len(v)) for (ds_, g), v in pool.items()}
    return dict(title=f"窓買いを分足で確かめる {days[0]}〜{days[-1]}（{len(days)}日）", half=[days[0], mid, days[-1]],
                n_days=len(days), n_down=sum(1 for d in days if d in down), bad=bad, best=best, top=top, by_rule=by_rule,
                by_entry=by_entry, by_n=by_n, by_set=by_set, n_rules=len(cand), n_pass=passed, pool=pl,
                pick=f"費用{PICK_COST}%・TOPIX（1306）を引いた前半の t", notes="　".join(notes) if notes else "")
