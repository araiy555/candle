"""隠れマルコフ（研究専用）：シモンズのやり方。日経平均の毎日の値動きから「見えない相場の状態」を推定し、
状態ごとに「次の日に上がりやすいか」を調べ、上がりやすい状態のときだけ持ったらどうなるかを試す。

先読みしないための決まり
- モデルの数字（状態ごとの平均・ばらつき・移り変わりの確率）は、前半のデータだけで決める
- 状態は前向きにだけ推定する（その日の引けまでの値動きだけを使い、あとの日は使わない）
- 「どの状態で持つか」も前半の成績だけで決める（前半で、ほかの日より次の日が上がりやすかった状態。差の t が2以上）
- やり方は3つ：前半だけで1回当てはめる／毎年、その前の約10年で当てはめ直す（相場の性格が変わっても追いつくため）／
  日経平均に加えて、アメリカの株・ドル円・VIX も同時に見る（Yahoo から取れる約10年分。D の日の状態には D より前の日付の値だけを使う）。後半はそのまま当てはめた本当の試し
- 売買は「その日の引けで状態を見て、引けで買う（または売る）、次の日の引けまで持つ」とする（1321の引けの売買を想定）
"""
from __future__ import annotations

import math
from datetime import date

from .hmm import fit, filtered

KS = (2, 3, 4)
WINDOW = 2450      # 当てはめ直すときに使う日数（約10年）
HOLD_T = 2.0       # 前半で t が2以上の状態だけ持つ（偶然のプラスで持たないため）
COST = 0.1          # 1回の売買（買って売る）の費用 %


def _name(j: int, k: int) -> str:
    if k == 2:
        return ("落ち着いた相場", "荒れた相場")[j]
    if k == 3:
        return ("落ち着いた相場", "ふつうの相場", "荒れた相場")[j]
    return ("とても落ち着いた相場", "落ち着いた相場", "荒れた相場", "とても荒れた相場")[j]


def _st(xs: list[float]) -> dict:
    n = len(xs)
    if n < 2:
        return dict(n=n, avg=None, up=None, t=None)
    m = sum(xs) / n
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1)) or 1e-12
    return dict(n=n, avg=round(m * 100, 4), up=round(sum(1 for x in xs if x > 0) / n * 100, 1),
                t=round(m / (sd / math.sqrt(n)), 2))


def _perf(daily: list[float], years: float) -> dict:
    """毎日の損益（割合）から、増えた割合・年あたり・シャープ・いちばん減った幅。"""
    eq, peak, dd = 1.0, 1.0, 0.0
    for r in daily:
        eq *= 1 + r
        peak = max(peak, eq)
        dd = max(dd, 1 - eq / peak)
    n = len(daily)
    m = sum(daily) / n if n else 0.0
    sd = math.sqrt(sum((x - m) ** 2 for x in daily) / (n - 1)) if n > 1 else 0.0
    return dict(total=round((eq - 1) * 100, 1), cagr=round((eq ** (1 / years) - 1) * 100, 2) if years > 0 and eq > 0 else None,
                sharpe=round(m / sd * math.sqrt(245), 2) if sd else None, dd=round(dd * 100, 1))


def _excess(xs: list[float], others: list[float]) -> dict:
    """その状態の日の平均と、ほかの日の平均の差（%）と、その差の t（ウェルチ）。"""
    if len(xs) < 2 or len(others) < 2:
        return dict(diff=None, t=None)
    m1, m2 = sum(xs) / len(xs), sum(others) / len(others)
    v1 = sum((x - m1) ** 2 for x in xs) / (len(xs) - 1)
    v2 = sum((x - m2) ** 2 for x in others) / (len(others) - 1)
    se = math.sqrt(v1 / len(xs) + v2 / len(others)) or 1e-12
    return dict(diff=round((m1 - m2) * 100, 4), t=round((m1 - m2) / se, 2))


def _states_once(rets, k, mid, iters):
    """前半だけで1回当てはめ、全期間を前向きに推定する。"""
    p = fit([r for _, r in rets[:mid]], k=k, iters=iters)
    probs = filtered([r for _, r in rets], p)
    return [max(range(k), key=lambda j: probs[t][j]) for t in range(len(rets))], p


def _states_yearly(rets, k, iters, window=WINDOW):
    """毎年の初めに、その前の約10年だけで当てはめ直し、その年の状態を前向きに推定する（後の日は使わない）。"""
    n = len(rets)
    state, p = [None] * n, None
    starts = [i for i in range(1, n) if rets[i][0][:4] != rets[i - 1][0][:4]]
    for si, i in enumerate(starts):
        if i < window:
            continue
        end = starts[si + 1] if si + 1 < len(starts) else n
        p = fit([r for _, r in rets[i - window:i]], k=k, iters=iters)
        probs = filtered([r for _, r in rets[i - window:end]], p)
        for t in range(i, end):
            pr = probs[t - (i - window)]
            state[t] = max(range(k), key=lambda j: pr[j])
    return state, p


MULTI = (("^GSPC", "アメリカの株（S&P500）"), ("JPY=X", "ドル円"), ("^VIX", "VIX（恐怖指数）"))
MULTI_ALL = MULTI + (("CL=F", "原油"), ("GC=F", "金"), ("HG=F", "銅"), ("^TNX", "米10年金利"))
DIFF = ("^VIX", "^TNX")                  # 差で見るもの（それ以外は変化率）


def _macro_obs(rets, macro: dict, series=MULTI) -> list:
    """日 D の引けで分かっている、株以外のデータ（D より前の日付の日足の変化）。足りない日は None。"""
    cols = []
    for code, _n in series:
        bars = macro.get(code) or []
        ds = [b[0] for b in bars]
        col, j = [], 0
        for d, _r in rets:
            while j < len(ds) and ds[j] < d:
                j += 1
            k = j - 1
            if k < 1 or (date.fromisoformat(d) - date.fromisoformat(ds[k])).days > 5:
                col.append(None)
                continue
            c0, c1 = bars[k - 1][1], bars[k][1]
            col.append(c1 - c0 if code in DIFF else (math.log(c1 / c0) if c0 > 0 and c1 > 0 else None))
        cols.append(col)
    return [None if any(c[t] is None for c in cols) else [c[t] for c in cols] for t in range(len(rets))]


def _states_multi(rets, k, iters, macro, series=MULTI):
    """日経平均の値動き＋株以外のデータを同時に見る。前半だけで当てはめる。"""
    from .hmm import filteredv, fitv, scale, scaler
    mo = _macro_obs(rets, macro, series)
    idx = [t for t in range(len(rets)) if mo[t] is not None]
    if len(idx) < 500:
        raise RuntimeError("株以外のデータが足りません（Yahooから取れなかった）")
    xs = [[rets[t][1]] + mo[t] for t in idx]
    half = len(idx) // 2
    sc = scaler(xs[:half])
    pv = fitv(scale(xs[:half], sc), k=k, iters=iters)
    st = filteredv(scale(xs, sc), pv)
    state = [None] * len(rets)
    for t, s_ in zip(idx, st):
        state[t] = s_
    m0, s0 = sc[0][0], sc[1][0]
    p = dict(mu=[v[0] * s0 + m0 for v in pv["mu"]], var=[v[0] * s0 * s0 for v in pv["var"]], a=pv["a"])
    return state, p


def study(bars: list[tuple], k: int, cost: float = COST, iters: int = 60, mode: str = "once", macro: dict | None = None) -> dict:
    """bars = [(日付, 終値, ...)]。k 個の状態で当てはめて、前半・後半の成績を出す。
    mode="once"：前半だけで1回当てはめる。mode="yearly"：毎年、前の約10年で当てはめ直す。"""
    rets = [(bars[i][0], math.log(bars[i][1] / bars[i - 1][1])) for i in range(1, len(bars)) if bars[i - 1][1] > 0]
    n = len(rets)
    if mode in ("multi", "multi_all"):
        state, p = _states_multi(rets, k, iters, macro or {}, MULTI if mode == "multi" else MULTI_ALL)
        start = next(i for i in range(n) if state[i] is not None)
    elif mode == "yearly":
        state, p = _states_yearly(rets, k, iters)
        start = next(i for i in range(n) if state[i] is not None)
    else:
        state, p = _states_once(rets, k, n // 2, iters)
        start = 0
    mid = start + (n - start) // 2
    # 日 t の引けで決めた状態 → 日 t+1 の値動き（引け→引け、割合）
    nxt = [math.exp(rets[t + 1][1]) - 1 for t in range(n - 1)]
    halves = ((start, mid - 1), (mid - 1, n - 1))                  # 予測する日が前半・後半のどちらに入るか
    rows = []
    for j in range(k):
        rr = dict(state=j, name=_name(j, k), daily_avg=round(p["mu"][j] * 100, 3), daily_sd=round(math.sqrt(p["var"][j]) * 100, 3),
                  stay=round(p["a"][j][j], 3))
        for h, (a, b) in zip(("first", "second"), halves):
            xs = [nxt[t] for t in range(a, b) if state[t] == j]
            ot = [nxt[t] for t in range(a, b) if state[t] != j]
            rr[h] = dict(_st(xs), **{"ex": _excess(xs, ot)})
        e1, e2 = rr["first"]["ex"]["diff"], rr["second"]["ex"]["diff"]
        rr["same"] = e1 is not None and e2 is not None and (e1 > 0) == (e2 > 0)
        rows.append(rr)
    # 前半で「ほかの日より」はっきり上がりやすかった状態（差の t≥2）のときだけ持つ。
    # ふつうの上げ相場では、どの状態でも平均はプラスになるので、ほかの日との差で決める
    hold = {r["state"]: 1 for r in rows if (r["first"]["ex"]["t"] or 0) >= HOLD_T}
    ls = {r["state"]: (1 if r["first"]["ex"]["t"] >= HOLD_T else -1) for r in rows if abs(r["first"]["ex"]["t"] or 0) >= HOLD_T}

    def run(pos_of, a: int, b: int):
        out, prev = [], 0
        for t in range(a, b):
            pos = pos_of.get(state[t], 0)
            r = pos * nxt[t] - abs(pos - prev) * cost / 200
            out.append(r)
            prev = pos
        return out

    years = lambda a, b: (b - a) / 245
    res = {}
    for key, pos_of in (("hold", hold), ("ls", ls), ("bench", {j: 1 for j in range(k)})):
        res[key] = dict(first=_perf(run(pos_of, *halves[0]), years(*halves[0])),
                        second=_perf(run(pos_of, *halves[1]), years(*halves[1])),
                        days=round(sum(1 for t in range(start, n - 1) if pos_of.get(state[t], 0) != 0) / (n - 1 - start) * 100, 1))
    sw = sum(1 for t in range(start + 1, n - 1) if hold.get(state[t], 0) != hold.get(state[t - 1], 0))
    beat = all((res["hold"][h]["sharpe"] or -9) > (res["bench"][h]["sharpe"] or -9) for h in ("first", "second"))
    return dict(k=k, mode=mode, trans=[[round(v * 100, 1) for v in row] for row in p["a"]], rows=rows, hold_states=[_name(j, k) for j in sorted(hold)], strat=res, switches=sw,
                beat=beat, half=[rets[start][0], rets[mid][0], rets[-1][0]])




def run(cfg, params: dict, progress=lambda m: None) -> dict:
    from .seasonal import clean, load as load_n225
    cost = float(params.get("cost", COST))
    bars, notes = clean(load_n225(cfg.data_dir, progress))
    if len(bars) < 2000:
        return dict(error=f"日経平均の日足が足りません（{len(bars)}日）")
    out = []
    macro, mfail = {}, []
    try:
        from . import macro as mc
        macro, mfail = mc.load_all(cfg.data_dir, progress)
    except Exception as e:
        mfail = [str(e)]
    errors = []
    for mode in ("once", "yearly", "multi", "multi_all"):
        for k in KS:
            progress(f"隠れマルコフ：状態 {k} 個で当てはめています（{dict(once='前半で1回', yearly='毎年当てはめ直す', multi='株以外のデータも見る', multi_all='商品・金利も見る')[mode]}）")
            try:
                out.append(study(bars, k, cost, iters=60 if mode == "once" else 40, mode=mode, macro=macro))
            except Exception as e:
                errors.append(f"状態{k}個・{mode}：{e}")
    return dict(title=f"隠れマルコフ 日経平均 {bars[0][0]}〜{bars[-1][0]}", results=out, cost=cost, notes=notes, errors=errors + mfail[:3],
                half=out[0]["half"] if out else None, days=len(bars))
