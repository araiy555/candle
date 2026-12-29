"""前日ストップ高の翌日売りを分足で確かめる（研究専用）。売買はしない。

前の日にストップ高で引けた株（と、値幅制限の8割以上上げて引けた株）を、次の日に空売りする。
時間ではなく値段の動きで売り、値段の動きで買い戻す（⑤ 窓売りと同じ売り方・買い戻し方）。
  - 売り方：寄り値で売る／寄り値から +1・2・3% 上がったら／寄りから1%以上下げたあと安値から +1・2・3% 戻ったら／
    1%以上上がったあと前の1分の安値を割ったら（その1分の終値で見て、次の1分の始値で売る）
  - 買い戻し方：引け／利益確定（指値・成行）／損切り／両方／トレーリング（どれにも届かなければ引け。日をまたいで持たない）。
    同じ1分で損切りと利確の両方に届いたら、損切りが先だったとする（自分に甘くしない）
  - 銘柄：前の20日の平均売買代金が3億円以上（前の日までの日足）・前の日の終値が300円以上・空売りできた株
    （その日より前に分かっていた最新の週に信用売り残があった株）。寄りが前の日の終値から −10% 以下の株は外す
    （空売りの値段の規制にかかる）。寄りでストップ高・ストップ安の株も外す。売る値段が前の日の終値の −10% 以下、
    またはストップ高・ストップ安の近く（値幅制限の98%）なら売れないとして外す。14:30 までに寄った株だけ
  - 1日に売る数は、寄った順（同じ1分なら前の日の上げの大きい順）に上から 1・3・5・10 銘柄（売る条件に届かなかった株も1つと数える）
  - ストップ高かどうかは、実際の値段（分足に合わせた前の日と前の前の日の終値）と値幅制限で決める。
    日足は株式分割を直した値段なので、分足に寄り値どうしの比で合わせる
  - 費用は 0.05%・0.15%・0.25%（1回の往復。成行のスプレッド・手数料・すべりをまとめて）に、貸株料（年1.15%）を足す
  - 相場（1306 TOPIX・2516 グロース250）の同じ時間の上げ下げを引いた成績も出す
  - 前半の日で、費用0.15%・TOPIXを引いた t がいちばん大きいルールを1つ選び、後半で試す。t は日ごとにまとめる
"""
from __future__ import annotations

import gzip
import json
import os
import time
from collections import defaultdict

from .gapbuy import _ix_table, _ixr, _stat, money
from .gapmin import ENTRIES, INDEXES, LAST, LEND, RULES, entries, exits, short_table, shortable
from .mine import limit_of
from .s3lab import available_days, s3_dir

VERSION = 1
NS = (1, 3, 5, 10)
COSTS = (0.05, 0.15, 0.25)
PICK_COST = 0.15
MIN_PX = 300
MIN_TV = 3e8
MIN_FIRST = 60                # 前半で選ぶとき、売買がこの回数より少ないルールは選ばない
S_LAST = 14 * 60 + 30         # 14:30 までに寄った株だけ
PRE_UP = 0.08                 # 日足で前の日にこれ以上上げた株だけ分足を読む（ストップ高の幅はどの値段でも1割より大きい）
NEAR = 0.8                    # 「ストップ高の近く」：値幅制限の8割以上上げて引けた
GAP_MIN = -0.10               # 寄りがこれ以下の下げなら外す（空売りの値段の規制）
CAP = 60                      # 1日に分足を読む株の数の上限（上げの大きい順）
WORKERS = 3
SETS = (("stop", "前の日にストップ高で引けた株"), ("near", "前の日に値幅制限の8割以上上げて引けた株（ストップ高も入る）"))


def _ok(x) -> bool:
    return x == x and x > 0


def sell_entries(b: list, m0: float, pc: float) -> dict:
    """⑤ の売り方のうち、実際に売れるものだけ。売る値段が前の日の終値の −10% 以下（値段の規制）・
    ストップ高・ストップ安の近く（値幅制限の98%）なら外す。"""
    lim = limit_of(pc)
    return {k: v for k, v in entries(b, m0).items()
            if v[1] > pc * (1 + GAP_MIN) and pc - lim * 0.98 < v[1] < pc + lim * 0.98}


def day_rows(bars: dict, cands: list) -> tuple[list, dict]:
    """cands：[(銘柄, 前の日の上げ, 寄り値, 引け, 前の日の終値, 前の前の日の終値)]（日足＝分割を直した値段）。"""
    out = []
    bad = skip = 0
    for c, up, op, cl, pc, pc2 in cands:
        bm = bars.get(c)
        if not bm:
            continue
        ms = sorted(bm)
        first = ms[0]
        if first > S_LAST:
            continue
        m0 = bm[first][0]
        if not m0 or m0 <= 0:
            continue
        f = m0 / op                                   # 日足（分割を直した値段）→ 実際の値段
        if not (0.02 < f < 50):
            bad += 1
            continue
        pc_, pc2_, cl_ = pc * f, pc2 * f, cl * f
        if pc_ < MIN_PX:
            continue
        if abs(bm[ms[-1]][3] / cl_ - 1) > 0.05 or abs(cl_ / m0 - 1) > 2 * limit_of(pc_) / pc_:
            bad += 1                                  # 日足と分足が合わない＝データがおかしい
            continue
        lim2 = limit_of(pc2_)
        rise = (pc_ - pc2_) / lim2                    # 前の日に、値幅制限の何割上げて引けたか
        if rise < NEAR:
            continue
        gap = m0 / pc_ - 1
        lim = limit_of(pc_)
        if gap <= GAP_MIN or m0 >= pc_ + lim * 0.98 or m0 <= pc_ - lim * 0.98:
            skip += 1                                 # 寄りで −10% 以下・ストップ高・ストップ安
            continue
        b = [[m] + list(bm[m][:4]) for m in ms if m < 15 * 60 + 31]
        tr = {}
        for ent, (i0, e) in sell_entries(b, m0, pc_).items():
            xs = exits(b, i0, e, cl_)
            tr[ent] = [b[i0][0], round(e, 4), {k: [round(px, 4), -1 if mx is None else mx] for k, (px, mx) in xs.items()}]
        out.append(dict(c=c, stop=rise >= 0.995, rise=round(rise, 3), up=round(pc_ / pc2_ - 1, 4), gap=round(gap, 5),
                        t0=first, m0=m0, pc=round(pc_, 4), cl=round(cl_, 4), tr=tr))
    return out, dict(bad=bad, skip=skip)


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


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    from .fundamental import _avg_tv
    from .mine import daily_tables
    workers = max(1, int(p.get("workers", WORKERS)))
    step = 2 if p.get("quick") else max(1, int(p.get("step", 1)))     # 速い版は1日おき
    progress("S3にある分足の日付を調べています")
    mdays = set(available_days("minute"))
    cal, data, _e, _m, notes, _info, _s, _bench = daily_tables(cfg.data_dir, progress)
    idx = {d: i for i, d in enumerate(cal)}
    days = [d for d in sorted(mdays) if idx.get(d, 0) >= 25][::step]
    if len(days) < 40:
        return dict(error=f"分足のある日が足りません（{len(days)}日）")
    cache = s3_dir(cfg.data_dir) / "stopsell"
    cache.mkdir(parents=True, exist_ok=True)

    def cands_of(d):
        i = idx[d]
        out = []
        for c, (o, cl, tv) in data.items():
            pc2, pc, op, ce = cl[i - 2], cl[i - 1], o[i], cl[i]
            if not (_ok(pc2) and _ok(pc) and _ok(op) and _ok(ce)) or pc < MIN_PX * 0.5:
                continue
            up = pc / pc2 - 1
            if up < PRE_UP:
                continue
            if (_avg_tv(tv, i - 1) or 0) < MIN_TV:          # ⑤と同じ数え方（前の日までの日足）
                continue
            out.append((c, up, op, ce, pc, pc2))
        out.sort(key=lambda x: -x[1])
        return out[:CAP]
    need = [d for d in days if _load(cache / f"{d}.json.gz") is None]
    progress(f"読み終わっている日：{len(days) - len(need)}/{len(days)}日。残り {len(need)}日を S3 から読みます")
    t0, done = time.time(), 0
    jobs = ((str(cfg.data_dir), d, cands_of(d), str(cache / f"{d}.json.gz")) for d in need)
    for d, err in _parallel(jobs, workers):
        done += 1
        left = (time.time() - t0) / done * (len(need) - done) / 60
        progress(f"{d} を読みました（{done}/{len(need)}日・残り約{left:.0f}分）" if not err else f"{d} を読めませんでした（{err}）")
    loaded = {d: _load(cache / f"{d}.json.gz") for d in days}
    progress("信用残（空売りできたか）を読んでいます")
    codes = {r["c"] for g in loaded.values() if g for r in g["rows"]}
    stab = short_table(cfg.data_dir, codes)
    progress("ルールごとに数えています")
    return evaluate(loaded, lambda c, d: shortable(stab, c, d), notes)


def _sel(g_: dict, d: str, st: str, can_short) -> tuple[list, dict]:
    """その日の対象の株を、寄った順（同じ1分なら前の日の上げの大きい順）に。空売りできない・分からない株は外す。"""
    cnt = dict(yes=0, no=0, unk=0)
    out = []
    for r in g_["rows"]:
        if st == "stop" and not r["stop"]:
            continue
        ok = can_short(r["c"], d)
        cnt["yes" if ok else "unk" if ok is None else "no"] += 1
        if ok:
            out.append(r)
    out.sort(key=lambda r: (r["t0"], -r["up"]))
    return out, cnt


def _trades(lst: list, tabs: list, ent: str, k: str, n: int, lend: float, detail: bool = False) -> list:
    """上から n 銘柄の、ある売り方・買い戻し方の売買。[(損益, 1306を引く, 2516を引く[, 銘柄, 売った分, 買い戻した分, 売値, 買値])]
    損益は空売りの向き（下がると＋）で、貸株料を引いたあと（費用はあとで引く）。"""
    out = []
    for r in lst[:n]:
        t = r["tr"].get(ent)
        if not t:
            continue
        m1, e, xs = t
        px, mx = xs[k]
        v = -(px / e - 1) - lend
        h1, h2 = (_ixr(tb, m1, mx) for tb in tabs)
        x = (v, v + h1 if h1 is not None else None, v + h2 if h2 is not None else None)
        out.append(x + ((r["c"], m1, mx, e, px) if detail else ()))
    return out


def evaluate(loaded: dict, can_short, notes=()) -> dict:
    """loaded：{日: 保存した中身}。can_short(銘柄, 日) → True/False/None。ここからは S3 を読まない。"""
    days = [d for d in sorted(loaded) if loaded[d]]
    if len(days) < 10:
        return dict(error="分足を読めた日がありません")
    lend = LEND / 100 / 365 * 7 / 5               # 1日分の貸株料（⑤と同じ）
    mid = days[len(days) // 2]
    tabs = {d: [_ix_table(loaded[d].get("ix", {}).get(c)) for c in INDEXES] for d in days}
    ex: dict = defaultdict(list)      # (対象, 売り方, 銘柄の数, 買い戻し方) → [(日, [(損益, 1306を引く, 2516を引く)])]
    pool = {st: [] for st, _n in SETS}
    short_cnt = dict(yes=0, no=0, unk=0)
    trig = {st: defaultdict(int) for st, _n in SETS}
    bad = skip = 0
    nmax = max(NS)
    lists = {}
    for d in days:
        g_ = loaded[d]
        bad += (g_.get("info") or {}).get("bad", 0)
        skip += (g_.get("info") or {}).get("skip", 0)
        for st, _n in SETS:
            lst, cnt = _sel(g_, d, st, can_short)
            lists[(d, st)] = lst
            if st == "near":
                for k, v in cnt.items():
                    short_cnt[k] += v
            pool[st].append(len(lst))
            for ent, _e in ENTRIES:
                flags = [bool(r["tr"].get(ent)) for r in lst[:nmax]]
                trig[st][ent] += sum(flags)
                cnts = {n: sum(flags[:n]) for n in NS}
                for k, _r in RULES:
                    per = _trades(lst, tabs[d], ent, k, nmax, lend)
                    for n in NS:
                        ex[(st, ent, n, k)].append((d, per[:cnts[n]]))
    names_e, names_r = dict(ENTRIES), dict(RULES)

    def stats(key, cost, vi):
        tr = ex.get(key, [])
        f_ = [[x[vi] - cost / 100 for x in xs if x[vi] is not None] for d, xs in tr if d < mid]
        s_ = [[x[vi] - cost / 100 for x in xs if x[vi] is not None] for d, xs in tr if d >= mid]
        return dict(first=_stat(f_), second=_stat(s_), all=_stat(f_ + s_))

    def row(key, full=False):
        st, ent, n, k = key
        out = dict(set=st, sname=dict(SETS)[st], entry=ent, ename=names_e[ent], n=n, rule=k, name=names_r[k],
                   c15={nm: stats(key, PICK_COST, vi) for vi, nm in ((0, "raw"), (1, "h1306"), (2, "h2516"))})
        if full:
            out["costs"] = {str(c): {nm: stats(key, c, vi) for vi, nm in ((0, "raw"), (1, "h1306"), (2, "h2516"))} for c in COSTS}
            tr = ex.get(key, [])
            out["money"] = money([(d, [x[0] - PICK_COST / 100 for x in xs]) for d, xs in tr], n)
            out["money_h"] = money([(d, [x[1] - PICK_COST / 100 for x in xs if x[1] is not None]) for d, xs in tr], n)
            out["log"] = [[d, x[3], x[4], x[5], round(x[6], 1), round(x[7], 1), round((x[0] - PICK_COST / 100) * 100, 3)]
                          for d, _xs in tr for x in _trades(lists[(d, st)], tabs[d], ent, k, n, lend, detail=True)]
        return out
    cand = []
    for key in ex:
        s1 = stats(key, PICK_COST, 1)["first"]
        if s1.get("trades", 0) >= MIN_FIRST and s1.get("t") is not None:
            cand.append((s1["t"], key))
    base = dict(n_days=len(days), half=[days[0], mid, days[-1]], bad=bad, skip=skip, short=short_cnt,
                pool={st: dict(avg=round(sum(v) / len(v), 2) if v else None, days=sum(1 for x in v if x)) for st, v in pool.items()},
                trig={st: dict(v) for st, v in trig.items()}, notes="　".join(notes) if notes else "",
                title=f"前日ストップ高の翌日売りを分足で確かめる {days[0]}〜{days[-1]}（{len(days)}日）")
    if not cand:
        return dict(base, error=f"前半に、売買が{MIN_FIRST}回以上あるルールがありません（対象の株が少なすぎます）")
    cand.sort(key=lambda x: -x[0])
    bkey = cand[0][1]
    st, be, bn, br = bkey
    best = row(bkey, full=True)
    top = [row(k) for _t, k in cand[:30]]
    by_rule = sorted((row((st, be, bn, k)) for k, _r in RULES), key=lambda x: -(x["c15"]["h1306"]["first"].get("t") or -99))
    by_entry = sorted((row((st, e, bn, br)) for e, _n in ENTRIES), key=lambda x: -(x["c15"]["h1306"]["first"].get("t") or -99))
    by_n = [row((st, be, n, br)) for n in NS]
    by_set = [row((s2, be, bn, br)) for s2, _n in SETS]
    return dict(base, best=best, top=top, by_rule=by_rule, by_entry=by_entry, by_n=by_n, by_set=by_set,
                n_rules=len(cand), n_pass=sum(1 for t, _k in cand if t >= 2),
                pick=f"費用{PICK_COST}%＋貸株料・TOPIX（1306）を引いた前半の t（前半の売買が{MIN_FIRST}回以上のルールから）")
