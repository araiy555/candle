"""組み合わせ予想：板・歩み値・値段・日経先物・ほかの銘柄・時間を組み合わせて、10秒後・1分後・5分後の値動きを予想する
（検証だけ。売買には使わない）。

30秒おきに、その時点までのデータだけで数字（特徴）を作り、先の値動きと並べる。
前半の日で学習（リッジ回帰。numpy を使わずに自分で計算）し、後半の日だけで当たり具合を測る。
学習に使った日で測ると良く見えてしまうので、後半の日は学習に一切使わない。
あわせて、「買い板の増減 × 約定の向き × 先物の向き」の組み合わせごとに、その後の値動きを前半・後半で並べる。
"""
from __future__ import annotations

import bisect
import math
from array import array

from .boardread import END, series, _mid
from .boardsim import days as board_days, load_board, load_futures, load_trades, LUNCH
from .trade import tick_size

STEP = 30                                  # 何秒おきに見るか
WARM = 300                                 # 前場・後場の始まりから何秒は見ない（5分前までのデータが要る）
HORIZONS = (10, 60, 300)
CLIP = {10: 0.5, 60: 1.0, 300: 2.0}        # 学習のときの値動き（%）の上限（極端な値に引っぱられないように）
LAMBDA = 1.0                               # リッジの強さ（標準化した特徴に対して。×0.001 を対角に足す）
BANDS = (("9:05〜10:00", 9 * 3600, 10 * 3600), ("10:00〜11:30", 10 * 3600, LUNCH[0]),
         ("12:30〜13:00", LUNCH[1], 13 * 3600), ("13:00〜14:30", 13 * 3600, 14 * 3600 + 1800),
         ("14:30〜15:20", 14 * 3600 + 1800, END + 1))

BASE_NAMES = [
    ("board", "買い板（5段目まで）の増減（30秒）"),
    ("board", "売り板（5段目まで）の増減（30秒）"),
    ("board", "板の偏り（5段目まで。買いが多いと＋）"),
    ("board", "板の偏り（1段目）"),
    ("tape", "約定の買い割合（30秒。買いが多いと＋）"),
    ("tape", "約定の買い割合（2分）"),
    ("tape", "出来高の多さ（30秒。ふだんとの比）"),
    ("price", "値動き（10秒）"),
    ("price", "値動き（1分）"),
    ("price", "値動き（5分）"),
    ("price", "スプレッド（ティック）"),
    ("other", "日経先物の値動き（1分）"),
    ("other", "日経先物の値動き（5分）"),
    ("other", "ほかの銘柄の値動き（1分・平均）"),
    ("other", "ほかの銘柄の値動き（5分・平均）"),
] + [("time", f"時間帯 {b[0]}") for b in BANDS[:-1]]
PAIRS = [(0, 4, "買い板の増減 × 約定の買い割合"), (1, 4, "売り板の増減 × 約定の買い割合"),
         (4, 11, "約定の買い割合 × 先物の値動き"), (0, 11, "買い板の増減 × 先物の値動き"),
         (8, 4, "値動き（1分） × 約定の買い割合"), (8, 11, "値動き（1分） × 先物の値動き")]
NAMES = BASE_NAMES + [("mix", n) for _, _, n in PAIRS]
GROUP_NAME = dict(board="① 板", tape="② 歩み値", price="③ 値段", other="④ 先物・ほかの銘柄", time="⑤ 時間", mix="組み合わせ")
NF = len(NAMES)


def _groups(i: int) -> set:
    """特徴 i が使っているデータの種類（掛け算は、元の2つの種類と「組み合わせ」）。"""
    if i < len(BASE_NAMES):
        return {BASE_NAMES[i][0]}
    a, b, _ = PAIRS[i - len(BASE_NAMES)]
    return {BASE_NAMES[a][0], BASE_NAMES[b][0], "mix"}


# データを1種類ずつ外して、当たりがどれだけ落ちるかを見る（落ちるほど、そのデータが効いている）
ABLATIONS = (("全部使う", set()), ("① 板を外す", {"board"}), ("② 歩み値を外す", {"tape"}), ("③ 値段を外す", {"price"}),
             ("④ 先物・ほかの銘柄を外す", {"other"}), ("⑤ 時間を外す", {"time"}), ("組み合わせ（掛け算）を外す", {"mix"}),
             ("① 板だけ", {"tape", "price", "other", "time", "mix"}))


def _ln(a, b):
    return math.log((a + 1) / (b + 1))


def _share(b, s):
    return (b - s) / (b + s) if b + s > 0 else 0.0


def _ret(arr, k, h):
    """arr[k-h] → arr[k] の値動き（%）。"""
    if k - h < 0 or not arr[k - h] or not arr[k]:
        return 0.0
    return (arr[k] / arr[k - h] - 1) * 100


def compact(board, trades) -> list[dict]:
    """前場・後場ごとに、1秒ごとの値を配列にまとめる（メモリを減らすため）。"""
    out = []
    for rows in series(board, trades):
        mids, last = array("d"), 0.0
        for r in rows:
            m = _mid(r)
            last = m or last
            mids.append(last)
        out.append(dict(t0=rows[0]["t"], mid=mids, ask=array("d", (r["ask"] for r in rows)),
                        bid=array("d", (r["bid"] for r in rows)),
                        aq1=array("d", (r["aq1"] for r in rows)), bq1=array("d", (r["bq1"] for r in rows)),
                        aq5=array("d", (r["aq5"] for r in rows)), bq5=array("d", (r["bq5"] for r in rows)),
                        buy=array("d", (r["buy"] for r in rows)), sell=array("d", (r["sell"] for r in rows))))
    return out


def fut_series(fut: list, t0: int, n: int) -> array:
    """先物 [秒, 値段] を、t0 から n 秒の1秒ごと（前の値を引き継ぐ）にする。無ければ 0。"""
    ts = [int(x[0]) for x in fut]
    out, i, cur = array("d"), bisect.bisect_right(ts, t0) - 1, 0.0
    if i >= 0:
        cur = fut[i][1]
    for t in range(t0, t0 + n):
        while i + 1 < len(fut) and ts[i + 1] <= t:
            i += 1
            cur = fut[i][1]
        out.append(cur)
    return out


def features(s, cb, cs, k: int, t: int, fs, o1: float, o5: float) -> list[float]:
    """k 秒目（前場・後場の始まりから）の特徴。s は1秒ごとの配列、cb/cs は買い・売りの約定の累計（cb[i] = 0〜i-1秒の合計）、
    fs は先物の1秒ごとの値段、o1/o5 はほかの銘柄の値動きの平均。検証（6月のデータ）と配信の予測で同じものを使う。"""
    m = s["mid"][k]
    b30, s30 = cb[k + 1] - cb[k - 29], cs[k + 1] - cs[k - 29]
    b120, s120 = cb[k + 1] - cb[k - 119], cs[k + 1] - cs[k - 119]
    avg30 = (cb[k + 1] + cs[k + 1]) / (k + 1) * 30
    bq5, aq5 = s["bq5"][k], s["aq5"][k]
    bq1, aq1 = s["bq1"][k], s["aq1"][k]
    tick = tick_size(m)
    f1 = _ret(fs, k, 60) if fs[k] else 0.0
    f5 = _ret(fs, k, 300) if fs[k] else 0.0
    x = [_ln(bq5, s["bq5"][k - 30]), _ln(aq5, s["aq5"][k - 30]),
         bq5 / (bq5 + aq5) - 0.5 if bq5 + aq5 > 0 else 0.0,
         bq1 / (bq1 + aq1) - 0.5 if bq1 + aq1 > 0 else 0.0,
         _share(b30, s30), _share(b120, s120), _ln(b30 + s30, avg30),
         _ret(s["mid"], k, 10), _ret(s["mid"], k, 60), _ret(s["mid"], k, 300),
         (s["ask"][k] - s["bid"][k]) / tick, f1, f5, o1, o5]
    x += [1.0 if lo <= t < hi else 0.0 for _, lo, hi in BANDS[:-1]]
    x += [x[i] * x[j] for i, j, _ in PAIRS]
    return x


def samples(sym: dict[str, list[dict]], fut: list, step: int = STEP):
    """その日の全銘柄の特徴と答え。[(銘柄, 時刻, 特徴, {h: 値動き%}, スプレッド%)]。"""
    # ほかの銘柄の値動き：同じ時刻の、全銘柄の 1分・5分 の値動きの合計（自分の分はあとで引く）
    tot: dict = {}
    for sess in sym.values():
        for si, s in enumerate(sess):
            for k in range(WARM, len(s["mid"]), step):
                a = tot.setdefault((si, k), [0.0, 0.0, 0])
                if s["mid"][k] and s["mid"][k - 300]:
                    a[0] += _ret(s["mid"], k, 60)
                    a[1] += _ret(s["mid"], k, 300)
                    a[2] += 1
    out = []
    for code, sess in sym.items():
        for si, s in enumerate(sess):
            n = len(s["mid"])
            fs = fut_series(fut, s["t0"], n)
            cb, cs = [0.0], [0.0]
            for i in range(n):
                cb.append(cb[-1] + s["buy"][i])
                cs.append(cs[-1] + s["sell"][i])
            for k in range(WARM, n, step):
                t = s["t0"] + k
                m = s["mid"][k]
                if t > END or not m or not s["mid"][k - 300] or s["ask"][k] <= 0 or s["bid"][k] <= 0:
                    continue
                ans = {}
                for h in HORIZONS:
                    if k + h < n and s["mid"][k + h]:
                        ans[h] = (s["mid"][k + h] / m - 1) * 100
                if len(ans) < len(HORIZONS):
                    continue                    # 前場・後場の終わり近く（先が足りない）
                a = tot.get((si, k), [0.0, 0.0, 0])
                mine1, mine5 = _ret(s["mid"], k, 60), _ret(s["mid"], k, 300)
                o1 = (a[0] - mine1) / (a[2] - 1) if a[2] > 1 else 0.0
                o5 = (a[1] - mine5) / (a[2] - 1) if a[2] > 1 else 0.0
                x = features(s, cb, cs, k, t, fs, o1, o5)
                out.append((code, t, x, ans, (s["ask"][k] - s["bid"][k]) / m * 100))
    return out


# --- 学習（リッジ回帰） -----------------------------------------------------------
class Moments:
    """特徴と答えの積み上げ（全部をメモリに置かずに学習するため）。"""

    def __init__(self):
        self.n = 0
        self.sx = [0.0] * NF
        self.xx = [[0.0] * NF for _ in range(NF)]
        self.sy = {h: 0.0 for h in HORIZONS}
        self.xy = {h: [0.0] * NF for h in HORIZONS}

    def add(self, x, ans):
        self.n += 1
        for i in range(NF):
            xi = x[i]
            if not xi:
                continue
            self.sx[i] += xi
            row = self.xx[i]
            for j in range(i, NF):
                row[j] += xi * x[j]
        for h in HORIZONS:
            y = max(-CLIP[h], min(CLIP[h], ans[h]))
            self.sy[h] += y
            v = self.xy[h]
            for i in range(NF):
                if x[i]:
                    v[i] += x[i] * y


    def to_dict(self) -> dict:
        return dict(n=self.n, sx=self.sx, xx=self.xx, sy={str(h): v for h, v in self.sy.items()},
                    xy={str(h): v for h, v in self.xy.items()}, names=[n for _, n in NAMES])

    @classmethod
    def from_dict(cls, d: dict) -> "Moments":
        mo = cls()
        if d.get("names") != [n for _, n in NAMES]:
            raise ValueError("特徴の並びが違います（組み合わせ予想をもう一度実行してください）")
        mo.n, mo.sx, mo.xx = d["n"], list(d["sx"]), [list(r) for r in d["xx"]]
        mo.sy = {h: d["sy"][str(h)] for h in HORIZONS}
        mo.xy = {h: list(d["xy"][str(h)]) for h in HORIZONS}
        return mo

    def merge(self, other: "Moments") -> "Moments":
        out = Moments()
        out.n = self.n + other.n
        out.sx = [a + b for a, b in zip(self.sx, other.sx)]
        out.xx = [[a + b for a, b in zip(r1, r2)] for r1, r2 in zip(self.xx, other.xx)]
        out.sy = {h: self.sy[h] + other.sy[h] for h in HORIZONS}
        out.xy = {h: [a + b for a, b in zip(self.xy[h], other.xy[h])] for h in HORIZONS}
        return out


# 配信で予測に使うモデル（板だけ・全部使う）
LIVE_MODELS = (("board", "板だけ", {"tape", "price", "other", "time", "mix"}), ("all", "全部使う", set()))


def export(mo: Moments) -> dict:
    """配信の予測で使う形にする。{key: {h: {coef: [[i, 係数]], const}}}。"""
    out = {}
    for key, _name, drop in LIVE_MODELS:
        m = fit(mo, drop)
        out[key] = {str(h): dict(coef=[[i, c] for i, c in m[h][4]], const=m[h][5]) for h in HORIZONS}
    return out


def _solve(a, b):
    """連立方程式 a w = b（ガウスの消去法）。"""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(m[r][c]))
        m[c], m[p] = m[p], m[c]
        if abs(m[c][c]) < 1e-12:
            continue
        for r in range(n):
            if r != c and m[r][c]:
                f = m[r][c] / m[c][c]
                for j in range(c, n + 1):
                    m[r][j] -= f * m[c][j]
    return [m[i][n] / m[i][i] if abs(m[i][i]) >= 1e-12 else 0.0 for i in range(n)]


def fit(mo: Moments, drop: set = frozenset()) -> dict:
    """標準化した特徴でリッジ回帰。{h: (重み(標準化), 平均, 標準偏差, 切片)}。drop の種類のデータは使わない（重み0）。"""
    keep = [i for i in range(NF) if not (_groups(i) & drop)]
    n = max(1, mo.n)
    mu = [s / n for s in mo.sx]
    cov = [[0.0] * NF for _ in range(NF)]
    for i in range(NF):
        for j in range(i, NF):
            cov[i][j] = cov[j][i] = mo.xx[i][j] / n - mu[i] * mu[j]
    sd = [math.sqrt(cov[i][i]) if cov[i][i] > 1e-12 else 0.0 for i in range(NF)]
    corr = [[cov[i][j] / (sd[i] * sd[j]) if sd[i] and sd[j] else 0.0 for j in range(NF)] for i in range(NF)]
    for i in range(NF):
        corr[i][i] = 1.0 + LAMBDA * 1e-3          # 似た特徴どうしで重みが暴れないように、少しだけ縮める
    out = {}
    for h in HORIZONS:
        ym = mo.sy[h] / n
        c = [((mo.xy[h][i] / n - mu[i] * ym) / sd[i]) if sd[i] else 0.0 for i in range(NF)]
        wk = _solve([[corr[i][j] for j in keep] for i in keep], [c[i] for i in keep])
        w = [0.0] * NF
        for i, v in zip(keep, wk):
            w[i] = v
        coef = [(i, w[i] / sd[i]) for i in range(NF) if sd[i] and w[i]]
        out[h] = (w, mu, sd, ym, coef, ym - sum(c * mu[i] for i, c in coef))
    return out


def predict(model, h, x) -> float:
    coef, const = model[h][4], model[h][5]
    return const + sum(c * x[i] for i, c in coef)


# --- 組み合わせの表 ----------------------------------------------------------------
def state(x) -> tuple[str, str, str]:
    bd = "買い板が減った" if x[0] < -0.2 else "買い板が増えた" if x[0] > 0.2 else "買い板そのまま"
    tp = "売りが多い" if x[4] < -0.3 else "買いが多い" if x[4] > 0.3 else "売り買い同じくらい"
    ft = "先物↓" if x[11] < -0.03 else "先物↑" if x[11] > 0.03 else "先物→"
    return bd, tp, ft


WALK_MIN = 2                               # 1日ずつくり返すとき、最初に学習する日数


def walk_score(rows) -> dict:
    """rows = [(答え{h}, {モデル: {h: 予測}})] → {モデル: {h: 当たり・ふだん・自信の高い1割・誤差}}。"""
    out = {}
    for key, _nm, _d in LIVE_MODELS:
        out[key] = {}
        for h in HORIZONS:
            pairs = [(p[key][h], a[h]) for a, p in rows]
            if not pairs:
                continue
            top = sorted(pairs, key=lambda x: -abs(x[0]))[:max(1, len(pairs) // 10)]
            hit, _s, base, _m = _hit_rate(pairs)
            thit, _s, tbase, _m = _hit_rate(top)
            out[key][str(h)] = dict(n=len(pairs), hit=hit, base=base, top=thit, top_base=tbase,
                                    mae=sum(abs(p - r) for p, r in pairs) / len(pairs),
                                    mae0=sum(abs(r) for _, r in pairs) / len(pairs))
    return out


def walk_sum(walk: list) -> dict:
    """日ごとの成績をまとめる（件数で重みをつけた平均）。days＝自信の高い1割で、ふだんより当たった日の数。"""
    out = {}
    for key, _nm, _d in LIVE_MODELS:
        for h in HORIZONS:
            xs = [d["score"][key][str(h)] for d in walk if str(h) in d["score"].get(key, {})]
            if not xs:
                continue

            def avg(f, xs=xs):
                w = [(x[f], x["n"]) for x in xs if x[f] is not None]
                return sum(v * c for v, c in w) / sum(c for _, c in w) if w else None
            out.setdefault(key, {})[str(h)] = dict(
                n=sum(x["n"] for x in xs), **{f: avg(f) for f in ("hit", "base", "top", "top_base", "mae", "mae0")},
                days=sum(1 for x in xs if x["top"] is not None and x["top_base"] is not None and x["top"] > x["top_base"]),
                ndays=len(xs))
    return out


def _hit_rate(pairs):
    """[(予想の向き, 値動き)] → (当たり, 動かなかった割合, ふだん, 件数(動いた))。"""
    moved = [(p, r) for p, r in pairs if r != 0]
    if not moved:
        return None, None, None, 0
    hit = sum(1 for p, r in moved if (p > 0) == (r > 0)) / len(moved)
    pu = sum(1 for p, _ in moved if p > 0) / len(moved)
    u = sum(1 for _, r in moved if r > 0) / len(moved)
    return hit, 1 - len(moved) / len(pairs), pu * u + (1 - pu) * (1 - u), len(moved)


def evaluate(model, test: dict) -> list[dict]:
    """後半の日で、予想の当たり具合を測る。test = {h: (予想, 値動き, スプレッド%)} の配列。"""
    out = []
    for h in HORIZONS:
        pred, ret, spr = test[h]
        n = len(pred)
        if not n:
            out.append(dict(h=h, n=0))
            continue
        order = sorted(range(n), key=lambda i: -abs(pred[i]))
        row = dict(h=h, n=n)
        for key, frac in (("all", 1.0), ("top", 0.1), ("top1", 0.01)):
            idx = order[:max(1, int(n * frac))]
            hit, still, base, moved = _hit_rate([(pred[i], ret[i]) for i in idx])
            gain = sum(ret[i] * (1 if pred[i] > 0 else -1) for i in idx) / len(idx)
            cost = sum(spr[i] for i in idx) / len(idx)
            row[key] = dict(n=len(idx), hit=hit, still=still, base=base, gain=gain, cost=cost)
        t = row["top"]
        if t["hit"] is None:
            row["verdict"] = "判断できない（動いた場面がない）"
        else:
            d = (t["hit"] - t["base"]) * 100
            row["verdict"] = (f"予想に意味がある（自信の高い1割で当たり {t['hit'] * 100:.0f}%、ふだんより {d:+.0f}ポイント）" if d >= 5 else
                              f"ふだんと変わらない（{d:+.0f}ポイント）" if d > -5 else f"予想と逆になりやすい（{d:+.0f}ポイント）")
            row["trade"] = ("スプレッドより大きく動く（売買で取れる可能性あり）" if t["gain"] > t["cost"] else
                            "動きがスプレッドより小さい（売買すると負ける）")
        out.append(row)
    return out


def _top(pred, n, frac=0.1):
    return sorted(range(n), key=lambda i: -abs(pred[i]))[:max(1, int(n * frac))]


def by_group(pred, ret, key, idx) -> tuple[int, int]:
    """日ごと（または銘柄ごと）に当たりとふだんを比べて、(ふだんより当たった数, 比べた数)。"""
    g: dict = {}
    for i in idx:
        g.setdefault(key[i], []).append((pred[i], ret[i]))
    win = tot = 0
    for pairs in g.values():
        hit, _, base, moved = _hit_rate(pairs)
        if moved >= 20:
            tot += 1
            win += hit > base
    return win, tot


def ablation(preds: dict, ret: dict, day: array, sym: array) -> list[dict]:
    """データを1種類ずつ外したときの当たり（後半の日・自信の高い1割）と、日ごと・銘柄ごとにふだんを上回った数。"""
    out = []
    for name, _drop in ABLATIONS:
        row = dict(name=name)
        for h in HORIZONS:
            pr, rt = preds[name][h], ret[h]
            n = len(pr)
            if not n:
                continue
            idx = _top(pr, n)
            hit, _, base, _ = _hit_rate([(pr[i], rt[i]) for i in idx])
            ahit, _, abase, _ = _hit_rate([(pr[i], rt[i]) for i in range(n)])
            dw, dn = by_group(pr, rt, day, idx)
            sw, sn = by_group(pr, rt, sym, idx)
            row[f"h{h}"] = dict(hit=hit, base=base, all=ahit, all_base=abase, days=dw, ndays=dn, syms=sw, nsyms=sn,
                                gain=sum(rt[i] * (1 if pr[i] > 0 else -1) for i in idx) / len(idx))
        out.append(row)
    return out


def combos(rows: list) -> list[dict]:
    """rows = [(状態, 前半か, {h: 値動き})] → 組み合わせごとの、1分後・5分後の上がった割合（前半・後半）。"""
    agg: dict = {}
    for st, first, ans in rows:
        for key in (st, ("全部", "", "")):
            a = agg.setdefault(key, {})
            for h in (60, 300):
                b = a.setdefault((first, h), [0, 0, 0, 0.0])   # 件数, 上がった, 下がった, 値動きの合計
                r = ans[h]
                b[0] += 1
                b[1] += r > 0
                b[2] += r < 0
                b[3] += r
    out = []
    for key, a in agg.items():
        row = dict(board=key[0], tape=key[1], fut=key[2])
        for first, name in ((True, "a"), (False, "b")):
            for h in (60, 300):
                n, up, dn, s = a.get((first, h), [0, 0, 0, 0.0])
                row[f"{name}{h}"] = dict(n=n, up=up / (up + dn) if up + dn else None, avg=s / n if n else None)
        out.append(row)
    out.sort(key=lambda r: (r["board"] != "全部", -(r["a60"]["n"] + r["b60"]["n"])))
    return out


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    from .s3lab import top_symbols

    data_dir = cfg.data_dir
    progress("板データのある日を確かめています")
    have = board_days(data_dir)
    d_from, d_to = p.get("from") or "0000", p.get("to") or "9999"
    sel = [d for d in have if d_from <= d <= d_to][-max(2, min(20, int(p.get("ndays", 20) or 20))):]
    if len(sel) < 2:
        return dict(title="組み合わせ予想", error="2日以上の板データが要ります（前半で学習、後半で確かめるため）", summary=dict(n=0))
    want = [c for c in p.get("symbols", []) if c.isalnum() and len(c) == 4]
    top = max(2, min(50, int(p.get("top", 40) or 40)))
    half = len(sel) // 2
    train_days, test_days = sel[:half], sel[half:]
    mo = Moments()
    mo_all = Moments()                     # 全部の日（配信の予測のモデルを作るため）
    model = None
    models: dict = {}
    test = {h: (array("d"), array("d"), array("d")) for h in HORIZONS}
    preds = {name: {h: array("d") for h in HORIZONS} for name, _ in ABLATIONS}
    tday, tsym, sym_id = array("i"), array("i"), {}
    crow, used, n_train, no_fut, walk = [], set(), 0, [], []
    for n, day in enumerate(sel, 1):
        first = day in train_days
        if not first and model is None:
            progress("前半の日で学習しています")
            models = {name: fit(mo, drop) for name, drop in ABLATIONS}
            model = models["全部使う"]
        codes = want or [c for c in top_symbols(data_dir, day) if len(c) == 4][:top]
        progress(f"{day}（{n}/{len(sel)}日・{'学習' if first else '確かめ'}）の板・歩み値・先物を読んでいます（{len(codes)}銘柄）")
        boards = load_board(data_dir, day, codes, progress)
        trades = load_trades(data_dir, day, [c for c in codes if boards.get(c)], progress)
        fut = load_futures(data_dir, day, progress)
        if not fut:
            no_fut.append(day)
        sym = {}
        for c in codes:
            if boards.get(c) and trades.get(c):
                sym[c] = compact(boards[c], trades[c])
                used.add(c)
        progress(f"{day}（{n}/{len(sel)}日）特徴を作っています（{len(sym)}銘柄）")
        # 1日ずつくり返す：その日より前の全部の日で学習 → その日を予測 → 照合 → その日も学習に足す
        wm = {key: fit(mo_all, drop) for key, _nm, drop in LIVE_MODELS} if n - 1 >= WALK_MIN else None
        wrows = []
        for code, t, x, ans, spr in samples(sym, fut):
            crow.append((state(x), first, ans))
            if wm:
                wrows.append((ans, {key: {h: predict(wm[key], h, x) for h in HORIZONS} for key in wm}))
            mo_all.add(x, ans)
            if first:
                mo.add(x, ans)
                n_train += 1
            else:
                for h in HORIZONS:
                    pr, rt, sp = test[h]
                    pr.append(predict(model, h, x))
                    rt.append(ans[h])
                    sp.append(spr)
                    for name, _ in ABLATIONS:
                        preds[name][h].append(predict(models[name], h, x))
                tday.append(n)
                tsym.append(sym_id.setdefault(code, len(sym_id)))
        if wm and wrows:
            walk.append(dict(day=day, learned=n - 1, n=len(wrows), score=walk_score(wrows)))
    if model is None:
        model = fit(mo)
    res = evaluate(model, test)
    walk_total = walk_sum(walk) if walk else None
    progress("データを1種類ずつ外して比べています")
    abl = ablation(preds, {h: test[h][1] for h in HORIZONS}, tday, tsym)
    weights = []
    for i, (g, name) in enumerate(NAMES):
        weights.append(dict(group=GROUP_NAME[g], name=name, **{f"w{h}": model[h][0][i] for h in HORIZONS}))
    n_test = len(test[60][0])
    try:
        from .predict import save_base
        save_base(data_dir, mo_all, sel)
    except Exception as e:                 # 予測のモデルを残せなくても、検証の結果は出す
        progress(f"予測のモデルを保存できませんでした（{e}）")
    span = f"{sel[0]}〜{sel[-1]}"
    return dict(title=f"組み合わせ予想 {span}（{len(sel)}日・{len(used)}銘柄）",
                summary=dict(n=n_train + n_test, train=n_train, test=n_test, days=len(sel), symbols=len(used)),
                train_days=train_days, test_days=test_days, no_fut=no_fut, horizons=res, weights=weights, ablation=abl, walk=walk, walk_total=walk_total,
                combos=combos(crow), step=STEP)
