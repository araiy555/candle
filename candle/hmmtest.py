"""隠れマルコフ（研究専用）：シモンズのやり方。日経平均の毎日の値動きから「見えない相場の状態」を推定し、
状態ごとに「次の日に上がりやすいか」を調べ、上がりやすい状態のときだけ持ったらどうなるかを試す。

先読みしないための決まり
- モデルの数字（状態ごとの平均・ばらつき・移り変わりの確率）は、前半のデータだけで決める
- 状態は前向きにだけ推定する（その日の引けまでの値動きだけを使い、あとの日は使わない）
- 「どの状態で持つか」も前半の成績だけで決める（前半で t が2以上の状態）。後半はそのまま当てはめた本当の試し
- 売買は「その日の引けで状態を見て、引けで買う（または売る）、次の日の引けまで持つ」とする（1321の引けの売買を想定）
"""
from __future__ import annotations

import math

from .hmm import fit, filtered

KS = (2, 3, 4)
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


def study(bars: list[tuple], k: int, cost: float = COST, iters: int = 60) -> dict:
    """bars = [(日付, 終値, ...)]。k 個の状態で当てはめて、前半・後半の成績を出す。"""
    rets = [(bars[i][0], math.log(bars[i][1] / bars[i - 1][1])) for i in range(1, len(bars)) if bars[i - 1][1] > 0]
    n = len(rets)
    mid = n // 2
    p = fit([r for _, r in rets[:mid]], k=k, iters=iters)
    probs = filtered([r for _, r in rets], p)
    # 日 t の引けで決めた状態 → 日 t+1 の値動き（引け→引け、割合）
    state = [max(range(k), key=lambda j: probs[t][j]) for t in range(n)]
    nxt = [math.exp(rets[t + 1][1]) - 1 for t in range(n - 1)]
    halves = ((0, mid - 1), (mid - 1, n - 1))                      # 予測する日が前半・後半のどちらに入るか
    rows = []
    for j in range(k):
        f = [nxt[t] for t in range(*halves[0]) if state[t] == j]
        s = [nxt[t] for t in range(*halves[1]) if state[t] == j]
        rows.append(dict(state=j, name=_name(j, k), daily_avg=round(p["mu"][j] * 100, 3), daily_sd=round(math.sqrt(p["var"][j]) * 100, 3),
                         stay=round(p["a"][j][j], 3), first=_st(f), second=_st(s),
                         same=bool(f and s and _st(f)["avg"] is not None and _st(s)["avg"] is not None and (_st(f)["avg"] > 0) == (_st(s)["avg"] > 0))))
    # 前半ではっきり上がりやすかった状態（t≥2）のときだけ持つ。ロング・ショートも試す（はっきり下がりやすい状態では売る）
    hold = {r["state"]: 1 for r in rows if (r["first"]["t"] or 0) >= HOLD_T}
    ls = {r["state"]: (1 if r["first"]["t"] >= HOLD_T else -1) for r in rows if abs(r["first"]["t"] or 0) >= HOLD_T}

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
                        days=round(sum(1 for t in range(n - 1) if pos_of.get(state[t], 0) != 0) / (n - 1) * 100, 1))
    sw = sum(1 for t in range(1, n - 1) if hold.get(state[t], 0) != hold.get(state[t - 1], 0))
    beat = all((res["hold"][h]["sharpe"] or -9) > (res["bench"][h]["sharpe"] or -9) for h in ("first", "second"))
    return dict(k=k, rows=rows, hold_states=[_name(j, k) for j in sorted(hold)], strat=res, switches=sw,
                beat=beat, half=[rets[0][0], rets[mid][0], rets[-1][0]])


def run(cfg, params: dict, progress=lambda m: None) -> dict:
    from .seasonal import clean, load as load_n225
    cost = float(params.get("cost", COST))
    bars, notes = clean(load_n225(cfg.data_dir, progress))
    if len(bars) < 2000:
        return dict(error=f"日経平均の日足が足りません（{len(bars)}日）")
    out = []
    for k in KS:
        progress(f"隠れマルコフ：状態 {k} 個で当てはめています")
        out.append(study(bars, k, cost))
    return dict(title=f"隠れマルコフ 日経平均 {bars[0][0]}〜{bars[-1][0]}", results=out, cost=cost, notes=notes,
                half=out[0]["half"], days=len(bars))
