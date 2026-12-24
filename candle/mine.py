"""小さな偏りさがし（研究専用）：ルネサンス式。勝率51〜55%くらいの小さな偏りを何百種類も見つけて、全部まとめて回したら期待値はどうか。

パターン ＝ 特徴（20種類）× 上位2割／下位2割 × 時刻（30分ごと9つ）× 持つ時間（30分・引けまで）× 向き（買い・売り）
  × 相場（全部・日経が寄りから上げ／下げ・隠れマルコフの落ち着いた／荒れた・前の夜の日経先物が上げ／下げ・
    SQの週・月末・月初・ゴトー日・月曜・金曜・FOMCの次の日・雇用統計の次の日）
  × 市場の上げ下げ（そのまま／引いて＝同じ金額で全銘柄の平均を売っておく）→ 約50,000 パターン
- 特徴：分足から9種類（直前の値動き・出来高・VWAP など）＋ 日足（5日・20日の値動き・25日平均・1年の高値）
  ＋ 決算（3日以内に発表した株の営業利益の前年比）＋ 信用残（買い残の重さ・信用倍率）
  ＋ 時価総額・空売り比率（売買内訳）・同じ業種の平均とくらべた値動き。どれも、その時点で分かっている値だけ
- 相場の条件には、隠れマルコフで推定した状態も入れる（シモンズのやり方の①②を③につなぐ）
- 先物は、S3 に2026年6月の分しか無いので、Yahoo の CME 日経先物（日足・約10年）で「前の夜」の動きを使う

1. 銘柄は「前の日の売買代金が3億円以上の全銘柄」（S3 の全銘柄の分足から。その日に動いた銘柄を後から選ばない）
2. 各時刻で、その時刻までの1分足だけから特徴を計算し、銘柄の中で上位2割・下位2割に分ける
3. 前半の日だけで「費用を引いても1回の平均がプラス・勝率51%以上・日ごとにまとめた t が2以上・50回以上」のパターンを選ぶ
4. 選んだパターンを全部まとめて後半にそのまま回す（後半が本当の試し）。期待値（1回・1日・1年の円）で見る

注意
- その日に取引の無かった銘柄は使えない（使えた割合を出す）
- 同じ銘柄・同じ時刻に、いくつものパターンが重なることがある（そのまま1回ずつ数える。重なりの割合も出す）
"""
from __future__ import annotations

import csv
import gc
import gzip
import json
import math
import time
import os

from .s3lab import INDEX_PROXY, _is_etf, available_days, minute_day, s3_dir

VERSION = 10
MIN_VALUE = 3e8          # 前の日の売買代金が3億円以上の全銘柄（ETF は除く）
CAPITAL = 1_000_000
TIMES = [9 * 60 + 30, 10 * 60, 10 * 60 + 30, 11 * 60, 12 * 60 + 30, 13 * 60, 13 * 60 + 30, 14 * 60, 14 * 60 + 30]
FEATURES = (("r5", "直前5分の値動き"), ("r30", "直前30分の値動き"), ("r60", "直前60分の値動き"), ("ropen", "寄り付きからの値動き"),
            ("gap", "朝の窓（前の日の引けから寄り付き）"), ("act", "直前30分の出来高の多さ（その日の平均とくらべて）"),
            ("pos", "その日の高値・安値の中の位置"), ("vwap", "VWAPからの離れ"),
            ("vola", "直前30分の値動きの荒さ"),
            # 日足・決算・信用残（前の日までに分かっている値）
            ("d5", "前の日までの5日の値動き"), ("d20", "前の日までの20日の値動き"), ("ma25", "25日平均からの離れ"),
            ("hi52", "1年の高値からの離れ"), ("esurp", "決算（3日以内に発表）の営業利益の前年比"),
            ("mlong", "信用買い残の重さ（1日の出来高の何日分）"), ("mratio", "信用倍率（買い残÷売り残）"),
            # 銘柄の情報（stats.json・supply.json）と、同じ業種とのくらべ
            ("size", "時価総額"), ("short", "空売り比率（売買内訳）"),
            ("srel30", "直前30分の値動き（同じ業種の平均とくらべて）"), ("sropen", "寄り付きからの値動き（同じ業種の平均とくらべて）"))
BUCKETS = (("hi", "上位2割"), ("lo", "下位2割"))
HOLDS = (("f30", "30分持つ"), ("fc", "引けまで持つ"))
MKTS = (("all", ""), ("up", "日経が寄りから上げている日"), ("dn", "日経が寄りから下げている日"),
        ("calm", "隠れマルコフで「落ち着いた相場」のとき"), ("rough", "隠れマルコフで「荒れた相場」のとき"),
        ("nup", "前の夜に日経先物（CME）が0.5%以上上げた日"), ("ndn", "前の夜に日経先物（CME）が0.5%以上下げた日"))
NIGHT_LINE = 0.005
MKTS += (("sqweek", "SQの週"), ("mend", "月末の最後の取引日"), ("mstart", "月初の最初の取引日"), ("gotobi", "5・10日（ゴトー日）"),
         ("mon", "月曜日"), ("fri", "金曜日"), ("fomc", "アメリカの金利の発表（FOMC）の次の取引日"),
         ("nfp", "アメリカの雇用統計（毎月だいたい第1金曜）の次の取引日"))
# FOMC の結果の発表日（アメリカの日付。発表は日本の翌朝なので、次の取引日に効く）
FOMC = ("2024-07-31", "2024-09-18", "2024-11-07", "2024-12-18", "2025-01-29", "2025-03-19", "2025-05-07", "2025-06-18",
        "2025-07-30", "2025-09-17", "2025-10-29", "2025-12-10", "2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17",
        "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09")


def calendar_tags(days: list[str]) -> dict:
    """{日付: [カレンダーの条件]}。日付だけで決まる（先読みにならない）。"""
    import bisect
    from datetime import date
    from .macro import calendar
    out = {d: [] for d in days}
    for d in days:
        c = calendar(d, days)
        x = date.fromisoformat(d)
        for k, tag in (("cal_sqweek", "sqweek"), ("cal_monthend", "mend"), ("cal_monthstart", "mstart"), ("cal_gotobi", "gotobi"),
                       ("cal_monday", "mon"), ("cal_friday", "fri")):
            if c.get(k):
                out[d].append(tag)
    for ev, tag in ([(f, "fomc") for f in FOMC] +
                    [(d, "nfp") for d in days if date.fromisoformat(d).weekday() == 4 and int(d[8:]) <= 7]):
        i = bisect.bisect_right(days, ev)              # その日より後の最初の取引日
        if i < len(days):
            out[days[i]].append(tag)
    return out
SIDES = ((1, "買い"), (-1, "売り"))
MIN_N = 50
MKT_LINE = 0.003            # 日経（1321）が寄りから ±0.3% 以上で「上げ」「下げ」


def _hm(m: int) -> str:
    return f"{m // 60}:{m % 60:02d}"


def read_day(data_dir, day: str, want: set) -> dict:
    """保存した1分足から {銘柄: {分: (始値, 終値, 出来高)}}。"""
    path = s3_dir(data_dir) / "minute" / f"{day}.csv.gz"
    if not path.exists():
        minute_day(data_dir, day, 1)
    out: dict = {}
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        rd = csv.reader(f)
        head = next(rd)
        ic, it, io, icl, iv = (head.index(k) for k in ("Code", "Time", "O", "C", "Vo"))
        for r in rd:
            code = r[ic]
            if code not in want:
                continue
            try:
                m = int(r[it][:2]) * 60 + int(r[it][3:5])
                out.setdefault(code, {})[m] = (float(r[io]), float(r[icl]), float(r[iv]))
            except (ValueError, IndexError):
                continue
    return out


def _ago(t: int, n: int) -> int:
    """t 分から、場の時間で n 分前の時刻（昼休み 11:30〜12:30 をとばす）。"""
    x = t - n
    if t >= 750 and x < 750:
        x -= 60
    return x


# 値幅制限（前の日の終値ごとの、1日に動ける幅）。これを大きく超える値は、データのまちがい
_LIMITS = ((100, 30), (200, 50), (500, 80), (700, 100), (1000, 150), (1500, 300), (2000, 400), (3000, 500), (5000, 700),
           (7000, 1000), (10000, 1500), (15000, 3000), (20000, 4000), (30000, 5000), (50000, 7000), (70000, 10000),
           (100000, 15000), (150000, 30000), (200000, 40000), (300000, 50000), (500000, 70000), (700000, 100000),
           (1000000, 150000))


def limit_of(px: float) -> float:
    for top, w in _LIMITS:
        if px < top:
            return w
    return px * 0.15


def bad_bars(bars: dict, prev_close=None) -> bool:
    """その日の分足に、ありえない値があるか。前の日の終値が分かれば、値幅制限（少し余裕をみて1.1倍）の外の値。
    分からない（分割などでずれている）ときは、その日の高値と安値の差が、値幅制限の2倍より大きいか。"""
    ps = [b[1] for b in bars.values()] + [b[0] for b in bars.values() if b[0] > 0]
    if not ps or min(ps) <= 0:
        return True
    lo, hi = min(ps), max(ps)
    op = bars[min(bars)][0] or bars[min(bars)][1]
    if prev_close and prev_close > 0 and abs(op - prev_close) <= limit_of(prev_close) * 1.1:
        w = limit_of(prev_close) * 1.1
        return lo < prev_close - w or hi > prev_close + w
    return hi - lo > 2 * limit_of(lo) * 1.1


def _at(mins: list, bars: dict, t: int):
    """t 分ちょうどまでの最後の終値（無ければ None）。mins は並べた分。"""
    lo, hi = 0, len(mins)
    while lo < hi:
        mid = (lo + hi) // 2
        if mins[mid] <= t:
            lo = mid + 1
        else:
            hi = mid
    return bars[mins[lo - 1]][1] if lo else None


def features(bars: dict, t: int, prev_close, mkt30) -> dict | None:
    """t 分の時点で分かっている特徴。t の分足が終わった時点（t 分ちょうど）までだけを使う。"""
    mins = sorted(m for m in bars if m < t)
    if len(mins) < 20:
        return None
    c = bars[mins[-1]][1]
    op = bars[mins[0]][0] or bars[mins[0]][1]
    if c <= 0 or op <= 0:
        return None
    f = {}
    for key, back in (("r5", 5), ("r30", 30), ("r60", 60)):
        p = _at(mins, bars, _ago(t, back) - 1)          # 場の時間で back 分前（昼休みをとばす）
        f[key] = c / p - 1 if p and p > 0 and _ago(t, back) > mins[0] else None
    f["ropen"] = c / op - 1
    g = op / prev_close - 1 if prev_close else None
    # 前の日の終値が分割などでずれているとき（値幅制限より大きい窓）は使わない
    f["gap"] = g if g is not None and abs(op - prev_close) <= limit_of(prev_close) * 1.05 else None
    vol_all = sum(bars[m][2] for m in mins)
    vol30 = sum(bars[m][2] for m in mins if m >= _ago(t, 30))
    span = max(1, len(mins))
    f["act"] = vol30 / (vol_all / span * 30) if vol_all > 0 else None
    closes = [bars[m][1] for m in mins]
    hi, lo = max(closes), min(closes)
    f["pos"] = (c - lo) / (hi - lo) if hi > lo else None
    val = sum(bars[m][1] * bars[m][2] for m in mins)
    f["vwap"] = c / (val / vol_all) - 1 if vol_all > 0 else None
    last = [bars[m][1] for m in mins if m >= _ago(t, 30)]
    rs = [last[i] / last[i - 1] - 1 for i in range(1, len(last)) if last[i - 1] > 0]
    if len(rs) >= 10:
        mu = sum(rs) / len(rs)
        f["vola"] = math.sqrt(sum((x - mu) ** 2 for x in rs) / len(rs))
    else:
        f["vola"] = None
    return f


def day_patterns(data: dict, prev_close: dict, universe: list, hstate: dict | None = None,
                 dfeat: dict | None = None, night: str | None = None, cals: list | None = None,
                 diag: dict | None = None) -> dict:
    """1日分。{パターンの番号（向きなし）: [回数, 合計, 上がった回数, 動かなかった回数]}（買いの向き・費用を引く前）。
    売りは、合計の符号を逆にして、上がった回数のかわりに下がった回数を使う（保存を半分にするため）。"""
    out: dict = {}
    diag = diag if diag is not None else {}
    bad = {c for c in universe if data.get(c) and bad_bars(data[c], prev_close.get(c))}      # ありえない値のある銘柄は、その日は使わない
    diag["bad"] = sorted(bad)
    big = diag.setdefault("big", [])
    idx = data.get(INDEX_PROXY) or {}
    imins = sorted(idx)
    i_open = idx[imins[0]][0] if imins else None
    for t in TIMES:
        ic = _at(imins, idx, t - 1) if imins else None
        mkt = None
        if ic and i_open:
            r = ic / i_open - 1
            mkt = "up" if r >= MKT_LINE else "dn" if r <= -MKT_LINE else None
        p30 = _at(imins, idx, _ago(t, 30) - 1) if imins else None
        mkt30 = ic / p30 - 1 if ic and p30 else None
        rows = []
        for code in universe:
            bars = data.get(code)
            if not bars or code in bad:
                continue
            f = features(bars, t, prev_close.get(code), mkt30)
            if f is None:
                continue
            if dfeat and code in dfeat:
                f.update(dfeat[code])
            mins = sorted(bars)
            # 買う値段：t 分の足の始値（特徴に使った最後の値段そのものでは買えないので、次の値段で）
            nxt = [m for m in mins if m >= t][:1]
            c = bars[nxt[0]][0] if nxt and nxt[0] <= t + 2 else None
            later = _at(mins, bars, t + 29)
            last = bars[mins[-1]][1]
            if not c or mins[-1] < t + 29:
                continue
            rows.append((f, later / c - 1, last / c - 1))
            if t == TIMES[0]:
                big.append((round(abs(last / c - 1), 4), code, round(c, 2), round(last, 2)))
        if len(rows) < 20:
            continue
        # 同じ業種（33業種）の平均とくらべた値動き（その業種に3銘柄以上あるときだけ）
        sec: dict = {}
        for r in rows:
            g = r[0].get("_sec")
            if g:
                sec.setdefault(g, []).append(r[0])
        for g, fs in sec.items():
            if len(fs) < 3:
                continue
            for k, out_k in (("r30", "srel30"), ("ropen", "sropen")):
                xs = [x[k] for x in fs if x.get(k) is not None]
                if len(xs) >= 3:
                    m = sum(xs) / len(xs)
                    for x in fs:
                        if x.get(k) is not None:
                            x[out_k] = x[k] - m
        # 市場の上げ下げを引く用：その時刻の全銘柄の平均（同じ金額で平均を売っておく＝相場全体の動きに左右されない）
        avg = {1: sum(r[1] for r in rows) / len(rows), 2: sum(r[2] for r in rows) / len(rows)}
        for fi, (fk, _fn) in enumerate(FEATURES):
            vals = sorted((r[0][fk], k) for k, r in enumerate(rows) if r[0].get(fk) is not None)
            if len(vals) < 20:
                continue
            q = len(vals) // 5
            if vals[-q][0] <= vals[q - 1][0]:
                continue              # 同じ値ばかりで上位・下位に分けられない（昼休みをまたぐときなど）
            groups = (("hi", [k for _v, k in vals[-q:]]), ("lo", [k for _v, k in vals[:q]]))
            for bk, ks in groups:
                for hk, hi in (("f30", 1), ("fc", 2)):
                    for hedge in ("r", "h"):
                        xs = [rows[k][hi] - (avg[hi] if hedge == "h" else 0.0) for k in ks]
                        n = len(xs)
                        tot = sum(xs)
                        up = sum(1 for x in xs if x > 0)
                        zero = sum(1 for x in xs if x == 0)
                        for mk in ("all", mkt, (hstate or {}).get(t), night, *(cals or ())):
                            if mk is None:
                                continue
                            g = out.setdefault(f"{fk}|{bk}|{t}|{hk}|{mk}|{hedge}", [0, 0.0, 0, 0])
                            g[0] += n
                            g[1] += tot
                            g[2] += up
                            g[3] += zero
    big.sort(reverse=True)
    del big[5:]
    return out


def _add(acc: list, g: list, side: int, cost: float) -> None:
    """日ごとの [回数, 合計, 上がった, 動かなかった] を、向き side の集計に足す。
    acc = [回数, 合計, 勝ち, 日数, 日ごとの平均（費用を引いた）の合計, その2乗の合計]"""
    n = g[0]
    if not n:
        return
    s = g[1] * side
    w = g[2] if side > 0 else n - g[2] - g[3]
    v = s / n - cost / 100
    acc[0] += n
    acc[1] += s
    acc[2] += w
    acc[3] += 1
    acc[4] += v
    acc[5] += v * v


def _stat(acc: list, cost: float) -> dict:
    n, s, w, k, sv, sv2 = acc
    if not n:
        return dict(n=0, avg=None, net=None, win=None, t=None, days=0)
    t = None
    if k >= 5:
        m = sv / k
        var = max((sv2 - k * m * m) / (k - 1), 0.0)
        sd = math.sqrt(var) or 1e-12
        t = round(m / (sd / math.sqrt(k)), 2)
    return dict(n=n, avg=round(s / n * 100, 4), net=round(s / n * 100 - cost, 4), win=round(w / n * 100, 1), t=t, days=k)


def name_of(key: str) -> str:
    """key = 特徴|上下|時刻|持つ時間|相場|向き|市場を引くか"""
    fk, bk, t, hk, mk, side, *hd = key.split("|")
    fn = dict(FEATURES)[fk]
    s = f"{_hm(int(t))}に「{fn}」が{dict(BUCKETS)[bk]}の株を{dict(SIDES)[int(side)]}・{dict(HOLDS)[hk]}"
    s += f"（{dict(MKTS)[mk]}だけ）" if mk != "all" else ""
    return s + ("［市場の上げ下げを引いて］" if hd and hd[0] == "h" else "")


def market_states(data_dir, days: list[str], progress=lambda m: None) -> tuple[dict, str]:
    """隠れマルコフ（1321 の5分ごとの値動き・出来高・日経とTOPIXの差、状態2つ）で、各日・各時刻の相場の状態。
    モデルは前半の日だけで決め、状態はその時刻までの5分足だけで推定する。{日付: {時刻(分): "calm"/"rough"}}"""
    from .hmm import filteredv, fitv, scale, scaler
    from .hmmminute import build, load_days
    try:
        data = load_days(data_dir, days, progress)
        if len(data) < 60:
            return {}, f"隠れマルコフの状態を出せませんでした（1321の分足が {len(data)}日分）"
        progress("隠れマルコフで、各時刻の相場の状態を推定しています")
        obs, info = build(data)
        mid = days[len(days) // 2]
        tr = [o for o, x in zip(obs, info) if x[0] < mid]
        sc = scaler(tr)
        p = fitv(scale(tr, sc), k=2, iters=30)
        st = filteredv(scale(obs, sc), p)
        slots = {d: sorted(k for k in a if k in b) for d, (a, b) in data.items()}
        by_day: dict = {}
        for (d, n, *_f), s in zip(info, st):
            end = 540 + slots[d][n] * 5 + 5                 # その5分足が終わる時刻（分）
            by_day.setdefault(d, []).append((end, "calm" if s == 0 else "rough"))
        out = {}
        for d, xs in by_day.items():
            m = {}
            for t in TIMES:
                last = [v for e, v in xs if e <= t]
                if last:
                    m[t] = last[-1]
            out[d] = m
        return out, ""
    except Exception as e:
        return {}, f"隠れマルコフの状態を出せませんでした（{e}）"


def daily_tables(data_dir, progress=lambda m: None) -> tuple:
    """日足（5年分）・決算・信用残を読む。(暦, 日足, 決算 {銘柄: [(使える日の番号, 前年比)]}, 信用残 {銘柄: [(使える日の番号, 買い残の重さ, 倍率)]}, 説明)"""
    import bisect
    from datetime import date, timedelta
    from .fundamental import _avg_tv, earnings_events, margin_rows, sync_files
    from .reversal import load_all
    notes = []
    progress("日足（5年分）を読んでいます")
    cal, data, bench, _fixed = load_all(data_dir, progress)
    earn, marg = {}, {}
    try:
        folder = sync_files(data_dir, progress)
    except Exception as e:
        folder = None
        notes.append(f"決算・信用残を取れませんでした（{e}）")
    if folder is not None:
        progress("決算・信用残を読んでいます")
        for s in data:
            base = folder / s
            try:
                er = json.loads((base / "earnings.json").read_text(encoding="utf-8"))
                ev = [(x["i"], x["f"].get("yoy")) for x in earnings_events(er if isinstance(er, list) else [], cal)]
                earn[s] = [x for x in ev if x[1] is not None]
            except (OSError, ValueError):
                pass
            try:
                rows = margin_rows(json.loads((base / "margin.json").read_text(encoding="utf-8")))
            except (OSError, ValueError):
                rows = []
            o, c, t = data[s]
            out = []
            for d0, lv, sv in rows:
                usable = (date.fromisoformat(d0) + timedelta(days=7)).isoformat()   # 基準日の7日後より後の取引日から
                i = bisect.bisect_right(cal, usable)
                if i >= len(cal) or i < 1:
                    continue
                vol, px = _avg_tv(t, i), c[i - 1]
                if not vol or not (px == px and px > 0):
                    continue
                out.append((i, lv / (vol / px), lv / sv if sv > 0 else None))
            if out:
                marg[s] = out
    info, short = {}, {}
    try:
        more = sync_more(data_dir, progress)
    except Exception as e:
        more = None
        notes.append(f"銘柄の情報・売買内訳を取れませんでした（{e}）")
    if more is not None:
        progress("銘柄の情報（業種・株数）と売買内訳（空売り）を読んでいます")
        for s in data:
            base = more / s
            try:
                st = json.loads((base / "stats.json").read_text(encoding="utf-8"))
                cap, close = st.get("latest_market_cap"), st.get("latest_close")
                info[s] = dict(sector=st.get("sector_33"),
                               shares=cap / close if cap and close else None)   # 株数（時価総額÷株価）。株数はめったに変わらない
            except (OSError, ValueError, TypeError, AttributeError):
                pass
            try:
                sp = json.loads((base / "supply.json").read_text(encoding="utf-8"))
                rows = ((sp or {}).get("breakdown") or {}).get("rows") or []
                out = []
                for r in rows:
                    d0, tot, sh = str(r.get("date") or "")[:10], r.get("sell_total"), r.get("sell_short")
                    if not d0 or not tot or sh is None:
                        continue
                    i = bisect.bisect_right(cal, d0) + 1          # 安全のため、その日の2取引日あとから使う
                    if i < len(cal):
                        out.append((i, float(sh) / float(tot)))
                if out:
                    short[s] = sorted(out)
            except (OSError, ValueError, TypeError, AttributeError):
                pass
    return cal, data, earn, marg, notes, info, short, bench


def sync_more(data_dir, progress=lambda m: None):
    """S3 の stocks-production/{銘柄}/ の stats.json（業種・時価総額）と supply.json（売買内訳）を取る。"""
    from pathlib import Path
    from .s3data import BUCKET, _run
    dest = Path(data_dir) / "s3" / "stocks"
    dest.mkdir(parents=True, exist_ok=True)
    progress("S3から銘柄の情報と売買内訳のファイルを取っています（初回は数分〜十数分）")
    _run(["sync", f"{BUCKET}/stocks-production/", str(dest), "--no-progress", "--exclude", "*",
          "--include", "*/stats.json", "--include", "*/supply.json"], timeout=7200)
    return dest


def daily_features(cal_idx: dict, data: dict, earn: dict, marg: dict, day: str, codes,
                   info: dict | None = None, short: dict | None = None) -> dict:
    """その日の朝に分かっている、銘柄ごとの日足・決算・信用残の特徴（前の日の引けまで）。"""
    i = cal_idx.get(day)
    if i is None or i < 30:
        return {}
    out = {}
    for code in codes:
        x = data.get(code)
        if not x:
            continue
        c = x[1]
        p = c[i - 1]
        if not (p == p and p > 0):
            continue
        f = {}
        for k, back in (("d5", 5), ("d20", 20)):
            q = c[i - 1 - back]
            f[k] = p / q - 1 if q == q and q > 0 else None
        w = [v for v in c[i - 25:i] if v == v]
        f["ma25"] = p / (sum(w) / len(w)) - 1 if len(w) >= 20 else None
        w = [v for v in c[max(0, i - 245):i] if v == v]
        f["hi52"] = p / max(w) - 1 if len(w) >= 120 else None
        ev = [y for j, y in earn.get(code, ()) if i - 3 <= j <= i]
        f["esurp"] = ev[-1] if ev else None
        mg = [m for m in marg.get(code, ()) if m[0] <= i]
        if mg:
            f["mlong"], f["mratio"] = mg[-1][1], mg[-1][2]
        inf = (info or {}).get(code) or {}
        if inf.get("shares"):
            f["size"] = inf["shares"] * p
        if inf.get("sector"):
            f["_sec"] = inf["sector"]
        sh = [v for j, v in (short or {}).get(code, ()) if j <= i]
        if sh:
            f["short"] = sh[-1]
        out[code] = f
    return out


def night_moves(data_dir, days: list[str], progress=lambda m: None) -> tuple[dict, str]:
    """前の夜の日経先物（CME・NKD=F）の動き。{日付: "nup"/"ndn"}（日付より前の日足だけを使う）。"""
    from datetime import date
    try:
        from . import macro
        mdata, _fail = macro.load_all(data_dir, progress)
        bars = mdata.get("NKD=F") or []
    except Exception as e:
        return {}, f"夜の日経先物を取れませんでした（{e}）"
    if len(bars) < 30:
        return {}, "夜の日経先物を取れませんでした"
    out, j = {}, 0
    for d in days:
        while j < len(bars) and bars[j][0] < d:
            j += 1
        k = j - 1
        if k < 1 or (date.fromisoformat(d) - date.fromisoformat(bars[k][0])).days > 5 or bars[k - 1][1] <= 0:
            continue
        r = bars[k][1] / bars[k - 1][1] - 1
        if r >= NIGHT_LINE:
            out[d] = "nup"
        elif r <= -NIGHT_LINE:
            out[d] = "ndn"
    return out, ""


WORKERS = 3              # 同時に読む日の数（メモリは1つあたり数百MB）


def _work(args) -> str:
    """1日分を S3 から読んで、パターンを数えて保存する（別のプロセスでも動く）。失敗したら理由を返す。"""
    data_dir, d, uni, prev_close, hstate, dfeat, night, cals, path = args
    try:
        from .scan import read_day as read_all
        _value, _lastc, data = read_all(data_dir, d, set(uni), slim=True)
        for c, bm in data.items():                      # 念のため（slim でない読み方のとき）
            if bm and len(next(iter(bm.values()))) != 3:
                data[c] = {m: (b[0], b[3], b[4]) for m, b in bm.items()}
        diag: dict = {}
        pats = day_patterns(data, prev_close, uni, hstate, dfeat, night, cals, diag) if uni else {}
        got = dict(v=VERSION, pats={k: [g[0], round(g[1], 6), g[2], g[3]] for k, g in pats.items()},
                   used=sum(1 for c in uni if c in data), wanted=len(uni), bad=diag.get("bad", []), big=diag.get("big", []))
        tmp = path + ".part"
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(got, f, separators=(",", ":"))
        os.replace(tmp, path)
        return ""
    except Exception as e:
        return f"{type(e).__name__}: {e}"


def _run_parallel(jobs, workers: int):
    """(日付, 失敗の理由) を終わった順に返す。同時に動かすのは workers 日まで（メモリを使いすぎないように）。"""
    if workers <= 1:
        for a in jobs:
            yield a[1], _work(a)
        return
    from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
    with ProcessPoolExecutor(max_workers=workers) as ex:
        running = {}
        it = iter(jobs)
        while True:
            while len(running) < workers:
                a = next(it, None)
                if a is None:
                    break
                running[ex.submit(_work, a)] = a[1]
            if not running:
                return
            fin, _ = wait(running, return_when=FIRST_COMPLETED)
            for fu in fin:
                d = running.pop(fu)
                try:
                    yield d, fu.result()
                except Exception as e:
                    yield d, f"{type(e).__name__}: {e}"


def _load(path):
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            got = json.load(f)
        return got if got.get("v") == VERSION else None
    except (OSError, ValueError, EOFError):
        return None


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    cost = float(p.get("cost", 0.05))
    progress("S3にある日付を調べています")
    days = available_days("minute")
    if len(days) < 60:
        return dict(error=f"日数が足りません（{len(days)}日）")
    cache = s3_dir(cfg.data_dir) / "mine"
    cache.mkdir(parents=True, exist_ok=True)
    notes = []
    need = [d for d in days if _load(cache / f"{d}.json.gz") is None]
    hmm_states = nights = {}
    tables = None
    progress(f"読み終わっている日：{len(days) - len(need)}/{len(days)}日。残り {len(need)}日を読みます"
             f"（その前に、準備として隠れマルコフ・日足・決算などを読みます）")
    if need:
        hmm_states, n1 = market_states(cfg.data_dir, days, lambda m: progress("準備：" + m))
        nights, n2 = night_moves(cfg.data_dir, days, lambda m: progress("準備：" + m))
        notes += [x for x in (n1, n2) if x]
        try:
            cal, ddata, earn, marg, n3, info, short, _bench = daily_tables(cfg.data_dir, lambda m: progress("準備：" + m))
            tables = ({d: i for i, d in enumerate(cal)}, ddata, earn, marg, info, short)
            notes += n3
        except Exception as e:
            notes.append(f"日足・決算・信用残を使えませんでした（{e}）")
    cal_tags = calendar_tags(days)
    if need and tables:
        # 日足（S3）から、その日の銘柄（前の日の売買代金3億円以上）と前の日の終値が分かるので、
        # 日ごとに独立して、いくつかの日を同時に読める（S3から取る待ち時間と計算を重ねる）
        cal_idx, ddata = tables[0], tables[1]
        workers = max(1, int(p.get("workers", WORKERS)))

        def jobs():
            for d in need:
                i = cal_idx.get(d)
                if i is None or i < 1:
                    uni, pc = [], {}
                else:
                    uni = [s for s, (_o, c, t) in ddata.items() if t[i - 1] == t[i - 1] and t[i - 1] >= MIN_VALUE]
                    pc = {s: ddata[s][1][i - 1] for s in uni if ddata[s][1][i - 1] == ddata[s][1][i - 1]}
                dfeat = daily_features(*tables[:4], d, uni, tables[4], tables[5])
                yield (str(cfg.data_dir), d, uni, pc, hmm_states.get(d), dfeat, nights.get(d), cal_tags.get(d),
                       str(cache / f"{d}.json.gz"))
        t0 = time.time()
        done = 0
        for d, err in _run_parallel(jobs(), workers):
            done += 1
            left = (time.time() - t0) / done * (len(need) - done) / 60
            progress(f"{d} を読みました（{done}/{len(need)}日・同時に{workers}日ずつ・残り約{left:.0f}分）"
                     if not err else f"{d} を読めませんでした（{err}）")
    used = wanted = bad_n = 0
    bigs: list = []
    ok_days = []
    prev_close: dict = {}
    prev_top: list = []
    for i, d in enumerate(days):
        path = cache / f"{d}.json.gz"
        got = _load(path)
        if got is None and not tables:
            # 日足が使えないときは、前の日の分足から銘柄を決める（1日ずつ順番に）
            progress(f"{d} を S3 から読んでいます（{i + 1}/{len(days)}日）")
            try:
                from .scan import read_day as read_all
                value, lastc, _x = read_all(cfg.data_dir, d, set(), slim=True)
                del _x
                _work((str(cfg.data_dir), d, prev_top, prev_close, hmm_states.get(d), {}, nights.get(d), cal_tags.get(d),
                       str(path)))
                prev_top = [c for c, v in value.items() if v >= MIN_VALUE and not _is_etf(c)]
                prev_close = {c: lastc[c] for c in prev_top if c in lastc}
                got = _load(path)
            except Exception as e:
                progress(f"{d} を読めませんでした（{e}）")
                prev_top, prev_close = [], {}
        if got is None:
            continue
        used += got.get("used", 0)
        wanted += got.get("wanted", 0)
        bad_n += len(got.get("bad", ()))
        bigs += [(x[0], d, *x[1:]) for x in got.get("big", ())]
        if got["pats"]:
            ok_days.append(d)
    del tables, hmm_states, nights, cal_tags                  # 読み終わったら、日足などはもう使わない
    gc.collect()
    ds = ok_days
    if len(ds) < 40:
        return dict(error=f"計算できた日が足りません（{len(ds)}日）")
    mid = ds[len(ds) // 2]
    second = [d for d in ds if d >= mid]
    years = len(second) / 245
    # 1回目：パターンごとに、前半・後半の成績を数える（1日ずつ読む。全部を一度にメモリに置かない）
    acc: dict = {}
    for j, d in enumerate(ds):
        if j % 50 == 0:
            progress(f"パターンを数えています（{j + 1}/{len(ds)}日）")
        h = 0 if d < mid else 1
        for k, g in _load(cache / f"{d}.json.gz")["pats"].items():
            a = acc.get(k)
            if a is None:
                a = acc[k] = [[[0, 0.0, 0, 0, 0.0, 0.0] for _ in range(2)] for _ in range(2)]   # [向き][前半・後半]
            _add(a[0][h], g, 1, cost)
            _add(a[1][h], g, -1, cost)
    rows = []
    for k, a in acc.items():
        fk, bk, t, hk, mk, hd = k.split("|")
        for si, side in enumerate((1, -1)):
            fa, fb = _stat(a[si][0], cost), _stat(a[si][1], cost)
            picked = fa["n"] >= MIN_N and (fa["net"] or 0) > 0 and (fa["win"] or 0) >= 51 and (fa["t"] or 0) >= 2
            full = f"{fk}|{bk}|{t}|{hk}|{mk}|{side}|{hd}"
            rows.append(dict(key=full, base=k, side=side, name=name_of(full), first=fa, second=fb, picked=picked,
                             both=picked and (fb["net"] or 0) > 0,
                             # 100万円を、そのパターンのその日の売買に同じ金額ずつ分けたときの、後半の1年あたりの円
                             yen_year=round(a[si][1][4] * CAPITAL / years) if a[si][1][3] and years else None))
    picked = [r for r in rows if r["picked"]]
    # 2回目：選んだパターンを全部まとめて後半に回す（全部／市場の上げ下げを引いたものだけ）
    want = {(r["base"], r["side"]) for r in picked}
    bdays = {"all": [], "h": []}
    for d in second:
        got = {v: [0, 0.0, 0] for v in bdays}
        pats = _load(cache / f"{d}.json.gz")["pats"]
        for base, side in want:
            g = pats.get(base)
            if not g or not g[0]:
                continue
            for v in ("all", "h") if base.endswith("|h") else ("all",):
                got[v][0] += g[0]
                got[v][1] += g[1] * side - g[0] * cost / 100
                got[v][2] += g[2] if side > 0 else g[0] - g[2] - g[3]
        for v, x in got.items():
            if x[0]:
                bdays[v].append((d, *x))

    def make_book(v):
        book_days = bdays[v]
        bn = sum(x[1] for x in book_days)
        out = dict(patterns=sum(1 for base, _s in want if v == "all" or base.endswith("|h")), n=bn)
        if bn:
            bs = sum(x[2] for x in book_days)
            per = [x[2] / x[1] for x in book_days]
            m = sum(per) / len(per)
            sd = math.sqrt(sum((x - m) ** 2 for x in per) / (len(per) - 1)) if len(per) > 1 else 0
            eq = peak = dd = 0.0
            yearly: dict = {}
            for (d, *_x), x in zip(book_days, per):
                eq += x
                peak = max(peak, eq)
                dd = max(dd, peak - eq)
                yearly[d[:4]] = yearly.get(d[:4], 0.0) + x * CAPITAL
            out.update(max_dd=round(dd * CAPITAL), worst_day=round(min(per) * CAPITAL), net=round(bs / bn * 100, 4),
                       win=round(sum(x[3] for x in book_days) / bn * 100, 1),
                       per_day=round(bn / len(second), 1), plus_days=sum(1 for x in book_days if x[2] > 0), days=len(book_days),
                       t=round(m / (sd / math.sqrt(len(per))), 2) if sd else None,
                       # 100万円を、その日の売買全部に同じ金額ずつ分けたとき（同時に持つ分も含めて、資金は100万円まで）
                       yen_day=round(sum(per) * CAPITAL / len(second)),
                       yen_year=round(sum(per) * CAPITAL / years) if years else None,
                       yearly={y: round(x) for y, x in sorted(yearly.items())})
        return out
    book, book_h = make_book("all"), make_book("h")
    picked.sort(key=lambda r: -(r["yen_year"] if r["yen_year"] is not None else -1e18))
    for r in picked:
        r.pop("base", None)
    hedged = [r for r in rows if r["key"].endswith("|h")]
    chance = round(len(rows) * 0.025)                   # 偏りが全く無くても、t が2以上になるのは約2.5%
    return dict(title=f"小さな偏りさがし {ds[0]}〜{ds[-1]}", cost=cost, patterns=len(rows), picked=len(picked), chance=chance,
                picked_hedged=sum(1 for r in hedged if r["picked"]), passed_hedged=sum(1 for r in hedged if r["both"]),
                passed=sum(1 for r in picked if r["both"]), book=book, book_h=book_h, rows=picked[:400], half=[ds[0], mid, ds[-1]],
                days=len(ds), coverage=round(used / wanted * 100, 1) if wanted else None, hmm_note="　".join(notes),
                min_value=MIN_VALUE, capital=CAPITAL, bad=bad_n,
                # データの確かめ用：9:30 から引けまでで、いちばん大きく動いた銘柄（データのまちがいが残っていないか）
                biggest=[dict(move=round(x[0] * 100, 1), day=x[1], code=x[2], at930=x[3], close=x[4])
                         for x in sorted(bigs, reverse=True)[:10]])
