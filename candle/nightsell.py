"""引けで空売りして、次の日に買い戻す（⑪・研究専用）。売買はしない。

その日に大きく上げた株を、引けで空売りし、次の日に値段の動きで買い戻す（夜をまたいで持つ）。
  - 売る株：15:24 までの最後の1分（15:10 より後に約定があること）の値段が、前の日の終値から +5%・+7%・+10% 以上
    （15:25〜15:30 は引けの板寄せで約定しないので、本番では 15:24 の時点で見て、引けの成行で売る注文を出す。
    引けの値段はそのとき分からないので、決めるのには使わない）。上げの大きい順に上から 1・3・5・10 銘柄
  - 外す株：15:24 の値段がストップ高・ストップ安の近く（値幅制限の98%・⑩と重ならないように）、
    空売りできない株（その日より前に分かっていた最新の週に信用売り残が無い）、
    前の20日の平均売買代金が3億円未満（前の日までの日足）、前の日の終値が300円未満
  - 売る値段：その日の引け（終値）
  - 買い戻し方：次の日の寄り／利益確定（指値・成行）／損切り／両方／トレーリング（どれにも届かなければ次の日の引け）。
    寄りが指値より下（損切りより上）なら、寄り値で買い戻したとする。同じ1分で両方に届いたら損切りが先（自分に甘くしない）。
    次の日に寄らなかった株（売買停止など）は数えない
  - 日足は株式分割を直した値段。分足（実際の値段）は寄り値・終値どうしの比で日足に合わせて、2日の値段をそろえる
  - 費用は 0.05%・0.15%・0.25%（1回の往復）に、貸株料（年1.15%・持った暦の日数ぶん。週末をまたぐと3日分）を足す。
    逆日歩（制度信用で売りが多すぎる時の追加の費用）はデータが無いので入っていない
  - 相場（1306 TOPIX・2516 グロース250）の、その日の引けから買い戻した時までの上げ下げを引いた成績も出す
  - 前半の日で、費用0.15%・TOPIXを引いた t がいちばん大きいルールを1つ選び、後半で試す。t は日ごとにまとめる
"""
from __future__ import annotations

import gzip
import json
import os
import time
from collections import defaultdict
from datetime import date

from .gapbuy import _ix_table, _stat, money
from .gapmin import INDEXES, LEND, RULES, exits, short_table, shortable
from .mine import limit_of
from .s3lab import available_days, s3_dir

VERSION = 1
GAINS = (0.05, 0.07, 0.10)
NS = (1, 3, 5, 10)
COSTS = (0.05, 0.15, 0.25)
PICK_COST = 0.15
MIN_PX = 300
MIN_TV = 3e8
MIN_FIRST = 60
PRE = 0.03                    # 日足の終値で前の日から +3% 以上の株だけ分足を読む（15:24 で +5% なら、ほぼ必ず入る）
CAP = 150
AT = 15 * 60 + 24             # 15:24 の1分（ここまでの値段で決める）
FRESH = 15 * 60 + 10          # 15:10 より後に約定があること
WORKERS = 3
OUT_RULES = [("nopen", "次の日の寄りで買い戻す")] + [(k, n.replace("引けで買い戻す", "次の日の引けで買い戻す")
                                                     .replace("引け）", "次の日の引け）"))
                                                    for k, n in RULES]


def _ok(x) -> bool:
    return x == x and x > 0


def eve_rows(bars: dict, cands: list) -> tuple[list, int]:
    """売る側：cands [(銘柄, 前の日の終値, その日の寄り, その日の終値)]（日足）。値段は日足（分割を直した値段）にそろえて残す。"""
    out, bad = [], 0
    for c, pc, op, ce in cands:
        bm = bars.get(c)
        if not bm:
            continue
        ms = sorted(bm)
        m0 = bm[ms[0]][0]
        if not m0 or m0 <= 0:
            continue
        f = m0 / op
        if not (0.02 < f < 50):
            bad += 1
            continue
        pc_ = pc * f
        if pc_ < MIN_PX:
            continue
        if abs(bm[ms[-1]][3] / (ce * f) - 1) > 0.05:
            bad += 1
            continue
        k = [m for m in ms if m <= AT]
        if not k or k[-1] < FRESH:
            continue
        p = bm[k[-1]][3]                              # 15:24 までの最後の値段（実際の値段）
        lim = limit_of(pc_)
        near = p >= pc_ + lim * 0.98 or p <= pc_ - lim * 0.98
        out.append(dict(c=c, gain=round(p / pc_ - 1, 5), near=near, e=round(ce, 6),
                        stopc=(ce * f) >= pc_ + lim * 0.995))
    return out, bad


def next_rows(bars: dict, cands: list) -> tuple[dict, int]:
    """買い戻す側：前の日に売ったかもしれない株の、その日の分足（日足にそろえた値段）。cands [(銘柄, 寄り, 終値)]（日足）。"""
    out, bad = {}, 0
    for c, op, ce in cands:
        bm = bars.get(c)
        if not bm:
            continue
        ms = sorted(bm)
        m0 = bm[ms[0]][0]
        if not m0 or m0 <= 0:
            continue
        f = m0 / op
        if not (0.02 < f < 50) or abs(bm[ms[-1]][3] / (ce * f) - 1) > 0.05:
            bad += 1
            continue
        out[c] = dict(cl=round(ce, 6), b=[[m] + [round(x / f, 6) for x in bm[m][:4]] for m in ms if m < 15 * 60 + 31])
    return out, bad


def _work(args) -> str:
    data_dir, d, ev, nx, path = args
    try:
        from .scan import read_day
        uni = {c for c, *_ in ev} | {c for c, *_ in nx} | set(INDEXES)
        _v, _l, bars = read_day(data_dir, d, uni, slim=False)
        eve, b1 = eve_rows(bars, ev)
        nxt, b2 = next_rows(bars, nx)
        ix = {c: [[m, bars[c][m][0], bars[c][m][3]] for m in sorted(bars[c])] for c in INDEXES if bars.get(c)}
        tmp = path + ".part"
        with gzip.open(tmp, "wt", encoding="utf-8") as fh:
            json.dump(dict(v=VERSION, eve=eve, nxt=nxt, ix=ix, bad=b1 + b2), fh)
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
    progress("S3にある分足の日付を調べています")
    mdays = set(available_days("minute"))
    cal, data, _e, _m, notes, _info, _s, _bench = daily_tables(cfg.data_dir, progress)
    idx = {d: i for i, d in enumerate(cal)}
    pairs = [(cal[i], cal[i + 1]) for i in range(25, len(cal) - 1) if cal[i] in mdays and cal[i + 1] in mdays]
    if p.get("quick"):                                   # 速い版：4組に1組（読む日はおよそ半分）
        pairs = pairs[::4]
    if len(pairs) < 40:
        return dict(error=f"続いた2日の分足が足りません（{len(pairs)}組）")
    cache = s3_dir(cfg.data_dir) / "nightsell"
    cache.mkdir(parents=True, exist_ok=True)

    def ev_of(d):
        i = idx[d]
        out = []
        for c, (o, cl, tv) in data.items():
            pc, op, ce = cl[i - 1], o[i], cl[i]
            if not (_ok(pc) and _ok(op) and _ok(ce)) or pc < MIN_PX * 0.5 or ce / pc - 1 < PRE:
                continue
            if (_avg_tv(tv, i - 1) or 0) < MIN_TV:
                continue
            out.append((c, pc, op, ce, ce / pc))
        out.sort(key=lambda x: -x[4])
        return [x[:4] for x in out[:CAP]]

    def nx_of(d):
        i = idx[d]
        prev = cal[i - 1]
        out = []
        for c, _pc, _op, _ce in ev_of(prev):
            o, cl, _t = data[c]
            if _ok(o[i]) and _ok(cl[i]):
                out.append((c, o[i], cl[i]))
        return out
    need_days = sorted({d for a, b in pairs for d in (a, b)})
    need = [d for d in need_days if _load(cache / f"{d}.json.gz") is None]
    progress(f"読み終わっている日：{len(need_days) - len(need)}/{len(need_days)}日。残り {len(need)}日を S3 から読みます")
    t0, done = time.time(), 0
    jobs = ((str(cfg.data_dir), d, ev_of(d), nx_of(d), str(cache / f"{d}.json.gz")) for d in need)
    for d, err in _parallel(jobs, workers):
        done += 1
        left = (time.time() - t0) / done * (len(need) - done) / 60
        progress(f"{d} を読みました（{done}/{len(need)}日・残り約{left:.0f}分）" if not err else f"{d} を読めませんでした（{err}）")
    loaded = {d: _load(cache / f"{d}.json.gz") for d in need_days}
    progress("信用残（空売りできたか）を読んでいます")
    codes = {r["c"] for g in loaded.values() if g for r in g["eve"]}
    stab = short_table(cfg.data_dir, codes)
    progress("ルールごとに数えています")
    return evaluate(loaded, pairs, lambda c, d: shortable(stab, c, d), notes)


def _nights(a: str, b: str) -> int:
    return max(1, (date.fromisoformat(b) - date.fromisoformat(a)).days)


def _trades(g0, g1, d0, d1, gp, n, k, can_short, detail=False) -> list:
    """d0 の引けで売り、d1 に買い戻す売買（上げの大きい順に上から n 銘柄）。損益は貸株料を引いたあと（費用はあとで引く）。"""
    lend = LEND / 100 / 365 * _nights(d0, d1)
    cl_ix = [(g0.get("ix", {}).get(c) or [[0, 0, None]])[-1][2] for c in INDEXES]
    tabs = [_ix_table(g1.get("ix", {}).get(c)) for c in INDEXES]
    lst = sorted((r for r in g0["eve"] if r["gain"] >= gp and not r["near"] and can_short(r["c"], d0)),
                 key=lambda r: -r["gain"])[:n]
    out = []
    for r in lst:
        x = g1["nxt"].get(r["c"])
        if not x or not x["b"]:
            continue
        b, e = x["b"], r["e"]
        if k == "nopen":
            px, mx = b[0][1], b[0][0]
        else:
            px, mx = exits(b, 0, e, x["cl"])[k]
        v = -(px / e - 1) - lend
        hs = []
        for c0, tb in zip(cl_ix, tabs):
            if not c0 or not tb:
                hs.append(None)
                continue
            at, cl1 = tb
            p1 = cl1 if mx is None else at.get(mx)
            hs.append(p1 / c0 - 1 if p1 else None)
        y = (v, v + hs[0] if hs[0] is not None else None, v + hs[1] if hs[1] is not None else None)
        out.append(y + ((r["c"], round(r["gain"] * 100, 2), -1 if mx is None else mx, e, px) if detail else ()))
    return out


def evaluate(loaded: dict, pairs: list, can_short, notes=()) -> dict:
    """loaded：{日: 保存した中身}・pairs：[(売る日, 買い戻す日)]。ここからは S3 を読まない。"""
    ps = [(a, b) for a, b in pairs if loaded.get(a) and loaded.get(b)]
    if len(ps) < 10:
        return dict(error="続いた2日の分足を読めた組がありません")
    mid = ps[len(ps) // 2][0]
    ex: dict = defaultdict(list)       # (上げ, 銘柄の数, 買い戻し方) → [(売る日, [(損益, 1306を引く, 2516を引く)])]
    pool = {g: [] for g in GAINS}
    short_cnt = dict(yes=0, no=0, unk=0)
    near = stopc = 0
    bad = sum((loaded[d] or {}).get("bad", 0) for d in loaded if loaded[d])
    nmax = max(NS)
    for a, b in ps:
        g0, g1 = loaded[a], loaded[b]
        for r in g0["eve"]:
            if r["gain"] >= min(GAINS):
                ok = can_short(r["c"], a)
                short_cnt["yes" if ok else "unk" if ok is None else "no"] += 1
                near += r["near"]
                stopc += r["stopc"] and not r["near"]
        for gp in GAINS:
            pool[gp].append(sum(1 for r in g0["eve"] if r["gain"] >= gp and not r["near"] and can_short(r["c"], a)))
            for k, _n in OUT_RULES:
                per = _trades(g0, g1, a, b, gp, nmax, k, can_short)
                lst = sorted((r for r in g0["eve"] if r["gain"] >= gp and not r["near"] and can_short(r["c"], a)),
                             key=lambda r: -r["gain"])
                for n in NS:
                    m = sum(1 for r in lst[:n] if (g1["nxt"].get(r["c"]) or {}).get("b"))
                    ex[(gp, n, k)].append((a, per[:m]))
    names = dict(OUT_RULES)

    def stats(key, cost, vi):
        tr = ex.get(key, [])
        f_ = [[x[vi] - cost / 100 for x in xs if x[vi] is not None] for d, xs in tr if d < mid]
        s_ = [[x[vi] - cost / 100 for x in xs if x[vi] is not None] for d, xs in tr if d >= mid]
        return dict(first=_stat(f_), second=_stat(s_), all=_stat(f_ + s_))

    nxt_of = dict(ps)

    def row(key, full=False):
        gp, n, k = key
        out = dict(gain=round(gp * 100), n=n, rule=k, name=names[k],
                   c15={nm: stats(key, PICK_COST, vi) for vi, nm in ((0, "raw"), (1, "h1306"), (2, "h2516"))})
        if full:
            out["costs"] = {str(c): {nm: stats(key, c, vi) for vi, nm in ((0, "raw"), (1, "h1306"), (2, "h2516"))} for c in COSTS}
            tr = ex.get(key, [])
            out["money"] = money([(d, [x[0] - PICK_COST / 100 for x in xs]) for d, xs in tr], n)
            out["money_h"] = money([(d, [x[1] - PICK_COST / 100 for x in xs if x[1] is not None]) for d, xs in tr], n)
            out["log"] = [[d, x[3], x[4], x[5], round(x[6], 2), round(x[7], 2), round((x[0] - PICK_COST / 100) * 100, 3)]
                          for d, _xs in tr for x in _trades(loaded[d], loaded[nxt_of[d]], d, nxt_of[d], gp, n, k,
                                                            can_short, detail=True)]
        return out
    cand = []
    for key in ex:
        s1 = stats(key, PICK_COST, 1)["first"]
        if s1.get("trades", 0) >= MIN_FIRST and s1.get("t") is not None:
            cand.append((s1["t"], key))
    base = dict(n_pairs=len(ps), half=[ps[0][0], mid, ps[-1][0]], bad=bad, short=short_cnt, near=near, stopc=stopc,
                pool={str(round(g * 100)): round(sum(v) / len(v), 2) if v else None for g, v in pool.items()},
                notes="　".join(notes) if notes else "",
                title=f"引けで空売りして次の日に買い戻す {ps[0][0]}〜{ps[-1][1]}（{len(ps)}組）")
    if not cand:
        return dict(base, error=f"前半に、売買が{MIN_FIRST}回以上あるルールがありません")
    cand.sort(key=lambda x: -x[0])
    bkey = cand[0][1]
    gp, bn, br = bkey
    return dict(base, best=row(bkey, full=True), top=[row(k) for _t, k in cand[:30]],
                by_rule=sorted((row((gp, bn, k)) for k, _n in OUT_RULES),
                               key=lambda x: -(x["c15"]["h1306"]["first"].get("t") or -99)),
                by_n=[row((gp, n, br)) for n in NS], by_gain=[row((g, bn, br)) for g in GAINS],
                n_rules=len(cand), n_pass=sum(1 for t, _k in cand if t >= 2),
                pick=f"費用{PICK_COST}%＋貸株料・TOPIX（1306）を引いた前半の t（前半の売買が{MIN_FIRST}回以上のルールから）")
