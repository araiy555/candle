"""隠れマルコフモデル（研究専用）：日経平均の毎日の値動きから、相場の「見えない状態」（落ち着いた相場・荒れた相場）を推定する。

先読みしないための決まり
- モデルの数字（状態ごとの平均・ばらつき・移り変わりの確率）は、検証の期間より前（FIT_END まで）の日足だけで決める
- 日本の取引日 D の状態は、D の前の日の引けまでの値動きだけから計算する（前向きの推定。後の日のデータは使わない）
"""
from __future__ import annotations

import math

FIT_END = "2021-12-31"
NAMES = ("落ち着いた相場", "荒れた相場")


def _pdf(x: float, mu: float, var: float) -> float:
    return math.exp(-(x - mu) ** 2 / (2 * var)) / math.sqrt(2 * math.pi * var)


def fit(xs: list[float], k: int = 2, iters: int = 60) -> dict:
    """ガウス分布の隠れマルコフモデルを、バウム・ウェルチ法で当てはめる（numpy を使わない）。"""
    n = len(xs)
    srt = sorted(abs(x) for x in xs)
    m = sum(xs) / n
    v = sum((x - m) ** 2 for x in xs) / n
    mu = [m] * k
    var = [v * f for f in ([0.4, 2.5] if k == 2 else [0.3 + 2.0 * j / (k - 1) for j in range(k)])]
    a = [[0.95 if i == j else 0.05 / (k - 1) for j in range(k)] for i in range(k)]
    pi = [1.0 / k] * k
    for _ in range(iters):
        b = [[max(_pdf(x, mu[j], var[j]), 1e-300) for j in range(k)] for x in xs]
        alpha, c = [[0.0] * k for _ in range(n)], [0.0] * n
        for j in range(k):
            alpha[0][j] = pi[j] * b[0][j]
        c[0] = sum(alpha[0]) or 1e-300
        alpha[0] = [x / c[0] for x in alpha[0]]
        for t in range(1, n):
            for j in range(k):
                alpha[t][j] = sum(alpha[t - 1][i] * a[i][j] for i in range(k)) * b[t][j]
            c[t] = sum(alpha[t]) or 1e-300
            alpha[t] = [x / c[t] for x in alpha[t]]
        beta = [[1.0] * k for _ in range(n)]
        for t in range(n - 2, -1, -1):
            for i in range(k):
                beta[t][i] = sum(a[i][j] * b[t + 1][j] * beta[t + 1][j] for j in range(k)) / c[t + 1]
        gamma = [[alpha[t][j] * beta[t][j] for j in range(k)] for t in range(n)]
        for t in range(n):
            s = sum(gamma[t]) or 1e-300
            gamma[t] = [g / s for g in gamma[t]]
        xi = [[0.0] * k for _ in range(k)]
        for t in range(n - 1):
            for i in range(k):
                for j in range(k):
                    xi[i][j] += alpha[t][i] * a[i][j] * b[t + 1][j] * beta[t + 1][j] / c[t + 1]
        pi = gamma[0][:]
        for i in range(k):
            row = sum(xi[i]) or 1e-300
            a[i] = [x / row for x in xi[i]]
            w = sum(gamma[t][i] for t in range(n)) or 1e-300
            mu[i] = sum(gamma[t][i] * xs[t] for t in range(n)) / w
            var[i] = max(sum(gamma[t][i] * (xs[t] - mu[i]) ** 2 for t in range(n)) / w, 1e-10)
    order = sorted(range(k), key=lambda j: var[j])         # ばらつきの小さい順に並べ直す（0=落ち着いた）
    return dict(mu=[mu[j] for j in order], var=[var[j] for j in order],
                a=[[a[i][j] for j in order] for i in order], pi=[pi[j] for j in order])


def filtered(xs: list[float], p: dict) -> list[list[float]]:
    """前向きの推定：t 番目は xs[0..t] だけを使った、各状態の確率。"""
    k = len(p["mu"])
    out, prev = [], p["pi"]
    for x in xs:
        pred = [sum(prev[i] * p["a"][i][j] for i in range(k)) for j in range(k)] if out else prev
        w = [pred[j] * max(_pdf(x, p["mu"][j], p["var"][j]), 1e-300) for j in range(k)]
        s = sum(w) or 1e-300
        prev = [v / s for v in w]
        out.append(prev)
    return out


def regimes(bars: list[tuple]) -> tuple[dict, dict]:
    """bars = [(日付, 終値, ...)]（日経平均の日足）。{日付 D: 状態の番号}（D の前の日の引けまでで決めた状態）と、モデルの説明。"""
    rets = [(bars[k][0], math.log(bars[k][1] / bars[k - 1][1])) for k in range(1, len(bars)) if bars[k - 1][1] > 0]
    train = [r for d, r in rets if d <= FIT_END][-6000:]          # 直近の約24年で当てはめる（重さを抑える）
    if len(train) < 500:
        return {}, {}
    p = fit(train)
    probs = filtered([r for _, r in rets], p)
    out = {}
    for k in range(len(rets) - 1):
        nxt = rets[k + 1][0]                                        # 次の日の状態として使う
        out[nxt] = max(range(len(probs[k])), key=lambda j: probs[k][j])
    info = dict(fit_until=FIT_END, days=len(train),
                states=[dict(name=NAMES[j], daily_avg=round(p["mu"][j] * 100, 3),
                             daily_sd=round(math.sqrt(p["var"][j]) * 100, 3), stay=round(p["a"][j][j], 3))
                        for j in range(len(p["mu"]))])
    return out, info


def load(data_dir, progress=lambda m: None) -> tuple[dict, dict]:
    """Yahoo の日経平均（1965年から）で状態を出す。取れなければ空。"""
    from .seasonal import clean, load as load_n225
    progress("隠れマルコフモデルで相場の状態を推定しています")
    bars, _notes = clean(load_n225(data_dir, progress))
    return regimes(bars)
