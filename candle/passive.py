"""指値で待つやり方（検証だけ）：買い気配に指値で買い注文を置き、売られてきたら買う。売るときも売り気配に指値で置いて待つ。

成行で追いかける（スプレッドを払う）のではなく、スプレッドをもらう側に回れるかを、6月の板と歩み値で確かめる。

約定の決め方（自分に甘くならないように）：
  - 置いたとき、同じ値段にすでに並んでいた株数（1段目の数量）が先に約定する。その値段で「並んでいた株数＋自分の株数」より多く
    約定したら、自分も約定したとみなす。自分の値段より不利な値段（買いなら下、売りなら上）で約定があったら、すぐ約定とみなす。
  - 前に並んでいた人の取り消しで順番が早まることは考えない（その分、約定は少なめに出る）。
  - 60秒待って約定しなければ取り消す。
売り方：買えたら、そのときの売り気配（買った値段より上）に指値で置く。-0.3% まで下がったら成行（買い気配）で売る。
5分たっても売れなければ成行（買い気配）で売る。手数料はなし。1回 100万円分（100株単位）で計算する。
"""
from __future__ import annotations

import bisect
from collections import defaultdict

from .boardsim import CLOSE, LUNCH, OPEN

WAIT = 60                      # 買いの指値を置いておく秒数
HOLD = 300                     # 買ってから売るまでの最大秒数
STOP = -0.3                    # これより下がったら成行で売る（%）
YEN = 1_000_000                # 1回に使うお金
END = 15 * 3600 + 20 * 60
AUCTION = 15 * 3600 + 25 * 60
SESSIONS = ((OPEN, LUNCH[0]), (LUNCH[1], CLOSE))

SIGNALS = (
    ("always", "いつでも（60秒ごとに置く）", "板読みの形とは関係なく、ずっと買い気配に置き続けた場合（基準）"),
    ("absorb", "吸（売り吸収型）が出たら置く", "見えない買いが売りを吸収している。買い気配が割れにくいはず"),
    ("sweep", "連（買い連続型）が出たら置く（押し目を待つ）", "連のあとに少し売られて下がってきたところを指値で拾う"),
    ("thick", "1段目の買い板が厚いとき（6割以上）", "買い板が厚いので、下がりにくいはず"),
    ("wide", "スプレッドが広いとき（0.1%以上）", "もらえるスプレッドが大きい"),
)


def _rows(board: list) -> list[list]:
    """取引時間の1秒ごとの板 [t, ask, bid, aq1, bq1]（前の値を引き継ぐ）。前場・後場それぞれ。"""
    ts = [int(r[0]) for r in board]
    out = []
    for a, b in SESSIONS:
        i = bisect.bisect_right(ts, a) - 1
        cur = board[i] if i >= 0 else None
        rows = []
        for t in range(a, b):
            while i + 1 < len(board) and ts[i + 1] <= t:
                i += 1
                cur = board[i]
            rows.append([t, cur[1], cur[2], cur[3], cur[4]] if cur else [t, 0.0, 0.0, 0.0, 0.0])
        out.append(rows)
    return out


def _mid(r):
    return (r[1] + r[2]) / 2 if r[1] > 0 and r[2] > 0 and r[1] >= r[2] else None


def _fill(prints: dict, t0: int, t1: int, px: float, need: float, buy: bool):
    """t0 より後〜t1 までに、指値 px（買いなら buy=True）が約定した秒。need＝前に並んでいた株数＋自分の株数。"""
    vol = 0.0
    for t in range(t0 + 1, t1 + 1):
        for p, q in prints.get(t, ()):
            if (buy and p < px) or (not buy and p > px):
                return t
            if p == px:
                vol += q
                if vol >= need:
                    return t
    return None


def _starts(rows: list, key: str, ev_t: set) -> list[int]:
    out, last = [], -10 ** 9
    for k, r in enumerate(rows):
        t = r[0]
        if t < OPEN + 300 or t > END or r[2] <= 0 or r[1] <= r[2]:
            continue
        if key == "always":
            ok = t - last >= 60
        elif key in ("absorb", "sweep"):
            ok = t in ev_t
        elif key == "thick":
            q = r[3] + r[4]
            ok = t % 10 == 0 and q > 0 and r[4] / q >= 0.6 and t - last >= 60
        else:
            m = _mid(r)
            ok = t % 10 == 0 and m and (r[1] - r[2]) / m * 100 >= 0.1 and t - last >= 60
        if ok:
            out.append(k)
            last = t
    return out


def simulate(board: list, trades: list, events: list[dict]) -> dict:
    """1銘柄・1日分。{シグナル: [1回ごとの結果 dict, …]}。同じシグナルでは、売り終わるまで次を置かない。"""
    prints: dict = defaultdict(list)
    for t, px, q in trades:
        prints[int(t)].append((px, q))
    ev_t = {key: {e["t"] for e in events if e["kind"] == key} for key in ("absorb", "sweep")}
    out: dict = {key: [] for key, _n, _d in SIGNALS}
    for rows in _rows(board):
        n = len(rows)
        for key, _name, _desc in SIGNALS:
            free_at = -1
            for k in _starts(rows, key, ev_t.get(key, set())):
                if k <= free_at:
                    continue
                r = rows[k]
                bid = r[2]
                shares = int(YEN // (bid * 100)) * 100
                if shares < 100:
                    continue
                end = min(n - 1, k + WAIT)
                f = _fill(prints, r[0], rows[end][0], bid, r[4] + shares, True)
                res = dict(t=r[0], filled=f is not None)
                if f is None:
                    m0, k5 = _mid(r), min(n - 1, k + 300)
                    res["miss5"] = (_mid(rows[k5]) / m0 - 1) * 100 if m0 and _mid(rows[k5]) else None
                    out[key].append(res)
                    free_at = end
                    continue
                kf = k + (f - r[0])
                rf = rows[kf]
                m1 = _mid(rows[min(n - 1, kf + 60)])
                res["after60"] = (m1 / bid - 1) * 100 if m1 else None   # 買えたあと1分の値動き（買った値段から）
                target = rf[1] if rf[1] > bid else None
                sell, how, ke = None, None, kf
                left = 0.0 if target is None else (rf[3] if rf[1] == target else 0.0) + shares
                vol = 0.0
                for j in range(kf + 1, min(n, kf + HOLD + 1)):
                    rj = rows[j]
                    ke = j
                    if rj[0] >= AUCTION:
                        break
                    if target is None and rj[1] > bid:          # 買い値より上に売り気配ができたら、そこに置く
                        target, left, vol = rj[1], rj[3] + shares, 0.0
                        continue
                    if target is not None:
                        for p, q in prints.get(rj[0], ()):
                            if p > target:
                                sell, how = target, "take"
                                break
                            if p == target:
                                vol += q
                                if vol >= left:
                                    sell, how = target, "take"
                                    break
                        if sell:
                            break
                    if rj[2] > 0 and (rj[2] / bid - 1) * 100 <= STOP:
                        sell, how = rj[2], "stop"
                        break
                if sell is None:
                    sell, how = (rows[ke][2] or bid), "time"
                res.update(pct=(sell / bid - 1) * 100, how=how, yen=shares * (sell - bid), cost=shares * bid)
                out[key].append(res)
                free_at = ke
    return out


class Book:
    """シグナルごと・前半の日／後半の日ごとに足していく。"""

    def __init__(self, days: list[str]):
        self.half = set(days[:max(1, len(days) // 2)])
        self.s = {key: [_blank(), _blank()] for key, _n, _d in SIGNALS}
        self.days = days

    def add(self, day: str, sim: dict) -> None:
        h = 0 if day in self.half else 1
        for key, rs in sim.items():
            b = self.s[key][h]
            for r in rs:
                b["placed"] += 1
                if not r["filled"]:
                    if r.get("miss5") is not None:
                        b["miss"] += r["miss5"]
                        b["miss_n"] += 1
                    continue
                b["n"] += 1
                b["wins"] += r["pct"] > 0
                b["pct"] += r["pct"]
                b["yen"] += r["yen"]
                b[r["how"]] += 1
                if r.get("after60") is not None:
                    b["a60"] += r["after60"]
                    b["a60_n"] += 1
                b["by_day"][day] = b["by_day"].get(day, 0.0) + r["yen"]

    def out(self) -> list[dict]:
        rows = []
        for key, name, desc in SIGNALS:
            parts = [_fin(b) for b in self.s[key]]
            days = {**self.s[key][0]["by_day"], **self.s[key][1]["by_day"]}
            rows.append(dict(key=key, name=name, desc=desc, first=parts[0], second=parts[1],
                             total=_fin(_merge(*self.s[key])),
                             plus_days=sum(1 for v in days.values() if v > 0), minus_days=sum(1 for v in days.values() if v < 0)))
        return rows


def _blank() -> dict:
    return dict(placed=0, n=0, wins=0, pct=0.0, yen=0.0, take=0, stop=0, time=0, a60=0.0, a60_n=0, miss=0.0, miss_n=0,
                by_day={})


def _merge(a: dict, b: dict) -> dict:
    m = _blank()
    for k in m:
        if k != "by_day":
            m[k] = a[k] + b[k]
    return m


def _fin(b: dict) -> dict:
    n = b["n"]
    return dict(placed=b["placed"], n=n, fill=round(n / b["placed"], 3) if b["placed"] else None,
                win=round(b["wins"] / n, 3) if n else None, avg=round(b["pct"] / n, 4) if n else None,
                yen=round(b["yen"]), take=b["take"], stop=b["stop"], time=b["time"],
                a60=round(b["a60"] / b["a60_n"], 4) if b["a60_n"] else None,
                miss=round(b["miss"] / b["miss_n"], 4) if b["miss_n"] else None)
