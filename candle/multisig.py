"""ルネサンス式（研究専用）：弱い癖をたくさん並べて、まとめて1つの点数にし、5分後の値動きを予想する。

板読みと同じデータ（1秒ごとの板・歩み値・先物）を使う。10秒おきの全部の時点で、その時点までに分かっている材料を並べる。
前半の日だけで「材料ごとの重み」（足し算の重み付け＝線形回帰）を決め、後半の日で確かめる。
点数が高い時点だけ買ったら（売り気配で買い、5分後に買い気配で売る。スプレッド込み）勝てるかを見る。
売買には使わない。numpy は使わない（PCに入っていないため）。
"""
from __future__ import annotations

import bisect
import math
from array import array

from .boardread import AUCTION, END, KINDS, OPEN_ONLY, _mid, series
from .boardsim import LUNCH, OPEN

STEP = 10            # 何秒おきに見るか
HOLD = 300           # 何秒後で見るか（5分）
NEAR = 60            # 「直前に形が出た」とみなす秒数
YEN = 1_000_000      # 1回に使うお金（損益を円にするため）
RIDGE = 1e-3         # 重みが大きくなりすぎないように（ほぼ効かない程度）
Y_CLIP = 2.0         # 5分の値動きは ±2% で切る（まれな大きな動きに引っぱられないように）

FLAG_KINDS = tuple(KINDS) + ("ssweep",)
FLAG_NAMES = {**{k: v[0] for k, v in KINDS.items()}, "ssweep": "売りの連"}

FEATURES = (
    ("imb1", "1段目の板の傾き（買い板の割合）"),
    ("imb5", "5段目までの板の傾き（買い板の割合）"),
    ("flow30", "30秒の買い−売り（ふだんの30秒の出来高で割る）"),
    ("flow300", "5分の買い−売り（ふだんの30秒の出来高で割る）"),
    ("vol30", "30秒の出来高（ふだんの何倍）"),
    ("ret30", "30秒の値動き"),
    ("ret300", "5分の値動き"),
    ("spr", "スプレッド"),
    ("vw", "VWAPからの距離"),
    ("hi", "その日の高値からの距離"),
    ("fut1", "先物の1分の動き"),
    ("fut5", "先物の5分の動き"),
    ("futday", "先物のその日の動き（始値から）"),
    ("dask", "売り板（5段目まで）の10秒の増減"),
    ("dbid", "買い板（5段目まで）の10秒の増減"),
    ("open", "寄りのあと（9:05〜10:00・12:30〜12:35）"),
    ("pm", "午後（12:35〜）"),
) + tuple((f"k_{k}", f"直前{NEAR}秒に「{FLAG_NAMES[k]}」が出た") for k in FLAG_KINDS)
NF = len(FEATURES)

PICKS = (   # (名前, 点数の上位何割か。マイナスは下位)
    ("上位10%", 0.10),
    ("上位1%", 0.01),
    ("上位0.1%", 0.001),
    ("下位1%（確認用：点数が低いときは下がるはず）", -0.01),
)


def _clip(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


def _pct(a, b):
    return (a / b - 1) * 100 if a and b else 0.0


def samples(board: list, trades: list, fut: list | None, found: list):
    """10秒おきの時点ごとに (材料のリスト, 5分後の仲値の動き%, 買って売ると%, 時刻) を返す。材料はその時点までのデータだけ。"""
    fts = [int(x[0]) for x in fut or []]

    def fut_at(t):
        i = bisect.bisect_right(fts, t) - 1
        return fut[i][1] if i >= 0 else None
    fut_open = next((x[1] for x in fut or [] if x[0] >= OPEN and x[1]), None)
    kt = {k: sorted(e["t"] for e in found if e["kind"] == k) for k in FLAG_KINDS}

    def near(k, t):
        v = kt[k]
        i = bisect.bisect_right(v, t) - 1
        return 1.0 if i >= 0 and t - v[i] <= NEAR else 0.0
    out = []
    cum_vol, elapsed, day_pv, day_q, day_hi = 0.0, 0, 0.0, 0.0, 0.0
    for rows in series(board, trades):
        n = len(rows)
        cb, cs = [0.0], [0.0]
        for r in rows:
            cb.append(cb[-1] + r["buy"])
            cs.append(cs[-1] + r["sell"])
        for k in range(n):
            r = rows[k]
            cum_vol += r["buy"] + r["sell"]
            elapsed += 1
            day_pv += r.get("pv", 0.0)
            day_q += r.get("vol", 0.0)
            m = _mid(r)
            if m:
                day_hi = max(day_hi, m)
            t = r["t"]
            if k % STEP or k < 30 or t < OPEN + 300 or t > END or not m:
                continue
            e, x = k + 1, k + HOLD
            if x + 1 >= n or rows[x + 1]["t"] >= AUCTION or not _mid(rows[x]):
                continue
            if rows[e]["ask"] <= 0 or rows[x + 1]["bid"] <= 0:
                continue
            avg = cum_vol / elapsed * 30
            if avg <= 0:
                continue
            q1, q5 = r["bq1"] + r["aq1"], r["bq5"] + r["aq5"]
            j30, j300 = k - 30, max(0, k - 300)
            r10 = rows[k - 10]
            fe, f1, f5 = fut_at(t), fut_at(t - 60), fut_at(t - 300)
            f = [
                r["bq1"] / q1 - 0.5 if q1 > 0 else 0.0,
                r["bq5"] / q5 - 0.5 if q5 > 0 else 0.0,
                _clip(((cb[k + 1] - cb[j30 + 1]) - (cs[k + 1] - cs[j30 + 1])) / avg, -20, 20),
                _clip(((cb[k + 1] - cb[j300 + 1]) - (cs[k + 1] - cs[j300 + 1])) / avg, -50, 50),
                _clip((cb[k + 1] - cb[j30 + 1] + cs[k + 1] - cs[j30 + 1]) / avg - 1, -1, 20),
                _clip(_pct(m, _mid(rows[j30])), -3, 3),
                _clip(_pct(m, _mid(rows[j300])), -5, 5),
                _clip((r["ask"] - r["bid"]) / m * 100, 0, 1),
                _clip(_pct(m, day_pv / day_q if day_q > 0 else None), -10, 10),
                _clip(_pct(m, day_hi), -10, 0),
                _clip(_pct(fe, f1), -2, 2),
                _clip(_pct(fe, f5), -3, 3),
                _clip(_pct(fe, fut_open), -10, 10),
                _clip(math.log((r["aq5"] + 100) / (r10["aq5"] + 100)), -3, 3),
                _clip(math.log((r["bq5"] + 100) / (r10["bq5"] + 100)), -3, 3),
                1.0 if any(lo <= t < hi for lo, hi in OPEN_ONLY) else 0.0,
                1.0 if t >= LUNCH[1] + 300 else 0.0,
            ] + [near(kd, t) for kd in FLAG_KINDS]
            y = _clip((_mid(rows[x]) / m - 1) * 100, -Y_CLIP, Y_CLIP)
            tr = (rows[x + 1]["bid"] / rows[e]["ask"] - 1) * 100
            out.append((f, y, tr, t))
    return out


class _Sums:
    """重みを決めるための合計（全部をメモリに持たずに、1件ずつ足す）。"""

    def __init__(self):
        self.n = 0
        self.sx = [0.0] * NF
        self.sxx = [[0.0] * NF for _ in range(NF)]
        self.sxy = [0.0] * NF
        self.sy = 0.0

    def add(self, f, y):
        self.n += 1
        self.sy += y
        sx, sxy, sxx = self.sx, self.sxy, self.sxx
        for i in range(NF):
            v = f[i]
            if v == 0.0:
                continue
            sx[i] += v
            sxy[i] += v * y
            row = sxx[i]
            for j in range(i, NF):
                row[j] += v * f[j]

    def fit(self):
        """材料をそろえて（平均0・ばらつき1）、線形回帰の重みを出す。(平均, ばらつき, 重み, 切片)"""
        n = self.n
        if n < NF * 10:
            return None
        mean = [s / n for s in self.sx]
        sd = [math.sqrt(max(self.sxx[i][i] / n - mean[i] ** 2, 0.0)) for i in range(NF)]
        my = self.sy / n
        a = [[0.0] * NF for _ in range(NF)]
        b = [0.0] * NF
        for i in range(NF):
            for j in range(NF):
                lo, hi = min(i, j), max(i, j)
                if sd[i] > 0 and sd[j] > 0:
                    a[i][j] = (self.sxx[lo][hi] / n - mean[i] * mean[j]) / (sd[i] * sd[j])
            a[i][i] = (a[i][i] if sd[i] > 0 else 0.0) + RIDGE + (1.0 if sd[i] == 0 else 0.0)
            b[i] = (self.sxy[i] / n - mean[i] * my) / sd[i] if sd[i] > 0 else 0.0
        w = _solve(a, b)
        return mean, sd, w, my


def _solve(a, b):
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(m[r][c]))
        m[c], m[p] = m[p], m[c]
        if abs(m[c][c]) < 1e-12:
            continue
        for r in range(n):
            if r != c and m[r][c]:
                k = m[r][c] / m[c][c]
                for j in range(c, n + 1):
                    m[r][j] -= k * m[c][j]
    return [m[i][n] / m[i][i] if abs(m[i][i]) > 1e-12 else 0.0 for i in range(n)]


def _score(model, f):
    mean, sd, w, my = model
    return my + sum(w[i] * (f[i] - mean[i]) / sd[i] for i in range(NF) if sd[i] > 0)


class Collector:
    """板読みの中で銘柄・日ごとに add し、最後に out でまとめる。日は古い順に add すること。"""

    def __init__(self, days: list[str]):
        self.days = list(days)
        self.half = set(days[:max(1, len(days) // 2)])
        self.sums = (_Sums(), _Sums())
        self.model = None
        self.first_f = array("f")                       # 前半の材料（重みが決まるまで持つ。全部つなげて1列に）
        # 時点ごと：点数・5分の動き・買って売ると・時刻・銘柄日の番号・前半か
        self.score, self.y, self.tr = array("f"), array("f"), array("f")
        self.t, self.sid, self.which = array("i"), array("i"), array("b")
        self.sid_day: list[str] = []
        self.corr = [[0.0] * 6 for _ in range(2)]       # n, Σs, Σy, Σss, Σyy, Σsy

    def _fit_first(self):
        if self.model is None:
            self.model = self.sums[0].fit()
            if self.model is not None:
                ff = self.first_f
                for i in range(0, len(ff), NF):
                    self.score.append(_score(self.model, ff[i:i + NF]))
            self.first_f = array("f")

    def add(self, day: str, board: list, trades: list, fut: list | None, found: list) -> None:
        w = 0 if day in self.half else 1
        if w == 1:
            self._fit_first()
            if self.model is None:
                return
        sid = len(self.sid_day)
        self.sid_day.append(day)
        for f, y, tr, t in samples(board, trades, fut, found):
            self.sums[w].add(f, y)
            if w == 0:
                self.first_f.extend(f)
            else:
                self.score.append(_score(self.model, f))
            self.y.append(y)
            self.tr.append(tr)
            self.t.append(int(t))
            self.sid.append(sid)
            self.which.append(w)

    def out(self) -> dict | None:
        self._fit_first()
        if self.model is None:
            return None
        n = len(self.score)
        for i in range(n):
            c = self.corr[self.which[i]]
            s, y = self.score[i], self.y[i]
            c[0] += 1
            c[1] += s
            c[2] += y
            c[3] += s * s
            c[4] += y * y
            c[5] += s * y
        corr = []
        for c in self.corr:
            k = c[0]
            v = (c[3] / k - (c[1] / k) ** 2) * (c[4] / k - (c[2] / k) ** 2) if k else 0
            corr.append(round((c[5] / k - c[1] / k * c[2] / k) / math.sqrt(v), 4) if v > 0 else None)
        firsts = sorted(self.score[i] for i in range(n) if self.which[i] == 0)
        rows = [self._pick("全部（10秒おきのどの時点でも買ったら）", lambda s: True)]
        for name, q in PICKS:
            if not firsts:
                continue
            if q > 0:
                cut = firsts[max(0, int(len(firsts) * (1 - q)) - 1)]
                rows.append(self._pick(name, lambda s, c=cut: s >= c, cut))
            else:
                cut = firsts[min(len(firsts) - 1, int(len(firsts) * -q))]
                rows.append(self._pick(name, lambda s, c=cut: s <= c, cut))
        second = self.sums[1].fit()
        wts = []
        for i, (key, name) in enumerate(FEATURES):
            a = self.model[2][i] if self.model[1][i] > 0 else None
            b = second[2][i] if second and second[1][i] > 0 else None
            wts.append(dict(key=key, name=name, first=round(a, 5) if a is not None else None,
                            second=round(b, 5) if b is not None else None,
                            same=None if a is None or b is None else (a > 0) == (b > 0)))
        wts.sort(key=lambda x: -abs(x["first"] or 0))
        days = self.days
        return dict(corr_first=corr[0], corr_second=corr[1], rows=rows, weights=wts, n_features=NF,
                    half=[days[0], days[max(0, len(days) // 2 - 1)]],
                    second_half=[days[len(days) // 2], days[-1]] if len(days) > 1 else None)

    def _pick(self, name, ok, cut=None):
        """点数の条件を満たした時点で買う。同じ銘柄は売るまで（5分）次を買わない。"""
        st = [dict(n=0, y=0.0, up=0, tr=0.0, win=0, days={}) for _ in range(2)]
        nxt: dict = {}
        for i in range(len(self.score)):
            if not ok(self.score[i]):
                continue
            sid, t = self.sid[i], self.t[i]
            if t < nxt.get(sid, -1):
                continue
            nxt[sid] = t + HOLD + 1
            s = st[self.which[i]]
            s["n"] += 1
            s["y"] += self.y[i]
            s["up"] += self.y[i] > 0
            s["tr"] += self.tr[i]
            s["win"] += self.tr[i] > 0
            d = self.sid_day[sid]
            s["days"][d] = s["days"].get(d, 0.0) + self.tr[i] / 100 * YEN
        res = dict(name=name, cut=round(cut, 5) if cut is not None else None)
        for w, key in ((0, "first"), (1, "second")):
            s = st[w]
            k = s["n"]
            res[key] = dict(n=k, y=round(s["y"] / k, 4) if k else None, up=round(s["up"] / k, 3) if k else None,
                            tr=round(s["tr"] / k, 4) if k else None, win=round(s["win"] / k, 3) if k else None,
                            yen=round(s["tr"] / 100 * YEN), plus_days=sum(v > 0 for v in s["days"].values()),
                            minus_days=sum(v < 0 for v in s["days"].values()))
        res["total"] = res["first"]["yen"] + res["second"]["yen"]
        return res
