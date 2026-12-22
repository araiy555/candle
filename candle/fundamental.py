"""信用残と決算の規則性（研究専用）。S3 の stocks-production/{銘柄}/margin.json・earnings.json と、5年分の日足を使う。

先読みしないための決まり
- 決算：発表日の時刻が分からないので、発表日の「次の取引日」の寄り付きで買ったとして測る
  （場中の発表でも、引け後の発表でも、それより前には動かない）
- 信用残：毎週の残高は、基準日から数営業日たってから公表されるので、基準日の7日後より後の取引日から使う

測り方は規則性さがしと同じ：特徴の大きさで5つの組に分け、組5と組1の差（全銘柄の平均との差）を、
決算は月ごと・信用残は週ごとに平均して、その回数で t値を出し、前半・後半で同じ向きかを見る。
"""
from __future__ import annotations

import json
import math
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

from .reversal import load_all

Q = 5
HOLDS = ((1, "その日の引け"), (5, "5日後の引け"), (20, "20日後の引け"))
MIN_TV = 1e8                         # 20日平均の売買代金 1億円以上（薄い株は値段が飛ぶので除く）
EARN_FEATS = (
    ("rev", "会社予想（営業利益）の修正率（前回の予想と比べて）"),
    ("prog", "営業利益の進み具合（通期予想に対して）"),
    ("yoy", "営業利益の前年同期比"),
    ("gap", "発表の次の日の朝の窓"),
)
MARGIN_FEATS = (
    ("ratio", "信用倍率（買い残÷売り残）"),
    ("longdays", "信用買い残の重さ（買い残÷1日の平均出来高）"),
    ("shortdays", "信用売り残の重さ（売り残÷1日の平均出来高）"),
    ("dlong", "信用買い残の先週からの増え方"),
    ("dshort", "信用売り残の先週からの増え方"),
)


def sync_files(data_dir, progress=lambda m: None) -> Path:
    from .s3data import BUCKET, _run
    dest = Path(data_dir) / "s3" / "stocks"
    dest.mkdir(parents=True, exist_ok=True)
    progress("S3から信用残と決算のファイルを取っています（初回は数分〜十数分）")
    _run(["sync", f"{BUCKET}/stocks-production/", str(dest), "--no-progress", "--exclude", "*",
          "--include", "*/margin.json", "--include", "*/earnings.json"], timeout=7200)
    return dest


def _num(x):
    try:
        v = float(x)
        return v if v == v else None
    except (TypeError, ValueError):
        return None


def _avg_tv(t, i: int, k: int = 20):
    xs = [t[j] for j in range(max(0, i - k), i) if t[j] == t[j]]
    return sum(xs) / len(xs) if len(xs) >= k // 2 else None


def earnings_events(rows: list, cal: list[str]) -> list[dict]:
    """1銘柄の決算の一覧から、発表ごとの特徴。i は発表の次の取引日。"""
    rows = sorted((r for r in rows if isinstance(r, dict) and r.get("disclosed_date")), key=lambda r: r["disclosed_date"])
    out = []
    prev_fc: dict = {}
    by_type: dict = {}
    import bisect
    for r in rows:
        d = str(r["disclosed_date"])[:10]
        i = bisect.bisect_right(cal, d)          # 発表日より後の最初の取引日
        fy = str(r.get("current_fiscal_year_end_date") or "")[:10]
        typ = str(r.get("type_of_current_period") or "")
        op, fc = _num(r.get("operating_profit")), _num(r.get("forecast_operating_profit"))
        f = {}
        old = prev_fc.get(fy)
        if fc is not None and old not in (None, 0):
            f["rev"] = fc / abs(old) - 1 if old > 0 else None
        if op is not None and fc and fc > 0 and typ in ("1Q", "2Q", "3Q"):
            f["prog"] = op / fc
        last = by_type.get(typ)
        if op is not None and last and last[1] and last[1] > 0 and last[0] < fy:
            f["yoy"] = op / last[1] - 1
        if fc is not None:
            prev_fc[fy] = fc
        if op is not None:
            by_type[typ] = (fy, op)
        if i < len(cal):
            out.append(dict(i=i, day=cal[i], f=f))
    return out


def margin_rows(m: dict) -> list[tuple]:
    hist = m.get("history") if isinstance(m, dict) else None
    out = []
    for r in hist or []:
        if not isinstance(r, dict) or not r.get("date"):
            continue
        lv, sv = _num(r.get("long_margin_trade_volume")), _num(r.get("short_margin_trade_volume"))
        if lv is None or sv is None:
            continue
        out.append((str(r["date"])[:10], lv, sv))
    return sorted(set(out))


def _fwd(o, c, i: int, h: int):
    """i の寄り付きで買って、i+h-1 の引けで売る。"""
    j = i + h - 1
    if j >= len(c) or not (o[i] == o[i] and o[i] > 0 and c[j] == c[j]):
        return None
    return c[j] / o[i] - 1


def _quintile(pts: list) -> list | None:
    """pts = [(特徴, 先の値動き, 同じ日の全銘柄の平均)]。組ごとの「平均との差」(%)。"""
    if len(pts) < 25:
        return None
    pts.sort(key=lambda x: x[0])
    n = len(pts)
    return [sum((y - m) for _, y, m in pts[q * n // Q:(q + 1) * n // Q]) / len(pts[q * n // Q:(q + 1) * n // Q]) * 100
            for q in range(Q)]


def _stat(xs: list[float]) -> dict:
    n = len(xs)
    if n < 2:
        return dict(n=n, avg=None, t=None)
    mu = sum(xs) / n
    sd = math.sqrt(sum((x - mu) ** 2 for x in xs) / (n - 1))
    return dict(n=n, avg=round(mu, 4), t=round(mu / (sd / math.sqrt(n)), 2) if sd > 0 else None)


def _summarize(groups: dict, mid: str, feats, unit: str, thr: float = 3.0) -> list:
    """groups[(特徴, 先)][期間] = 組ごとの差。期間ごとの組5−組1 で t値を出す。"""
    rows = []
    for fk, fname in feats:
        for h, hname in HOLDS:
            per = sorted(groups.get((fk, h), {}).items())
            if len(per) < 10:
                continue
            sp = [(k, q[Q - 1] - q[0]) for k, q in per]
            a = _stat([x for _, x in sp])
            f1 = _stat([x for k, x in sp if k < mid])
            f2 = _stat([x for k, x in sp if k >= mid])
            quint = [round(sum(q[i] for _, q in per) / len(per), 4) for i in range(Q)]
            same = f1["avg"] is not None and f2["avg"] is not None and f1["avg"] * f2["avg"] > 0
            rows.append(dict(feature=fk, name=fname, hold=h, hname=hname, unit=unit, quint=quint, spread=a,
                             first=f1, second=f2, same=same, best=max(range(Q), key=lambda i: quint[i]) + 1,
                             strong=same and a["t"] is not None and abs(a["t"]) >= thr))
    rows.sort(key=lambda r: -abs(r["spread"]["t"] or 0))
    return rows


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    try:
        cal, data, _bench, _fixed = load_all(cfg.data_dir, progress)
    except Exception as e:
        return dict(title="信用残と決算", error=f"S3から日足を取れませんでした：{e}")
    try:
        folder = sync_files(cfg.data_dir, progress)
    except Exception as e:
        return dict(title="信用残と決算", error=f"S3から信用残と決算を取れませんでした：{e}")
    n = len(cal)
    mid = cal[n // 2]
    try:
        from . import hmm
        reg, hinfo = hmm.load(cfg.data_dir, progress)
    except Exception as e:
        reg, hinfo = {}, dict(error=str(e)[:200])
    # 日ごとの全銘柄（売買代金1億円以上）の平均の値動き（地合いを引くため）
    progress("全銘柄の平均の値動きを計算しています")
    liquid = defaultdict(set)
    for s, (o, c, t) in data.items():
        run_sum, cnt = 0.0, 0
        for i in range(n):
            if i >= 20:
                old = t[i - 20]
                if old == old:
                    run_sum -= old
                    cnt -= 1
            if i >= 1 and cnt >= 10 and run_sum / cnt >= MIN_TV:
                liquid[i].add(s)
            x = t[i]
            if x == x:
                run_sum += x
                cnt += 1
    mkt = {h: {} for h, _ in HOLDS}
    for i in range(n):
        for h, _ in HOLDS:
            xs = [_fwd(*data[s][:2], i, h) for s in liquid[i]]
            xs = [x for x in xs if x is not None]
            if len(xs) >= 50:
                mkt[h][i] = sum(xs) / len(xs)
    eg: dict = defaultdict(lambda: defaultdict(list))
    mg: dict = defaultdict(lambda: defaultdict(list))
    egr: dict = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))      # 相場の状態ごと
    mgr: dict = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    n_events = n_weeks = n_files = 0
    names = sorted(data)
    for j, s in enumerate(names, 1):
        if j % 300 == 0:
            progress(f"信用残と決算を読んでいます {j}/{len(names)}")
        o, c, t = data[s]
        base = folder / s
        try:
            er = json.loads((base / "earnings.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            er = None
        try:
            mr = json.loads((base / "margin.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            mr = None
        if er is not None or mr is not None:
            n_files += 1
        for ev in earnings_events(er if isinstance(er, list) else [], cal) if er else []:
            i = ev["i"]
            if i < 1 or s not in liquid[i] or not (c[i - 1] == c[i - 1] and o[i] == o[i] and c[i - 1] > 0):
                continue
            f = dict(ev["f"], gap=o[i] / c[i - 1] - 1)
            n_events += 1
            month = cal[i][:7]
            for h, _ in HOLDS:
                y, m = _fwd(o, c, i, h), mkt[h].get(i)
                if y is None or m is None:
                    continue
                for fk, _ in EARN_FEATS:
                    if f.get(fk) is not None:
                        eg[(fk, h)][month].append((f[fk], y, m))
                        if cal[i] in reg:
                            egr[reg[cal[i]]][(fk, h)][month].append((f[fk], y, m))
        rows = margin_rows(mr) if mr else []
        for k in range(1, len(rows)):
            d0, lv, sv = rows[k]
            usable = (date.fromisoformat(d0) + timedelta(days=7)).isoformat()
            import bisect
            i = bisect.bisect_right(cal, usable)
            if i >= n or i < 1 or s not in liquid[i]:
                continue
            vol = _avg_tv(t, i)
            px = c[i - 1]
            if not vol or not (px == px and px > 0):
                continue
            avgvol = vol / px
            _, lv0, sv0 = rows[k - 1]
            f = dict(ratio=lv / sv if sv > 0 else None, longdays=lv / avgvol, shortdays=sv / avgvol,
                     dlong=lv / lv0 - 1 if lv0 > 0 else None, dshort=sv / sv0 - 1 if sv0 > 0 else None)
            n_weeks += 1
            for h, _ in HOLDS:
                y, m = _fwd(o, c, i, h), mkt[h].get(i)
                if y is None or m is None:
                    continue
                for fk, _ in MARGIN_FEATS:
                    if f.get(fk) is not None:
                        mg[(fk, h)][cal[i]].append((f[fk], y, m))
                        if cal[i] in reg:
                            mgr[reg[cal[i]]][(fk, h)][cal[i]].append((f[fk], y, m))
    if not n_files:
        return dict(title="信用残と決算", error="信用残・決算のファイルが1つも読めませんでした（S3の場所が違うかもしれません）")
    progress("まとめています")
    eq = {key: {k: q for k, v in per.items() if (q := _quintile(v))} for key, per in eg.items()}
    # 信用残は週ごとにまとめる（同じ週の別の日に使える銘柄も同じ週として扱う）
    def weekly(src):
        mw: dict = defaultdict(lambda: defaultdict(list))
        for key, per in src.items():
            for d, v in per.items():
                y, wk, _ = date.fromisoformat(d).isocalendar()
                mw[key][f"{y}-W{wk:02d}"] += v
        return {key: {k: q for k, v in per.items() if (q := _quintile(v))} for key, per in mw.items()}
    midw = "{}-W{:02d}".format(*date.fromisoformat(mid).isocalendar()[:2])
    mq = weekly(mg)
    earn = _summarize(eq, mid[:7], EARN_FEATS, "月")
    marg = _summarize(mq, midw, MARGIN_FEATS, "週")
    from .hmm import NAMES as HN
    by_reg = []
    for st, sname in enumerate(HN):
        e2 = {key: {k: q for k, v in per.items() if (q := _quintile(v))} for key, per in egr[st].items()}
        for kind, rows in (("決算", _summarize(e2, mid[:7], EARN_FEATS, "月", 3.5)),
                           ("信用残", _summarize(weekly(mgr[st]), midw, MARGIN_FEATS, "週", 3.5))):
            for r in rows:
                by_reg.append(dict(r, regime=sname, kind=kind))
    by_reg.sort(key=lambda r: -abs(r["spread"]["t"] or 0))
    return dict(title=f"信用残と決算 {cal[0]}〜{cal[-1]}", earnings=earn, margin=marg, by_regime=by_reg, hmm=hinfo, half=[cal[0], mid, cal[-1]],
                files=n_files, events=n_events, weeks=n_weeks, summary=dict(n=n_files))
