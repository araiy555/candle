"""リターンの反転（下がりすぎた株は、次の数日で少し戻りやすい）を日足で確かめる。研究専用。

やり方（毎日、その日の終わりまでに分かることだけで決める）:
  - 銘柄：その日までの20営業日の平均売買代金が多い順に top 銘柄（ETFは除く）。毎日選び直す
    （今の人気銘柄で昔を試すと良く出すぎるため）。
  - 下げ：その日の終値が、look 日前の終値からどれだけ下がったか。いちばん下げた k 銘柄を選ぶ。
  - 次の日の始値で買い、hold 日目の終値で売る。1回の売買で cost（スプレッド・すべり）を引く。
  - お金：hold 本の枠に分け、毎日1つの枠で k 銘柄を同じ額ずつ買う（毎日買って、hold 日たったら売る）。
比較：同じ銘柄群を全部同じ額ずつ持っていた場合（相場全体が上がっただけか）と、1321（日経225）。
日足は S3 の5年分（タートルズと同じ。1日で40%以上動いた日は直す）。手数料・金利は入れていない。
"""
from __future__ import annotations

import math
from array import array

from . import turtle
from .s3lab import _is_etf

NAN = float("nan")
LOOKS = ((1, "前の日から"), (5, "5日前から"))
KS = (5, 20)
HOLDS = (1, 3, 5)
TV_DAYS = 20


def _ok(x: float) -> bool:
    return x == x and x > 0


def load_all(data_dir, progress=lambda m: None) -> tuple[list[str], dict, list, dict]:
    """全銘柄の日足を、営業日の暦にそろえた配列で持つ。{銘柄: (始値, 終値, 売買代金)}。
    戻り値：(暦, 銘柄の配列, 1321の日足, 直した内容)"""
    d = turtle.sync_s3_daily(data_dir, progress)

    def read(s):
        try:
            return turtle.parse_csv_tv((d / f"{s}.csv").read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            return [], {}
    cal = set()
    for s in [turtle.BENCH] + turtle.LARGE[:5]:
        cal.update(b[0] for b in read(s)[0])
    cal = sorted(cal)
    idx = {day: i for i, day in enumerate(cal)}
    n = len(cal)
    names = sorted(x.stem for x in d.glob("*.csv"))
    data, fixed, bench = {}, {}, []
    for j, s in enumerate(names, 1):
        if j % 200 == 0:
            progress(f"日足を読んでいます {j}/{len(names)}")
        bars, tv = read(s)
        if len(bars) < 60:
            continue
        bars, notes = turtle.clean(bars)
        if s == turtle.BENCH:
            bench = bars
            if notes:
                fixed[s] = notes
            continue
        if _is_etf(s):
            continue
        if notes:
            fixed[s] = notes
        o, c, t = array("d", [NAN]) * n, array("d", [NAN]) * n, array("d", [NAN]) * n
        for b in bars:
            i = idx.get(b[0])
            if i is not None:
                o[i], c[i] = b[1], b[4]
                t[i] = tv.get(b[0], NAN)
        data[s] = (o, c, t)
    return cal, data, bench, fixed


def rank_days(cal: list[str], data: dict, top: int, progress=lambda m: None) -> dict:
    """毎日の銘柄群と、下げの大きい順の並び（look ごと）。{look: [日ごとの(銘柄, 下げ)の並び]}, 銘柄群"""
    n = len(cal)
    avg = {}
    for s, (_o, _c, t) in data.items():           # 20営業日の平均売買代金（その日を含む）
        a = array("d", [NAN]) * n
        q, tot = [], 0.0
        for i in range(n):
            v = t[i]
            if _ok(v):
                q.append((i, v))
                tot += v
            while q and q[0][0] <= i - TV_DAYS:
                tot -= q.pop(0)[1]
            if len(q) >= 15:
                a[i] = tot / len(q)
        avg[s] = a
    uni = [[] for _ in range(n)]
    ranked = {lk: [[] for _ in range(n)] for lk, _ in LOOKS}
    syms = list(data)
    for i in range(TV_DAYS, n):
        if i % 200 == 0:
            progress(f"毎日の銘柄を選んでいます {i}/{n}")
        live = [(avg[s][i], s) for s in syms if avg[s][i] == avg[s][i] and _ok(data[s][1][i])]
        live.sort(reverse=True)
        uni[i] = [s for _v, s in live[:top]]
        for lk, _ in LOOKS:
            r = []
            for s in uni[i]:
                p = data[s][1][i - lk]
                if _ok(p):
                    r.append((data[s][1][i] / p - 1, s))
            r.sort()
            ranked[lk][i] = r[:max(KS)]
    return dict(uni=uni, ranked=ranked)


def _path(o, c, t: int, hold: int, n: int) -> list[float] | None:
    """t 日に選んだ銘柄を t+1 日の始値で買って t+hold 日の終値で売るときの、日ごとの値動き（割合）。"""
    if t + hold >= n or not _ok(o[t + 1]):
        return None
    out, prev = [], o[t + 1]
    for d in range(t + 1, t + hold + 1):
        x = c[d] if _ok(c[d]) else prev          # 売買がない日は動かなかったとみなす
        out.append(x / prev - 1)
        prev = x
    return out


def simulate(cal, data, ranks, look: int, k: int, hold: int, cost: float, start: int, capital: float) -> dict:
    n = len(cal)
    daily = [0.0] * n
    rets, days = [], []
    for t in range(start, n - 1):
        picks = [s for _r, s in ranks["ranked"][look][t][:k]]
        paths = []
        for s in picks:
            o, c, _ = data[s]
            p = _path(o, c, t, hold, n)
            if p is None:
                continue
            p[0] -= cost / 2
            p[-1] -= cost / 2
            paths.append(p)
            tot = 1.0
            for x in p:
                tot *= 1 + x
            rets.append(tot - 1)
            days.append(cal[t])
        if not paths:
            continue
        for j in range(hold):                           # 枠1つ分（資産の 1/hold）を k 銘柄に同じ額ずつ
            daily[t + 1 + j] += sum(p[j] for p in paths) / len(paths) / hold
    curve, v = [], capital
    for i in range(start + 1, n):
        v *= 1 + daily[i]
        curve.append((cal[i], v))
    st = turtle.stats(curve, [], capital)
    mid = st.get("mid")
    a = [r for r, d in zip(rets, days) if d < mid]
    b = [r for r, d in zip(rets, days) if d >= mid]
    st.update(n=len(rets), win=round(sum(r > 0 for r in rets) / len(rets), 3) if rets else None,
              avg=round(sum(rets) / len(rets) * 100, 3) if rets else None,
              avg_first=round(sum(a) / len(a) * 100, 3) if a else None,
              avg_second=round(sum(b) / len(b) * 100, 3) if b else None)
    return st


def market(cal, data, ranks, start: int, capital: float) -> dict:
    """比較用：前の日の銘柄群を全部同じ額ずつ持っていた場合（手数料なし）。"""
    n = len(cal)
    curve, v = [], capital
    for i in range(start + 1, n):
        r = []
        for s in ranks["uni"][i - 1]:
            c = data[s][1]
            if _ok(c[i]) and _ok(c[i - 1]):
                r.append(c[i] / c[i - 1] - 1)
        v *= 1 + (sum(r) / len(r) if r else 0.0)
        curve.append((cal[i], v))
    return turtle.stats(curve, [], capital)


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    top = max(20, min(1000, int(p.get("top") or 300)))
    cost = max(0.0, min(2.0, float(p.get("cost") if p.get("cost") not in (None, "") else 0.1))) / 100
    capital = max(100_000, float(p.get("capital") or 1_000_000))
    try:
        cal, data, bdata, fixed = load_all(cfg.data_dir, progress)
    except Exception as e:
        return dict(title="反転", error=f"S3から日足を取れませんでした：{e}", summary=dict(n=0))
    if len(cal) < 100 or not data:
        return dict(title="反転", error="日足が足りません", summary=dict(n=0))
    ranks = rank_days(cal, data, top, progress)
    start = TV_DAYS + max(lk for lk, _ in LOOKS)
    rows = []
    total = len(LOOKS) * len(KS) * len(HOLDS)
    for lk, lname in LOOKS:
        for k in KS:
            for h in HOLDS:
                progress(f"計算しています {len(rows) + 1}/{total}")
                st = simulate(cal, data, ranks, lk, k, h, cost, start, capital)
                rows.append(dict(look=lk, look_name=lname, k=k, hold=h, **st))
    mk = market(cal, data, ranks, start, capital)
    first = rows[0]
    b = turtle.bench(bdata, capital, first["from_"]) if bdata and first.get("from_") else None
    return dict(title=f"反転 {first.get('from_')}〜{first.get('to')}（毎日の売買代金上位{top}銘柄・S3）",
                summary=dict(n=len(data)), rows=rows, market=mk, bench=b, capital=capital, top=top,
                cost=round(cost * 100, 3), half=[first.get("from_"), first.get("mid")],
                second_half=[first.get("mid"), first.get("to")], fixed_count=len(fixed),
                bench_bad=turtle.suspicious(bdata)[:5] if bdata else [])
