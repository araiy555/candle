"""小さな偏りさがし ③全部まとめて点数で選ぶ（研究専用）：ルネサンス式。

①②は「パターンを1つずつ」回した。ここでは、前半で見つけた偏り（全部の特徴 × 上位・下位 × 相場の条件）を
1つの点数にまとめる。毎日、銘柄ごとに「当てはまるパターンの前半の期待値」を足して点数にし、
点数のいちばん高い株を買い、いちばん低い株を売る（その日の寄りで入って、その日の引けで閉じる）。

- 点数に使うのは、前半だけで「日ごとにまとめた t が2以上（プラスでもマイナスでも）」のパターン。重みは前半の平均の値動き
  （市場の上げ下げを引いた値）。後半は前半の重みのまま回す（後半が本当の試し）
- 100万円で実際に回せる形：毎日、買い N銘柄・売り N銘柄だけ（N = 5・10・20・50）。100万円を 2N に同じだけ分ける
- 「買いと売りを同じだけ」なので、相場全体の上げ下げはほぼ消える（売りは信用。費用＋貸株料を引く）
- 買いだけ（売りなし・信用いらない）も出す。こちらは相場全体の上げ下げも含む
"""
from __future__ import annotations

import math

from .minedaily import FEATS, MIN_N, _cost, setup

CAPITAL = 1_000_000
NS = (5, 10, 20, 50)
T_LINE = 2.0


def buckets(df: dict) -> dict:
    """{特徴|上下: 銘柄の集まり}。値だけで並べる（あとの値動きは見ない）。"""
    out = {}
    for fk, _n in FEATS:
        xs = sorted(((f[fk], c) for c, f in df.items() if f.get(fk) is not None), key=lambda x: x[0])
        if len(xs) < 50:
            continue
        q = len(xs) // 5
        if xs[-q][0] <= xs[q - 1][0]:
            continue
        out[f"{fk}|lo"] = {c for _v, c in xs[:q]}
        out[f"{fk}|hi"] = {c for _v, c in xs[-q:]}
    return out


def day_returns(i: int, data: dict, codes) -> dict:
    """その日の寄りから引けまでの値動き（市場の平均を引いた値と、そのままの値）。"""
    raw = {}
    for c in codes:
        o, cl, _t = data[c]
        a, b = o[i], cl[i]
        if a == a and b == b and a > 0 and b > 0:
            raw[c] = b / a - 1
    if len(raw) < 50:
        return {}
    avg = sum(raw.values()) / len(raw)
    return {c: (r - avg, r) for c, r in raw.items()}


def learn(stats: dict) -> dict:
    """{特徴|上下|相場: [日ごとの平均…]} から、t が T_LINE 以上のものの重み（平均）。"""
    w = {}
    for k, xs in stats.items():
        n = len(xs)
        if n < 30:
            continue
        m = sum(xs) / n
        sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1))
        if sd > 0 and abs(m / (sd / math.sqrt(n))) >= T_LINE:
            w[k] = m
    return w


def scores(bk: dict, conds: list, w: dict) -> dict:
    s: dict = {}
    for key, members in bk.items():
        for mk in conds:
            x = w.get(f"{key}|{mk}")
            if x:
                for c in members:
                    s[c] = s.get(c, 0.0) + x
    return s


def _book(per: list, days_n: int, years: float) -> dict:
    """per：[(日付, その日の1回あたりの平均（費用を引いたあと）, 回数, 勝った回数)]。"""
    if not per:
        return {}
    xs = [x[1] for x in per]
    m = sum(xs) / len(xs)
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1)) if len(xs) > 1 else 0
    eq = peak = dd = 0.0
    yearly: dict = {}
    for d, x, _n, _w in per:
        eq += x
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
        yearly[d[:4]] = yearly.get(d[:4], 0.0) + x * CAPITAL
    n = sum(x[2] for x in per)
    return dict(days=len(per), per_day=round(n / days_n, 1), win=round(sum(x[3] for x in per) / n * 100, 1) if n else None,
                net=round(m * 100, 4), t=round(m / (sd / math.sqrt(len(xs))), 2) if sd else None,
                plus_days=sum(1 for x in xs if x > 0), yen_year=round(sum(xs) * CAPITAL / years) if years else None,
                max_dd=round(dd * CAPITAL), worst_day=round(min(xs) * CAPITAL),
                yearly={y: round(v) for y, v in sorted(yearly.items())})


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    cost = float(p.get("cost", 0.05))
    try:
        cal, data, days, mid_i, prepare, notes = setup(cfg, progress)
    except RuntimeError as e:
        return dict(error=str(e))
    # 前半：パターンごとに、日ごとの平均（市場の上げ下げを引いた値動き）を集める
    stats: dict = {}
    first = [i for i in days if i < mid_i]
    for step, i in enumerate(first):
        if step % 50 == 0:
            progress(f"前半：{cal[i]} を計算しています（{step + 1}/{len(first)}日）")
        codes, df, conds = prepare(i)
        rets = day_returns(i, data, codes)
        if not rets:
            continue
        for key, members in buckets(df).items():
            hs = [rets[c][0] for c in members if c in rets]
            if len(hs) < 10:
                continue
            m = sum(hs) / len(hs)
            for mk in conds:
                stats.setdefault(f"{key}|{mk}", []).append(m)
    w = learn(stats)
    n_pat = len(stats)
    del stats
    if not w:
        return dict(error="前半で、点数に使えるパターンがありませんでした")
    # 後半：前半の重みのまま、毎日、点数の高い N銘柄を買い・低い N銘柄を売る
    second = [i for i in days if i >= mid_i]
    years = len(second) / 245
    ls = {n: [] for n in NS}
    lo = {n: [] for n in NS}
    c_long, c_short = _cost(1, 1, cost) / 100, _cost(1, -1, cost) / 100
    spread_days = []
    for step, i in enumerate(second):
        if step % 50 == 0:
            progress(f"後半：{cal[i]} を回しています（{step + 1}/{len(second)}日）")
        codes, df, conds = prepare(i)
        rets = day_returns(i, data, codes)
        if not rets:
            continue
        sc = scores(buckets(df), conds, w)
        ranked = sorted((v, c) for c, v in sc.items() if c in rets and v != 0)
        if len(ranked) < 20:
            continue
        k10 = max(1, len(ranked) // 10)
        top_all, bot_all = [c for _v, c in ranked[-k10:]], [c for _v, c in ranked[:k10]]
        spread_days.append(sum(rets[c][0] for c in top_all) / len(top_all) - sum(rets[c][0] for c in bot_all) / len(bot_all))
        pos = [c for v, c in reversed(ranked) if v > 0]     # 点数が高い順（プラスのものだけ）
        neg = [c for v, c in ranked if v < 0]               # 点数が低い順（マイナスのものだけ）
        for n in NS:
            top, bot = pos[:n], neg[:n]
            if not top or not bot:
                continue
            # 買いと売りを同じ金額（買い側・売り側それぞれに半分）：市場の上げ下げは打ち消し合う
            x = (sum(rets[c][1] for c in top) / len(top) - c_long - sum(rets[c][1] for c in bot) / len(bot) - c_short) / 2
            wins = sum(1 for c in top if rets[c][1] - c_long > 0) + sum(1 for c in bot if -rets[c][1] - c_short > 0)
            ls[n].append((cal[i], x, len(top) + len(bot), wins))
            ys = [rets[c][1] - c_long for c in top]
            lo[n].append((cal[i], sum(ys) / len(ys), len(ys), sum(1 for y in ys if y > 0)))
    if not spread_days:
        return dict(error="後半で計算できた日がありませんでした")
    m = sum(spread_days) / len(spread_days)
    sd = math.sqrt(sum((x - m) ** 2 for x in spread_days) / (len(spread_days) - 1)) if len(spread_days) > 1 else 0
    return dict(title=f"全部まとめて点数で選ぶ {cal[days[0]]}〜{cal[days[-1]]}", cost=cost,
                half=[cal[days[0]], cal[mid_i], cal[days[-1]]], patterns=n_pat, used=len(w),
                chance=round(n_pat * 0.05),
                # 点数の上位1割と下位1割の差（市場を引いた値動き・費用の前）。点数そのものに力があるか
                spread=dict(avg=round(m * 100, 4), t=round(m / (sd / math.sqrt(len(spread_days))), 2) if sd else None,
                            days=len(spread_days)),
                long_short={str(n): _book(ls[n], len(second), years) for n in NS},
                long_only={str(n): _book(lo[n], len(second), years) for n in NS},
                capital=CAPITAL, notes="　".join(notes), min_n=MIN_N)
