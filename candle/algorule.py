"""アルゴの売買ルールを確かめる（研究専用。売買はしない）。2026年6月の板（1秒ごと）と歩み値（約定1回ずつ）。

入る条件（どれも、その時点までのデータだけで決める）
  A 順張り（隠れた大口の売り＝アイスバーグの吸収）：
    同じ売り気配の値段で、買いの約定が10回以上続き、そこで約定した株数が見えていた売り板（1段目）の2倍以上
    （見えている以上に湧いて出ていた）。その値段の売り板が全部食われて売り気配が上がった次の1秒に、成行で買う。
    売りはその反対（買い気配の値段で売りの約定が10回以上・見えていた買い板の2倍以上 → 買い気配が下がったら売る）。
  B 逆張り（見せ板・一斉の薄化によるダマシの下げ）：
    30秒の中で、買い板（5段目まで）が半分以上消えて、仲値が3ティック以上下がったのに
    （大型は板が厚いので、30%以上消えて2ティック以上）、
    歩み値に大口の売り（ふだんの1回の株数の5倍以上）が無く、売りの約定も消えた買い板の半分より少ない。
    そのあと、直前30分の安値の近く（1ティック以内）まで来て、買い気配が上がった（反発した）次の1秒に、成行で買う
    （5分のうちに反発しなければ見送る。30分の安値を2ティック以上割ったら見送る）。売りはその反対。
出る条件（入った次の秒から毎秒見て、出ると決めた次の約定のある秒に成行。時間では出ない）
  損切りと利確の幅だけ（−3/+3・−5/+5・−5/+10・−10/+10 ティック）。入る条件そのものに勝ちがあるかを見るため、
  1ティックの揺れで出てしまう「崩れたら」は使わない。同じ秒に両方なら損切り。
  どれも起きなければ引けの板寄せで出る
銘柄（その日より前の20日の平均売買代金で決める。その日のことは使わない）
  - 大型：上位30位まで・前の日の終値が1000〜5000円
  - 小型の人気株：301位より下で、その日のその時点までの売買代金が、前の20日の1日の平均を超えた株
    （超えた時から入る。その時点で分かっていることだけ）
  - 小型すべて：301位より下（人気かどうかは問わない。くらべるため）
- 入るのも出るのも成行（スプレッドを全部払う）。特別気配・ストップ高安の近く・直前60秒に約定が無い時は入らない
- 売りは空売りできた株だけ。貸株料を引く。費用（スプレッドとは別）を1回ごとに引く
- 相場（大型は TOPIX 1306・小型はグロース250 2516）の同じ時間の上げ下げを引いた成績も出す
- 株式分割：前の日の終値（日足）を、その日の引け値との比で実際の値段に戻す
- 前半の日で合格（プラス・t 2.5以上・件数）したルールを、後半の日で試す。t は日ごと
- 1回ずつの売買（銘柄・入った・出た時刻と値段・出た理由）を全部残す
"""
from __future__ import annotations

import gzip
import json
import os
import time

from .boardmine import INDEX, MIN_T, _roll, _stat, close_price, make_hedge
from .boardread import AUCTION, END, _mid, series
from .trade import tick_size

VERSION = 2
LEND = 0.0115 / 365
WORKERS = 2
MIN_N = 50
A_RUN, A_HIDDEN = 10, 2.0            # A：同じ値段の約定が10回以上・見えていた板の2倍以上約定
B_WIN, B_DROP, B_TICKS, B_BIG = 30, 0.5, 3, 5   # B：30秒・板が半分以上消えた・3ティック以上・大口＝ふだんの5倍
B_DROP_L, B_TICKS_L = 0.3, 2         # B の大型：板が厚いので 30%以上消えた・2ティック以上
B_ARM = 300                          # B：反発を待つのは5分まで（入るのを見送るだけ。出るのには使わない）
SLOW_WIN = 10
GROUPS = (("large", "大型（上位30位・1000〜5000円）"), ("hot", "小型の人気株（301位より下・その時点の売買代金が前の20日の1日平均を超えた）"),
          ("small", "小型すべて（301位より下）"))
PATTERNS = {
    "A_buy": (1, "A 順張り買い：隠れた売り板（アイスバーグ）を食い切って、売り気配が上がった"),
    "A_sell": (-1, "A 順張り売り：隠れた買い板（アイスバーグ）を食い切って、買い気配が下がった"),
    "B_buy": (1, "B 逆張り買い：買い板が消えて下げたが大口の売りは無く、30分の安値の近くで反発した"),
    "B_sell": (-1, "B 逆張り売り：売り板が消えて上げたが大口の買いは無く、30分の高値の近くで反落した"),
}
MODES = (("s1", 3, 3, False, False), ("s2", 5, 5, False, False), ("s3", 5, 10, False, False), ("s4", 10, 10, False, False))
MODE_NAME = {"s1": "損切り−3ティック・利確+3ティック", "s2": "損切り−5ティック・利確+5ティック",
             "s3": "損切り−5ティック・利確+10ティック", "s4": "損切り−10ティック・利確+10ティック"}
SHOW_MODE = "s2"                     # 1回ずつの売買に出す出方


class _Pos:
    __slots__ = ("pat", "side", "t0", "px", "lv", "tick", "rate0", "out")

    def __init__(self, pat, side, t0, px, lv, tick, rate0):
        self.pat, self.side, self.t0, self.px, self.lv, self.tick, self.rate0 = pat, side, t0, px, lv, tick, rate0
        self.out = {}


def _prints_by_sec(board, trades):
    """約定1回ずつに向き（買い・売り）をつけて、秒ごとに。{秒: [(値段, 株数, 向き)]}。"""
    import bisect
    ts = [r[0] for r in board]
    out: dict = {}
    last_px, last_side = None, 0
    for t, px, q in trades:
        i = bisect.bisect_left(ts, int(t)) - 1
        ask, bid = (board[i][1], board[i][2]) if i >= 0 else (0, 0)
        if ask and px >= ask:
            side = 1
        elif bid and px <= bid:
            side = -1
        elif last_px is not None and px != last_px:
            side = 1 if px > last_px else -1
        else:
            side = last_side
        last_px, last_side = px, side
        out.setdefault(int(t), []).append((px, q, side))
    return out


def scan(board, trades, meta: dict, hedge=None) -> list:
    """1銘柄・1日。[[パターン, 向き, 入った秒, 入った値段, グループ, {出方: [出た秒, 出た値段, 理由, 損益, 相場を引いた損益]}]]。
    損益は費用を引く前（スプレッドと貸株料は引いてある）。"""
    from .mine import limit_of
    pr = _prints_by_sec(board, trades)
    sizes = sorted(q for v in pr.values() for _p, q, _s in v) or [100]
    med = sizes[len(sizes) // 2]
    close = close_price(trades) or (trades[-1][1] if trades else None)   # 引けの約定が無い日は最後の約定
    prev = meta.get("prev")
    lim = (prev - limit_of(prev), prev + limit_of(prev)) if prev else None
    sok = meta.get("short") is True
    groups = set(meta.get("groups", ()))
    tv20 = meta.get("tv") or 0
    b_drop, b_ticks = (B_DROP_L, B_TICKS_L) if "large" in groups else (B_DROP, B_TICKS)
    out, open_ = [], {}
    cum_tv = 0.0
    for rows in series(board, trades):
        n = len(rows)
        cnt = [0]
        for x in rows:
            cnt.append(cnt[-1] + len(pr.get(x["t"], ())))
        live = [cnt[k + 1] - cnt[max(0, k - 59)] > 0 for k in range(n)]
        los = _roll([x["bid"] for x in rows], 1800, 31)
        his = _roll([x["ask"] for x in rows], 1800, 31, mx=True)
        a_st = {1: [0, 0, 0.0, 0.0], -1: [0, 0, 0.0, 0.0]}   # 向き → [値段, 連続の回数, 約定した株数, 見えていた板の最大]
        arm = {}                                          # B：向き → (見つけた秒, 安値・高値, 反発した安値)
        for k in range(n):
            x = rows[k]
            cum_tv += x.get("pv", 0.0)
            secp = pr.get(x["t"], ())
            # ---- 出る ----
            for pat in list(open_):
                ps = open_[pat]
                _exit_step(ps, k, x, live, cnt)
                if all(m in ps.out and not isinstance(ps.out[m], str) for m, *_ in MODES):
                    out.append(_record(ps, hedge, close, groups))
                    del open_[pat]
            if not (x["ask"] > 0 and x["bid"] > 0 and x["ask"] > x["bid"]):
                a_st = {1: [0, 0, 0.0, 0.0], -1: [0, 0, 0.0, 0.0]}
                continue
            tick = tick_size(x["bid"])
            sig = []
            # ---- A：アイスバーグの吸収 ----
            for side, px_key, q_key in ((1, "ask", "aq1"), (-1, "bid", "bq1")):
                st = a_st[side]
                level = x[px_key]
                if st[0] and level != st[0]:
                    broke = (side > 0 and level > st[0]) or (side < 0 and level < st[0])
                    if broke and st[1] >= A_RUN and st[3] > 0 and st[2] >= A_HIDDEN * st[3]:
                        sig.append(("A_buy" if side > 0 else "A_sell", side, st[0]))
                    st[:] = [0, 0, 0.0, 0.0]
                if not st[0]:
                    st[:] = [level, 0, 0.0, 0.0]
                st[3] = max(st[3], x[q_key])
                for p, q, s in secp:
                    if p == level and s == side:
                        st[1] += 1
                        st[2] += q
            # ---- B：ダマシの下げ・上げ ----
            if k >= B_WIN and los[k] and his[k]:
                w = rows[k - B_WIN:k + 1]
                m0, m1 = _mid(w[0]), _mid(x)
                wp = [y for z in w for y in pr.get(z["t"], ())]
                for side, q5, mv_ok in ((1, "bq5", m0 and m1 and m0 - m1 >= b_ticks * tick),
                                        (-1, "aq5", m0 and m1 and m1 - m0 >= b_ticks * tick)):
                    if side in arm or not mv_ok:
                        continue
                    top = max(z[q5] for z in w[:-5]) if len(w) > 5 else 0
                    drop = top - min(z[q5] for z in w[-6:])
                    if top <= 0 or drop < b_drop * top:
                        continue
                    opp = [q for _p, q, s in wp if s == -side]
                    if any(q >= B_BIG * med for q in opp) or sum(opp) >= 0.5 * drop:
                        continue
                    arm[side] = [x["t"], los[k] if side > 0 else his[k], None]
            for side in list(arm):
                t0, ref, ext = arm[side]
                if x["t"] - t0 > B_ARM:
                    del arm[side]
                    continue
                q = x["bid"] if side > 0 else x["ask"]
                if (side > 0 and q < ref - 2 * tick) or (side < 0 and q > ref + 2 * tick):
                    del arm[side]                                  # 安値を大きく割った：ダマシではなかった
                    continue
                near = (side > 0 and q <= ref + tick) or (side < 0 and q >= ref - tick)
                if near:
                    arm[side][2] = q if ext is None else (min(ext, q) if side > 0 else max(ext, q))
                elif ext is not None and k > 0:
                    pq = rows[k - 1]["bid"] if side > 0 else rows[k - 1]["ask"]
                    if (side > 0 and q > pq) or (side < 0 and q < pq):
                        sig.append(("B_buy" if side > 0 else "B_sell", side, ext))
                        del arm[side]
            # ---- 入る ----
            if not sig or k + 1 >= n or not live[k] or x["t"] > END:
                continue
            gk = set(groups)
            if "hot_cand" in gk:
                gk.discard("hot_cand")
                if tv20 and cum_tv >= tv20:
                    gk.add("hot")
            if not gk:
                continue
            e = rows[k + 1]
            if not live[k + 1] or not (e["ask"] > 0 and e["bid"] > 0 and e["ask"] > e["bid"]) or e["t"] >= END:
                continue
            et = tick_size(e["bid"])
            if lim and (e["ask"] >= lim[1] - et or e["bid"] <= lim[0] + et):
                continue
            rate0 = cnt[k + 1] - cnt[max(0, k + 1 - SLOW_WIN)]
            for pat, side, lv in sig:
                if pat in open_ or (side < 0 and not sok):
                    continue
                ps = _Pos(pat, side, e["t"], e["ask"] if side > 0 else e["bid"], lv, et, rate0)
                ps.out["_g"] = sorted(gk)                      # 入った時のグループ（人気株になったかはその時点で）
                open_[pat] = ps
    for ps in open_.values():
        out.append(_record(ps, hedge, close, groups))
    return out


def _exit_step(ps, k, x, live, cnt):
    if x["t"] <= ps.t0:
        return
    for mode in [m for m, v in ps.out.items() if m != "_g" and isinstance(v, str)]:
        if live[k] and x["ask"] > 0 and x["bid"] > 0 and x["t"] < AUCTION:
            ps.out[mode] = (x["t"], x["bid"] if ps.side > 0 else x["ask"], ps.out[mode])
    if not (x["ask"] > 0 and x["bid"] > 0):
        return
    q = x["bid"] if ps.side > 0 else x["ask"]
    broken = (ps.side > 0 and q < ps.lv) or (ps.side < 0 and q > ps.lv)
    gain = ps.side * (q - ps.px) / ps.tick
    rate = cnt[k + 1] - cnt[max(0, k + 1 - SLOW_WIN)]
    slow = x["t"] - ps.t0 > SLOW_WIN and rate * 3 < ps.rate0
    for mode, sl, tp, use_broken, use_slow in MODES:
        if mode in ps.out:
            continue
        w = None
        if use_broken and broken:
            w = "崩れた（抜けた値段・反発した値段の内側に戻った）"
        elif sl and gain <= -sl:
            w = f"損切り（−{sl}ティック）"
        elif tp and gain >= tp:
            w = f"利確（+{tp}ティック）"
        elif use_slow and slow:
            w = "歩み値が遅くなった"
        if w:
            ps.out[mode] = w


def _record(ps, hedge, close, groups):
    res = {}
    for mode, *_ in MODES:
        v = ps.out.get(mode)
        if isinstance(v, str) or v is None:
            v = (None, close, v if isinstance(v, str) else "引け（出る条件が出なかった）")
        t1, px, why = v
        if not px:
            continue
        r = ps.side * (px / ps.px - 1) - (LEND if ps.side < 0 else 0)
        ir = hedge(ps.t0, t1) if hedge else 0.0
        res[mode] = [t1, round(px, 4), why, round(r, 6), round(r - ps.side * ir, 6), round(ps.side * (px - ps.px) / ps.tick, 1)]
    return [ps.pat, ps.side, ps.t0, round(ps.px, 4), ps.out.get("_g", sorted(groups)), res]


# ---------------------------------------------------------------- 読み込み・並列

def groups_of(meta_all: dict) -> dict:
    """{銘柄: meta + groups}。順位は前の20日の平均売買代金（その日のことは使わない）。"""
    ranked = sorted(meta_all.items(), key=lambda kv: -(kv[1].get("tv") or 0))
    out = {}
    for r, (c, m) in enumerate(ranked):
        g = []
        if r < 30:
            g.append("large_cand")
        if r >= 300:
            g += ["small", "hot_cand"]
        if g:
            out[c] = dict(m, groups=g, rank=r)
    return out


def _work(args) -> str:
    from .boardlimit import _boards_day, _rows_of, _trades_day
    data_dir, day, meta, path = args
    try:
        want = set(meta)
        trades = _trades_day(data_dir, day, want | set(INDEX))
        idx = {c: make_hedge(_rows_of(trades.pop(c, None))) for c in INDEX}
        idx = {c: h for c, h in idx.items() if h}
        recs, used = [], {}
        for c, board in _boards_day(data_dir, day, want):
            t = _rows_of(trades.pop(c, None))
            if not board or not t:
                continue
            m = dict(meta[c])
            cp = close_price(t)
            if cp and m.get("close_adj") and m.get("prev"):
                f = cp / m["close_adj"]                  # 日足は株式分割を直した値段なので、実際の値段に合わせる
                if abs(f - 1) > 0.01:
                    m["prev"] *= f
            g = [x for x in m["groups"] if x != "large_cand"]
            if "large_cand" in m["groups"] and m.get("prev") and 1000 <= m["prev"] <= 5000:
                g.append("large")
            if not g:
                continue
            m["groups"] = g
            hg = (idx.get(INDEX[0]) if "large" in g else idx.get(INDEX[1])) or idx.get(INDEX[0])
            for r in scan(board, t, m, hg):
                recs.append([c] + r)
            for x in g:
                if x != "hot_cand":
                    used[x] = used.get(x, 0) + 1
        tmp = path + ".part"
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(dict(v=VERSION, used=used, recs=recs, index=sorted(idx)), f)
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


# ---------------------------------------------------------------- まとめ

def evaluate(by_day: dict, days: list, group: str, cost: float = 0.0, min_n: int = MIN_N) -> list:
    mid = len(days) // 2
    halves = (days[:mid], days[mid:])
    grp: dict = {}
    for d in days:
        for r in by_day.get(d, ()):
            if group in r[5]:
                grp.setdefault(r[1], {}).setdefault(d, []).append(r)
    rows = []
    for pat, (side, name) in PATTERNS.items():
        g = grp.get(pat)
        if not g:
            continue
        for mode, *_ in MODES:
            def dm(ds, col):
                o = []
                for d in ds:
                    xs = [r[6][mode][col] - cost for r in g.get(d, ()) if mode in r[6]]
                    if xs:
                        o.append((sum(xs) / len(xs), len(xs)))
                return o
            s1 = _stat(dm(halves[0], 3))
            if not s1.get("n"):
                continue
            allr = [r[6][mode] for d in days for r in g.get(d, ()) if mode in r[6]]
            pl = [v[3] - cost for v in allr]
            wins, losses = [v for v in pl if v > 0], [v for v in pl if v <= 0]
            whys: dict = {}
            for v in allr:
                w = (v[2] or "引け").split("（")[0]
                whys[w] = whys.get(w, 0) + 1
            hold = sorted(v[0] - r[3] for d in days for r in g.get(d, ()) if mode in r[6]
                          for v in [r[6][mode]] if v[0])
            ok = s1.get("n", 0) >= min_n and (s1.get("avg") or 0) > 0 and (s1.get("t") or 0) >= MIN_T
            rows.append(dict(pat=pat, side=side, name=name, mode=mode, mode_name=MODE_NAME[mode], passed=ok,
                             first=s1, second=_stat(dm(halves[1], 3)), second_h=_stat(dm(halves[1], 4)),
                             all=_stat(dm(days, 3)), all_h=_stat(dm(days, 4)),
                             win=round(len(wins) / len(pl) * 100, 1) if pl else None,
                             avg_win=round(sum(wins) / len(wins) * 100, 3) if wins else None,
                             avg_loss=round(sum(losses) / len(losses) * 100, 3) if losses else None,
                             ticks=round(sum(v[5] for v in allr) / len(allr), 2) if allr else None,
                             whys=sorted(whys.items(), key=lambda kv: -kv[1]), hold_med=hold[len(hold) // 2] if hold else None))
    rows.sort(key=lambda r: (not r["passed"], r["pat"], r["mode"]))
    return rows


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    from .boardmine import universe
    from .boardsim import days as board_days
    from .reversal import load_all
    from .s3lab import s3_dir
    workers = max(1, int(p.get("workers", WORKERS)))
    cost = float(p.get("cost", 0.05)) / 100
    quick = bool(p.get("quick"))
    progress("板データのある日を確かめています")
    days = sorted(board_days(cfg.data_dir))
    if quick:
        days = days[::2]
    if len(days) < 6:
        return dict(error=f"板データの日が足りません（{len(days)}日）")
    cache = s3_dir(cfg.data_dir) / "algorule"
    cache.mkdir(parents=True, exist_ok=True)
    need = [d for d in days if _load(str(cache / f"{d}.json.gz")) is None]
    notes = []
    if need:
        progress("日足（前の日の終値・売買代金）を読んでいます")
        cal, data, _bench, _fixed = load_all(cfg.data_dir, progress)
        metas = {d: groups_of(universe(cal, data, d, {})) for d in need}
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
            for m in metas.values():
                for x in m.values():
                    x["short"] = None
        progress(f"読み終わっている日：{len(days) - len(need)}/{len(days)}日。残り {len(need)}日を S3 から読みます")
        t0, done = time.time(), 0
        jobs = [(str(cfg.data_dir), d, metas[d], str(cache / f"{d}.json.gz")) for d in need if metas[d]]
        for d, err in _parallel(jobs, workers):
            done += 1
            left = (time.time() - t0) / done * (len(jobs) - done) / 60
            progress(f"{d} を調べました（{done}/{len(jobs)}日・残り約{left:.0f}分）" if not err else f"{d} を読めませんでした（{err}）")
    by_day, used, miss = {}, {}, 0
    for d in days:
        g = _load(str(cache / f"{d}.json.gz"))
        if g:
            by_day[d] = g["recs"]
            miss += len(g.get("index", [])) < len(INDEX)
            for k, n in g.get("used", {}).items():
                used.setdefault(k, []).append(n)
    ds = sorted(by_day)
    if len(ds) < 6:
        return dict(error=f"読めた日が足りません（{len(ds)}日）")
    if miss:
        notes.append(f"相場の歩み値（1306・2516）が足りない日 {miss}日（足りない方は 1306 で引きました）")
    sections = []
    for gid, label in GROUPS:
        u = used.get(gid if gid != "hot" else "small", [])
        rows = evaluate(by_day, ds, gid, cost)
        sections.append(dict(id=gid, title=label, symbols=round(sum(u) / len(u)) if u else 0, rows=rows,
                             n_passed=sum(1 for r in rows if r["passed"]),
                             n_ok=sum(1 for r in rows if r["passed"] and (r["second"].get("avg") or 0) > 0
                                      and (r["second_h"].get("avg") or 0) > 0)))
    trades = [[d] + r for d in ds for r in by_day[d]]
    return dict(title=f"アルゴの売買ルール{'（速い版：1日おき）' if quick else ''} {ds[0]}〜{ds[-1]}（{len(ds)}日）",
                days=len(ds), half=[ds[0], ds[len(ds) // 2], ds[-1]], cost=cost * 100, sections=sections,
                patterns={k: v[1] for k, v in PATTERNS.items()}, modes=MODE_NAME, show_mode=MODE_NAME[SHOW_MODE], n_trades=len(trades),
                trades=[[t[0], t[1], t[2], t[3], t[4], t[5], ",".join(t[6]), t[7].get(SHOW_MODE)] for t in trades[-3000:]],
                notes=notes)
