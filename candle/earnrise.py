"""⑫ 決算・業績予想の修正のあと、どこまで上がるか（研究専用）。

S3 の決算（earnings.json：発表日・実績・会社予想）と5年分の日足（分割を直した値段）を使う。

先読みしないための決まり
- 発表の時刻が分からないので、発表日の「次の取引日」の寄りで買う（場中の発表でも、それより前には買わない）
- 特徴（修正率・進み具合・前年比）は、その発表とそれより前の発表だけで計算する
- 次の日の窓（寄り値÷前の日の終値）は、寄った時に分かる。窓で選ぶルールは、寄りで買う
- 銘柄：前の20日（買う日より前）の平均売買代金が1億円以上・前の日の終値100円以上。ETF は除く
- 寄りでストップ高（前の日の終値＋値幅制限の98%以上）は買えないとして外す。
  売る日がストップ安に張り付いている（高値＝安値で、ストップ安の近く）ときは売れないとして次の日へ

1) どこまで上がったか（分布）
  「上げが終わる」＝ 高値から −10% 下がった日。最長 MAX_DAYS 取引日。
  - 開示前の終値から一番高いところまで（窓もふくむ）／次の日の寄りから一番高いところまで（買って取れる分）
  - そこまでの日数・その前に寄りから一番下がった幅
  - 寄りから +5・10・20・30% に届いた割合、−5・10% まで下がった割合
  特徴の組ごと（1つ・2つの組み合わせ）に出し、ふつうの日（同じ銘柄の決算でない日）とくらべる。前半・後半も別に出す。

2) 売買ルール
  組（特徴の条件）× 買い方（寄り／その日が陽線なら引け）× 売り方（利確・損切り・両方・トレーリング・持ち続ける）
  × 1日の銘柄数。どれにも当たらなければ MAX_DAYS 取引日目の引けで売る（最後の手じまい）。
  同じ日に利確と損切りの両方に届いたら損切りが先。窓で飛び越えたら寄り値。
  費用 0.1%（0.3% も出す）。TOPIX（1306）を引いた成績（買った寄りから売った日の引けまで）。グロース（2516）も出す。
  前半で、費用0.1%・TOPIXを引いた t がいちばん大きいルールを1つ選び、後半で試す。t は買った月ごと（持つ期間が重なるので）。
"""
from __future__ import annotations

import bisect
import json
import math
from array import array
from collections import defaultdict
from pathlib import Path

NAN = float("nan")
MIN_TV = 1e8
MIN_PX = 100
MAX_DAYS = 120
END = 0.10                    # 高値から −10% で上げが終わり
COSTS = (0.1, 0.3)
LOT = 100_000
MIN_FIRST = 40
INDEXES = ("1306", "2516")
UPS = (5, 10, 20, 30)
DOWNS = (5, 10)

BANDS = {
    "rev": ("会社予想（営業利益）の修正率", [(None, -0.10, "−10%以下"), (-0.10, -0.001, "−10〜0%"), (-0.001, 0.001, "変えず"),
                                     (0.001, 0.10, "0〜+10%"), (0.10, 0.30, "+10〜30%"), (0.30, None, "+30%以上")]),
    "prog": ("営業利益の進み具合（ふつうを1として）", [(None, 0.8, "0.8未満"), (0.8, 1.2, "0.8〜1.2"), (1.2, 1.5, "1.2〜1.5"), (1.5, None, "1.5以上")]),
    "yoy": ("営業利益の前年同期比", [(None, -0.2, "−20%以下"), (-0.2, 0, "−20〜0%"), (0, 0.3, "0〜+30%"), (0.3, 1.0, "+30〜100%"), (1.0, None, "+100%以上")]),
    "gap": ("次の日の窓", [(None, -0.03, "−3%以下"), (-0.03, 0.03, "−3〜+3%"), (0.03, 0.07, "+3〜7%"), (0.07, 0.15, "+7〜15%"), (0.15, None, "+15%以上")]),
    "run": ("発表前の20日の上げ下げ", [(None, -0.1, "−10%以下"), (-0.1, 0.1, "−10〜+10%"), (0.1, None, "+10%以上")]),
    "size": ("前の20日の平均売買代金", [(None, 5e8, "1〜5億円"), (5e8, 3e9, "5〜30億円"), (3e9, None, "30億円以上")]),
}
PAIRS = (("rev", "gap"), ("rev", "size"), ("rev", "run"), ("prog", "gap"), ("yoy", "gap"), ("gap", "size"), ("gap", "run"))
EXITS = ([(f"tp{tp}_sl{sl}", tp, sl, None) for tp in (5, 10, 20, 30) for sl in (5, 10, 15)]
         + [(f"tp{tp}", tp, None, None) for tp in (5, 10, 20, 30)]
         + [(f"sl{sl}", None, sl, None) for sl in (5, 10, 15)]
         + [("trail10", None, None, 10), ("trail20", None, None, 20), ("tp30_trail10", 30, None, 10),
            ("sl10_trail20", None, 10, 20), ("hold", None, None, None)])
ENTRIES = (("open", "次の日の寄りで買う"), ("green", "次の日が陽線（引け＞寄り）なら引けで買う"))
NS = (3, 0)                   # 0 は全部


def exit_name(k: str) -> str:
    for name, tp, sl, tr in EXITS:
        if name == k:
            p = []
            if tp:
                p.append(f"+{tp}%で利確")
            if sl:
                p.append(f"−{sl}%で損切り")
            if tr:
                p.append(f"高値から−{tr}%で売る")
            return "・".join(p) if p else f"持ち続ける（{MAX_DAYS}日目の引け）"
    return k


def band_of(key: str, v):
    if v is None or v != v:
        return None
    for lo, hi, name in BANDS[key][1]:
        if (lo is None or v >= lo) and (hi is None or v < hi):
            return name
    return None


def _ok(x) -> bool:
    return x == x and x > 0


_LIM = None


def _limit(pc: float) -> float:
    global _LIM
    if _LIM is None:
        from .mine import limit_of
        _LIM = limit_of
    return _LIM(pc)


def _stuck_low(o, h, l, c, j) -> bool:
    """j の日がストップ安に張り付き（高値＝安値で、前の日の終値から値幅制限の98%以上下）。売れない。"""
    if h[j] != l[j] or j < 1 or not _ok(c[j - 1]):
        return False
    return l[j] <= c[j - 1] - _limit(c[j - 1]) * 0.98


def rise(o, h, l, c, i0: int, base: float, n: int):
    """i0 の日から見て、上げが終わる（高値から −END）までの (一番高い値, その日の番号, その前の一番安い値, 終わった日)。"""
    peak, pj, low_before = -1.0, None, None
    lo = math.inf
    for j in range(i0, min(n, i0 + MAX_DAYS)):
        if not _ok(h[j]):
            continue
        if h[j] > peak:
            peak, pj, low_before = h[j], j, lo
        lo = min(lo, l[j])
        if l[j] <= peak * (1 - END):
            return peak, pj, low_before if low_before != math.inf else None, j
    return (peak, pj, low_before if low_before != math.inf else None, None) if pj is not None else None


def simulate(o, h, l, c, i0: int, entry: float, first_full: bool, tp, sl, tr, n: int):
    """i0 の日に entry で買ってから。first_full=True なら i0 の日の値動きも使う（寄りで買ったとき）。
    戻り値 (売った日の番号, 売値, 理由)。データが足りなければ None。"""
    peak = entry
    start = i0 if first_full else i0 + 1
    last = min(n, i0 + MAX_DAYS)
    for j in range(start, last):
        if not (_ok(o[j]) and _ok(h[j]) and _ok(l[j]) and _ok(c[j])):
            continue
        if _stuck_low(o, h, l, c, j):
            continue
        stops = []
        if sl:
            stops.append((entry * (1 - sl / 100), "損切り"))
        if tr:
            stops.append((peak * (1 - tr / 100), "トレーリング"))
        stop, sw = max(stops) if stops else (None, "")
        tgt = entry * (1 + tp / 100) if tp else None
        if j > i0:
            if stop is not None and o[j] <= stop:
                return j, o[j], sw
            if tgt is not None and o[j] >= tgt:
                return j, o[j], "利確"
        if stop is not None and l[j] <= stop:
            return j, stop, sw
        if tgt is not None and h[j] >= tgt:
            return j, tgt, "利確"
        peak = max(peak, h[j])
    j = last - 1
    if j < start or last - i0 < MAX_DAYS:
        return None                           # 最後の日まで来ていない（まだ持っている）。売買には使わない
    while j > start and not _ok(c[j]):
        j -= 1
    return (j, c[j], f"{MAX_DAYS}日目の引け") if _ok(c[j]) else None


def events_of(rows: list, cal: list[str]) -> list[dict]:
    """1銘柄の決算の一覧から、発表ごとの特徴。i は発表の次の取引日、k は発表日より前の最後の取引日。"""
    from .fundamental import _num
    rows = sorted((r for r in rows if isinstance(r, dict) and r.get("disclosed_date")), key=lambda r: r["disclosed_date"])
    out, prev_fc, by_type = [], {}, {}
    for r in rows:
        d = str(r["disclosed_date"])[:10]
        i = bisect.bisect_right(cal, d)
        k = bisect.bisect_left(cal, d) - 1
        fy = str(r.get("current_fiscal_year_end_date") or "")[:10]
        typ = str(r.get("type_of_current_period") or "")
        op, fc = _num(r.get("operating_profit")), _num(r.get("forecast_operating_profit"))
        f = {}
        old = prev_fc.get(fy)
        if fc is not None and old is not None and old > 0:
            f["rev"] = fc / old - 1
        if op is not None and fc and fc > 0 and typ in ("1Q", "2Q", "3Q"):
            f["prog"] = (op / fc) / (int(typ[0]) / 4)
        last = by_type.get(typ)
        if op is not None and last and last[1] and last[1] > 0 and last[0] < fy:
            f["yoy"] = op / last[1] - 1
        if fc is not None:
            prev_fc[fy] = fc
        if op is not None:
            by_type[typ] = (fy, op)
        if 0 <= k < i < len(cal):
            out.append(dict(i=i, k=k, day=cal[i], disclosed=d, f=f))
    return out


def _avg(t, i, k=20):
    xs = [t[j] for j in range(max(0, i - k), i) if t[j] == t[j]]
    return sum(xs) / len(xs) if len(xs) >= k // 2 else None


def _q(xs, p):
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * len(xs)))]


def dist(evs: list[dict]) -> dict:
    """どこまで上がったかの分布（% で）。"""
    n = len(evs)
    if not n:
        return dict(n=0)
    buy = [e for e in evs if e.get("po") is not None]
    po = [e["po"] for e in buy]
    pb = [e["pb"] for e in evs if e.get("pb") is not None]
    dd = [e["dd"] for e in buy if e.get("dd") is not None]
    days = [e["pd"] for e in buy if e.get("pd") is not None]
    r = lambda v: None if v is None else round(v * 100, 1)
    out = dict(n=n, nb=len(buy),
               base_med=r(_q(pb, .5)), base_p75=r(_q(pb, .75)),
               med=r(_q(po, .5)), p25=r(_q(po, .25)), p75=r(_q(po, .75)), p90=r(_q(po, .9)),
               days=_q(days, .5), dd_med=r(_q(dd, .5)),
               gap=r(_q([e["f"]["gap"] for e in evs if e["f"].get("gap") is not None], .5)))
    for u in UPS:
        out[f"up{u}"] = round(sum(1 for x in po if x >= u / 100) / len(po) * 100) if po else None
    for d in DOWNS:
        out[f"dn{d}"] = round(sum(1 for x in dd if x <= -d / 100) / len(dd) * 100) if dd else None
    return out


def groups_of(e: dict) -> list[str]:
    """その発表が入る組の名前（全部・1つの特徴・2つの特徴）。"""
    bs = {k: band_of(k, e["f"].get(k)) for k in BANDS}
    out = ["全部の決算"]
    for k in BANDS:
        if bs[k]:
            out.append(f"{BANDS[k][0]}：{bs[k]}")
    for a, b in PAIRS:
        if bs[a] and bs[b]:
            out.append(f"{BANDS[a][0]}：{bs[a]}／{BANDS[b][0]}：{bs[b]}")
    return out


def _tstat(xs):
    n = len(xs)
    if n < 2:
        return None
    m = sum(xs) / n
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1))
    return round(m / (sd / math.sqrt(n)), 2) if sd > 0 else None


def _stat(trades: list, key: str = "r") -> dict:
    """trades: [(月, 値)]。t は月ごとの平均で。"""
    xs = [v[key] for v in trades if v.get(key) is not None]
    if not xs:
        return dict(trades=0)
    by = defaultdict(list)
    for v in trades:
        if v.get(key) is not None:
            by[v["m"]].append(v[key])
    ms = [sum(a) / len(a) for a in by.values()]
    return dict(trades=len(xs), months=len(ms), avg=round(sum(xs) / len(xs) * 100, 2), t=_tstat(ms),
                win=round(sum(1 for x in xs if x > 0) / len(xs) * 100))


def money(trades: list, cal: list[str]) -> dict:
    """1銘柄10万円で。売った日に損益が出たとする。"""
    if not trades:
        return dict(total=0, max_dd=0, max_open=0, capital=0, yearly={})
    pnl = defaultdict(float)
    for v in trades:
        pnl[v["xd"]] += v["r"] * LOT
    eq = peak = dd = 0.0
    for d in sorted(pnl):
        eq += pnl[d]
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    ev = []
    for v in trades:
        ev.append((v["ed"], 1))
        ev.append((v["xd"], -1))
    cur = mx = 0
    for _d, x in sorted(ev, key=lambda z: (z[0], -z[1])):
        cur += x
        mx = max(mx, cur)
    yearly = defaultdict(float)
    for d, v in pnl.items():
        yearly[d[:4]] += v
    return dict(total=round(eq), max_dd=round(dd), max_open=mx, capital=mx * LOT,
                yearly={y: round(v) for y, v in sorted(yearly.items())})


def load(data_dir, progress, step: int = 1):
    """(暦, {銘柄: (o,h,l,c,t)}, {指数: (o,c)}, 直した内容の数, 決算のフォルダ)。"""
    from . import turtle
    from .fundamental import sync_files
    from .s3lab import _is_etf
    d = turtle.sync_s3_daily(data_dir, progress)
    folder = sync_files(data_dir, progress)

    def read(s):
        try:
            return turtle.parse_csv_tv((d / f"{s}.csv").read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            return [], {}
    cal = set()
    for s in [turtle.BENCH] + list(turtle.LARGE[:5]):
        cal.update(b[0] for b in read(s)[0])
    cal = sorted(cal)
    idx = {x: i for i, x in enumerate(cal)}
    n = len(cal)

    def arrays(bars, tv):
        o, h, l, c, t = (array("d", [NAN]) * n for _ in range(5))
        for b in bars:
            i = idx.get(b[0])
            if i is not None:
                o[i], h[i], l[i], c[i] = b[1], b[2], b[3], b[4]
                t[i] = tv.get(b[0], NAN)
        return o, h, l, c, t
    ix = {}
    for s in INDEXES + (turtle.BENCH,):
        bars, tv = read(s)
        if bars:
            o, h, l, c, t = arrays(turtle.clean(bars)[0], tv)
            ix[s] = (o, c)
    names = sorted(x.stem for x in d.glob("*.csv") if not _is_etf(x.stem))
    names = [s for s in names if (folder / s / "earnings.json").exists()][::step]
    return cal, names, ix, read, arrays, folder


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    from . import turtle
    title = "⑫ 決算・業績予想の修正のあと、どこまで上がるか"
    quick = bool(p.get("quick"))
    try:
        cal, names, ix, read, arrays, folder = load(cfg.data_dir, progress, 3 if quick else 1)
    except Exception as e:
        return dict(title=title, error=f"S3から日足・決算を取れませんでした：{e}")
    if not names:
        return dict(title=title, error="決算のファイルが1つも読めませんでした")
    if "1306" not in ix:
        return dict(title=title, error="TOPIX（1306）の日足がありません")
    res = compute(cal, names, ix, read, arrays, folder, progress)
    res.update(title=title + ("（速い版：3銘柄に1つ）" if quick else ""), quick=quick)
    return res


def compute(cal, names, ix, read, arrays, folder, progress=lambda m: None) -> dict:
    from . import turtle
    n = len(cal)
    evs, base_samples, fixed = [], [], 0
    ex_keys = [(en, *x) for en, _ in ENTRIES for x in EXITS]
    stuck_open = 0
    for jn, s in enumerate(names, 1):
        if jn % 200 == 0:
            progress(f"日足と決算を読んでいます {jn}/{len(names)}")
        bars, tv = read(s)
        if len(bars) < 60:
            continue
        bars, notes = turtle.clean(bars)
        fixed += bool(notes)
        o, h, l, c, t = arrays(bars, tv)
        try:
            er = json.loads((folder / s / "earnings.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        evd = set()
        for ev in events_of(er if isinstance(er, list) else [], cal):
            i, k = ev["i"], ev["k"]
            if i < 21 or not (_ok(o[i]) and _ok(c[i - 1]) and _ok(c[k])) or c[i - 1] < MIN_PX:
                continue
            tv20 = _avg(t, i)
            if not tv20 or tv20 < MIN_TV:
                continue
            k20 = k - 20
            ev["f"].update(gap=o[i] / c[i - 1] - 1, size=tv20,
                           run=c[k] / c[k20] - 1 if k20 >= 0 and _ok(c[k20]) else None)
            ev.update(symbol=s, m=cal[i][:7])
            evd.add(i)
            # どこまで上がったか
            rb = rise(o, h, l, c, k + 1, c[k], n)
            if rb:
                ev["pb"] = rb[0] / c[k] - 1
            limit_up = o[i] >= c[i - 1] + _limit(c[i - 1]) * 0.98
            ev["late"] = i + MAX_DAYS > n             # 最後の日まで MAX_DAYS 日ない（売買のルールには使わない）
            ev["stuck"] = limit_up
            if limit_up:
                stuck_open += 1
            else:
                ro = rise(o, h, l, c, i, o[i], n)
                if ro:
                    ev["po"] = ro[0] / o[i] - 1
                    ev["pd"] = ro[1] - i
                    ev["dd"] = (min(ro[2], l[ro[1]]) if ro[2] is not None else l[ro[1]]) / o[i] - 1
                    ev["dd"] = min(ev["dd"], 0)
                # 売買（買い方 × 売り方）。最後まで見られる発表だけ（途中で持ったままのものを落とすと甘くなるため）
                res = {}
                if ev["late"]:
                    ex_iter = ()
                else:
                    ex_iter = ex_keys
                for en, name, tp, sl, tr in ex_iter:
                    if en == "open":
                        e, full, ed = o[i], True, i
                    else:
                        if not (_ok(c[i]) and c[i] > o[i]) or c[i] >= c[i - 1] + _limit(c[i - 1]) * 0.98:
                            continue
                        e, full, ed = c[i], False, i
                    r = simulate(o, h, l, c, ed, e, full, tp, sl, tr, n)
                    if r is None:
                        continue
                    xj, xp, why = r
                    ret = xp / e - 1
                    hs = {}
                    for sx in INDEXES:
                        if sx in ix:
                            io, ic = ix[sx]
                            ie = io[i] if en == "open" else ic[i]
                            if _ok(ie) and _ok(ic[xj]):
                                hs[sx] = ic[xj] / ie - 1
                    res[(en, name)] = (ret, hs.get("1306"), hs.get("2516"), xj, why)
                ev["res"] = res
            evs.append(ev)
        # ふつうの日（決算の前後5日でない日）を10日に1日
        for i in range(25, n - 1, 10):
            if any(abs(i - x) <= 5 for x in evd) or not (_ok(o[i]) and _ok(c[i - 1])) or c[i - 1] < MIN_PX:
                continue
            tv20 = _avg(t, i)
            if not tv20 or tv20 < MIN_TV:
                continue
            ro = rise(o, h, l, c, i, o[i], n)
            if ro:
                dd = min((min(ro[2], l[ro[1]]) if ro[2] is not None else l[ro[1]]) / o[i] - 1, 0)
                base_samples.append(dict(f=dict(gap=o[i] / c[i - 1] - 1), po=ro[0] / o[i] - 1, pd=ro[1] - i, dd=dd,
                                         pb=None, m=cal[i][:7]))
    if not evs:
        return dict(error="使える決算がありませんでした")
    days_sorted = sorted(e["i"] for e in evs)
    mid_i = days_sorted[len(days_sorted) // 2]
    mid = cal[mid_i]
    first = lambda e: e["i"] < mid_i
    progress(f"まとめています（決算 {len(evs)}件）")

    # 1) 分布
    by = defaultdict(list)
    for e in evs:
        for g in groups_of(e):
            by[g].append(e)
    table = []
    for g, es in by.items():
        if len(es) < 30:
            continue
        d = dist(es)
        d1, d2 = dist([e for e in es if first(e)]), dist([e for e in es if not first(e)])
        table.append(dict(group=g, all=d, first=dict(med=d1.get("med"), up10=d1.get("up10"), n=d1.get("nb")),
                          second=dict(med=d2.get("med"), up10=d2.get("up10"), n=d2.get("nb"))))
    table.sort(key=lambda x: -(x["all"].get("med") or -99))
    base = dist(base_samples)

    # 2) 売買ルール
    rules = []
    gnames = [g for g, es in by.items() if len(es) >= MIN_FIRST]
    c0 = COSTS[0] / 100
    for g in gnames:
        es = [e for e in by[g] if e.get("res")]
        if len(es) < MIN_FIRST:
            continue
        for en, _ in ENTRIES:
            k0 = (en, EXITS[0][0])
            ese = [e for e in es if k0 in e["res"]]
            for nn in NS:
                sub = _top(ese, nn)
                f1 = [e for e in sub if e["i"] < mid_i]
                if len(f1) < MIN_FIRST:
                    continue
                for name, *_x in EXITS:
                    by_m = defaultdict(list)
                    for e in f1:
                        x = e["res"].get((en, name))
                        if x is not None and x[1] is not None:
                            by_m[e["m"]].append(x[0] - x[1] - c0)
                    ms = [sum(a) / len(a) for a in by_m.values()]
                    rules.append(dict(group=g, entry=en, exit=name, n=nn, t1=_tstat(ms)))
    if not rules:
        return dict(error="前半で回数の足りるルールがありませんでした", n_events=len(evs))
    rules.sort(key=lambda r: -(r["t1"] if r["t1"] is not None else -99))
    n_pass = sum(1 for r in rules if (r["t1"] or 0) >= 2)

    def detail(r):
        tr = r.get("trades") or _trades([e for e in by[r["group"]] if e.get("res")], r["entry"], r["exit"], r["n"], cal)
        r["trades"] = tr
        f1 = [v for v in tr if v["i"] < mid_i]
        f2 = [v for v in tr if v["i"] >= mid_i]
        out = dict(group=r["group"], entry=r["entry"], entry_name=dict(ENTRIES)[r["entry"]], exit=r["exit"],
                   exit_name=exit_name(r["exit"]), n=r["n"], costs={})
        for cst in COSTS:
            cc = cst / 100
            adj = lambda vs: [dict(v, r=v["r"] - cc, h1=None if v["h1"] is None else v["h1"] - cc,
                                   h2=None if v["h2"] is None else v["h2"] - cc) for v in vs]
            a1, a2 = adj(f1), adj(f2)
            out["costs"][str(cst)] = {k: dict(first=_stat(a1, k), second=_stat(a2, k)) for k in ("r", "h1", "h2")}
        c0 = COSTS[0] / 100
        a2 = [dict(v, r=v["r"] - c0) for v in f2]
        out["money2"] = money(a2, cal)
        out["money"] = money([dict(v, r=v["r"] - c0) for v in tr], cal)
        cnt = defaultdict(int)
        for v in tr:
            cnt[v["why"]] += 1
        out["why"] = dict(cnt)
        out["hold_days"] = _q([v["hold"] for v in tr], .5)
        return out
    best = detail(rules[0])
    best["log"] = [dict(symbol=v["symbol"], disclosed=v["disclosed"], entry_day=v["ed"], exit_day=v["xd"], why=v["why"],
                        ret=round(v["r"] * 100, 2), gap=None if v["gap"] is None else round(v["gap"] * 100, 1))
                   for v in sorted(rules[0]["trades"], key=lambda v: v["ed"])]
    top = [detail(r) for r in rules[:30]]
    # 売り方ごと（いちばん良い組・買い方・銘柄数のまま）
    by_exit = []
    for name, *_x in EXITS:
        r = next((x for x in rules if x["group"] == rules[0]["group"] and x["entry"] == rules[0]["entry"]
                  and x["n"] == rules[0]["n"] and x["exit"] == name), None)
        if r:
            d = detail(r)
            by_exit.append(dict(exit=name, exit_name=d["exit_name"], c=d["costs"][str(COSTS[0])]))
    by_n = []
    for nn in NS:
        r = next((x for x in rules if x["group"] == rules[0]["group"] and x["entry"] == rules[0]["entry"]
                  and x["exit"] == rules[0]["exit"] and x["n"] == nn), None)
        if r:
            by_n.append(dict(n=nn, c=detail(r)["costs"][str(COSTS[0])]))
    return dict(n_events=len(evs), n_stocks=len(names), stuck_open=stuck_open, fixed=fixed,
                half=[cal[days_sorted[0]], mid, cal[days_sorted[-1]]], base=base, table=table,
                n_rules=len(rules), n_pass=n_pass, best=best, top=top, by_exit=by_exit, by_n=by_n,
                pick="前半で、費用0.1%・TOPIXを引いた t（買った月ごと）がいちばん大きいルール",
                bands={k: dict(name=v[0], bands=[b[2] for b in v[1]]) for k, v in BANDS.items()})


def _key(e):
    f = e["f"]
    return (f.get("rev") if f.get("rev") is not None else -9, f.get("yoy") if f.get("yoy") is not None else -9)


def _top(es, nn):
    """同じ日に買う株を、修正率（無ければ前年比）の大きい順に nn 銘柄。nn=0 は全部。"""
    if not nn:
        return es
    by = defaultdict(list)
    for e in es:
        by[e["i"]].append(e)
    return [e for vs in by.values() for e in sorted(vs, key=_key, reverse=True)[:nn]]


def _trades(es, en, name, nn, cal):
    """組の発表から、その買い方・売り方の売買。nn>0 なら同じ日に買う株を修正率（無ければ前年比）の大きい順に nn 銘柄。"""
    rows = []
    for e in _top([e for e in es if (en, EXITS[0][0]) in e["res"]], nn):
        x = e["res"].get((en, name))
        if x is None:
            continue
        ret, h1, h2, xj, why = x
        rows.append(dict(i=e["i"], m=e["m"], symbol=e["symbol"], disclosed=e["disclosed"], ed=cal[e["i"]], xd=cal[xj],
                         hold=xj - e["i"], r=ret, h1=None if h1 is None else ret - h1, h2=None if h2 is None else ret - h2,
                         why=why, gap=e["f"].get("gap")))
    return rows
