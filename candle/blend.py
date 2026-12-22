"""組み合わせ売買（研究専用）：見つかった小さな規則性を、決まったルールで機械的に売買したらどうなるか。
ルネサンス式に「1つ1つは小さい規則性を、まとめて回す」。5年分の日足で、買いだけ（信用の買いで持つ想定）。

使う規則性（自動検証で候補になったもの）
- 決算：発表の次の取引日に、朝の窓が大きく上げて始まった株を寄り付きで買い、5日持つ
- 信用残：信用買い残が軽い（1日の平均出来高に比べて少ない）株を買い、20日持つ
- 反転：売買代金上位300銘柄のうち、前の日に一番下げた20銘柄を寄り付きで買い、5日持つ

先読みしないための決まり
- 「大きく上げた」「軽い」の線（しきい値）は、期間の前半のデータだけで決める。後半は、その線をそのまま使った本当の試し
- 決算は発表の次の取引日、信用残は基準日の7日後より後の取引日から使う
- 費用は1回の売買（買って売る）ごとに cost%（初期値 0.1%）を引く
"""
from __future__ import annotations

import bisect
import json
from datetime import date, timedelta
from pathlib import Path

from .fundamental import earnings_events, margin_rows, sync_files
from .reversal import load_all

NAN = float("nan")
MIN_TV = 1e8
CAPITAL = 1_000_000


def _ok(x) -> bool:
    return x == x and x > 0


def _avg20(t, n):
    """前の日までの20日平均の売買代金（今日の分は含めない）。"""
    out = [NAN] * n
    s, cnt = 0.0, 0
    for i in range(n):
        if i >= 1 and cnt >= 10:
            out[i] = s / cnt
        x = t[i]
        if x == x:
            s += x
            cnt += 1
        if i >= 20:
            old = t[i - 20]
            if old == old:
                s -= old
                cnt -= 1
    return out


def _path(o, c, i: int, hold: int, cost: float):
    """i の寄りで買い、i+hold-1 の引けで売る。日ごとの値動き（1日目は寄り→引け）。"""
    j = i + hold - 1
    if j >= len(c) or not _ok(o[i]) or any(not _ok(c[k]) for k in range(i, j + 1)):
        return None
    p = [c[i] / o[i] - 1] + [c[k] / c[k - 1] - 1 for k in range(i + 1, j + 1)]
    p[0] -= cost / 2
    p[-1] -= cost / 2
    return p


def _sleeve(trades: dict, hold: int, n: int) -> tuple[list[float], list[float]]:
    """trades = {入る日: [日ごとの値動き,…]}。資金を hold 個の枠に分け、その日の新しい売買で1枠を均等に使う。
    戻り値：(日ごとの損益率, 日ごとの資金を使っている割合)"""
    daily, used = [0.0] * n, [0.0] * n
    for i, paths in trades.items():
        if not paths:
            continue
        for k in range(hold):
            if i + k < n:
                daily[i + k] += sum(p[k] for p in paths) / len(paths) / hold
                used[i + k] += 1 / hold
    return daily, used


def _trade_stats(rets: list[tuple], mid: str) -> dict:
    """rets = [(日付, 1回の損益率)]"""
    def s(xs):
        return dict(n=len(xs), win=round(sum(x > 0 for x in xs) / len(xs), 3) if xs else None,
                    avg=round(sum(xs) / len(xs) * 100, 3) if xs else None)
    return dict(all=s([r for _, r in rets]), first=s([r for d, r in rets if d < mid]),
                second=s([r for d, r in rets if d >= mid]))


def _curve(cal, daily, start, capital=CAPITAL):
    v, out = capital, []
    for i in range(start, len(cal)):
        v *= 1 + daily[i]
        out.append((cal[i], v))
    return out


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    from . import turtle
    cost = float(p.get("cost", 0.1)) / 100
    try:
        cal, data, bench, _fixed = load_all(cfg.data_dir, progress)
        folder = sync_files(cfg.data_dir, progress)
    except Exception as e:
        return dict(title="組み合わせ売買", error=f"S3から読めませんでした：{e}")
    n = len(cal)
    mid = cal[n // 2]
    imid = n // 2
    progress("銘柄ごとの売買代金をそろえています")
    avg = {s: _avg20(t, n) for s, (_o, _c, t) in data.items()}
    liquid = [set() for _ in range(n)]
    for s, a in avg.items():
        for i in range(n):
            if a[i] == a[i] and a[i] >= MIN_TV:
                liquid[i].add(s)
    # 全銘柄の平均（引け→引け）：市場の上げ下げを引いた成績を出すため
    mkt = [0.0] * n
    for i in range(1, n):
        xs = [data[s][1][i] / data[s][1][i - 1] - 1 for s in liquid[i]
              if _ok(data[s][1][i]) and _ok(data[s][1][i - 1])]
        mkt[i] = sum(xs) / len(xs) if xs else 0.0
    progress("決算と信用残を読んでいます")
    events, margins = [], []                 # (i, 銘柄, 値)
    for s in data:
        base = Path(folder) / s
        try:
            er = json.loads((base / "earnings.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            er = None
        o, c, _t = data[s]
        for ev in earnings_events(er if isinstance(er, list) else [], cal):
            i = ev["i"]
            if 1 <= i < n and s in liquid[i] and _ok(c[i - 1]) and _ok(o[i]):
                events.append((i, s, o[i] / c[i - 1] - 1))
        try:
            mr = json.loads((base / "margin.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            mr = None
        for d0, lv, _sv in margin_rows(mr) if mr else []:
            i = bisect.bisect_right(cal, (date.fromisoformat(d0) + timedelta(days=7)).isoformat())
            if 1 <= i < n and s in liquid[i] and _ok(c[i - 1]):
                margins.append((i, s, lv / (avg[s][i] / c[i - 1])))
    # しきい値は前半だけで決める
    eg = sorted(g for i, _s, g in events if i < imid)
    mg = sorted(x for i, _s, x in margins if i < imid)
    if len(eg) < 50 or len(mg) < 50:
        return dict(title="組み合わせ売買", error=f"決算か信用残が足りません（決算 {len(eg)}回・信用残 {len(mg)}件）")
    gap_thr = eg[int(len(eg) * 0.8)]
    light_thr = mg[int(len(mg) * 0.2)]
    sleeves = {}
    # 決算
    tr, rets = {}, []
    for i, s, g in events:
        if g >= gap_thr:
            pth = _path(*data[s][:2], i, 5, cost)
            if pth:
                tr.setdefault(i, []).append(pth)
                rets.append((cal[i], _prod(pth)))
    sleeves["earn"] = (f"決算：朝の窓が +{gap_thr * 100:.1f}% 以上で始まった株を寄りで買い、5日持つ", 5, tr, rets)
    # 信用残（その日に使えるようになった中で、軽い順に20銘柄まで）
    by_day: dict = {}
    for i, s, x in margins:
        if x <= light_thr:
            by_day.setdefault(i, []).append((x, s))
    tr, rets = {}, []
    for i, lst in by_day.items():
        for _x, s in sorted(lst)[:20]:
            pth = _path(*data[s][:2], i, 20, cost)
            if pth:
                tr.setdefault(i, []).append(pth)
                rets.append((cal[i], _prod(pth)))
    sleeves["margin"] = (f"信用残：信用買い残が平均出来高の {light_thr:.2f} 日分以下の株（軽い順に20銘柄まで）を買い、20日持つ", 20, tr, rets)
    # 反転
    tr, rets = {}, []
    for i in range(2, n):
        top = sorted((avg[s][i], s) for s in liquid[i])[-300:]
        rr = [(data[s][1][i - 1] / data[s][1][i - 2] - 1, s) for _a, s in top
              if _ok(data[s][1][i - 1]) and _ok(data[s][1][i - 2])]
        for _r, s in sorted(rr)[:20]:
            pth = _path(*data[s][:2], i, 5, cost)
            if pth:
                tr.setdefault(i, []).append(pth)
                rets.append((cal[i], _prod(pth)))
        if i % 200 == 0:
            progress(f"反転を計算しています {i}/{n}")
    sleeves["rev"] = ("反転：売買代金上位300銘柄で、前の日に一番下げた20銘柄を寄りで買い、5日持つ", 5, tr, rets)
    start = 25
    rows = []
    dailies, useds = {}, {}
    for key, (name, hold, trd, rets) in sleeves.items():
        dailies[key], useds[key] = _sleeve(trd, hold, n)
        rows.append(_row(key, name, cal, dailies[key], useds[key], mkt, start, rets, mid, turtle))
    comb = [sum(dailies[k][i] for k in dailies) / len(dailies) for i in range(n)]
    cu = [sum(useds[k][i] for k in useds) / len(useds) for i in range(n)]
    rows.append(_row("all", "3つを同じ金額ずつ組み合わせ", cal, comb, cu, mkt, start, [], mid, turtle))
    b = turtle.bench(bench, CAPITAL, cal[start]) if bench else None
    return dict(title=f"組み合わせ売買 {cal[start]}〜{cal[-1]}（{CAPITAL:,}円から・費用 {cost * 100:g}%）",
                rows=rows, bench=b, half=[cal[start], mid, cal[-1]], cost=cost * 100, summary=dict(n=len(rows)))


def _prod(p):
    v = 1.0
    for x in p:
        v *= 1 + x
    return v - 1


def _row(key, name, cal, daily, used, mkt, start, rets, mid, turtle):
    plain = turtle.stats(_curve(cal, daily, start), [], CAPITAL)
    # 市場の上げ下げを引いた成績（使っている資金の分だけ、全銘柄の平均を売っていたとしたら）
    hedged = turtle.stats(_curve(cal, [daily[i] - mkt[i] * used[i] for i in range(len(daily))], start), [], CAPITAL)
    u = used[start:]
    return dict(key=key, name=name, plain=plain, hedged=hedged, used=round(sum(u) / len(u) * 100, 1) if u else None,
                trades=_trade_stats(rets, mid) if rets else None)
