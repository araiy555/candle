"""隠れマルコフの天気予報 × シンプルな売買（研究専用）：記事の3つの直し方どおり。

1. 隠れマルコフに入れるのは生の値動きではなく「歪み」：
   日経（1321）の20日の値動きの荒さ・その荒さの20日での変化・全銘柄の平均と日経の20日の強弱の差・日経の25日平均からの離れ
2. 隠れマルコフは売買のサインに使わず、天気予報だけ（状態3つ：落ち着いた・ふつう・嵐。荒さの小さい順）。
   前半だけで学習し、毎日その日の引けまでのデータだけで今の状態を推定する（先読みしない）。売買は次の日の寄りから
3. 売買はシンプルなルールで、数日〜数週間（1日の中の短い売買はしない）：
   A. 押し目買い：5日で一番下げた N銘柄を、次の日の寄りで買い、5日後の引けで売る
   B. ペアトレード：③と同じ（入る線 2σ・出る線 0.5σ・平均 20日・業種ごと1ペア・最長 10日）
   C. 窓売り：前の日に日経が下げた日に、寄りの窓が一番大きく開いた N銘柄を寄りで売り、その日の引けで買い戻す
   それぞれ「全部の日」「落ち着いた日だけ」「落ち着いた・ふつうの日（嵐は休む）」「嵐の日だけ」で比べる
- 100万円・費用（1回の売買ごと）と売りの貸株料を引く。100株の単位は考えていない
"""
from __future__ import annotations

import math

from . import hmm, pairs

CAPITAL = 1_000_000
N = 10
DIP_HOLD = 5
MIN_TV = 3e8
STATES = ("calm", "normal", "storm")
NAMES = dict(calm="落ち着いた", normal="ふつう", storm="嵐")
FILTERS = (("all", "全部の日", None), ("calm", "落ち着いた日だけ", {"calm"}),
           ("nostorm", "嵐の日は休む", {"calm", "normal"}), ("storm", "嵐の日だけ", {"storm"}))


def _ok(x) -> bool:
    return x == x and x > 0


def _sd(xs):
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1)) if len(xs) > 1 else 0.0


def weather_inputs(cal: list, data: dict, bench: list, codes_tv) -> tuple[list, list]:
    """日の番号 j ごとの「歪み」の4つ（その日の引けまでで分かる値）。(番号の並び, 値の並び)"""
    by = {b[0]: b[4] for b in bench}
    nk = [by.get(d) for d in cal]
    idx, xs = [], []
    for j in range(45, len(cal)):
        w = [nk[k] for k in range(j - 40, j + 1)]
        if not all(x and x > 0 for x in w):
            continue
        r = [w[k] / w[k - 1] - 1 for k in range(1, len(w))]
        v_now, v_before = _sd(r[-20:]), _sd(r[-40:-20])
        if v_now <= 0 or v_before <= 0:
            continue
        ma25 = sum(nk[k] for k in range(j - 24, j + 1)) / 25
        # 全銘柄（売買代金3億円以上）の20日の平均の値動き − 日経の20日の値動き
        rs = []
        for c in codes_tv(j):
            cl = data[c][1]
            if _ok(cl[j]) and _ok(cl[j - 20]):
                rs.append(cl[j] / cl[j - 20] - 1)
        if len(rs) < 50:
            continue
        rel = sum(rs) / len(rs) - (nk[j] / nk[j - 20] - 1)
        idx.append(j)
        xs.append([math.log(v_now), math.log(v_now / v_before), rel, nk[j] / ma25 - 1])
    return idx, xs


def weather(idx: list, xs: list, mid: int) -> tuple[dict, dict]:
    """{日の番号: 状態}（その日の引けまででの推定）と、状態ごとの説明。"""
    first = [x for j, x in zip(idx, xs) if j < mid]
    sc = hmm.scaler(first)
    p = hmm.fitv(hmm.scale(first, sc), 3, 40)
    order = sorted(range(3), key=lambda k: p["mu"][k][0])          # 荒さの小さい順に 落ち着いた・ふつう・嵐
    name = {k: STATES[r] for r, k in enumerate(order)}
    st = hmm.filteredv(hmm.scale(xs, sc), p)
    out = {j: name[s] for j, s in zip(idx, st)}
    info = {}
    for k in range(3):
        mu = [p["mu"][k][d] * sc[1][d] + sc[0][d] for d in range(4)]
        info[name[k]] = dict(vol=round(math.exp(mu[0]) * math.sqrt(245) * 100, 1), volchg=round((math.exp(mu[1]) - 1) * 100, 1),
                             rel=round(mu[2] * 100, 2), ma=round(mu[3] * 100, 2),
                             days=sum(1 for s in out.values() if s == name[k]), stay=round(p["a"][k][k] * 100, 1))
    return out, info


def _book(per: list, years: float, block: int = 1) -> dict:
    """per：[(日の番号, その日に入った分の損益の割合（100万円あたり）, 回数, 勝った回数)]"""
    if not per:
        return dict(days=0, trades=0)
    xs = [x[1] for x in per]
    n = sum(x[2] for x in per)
    blocks = [sum(xs[k:k + block]) for k in range(0, len(xs) - block + 1, block)] if block > 1 else xs
    t = None
    if len(blocks) > 2:
        sd = _sd(blocks)
        t = round((sum(blocks) / len(blocks)) / (sd / math.sqrt(len(blocks))), 2) if sd else None
    eq = peak = dd = 0.0
    for x in xs:
        eq += x
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    return dict(days=len(per), trades=n, win=round(sum(x[3] for x in per) / n * 100, 1) if n else None,
                avg=round(sum(x[1] for x in per) / len(per) * 100, 4), t=t,
                yen_year=round(sum(xs) * CAPITAL / years) if years else None, max_dd=round(dd * CAPITAL))


def gap_check(gtr: list, cal: list, mid: int, data: dict, info: dict) -> dict:
    """C（窓売り）が本物かを確かめる数字。"""
    if not gtr:
        return {}
    out = {}
    # 窓の大きさごと
    bands = ((0, .03), (.03, .06), (.06, .10), (.10, .15), (.15, .25), (.25, 9))
    out["by_gap"] = []
    for lo, hi in bands:
        xs = [t[3] for t in gtr if lo <= t[2] < hi]
        if xs:
            out["by_gap"].append(dict(band=f"{lo * 100:.0f}〜{hi * 100:.0f}%" if hi < 9 else f"{lo * 100:.0f}%〜", n=len(xs),
                                      win=round(sum(1 for x in xs if x > 0) / len(xs) * 100, 1),
                                      avg=round(sum(xs) / len(xs) * 100, 3)))
    # 年ごと
    yr: dict = {}
    for t in gtr:
        yr.setdefault(cal[t[0]][:4], []).append(t[3])
    out["by_year"] = [dict(year=y, n=len(xs), avg=round(sum(xs) / len(xs) * 100, 3),
                           win=round(sum(1 for x in xs if x > 0) / len(xs) * 100, 1)) for y, xs in sorted(yr.items())]
    # 寄りの値段ごと（安い株ほど値幅が粗い）
    out["by_px"] = []
    for lo, hi in ((0, 300), (300, 1000), (1000, 3000), (3000, 1e9)):
        xs = [t[3] for t in gtr if lo <= t[4] < hi]
        if xs:
            out["by_px"].append(dict(band=f"{lo:.0f}〜{hi:.0f}円" if hi < 1e9 else f"{lo:.0f}円〜", n=len(xs),
                                     avg=round(sum(xs) / len(xs) * 100, 3)))
    # 大当たりに頼っていないか：日ごとの損益で上位5%の日を除くと
    day: dict = {}
    for t in gtr:
        day.setdefault(t[0], []).append(t[3])
    dv = sorted((sum(v) / len(v) for v in day.values()), reverse=True)
    cut = max(1, len(dv) // 20)
    out["days"] = len(dv)
    out["avg_day"] = round(sum(dv) / len(dv) * 100, 3)
    out["avg_day_wo_top5"] = round(sum(dv[cut:]) / len(dv[cut:]) * 100, 3)
    out["med_trade"] = round(sorted(t[3] for t in gtr)[len(gtr) // 2] * 100, 3)
    # 同じ銘柄ばかりでないか
    cnt: dict = {}
    for t in gtr:
        cnt.setdefault(t[1], []).append(t[3])
    out["codes"] = len(cnt)
    out["top_codes"] = [dict(code=c, n=len(v), sum=round(sum(v) * 100, 1)) for c, v in
                        sorted(cnt.items(), key=lambda kv: -sum(kv[1]))[:10]]
    # 後半の最近の売買（自分の目で確かめる用）
    last = sorted((t for t in gtr if t[0] >= mid), key=lambda t: -t[0])[:30]
    out["recent"] = [dict(day=cal[t[0]], code=t[1], gap=round(t[2] * 100, 1), ret=round(t[3] * 100, 2), open=t[4]) for t in last]
    return out


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    from .fundamental import _avg_tv
    from .mine import daily_tables
    cost = float(p.get("cost", 0.05)) / 100
    cal, data, _e, _m, notes, info, _s, bench = daily_tables(cfg.data_dir, progress)
    if not bench or len(cal) < 600:
        return dict(error="日経（1321）の日足か、日数が足りません")
    tv_cache: dict = {}

    def codes_tv(j):
        if j not in tv_cache:
            tv_cache[j] = [c for c in data if (_avg_tv(data[c][2], j) or 0) >= MIN_TV]
        return tv_cache[j]
    progress("隠れマルコフに入れる「歪み」を計算しています")
    idx, xs = weather_inputs(cal, data, bench, codes_tv)
    if len(idx) < 400:
        return dict(error=f"「歪み」を計算できた日が足りません（{len(idx)}日）")
    start = max(idx[0] + 1, pairs.FORM + 1)
    end = len(cal) - DIP_HOLD - 1
    mid = start + (end - start) // 2
    progress("隠れマルコフを前半だけで学習しています")
    wx, winfo = weather(idx, xs, mid)
    # その日の朝の状態 ＝ 前の日の引けでの推定
    morning = {j + 1: s for j, s in wx.items()}
    nk = {b[0]: b[4] for b in bench}
    lend = pairs.LEND / 100 / 365 * 7 / 5
    per = {(r, f): {0: [], 1: []} for r in ("dip", "gap", "pair") for f, _n, _s in FILTERS}
    pairs_at: dict = {}
    gtr: list = []                   # C の1回ごと：(日, 銘柄, 窓, 損益, 寄りの値段)
    for n_, i in enumerate(range(start, end)):
        if n_ % 50 == 0:
            progress(f"押し目買い・窓売りを回しています（{cal[i]}）")
        st = morning.get(i)
        h = 0 if i < mid else 1
        codes = codes_tv(i - 1)
        # A. 押し目買い：前の日の引けまでの5日で一番下げた N銘柄を、寄りで買って5日後の引けで売る
        dn = []
        for c in codes:
            o, cl, _t = data[c]
            if _ok(cl[i - 1]) and _ok(cl[i - 6]) and _ok(o[i]) and _ok(cl[i + DIP_HOLD - 1]):
                dn.append((cl[i - 1] / cl[i - 6] - 1, c))
        dn.sort()
        dip = [data[c][1][i + DIP_HOLD - 1] / data[c][0][i] - 1 - cost for _r, c in dn[:N]]
        # C. 窓売り：前の日に日経が下げた日だけ。窓の一番大きい N銘柄を寄りで売り、引けで買い戻す
        gap = []
        a, b = nk.get(cal[i - 2]), nk.get(cal[i - 1])
        if a and b and b < a:
            gs = []
            for c in codes:
                o, cl, _t = data[c]
                if _ok(cl[i - 1]) and _ok(o[i]) and _ok(cl[i]):
                    gs.append((o[i] / cl[i - 1] - 1, c))
            gs.sort(reverse=True)
            gap = [-(data[c][1][i] / data[c][0][i] - 1) - cost - lend for _g, c in gs[:N]]
            for g, c in gs[:N]:
                gtr.append((i, c, g, -(data[c][1][i] / data[c][0][i] - 1) - cost - lend, data[c][0][i]))
        for f, _n, allow in FILTERS:
            if allow is not None and st not in allow:
                continue
            if dip:
                # 5日持つので、100万円を5つに分けて毎日入れ替える（その日に入った分は100万円の1/5）
                per[("dip", f)][h].append((i, sum(dip) / len(dip) / DIP_HOLD, len(dip), sum(1 for x in dip if x > 0)))
            if gap:
                per[("gap", f)][h].append((i, sum(gap) / len(gap), len(gap), sum(1 for x in gap if x > 0)))
        if (i - start) % pairs.REFORM == 0:
            sectors = {c: (inf or {}).get("sector") for c, inf in info.items()}
            pairs_at[i] = pairs.choose_pairs(i, data, [c for c in codes if sectors.get(c)], sectors, 1)
    # B. ペアトレード（入る日だけを天気で絞る。持っているものは、そのまま決まりどおり閉じる）
    memo: dict = {}
    for f, _n, allow in FILTERS:
        progress(f"ペアトレードを回しています（{_n}）")
        ok = None if allow is None else {j for j, s in morning.items() if s in allow}
        daily, trades = pairs.simulate(cal, data, pairs_at, start, end, 2.0, 0.5, 20, 10, cost * 100, memo, ok)
        for h, (lo, hi) in enumerate(((start, mid), (mid, end))):
            ts = [r for d, r in trades if lo <= d < hi]
            for j in range(lo, hi):
                x = daily.get(j, 0.0)
                tn = [r for d, r in trades if d == j]
                per[("pair", f)][h].append((j, x, len(tn), sum(1 for r in tn if r > 0)))
            del ts
    years = [(mid - start) / 245, (end - mid) / 245]
    rules = (("dip", f"A. 押し目買い（5日で一番下げた{N}銘柄を寄りで買い、{DIP_HOLD}日後の引けで売る）", DIP_HOLD),
             ("pair", "B. ペアトレード（2σで入り、0.5σで出る・最長10日・同時に10ペアまで）", 20),
             ("gap", f"C. 窓売り（前の日に日経が下げた日、窓の一番大きい{N}銘柄を寄りで売り、引けで買い戻す）", 1))
    out = []
    for r, name, blk in rules:
        out.append(dict(rule=r, name=name, filters=[
            dict(key=f, name=fn, first=_book(per[(r, f)][0], years[0], blk), second=_book(per[(r, f)][1], years[1], blk))
            for f, fn, _s in FILTERS]))
    gapcheck = gap_check(gtr, cal, mid, data, info)
    return dict(gapcheck=gapcheck, title=f"隠れマルコフの天気予報 × シンプルな売買 {cal[start]}〜{cal[end - 1]}", cost=cost * 100,
                half=[cal[start], cal[mid], cal[end - 1]], weather=winfo, names=NAMES, rules=out,
                now=NAMES.get(wx.get(max(wx)), "—") if wx else "—", capital=CAPITAL, notes="　".join(notes))
