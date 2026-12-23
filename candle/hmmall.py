"""隠れマルコフ（たくさんの銘柄・研究専用）：シモンズのやり方の③「勝率がわずかに偏るパターンを何百種類も見つけて、まとめて回す」。

やること
1. 銘柄ごとに、5分ごとの「値動き・出来高（前の20日の同じ時間とくらべて）・TOPIX(1306)との差」から隠れマルコフで状態を推定する
2. 銘柄 × 状態 × 持つ時間（30分・引けまで） × 向き（買い・売り）のパターンを全部作る
3. 前半で「費用を引いても1回の平均がプラス」だったパターンだけを選ぶ（前半だけで選ぶ）
4. 選んだパターンを全部まとめて、後半にそのまま回す（後半が本当の試し）。期待値（1回・1年・円）で見る

先読みしないための決まり
- モデルの数字・パターンの選び方は、前半の日だけで決める
- 状態は、その5分足が終わった時点までのデータだけで推定する
- 分足は、その日の売買代金上位100銘柄しか保存していないので、半分以上の日に上位100に入っていた銘柄だけを使う
"""
from __future__ import annotations

import csv
import gzip
import math

from .hmm import filteredv, fitv, scale, scaler
from .hmmminute import _five, build, _names
from .s3lab import TOPIX_PROXY, available_days, minute_day, s3_dir

K = 3
CAPITAL = 1_000_000
HOLDS = (("f30", "30分", 6), ("fc", "引けまで", None))
MIN_TRADES = 30


def pick_symbols(data_dir, days: list[str], share: float = 0.5, limit: int = 60) -> list[str]:
    """保存した分足に、半分以上の日で入っている銘柄（ETF は除く）。"""
    from .s3lab import _is_etf
    cnt: dict = {}
    for d in days:
        p = s3_dir(data_dir) / "top" / f"{d}.txt"
        if not p.exists():
            continue
        for c in p.read_text(encoding="utf-8").split()[:100]:
            cnt[c] = cnt.get(c, 0) + 1
    need = len(days) * share
    got = sorted((c for c, n in cnt.items() if n >= need and not _is_etf(c)), key=lambda c: -cnt[c])
    return got[:limit]


def load(data_dir, days: list[str], symbols: list[str], progress=lambda m: None) -> dict:
    """{銘柄: {日付: 5分足}} と 1306。1日のファイルを1回だけ読む。"""
    want = set(symbols) | {TOPIX_PROXY}
    out: dict = {s: {} for s in want}
    for i, d in enumerate(days):
        path = s3_dir(data_dir) / "minute" / f"{d}.csv.gz"
        if not path.exists():
            progress(f"{d} の分足を S3 から取っています（{i + 1}/{len(days)}日）")
            try:
                minute_day(data_dir, d, 1)
            except Exception:
                continue
        elif i % 50 == 0:
            progress(f"分足を読んでいます（{i + 1}/{len(days)}日）")
        rows: dict = {}
        try:
            with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
                for r in csv.DictReader(f):
                    if r["Code"] in want:
                        try:
                            rows.setdefault(r["Code"], []).append(
                                [r["Time"][:5], 0, 0, 0, float(r["C"]), float(r["Vo"])])
                        except (ValueError, TypeError):
                            pass
        except OSError:
            continue
        for c, rs in rows.items():
            five = _five(sorted(rs))
            if len(five) >= 30:
                out[c][d] = five
    return out


def _trade_list(info, state, j: int, side: int, key: str, days: set) -> list:
    """状態 j になった5分足の終わりに side の向きで入り、key の時間だけ持つ（持っている間は入らない）。"""
    hold = dict(f30=6, fc=10 ** 6)[key]
    ki = ("f5", "f30", "fc").index(key)
    res, busy = [], (None, -1)
    for (d, n, *f), s in zip(info, state):
        if s != j or d not in days or (busy[0] == d and n < busy[1]) or f[ki] is None:
            continue
        res.append((d, side * f[ki]))
        busy = (d, n + hold)
    return res


def _st(xs: list, cost: float) -> dict:
    n = len(xs)
    if n < 2:
        return dict(n=n, avg=None, net=None, win=None, t=None)
    m = sum(xs) / n
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1)) or 1e-12
    return dict(n=n, avg=round(m * 100, 4), net=round(m * 100 - cost, 4),
                win=round(sum(1 for x in xs if x > 0) / n * 100, 1), t=round(m / (sd / math.sqrt(n)), 2))


def study_symbol(sym: str, data: dict, topix: dict, mid: str, cost: float, iters: int = 20) -> list:
    both = {d: (data[d], topix[d]) for d in data if d in topix}
    if len(both) < 60:
        return []
    obs, info = build(both)
    if len(obs) < 2000:
        return []
    first = {d for d in both if d < mid}
    second = {d for d in both if d >= mid}
    tr = [o for o, x in zip(obs, info) if x[0] in first]
    if len(tr) < 1000:
        return []
    sc = scaler(tr)
    p = fitv(scale(tr, sc), k=K, iters=iters)
    state = filteredv(scale(obs, sc), p)
    names = _names(K)
    pats = []
    for j in range(K):
        for key, hname, _h in HOLDS:
            for side in (1, -1):
                a = _trade_list(info, state, j, side, key, first)
                b = _trade_list(info, state, j, side, key, second)
                fa, fb = _st([x for _d, x in a], cost), _st([x for _d, x in b], cost)
                pats.append(dict(sym=sym, state=names[j], hold=hname, side="買い" if side > 0 else "売り",
                                 first=fa, second=fb, first_days=len(first), second_days=len(second),
                                 picked=fa["n"] >= MIN_TRADES and (fa["net"] or 0) > 0 and (fa["t"] or 0) >= 2,
                                 trades_b=b))
    return pats


def run(cfg, params: dict, progress=lambda m: None) -> dict:
    cost = float(params.get("cost", 0.1))
    progress("S3にある日付を調べています")
    days = available_days("minute")
    if len(days) < 120:
        return dict(error=f"日数が足りません（{len(days)}日）")
    syms = pick_symbols(cfg.data_dir, days)
    if len(syms) < 5:
        progress("銘柄を選ぶために、分足を保存しています")
        load(cfg.data_dir, days, [], progress)
        syms = pick_symbols(cfg.data_dir, days)
    if len(syms) < 5:
        return dict(error=f"半分以上の日に上位100に入っている銘柄が足りません（{len(syms)}銘柄）")
    mid = days[len(days) // 2]
    pats = []
    step = 10
    for s0 in range(0, len(syms), step):
        part = syms[s0:s0 + step]
        progress(f"{s0 + 1}〜{s0 + len(part)}番目の銘柄（全{len(syms)}銘柄）の分足を読んでいます")
        data = load(cfg.data_dir, days, part)
        topix = data.pop(TOPIX_PROXY, {})
        for i, sym in enumerate(part):
            progress(f"隠れマルコフ：{sym}（{s0 + i + 1}/{len(syms)}銘柄）の状態を推定しています")
            try:
                pats.extend(study_symbol(sym, data.get(sym, {}), topix, mid, cost))
            except Exception:
                continue
    picked = [p for p in pats if p["picked"]]
    # 前半で選んだパターンを全部まとめて、後半に回す
    allb = [x for p in picked for _d, x in p["trades_b"]]
    second_days = len([d for d in days if d >= mid])
    years = second_days / 245 if second_days else 1
    book = _st(allb, cost)
    if book["net"] is not None:
        book["per_year"] = round(len(allb) / years)
        book["yen_year"] = round(book["net"] / 100 * CAPITAL * len(allb) / years)
    # 期待値の大きい順（後半の、費用を引いた1年の円）
    for p in pats:
        b = p["second"]
        p.pop("trades_b", None)
        p["yen_year"] = round(b["net"] / 100 * CAPITAL * b["n"] / years) if b["net"] is not None else None
        p["both"] = p["picked"] and (b["net"] or 0) > 0
    keep = sorted(picked, key=lambda p: -(p["yen_year"] or -1e18))
    return dict(title=f"隠れマルコフ（たくさんの銘柄） {days[0]}〜{days[-1]}", cost=cost, symbols=len(syms),
                patterns=len(pats), picked=len(picked), passed=sum(1 for p in picked if p["both"]),
                book=book, rows=keep[:300], half=[days[0], mid, days[-1]], capital=CAPITAL)
