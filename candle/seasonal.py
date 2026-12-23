"""季節性・時期性のアノマリー（相場格言）を、日経平均の長い日足で確かめる。研究専用。

日足は Yahoo の日経平均（^N225。1965年から）。終値だけを使う（昔の始値・高値・安値は当てにならないため）。
それぞれの格言について、言われている期間の値動きを、ふだん（同じ日数ならどれくらい動くか）と比べる。
期間を年で半分に分け、前半も後半も言われている向きに出たかを見る。t値は「差 ÷ ばらつき」で、2以上なら偶然では出にくい。
"""
from __future__ import annotations

import json
import math
import statistics
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from .bars import JST

from datetime import timezone

# Windows cannot convert timestamps before 1970 with fromtimestamp (Errno 22).
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

SYMBOL = "^N225"
URL = "https://query1.finance.yahoo.com/v8/finance/chart/{code}"


def fetch(symbol: str = SYMBOL) -> list[tuple]:
    """Yahoo の日足 [(日付, 終値, 出来高 or None)]（古い順・全期間）。"""
    import requests
    r = requests.get(URL.format(code=symbol), params={"interval": "1d", "period1": -2208994789, "period2": int(time.time()) + 86400},
                     headers={"User-Agent": "Mozilla/5.0"}, timeout=60)
    r.raise_for_status()
    bars = parse(r.json())
    if not daily(bars):
        raise RuntimeError(f"Yahooから日足ではないデータが返りました（{len(bars)}本）")
    return bars


def daily(bars: list) -> bool:
    """日足か（Yahoo は条件によって月足や3か月足を返すことがある）。日付の間の真ん中の値が5日以下なら日足。"""
    if len(bars) < 30:
        return False
    from datetime import date as _d
    gaps = sorted((_d.fromisoformat(bars[k][0]) - _d.fromisoformat(bars[k - 1][0])).days for k in range(1, len(bars)))
    return gaps[len(gaps) // 2] <= 5


def parse(payload: dict) -> list[tuple]:
    res = (payload.get("chart", {}).get("result") or [None])[0]
    if not res or not res.get("timestamp"):
        return []
    q = res["indicators"]["quote"][0]
    out = {}
    for i, ts in enumerate(res["timestamp"]):
        c = q["close"][i]
        if c is None or c <= 0:
            continue
        v = (q.get("volume") or [None] * (i + 1))[i]
        d = (EPOCH + timedelta(seconds=ts)).astimezone(JST).strftime("%Y-%m-%d")
        out[d] = (d, float(c), float(v) if v else None)
    return [out[d] for d in sorted(out)]


def load(data_dir, progress=lambda m: None) -> list[tuple]:
    p = Path(data_dir) / "lab" / "seasonal" / "n225.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        if time.time() - p.stat().st_mtime < 86400:
            cached = [tuple(x) for x in json.loads(p.read_text(encoding="utf-8"))]
            if daily(cached):
                return cached
    except (OSError, ValueError):
        pass
    progress("Yahooから日経平均の日足（1965年から）を取っています")
    bars = fetch()
    if bars:
        p.write_text(json.dumps(bars), encoding="utf-8")
    return bars


def clean(bars: list[tuple], jump: float = 0.25) -> tuple[list[tuple], list[str]]:
    """1日で25%以上動いて、次の日に戻った日（値段の間違い）を消す。日経平均の1日の最大の下げは1987年の-14.9%。"""
    out, notes = [], []
    for i, b in enumerate(bars):
        if out and i + 1 < len(bars):
            prev, nxt = out[-1][1], bars[i + 1][1]
            if abs(b[1] / prev - 1) >= jump and abs(nxt / prev - 1) < jump / 2:
                notes.append(f"{b[0]}（{prev:g}→{b[1]:g}→{nxt:g}）を消した")
                continue
        out.append(b)
    return out, notes


# --- 計算の部品 -------------------------------------------------------------------------
def _d(s: str) -> date:
    return date.fromisoformat(s)


def _close_on_or_before(bars, idx_by_day, target: date):
    """target 以前で一番近い営業日の（位置, 終値）。"""
    for k in range(10):
        i = idx_by_day.get((target - timedelta(days=k)).isoformat())
        if i is not None:
            return i, bars[i][1]
    return None, None


def _window(bars, idx, y: int, a: tuple, b: tuple):
    """y年の a=(月,日) 以前の終値から、b=(月,日) 以前の終値までの騰落率と営業日数。b が a より前なら翌年。"""
    yb = y + 1 if b < a else y
    try:
        i0, c0 = _close_on_or_before(bars, idx, date(y, *a))
        i1, c1 = _close_on_or_before(bars, idx, date(yb, *b))
    except ValueError:
        return None
    if i0 is None or i1 is None or i1 <= i0:
        return None
    return c1 / c0 - 1, i1 - i0


def _t(x: list[float], base: float) -> float | None:
    if len(x) < 3:
        return None
    sd = statistics.stdev(x)
    return round((statistics.mean(x) - base) / (sd / math.sqrt(len(x))), 2) if sd > 0 else None


def _row(key, name, claim, how, sign, samples: list[tuple], base_daily: float, kind="ret"):
    """samples: [(年, 値, 営業日数)]。値は騰落率（kind=ret）か、比べる量そのもの（kind=ratio。1が「ふだん」）。"""
    if not samples:
        return dict(key=key, name=name, claim=claim, how=how, n=0)
    years = sorted({s[0] for s in samples})
    cut = years[len(years) // 2]

    def part(ss):
        if not ss:
            return dict(n=0)
        vals = [v for _y, v, _n in ss]
        base = statistics.mean([base_daily * n for _y, _v, n in ss]) if kind == "ret" else 1.0
        avg = statistics.mean(vals)
        hit = sum((v > (base_daily * n if kind == "ret" else 1.0)) == (sign > 0) for _y, v, n in ss) / len(ss)
        f = 100 if kind == "ret" else 1
        return dict(n=len(ss), avg=round(avg * f, 3), base=round(base * f, 3), diff=round((avg - base) * f, 3),
                    hit=round(hit, 3), t=_t(vals, base), years=f"{ss[0][0]}〜{ss[-1][0]}")
    a, b, c = part(samples), part([s for s in samples if s[0] < cut]), part([s for s in samples if s[0] >= cut])
    ok = all(p.get("n") and p["diff"] * sign > 0 for p in (b, c))
    return dict(key=key, name=name, claim=claim, how=how, sign=sign, kind=kind, all=a, first=b, second=c,
                same=ok, strong=ok and (a.get("t") or 0) * sign >= 2)


def analyze(bars: list[tuple]) -> dict:
    idx = {b[0]: i for i, b in enumerate(bars)}
    ret = [None] + [bars[i][1] / bars[i - 1][1] - 1 for i in range(1, len(bars))]
    base_daily = statistics.mean(r for r in ret[1:])
    y0, y1 = int(bars[0][0][:4]) + 1, int(bars[-1][0][:4]) - 1          # 途中から・途中までの年は使わない
    rows = []

    # 月ごとの騰落率（前の月の最後の終値 → その月の最後の終値）
    month_end = {}
    for i, b in enumerate(bars):
        month_end[b[0][:7]] = i
    months = sorted(month_end)
    mret = {}
    for k in range(1, len(months)):
        i0, i1 = month_end[months[k - 1]], month_end[months[k]]
        mret[months[k]] = (bars[i1][1] / bars[i0][1] - 1, i1 - i0)

    def month_samples(m):
        return [(int(ym[:4]), v, n) for ym, (v, n) in mret.items() if int(ym[5:]) == m and y0 <= int(ym[:4]) <= y1]

    # 1. 月曜日効果：月曜の1日の騰落率
    mon = [(int(bars[i][0][:4]), ret[i], 1) for i in range(1, len(bars))
           if _d(bars[i][0]).weekday() == 0 and y0 <= int(bars[i][0][:4]) <= y1]
    rows.append(_row("monday", "月曜日効果", "月曜日は高くなりやすい", "月曜の1日の騰落率（前の営業日の終値→月曜の終値）", +1, mon, base_daily))

    # 2. 2日新甫：月の最初の営業日が2日の月の、その月の騰落率
    first_day = {}
    for b in bars:
        first_day.setdefault(b[0][:7], int(b[0][8:]))
    shin = [(int(ym[:4]), v, n) for ym, (v, n) in mret.items() if first_day.get(ym) == 2 and y0 <= int(ym[:4]) <= y1]
    rows.append(_row("shinpo", "2日新甫は荒れる", "月初の取引が2日から始まる月は安くなりやすい", "最初の営業日が2日の月の、その月の騰落率", -1, shin, base_daily))

    # 3. SQ週は荒れる：第2金曜日がある週の、1日の値動きの大きさ（ふだんの何倍か）
    absr = [abs(r) for r in ret[1:]]
    mean_abs = statistics.mean(absr)
    by_week: dict = {}
    for i in range(1, len(bars)):
        dd = _d(bars[i][0])
        by_week.setdefault(dd.isocalendar()[:2], []).append(abs(ret[i]))
    sq = []
    for ym in months:
        y, m = int(ym[:4]), int(ym[5:])
        if not y0 <= y <= y1:
            continue
        d = date(y, m, 1)
        fri = d + timedelta(days=(4 - d.weekday()) % 7 + 7)                # 第2金曜日
        w = by_week.get(fri.isocalendar()[:2])
        if w:
            sq.append((y, statistics.mean(w) / mean_abs, len(w)))
    rows.append(_row("sq", "SQ週は荒れる", "SQ（第2金曜日）がある週は値動きが大きくなりやすい",
                     "第2金曜日がある週の1日の値動きの大きさ（ふだんを1とした倍率）", +1, sq, base_daily, kind="ratio"))

    # 4. 1月効果・4月効果・10月効果
    rows.append(_row("jan", "1月効果", "1月は他の月より上がりやすい", "1月の騰落率", +1, month_samples(1), base_daily))
    # 5. 節分天井・彼岸底
    def win(a, b):
        out = []
        for y in range(y0, y1 + 1):
            w = _window(bars, idx, y, a, b)
            if w:
                out.append((y, w[0], w[1]))
        return out
    rows.append(_row("setsubun", "節分天井・彼岸底", "2月上旬から3月下旬にかけて安くなりやすい", "2/3 → 3/20 の騰落率", -1, win((2, 3), (3, 20)), base_daily))

    # 6. 二八の休み相場：2月・8月の1日の売買高（その年の平均を1とした倍率）
    vol_by_year: dict = {}
    for b in bars:
        if b[2]:
            vol_by_year.setdefault(int(b[0][:4]), []).append(b[2])
    nippachi = []
    for ym in months:
        y, m = int(ym[:4]), int(ym[5:])
        if m not in (2, 8) or not y0 <= y <= y1 or len(vol_by_year.get(y, [])) < 200:
            continue
        v = [b[2] for b in bars if b[0][:7] == ym and b[2]]
        if v:
            nippachi.append((y, statistics.mean(v) / statistics.mean(vol_by_year[y]), len(v)))
    rows.append(_row("nippachi", "二八の休み相場", "2月と8月は売買が少なくなりやすい",
                     "2月・8月の1日の売買高（その年の平均を1とした倍率。売買高がある年だけ）", -1, nippachi, base_daily, kind="ratio"))

    rows.append(_row("apr", "4月効果", "4月は他の月より上がりやすい", "4月の騰落率", +1, month_samples(4), base_daily))
    # 8・9. Sell in May（5月のハイテク相場で売れ も、日経平均では同じ見方になる）
    rows.append(_row("may", "Sell in May（5月のハイテク相場で売れ）", "5月から（10月まで）安くなりやすい",
                     "4月末 → 10月末 の騰落率", -1, win((4, 30), (10, 31)), base_daily))
    # 10. 祇園天井・天神底
    rows.append(_row("gion", "祇園天井・天神底", "7月上旬から8月下旬にかけて安くなりやすい", "7/10 → 8/25 の騰落率", -1, win((7, 10), (8, 25)), base_daily))
    # 11. 10月効果（10月に底入れ → そのあと上がる）
    rows.append(_row("oct", "10月効果", "10月に底入れしやすい（そのあと上がる）", "10月末 → 12月末 の騰落率", +1, win((10, 31), (12, 31)), base_daily))
    # 12. 掉尾の一振
    rows.append(_row("tobi", "掉尾の一振", "年末に向けて高くなりやすい", "12/15 → 12/31（年の最後の営業日）の騰落率", +1, win((12, 15), (12, 31)), base_daily))
    # 13. 大統領サイクル：米国の中間選挙の年（底入れ）・大統領選挙の前の年（上がる）
    yr = {}
    for y in range(y0, y1 + 1):
        i0, c0 = _close_on_or_before(bars, idx, date(y - 1, 12, 31))
        i1, c1 = _close_on_or_before(bars, idx, date(y, 12, 31))
        if i0 is not None and i1 is not None and i1 > i0:
            yr[y] = (c1 / c0 - 1, i1 - i0)
    mid = [(y, v, n) for y, (v, n) in yr.items() if y % 4 == 2]
    pre = [(y, v, n) for y, (v, n) in yr.items() if y % 4 == 3]
    rows.append(_row("midterm", "大統領サイクル（中間選挙の年）", "米国の中間選挙の年は安くなりやすい（底入れの年）", "中間選挙の年（2022年など）の1年の騰落率", -1, mid, base_daily))
    rows.append(_row("preelect", "大統領サイクル（選挙の前の年）", "大統領選挙に向けて高くなりやすい", "大統領選挙の前の年（2023年など）の1年の騰落率", +1, pre, base_daily))

    # 参考：曜日ごと・月ごとの平均
    wd = []
    for k, nm in enumerate("月火水木金"):
        xs = [ret[i] for i in range(1, len(bars)) if _d(bars[i][0]).weekday() == k]
        wd.append(dict(name=nm, n=len(xs), avg=round(statistics.mean(xs) * 100, 3) if xs else None,
                       up=round(sum(x > 0 for x in xs) / len(xs), 3) if xs else None))
    mt = []
    for m in range(1, 13):
        xs = [v for _y, v, _n in month_samples(m)]
        mt.append(dict(name=f"{m}月", n=len(xs), avg=round(statistics.mean(xs) * 100, 2) if xs else None,
                       up=round(sum(x > 0 for x in xs) / len(xs), 3) if xs else None))
    return dict(rows=rows, weekdays=wd, months=mt, base_daily=round(base_daily * 100, 4), years=[y0, y1])


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    try:
        bars = load(cfg.data_dir, progress)
    except Exception as e:
        return dict(title="季節性", error=f"Yahooから日経平均の日足を取れませんでした：{e}", summary=dict(n=0))
    bars, notes = clean(bars)
    if len(bars) < 2000:
        return dict(title="季節性", error=f"日足が足りません（{len(bars)}日）", summary=dict(n=0))
    progress("計算しています")
    r = analyze(bars)
    return dict(title=f"季節性・時期性のアノマリー（日経平均 {bars[0][0]}〜{bars[-1][0]}・{len(bars):,}日）",
                summary=dict(n=len(bars)), fixed=notes[:10], **r)
