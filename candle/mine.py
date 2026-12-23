"""小さな偏りさがし（研究専用）：ルネサンス式。勝率51〜55%くらいの小さな偏りを何百種類も見つけて、全部まとめて回したら期待値はどうか。

パターン ＝ 特徴（10種類）× 上位2割／下位2割 × 時刻（30分ごと9つ）× 持つ時間（30分・引けまで）× 向き（買い・売り）× 相場（全部・上げ・下げ・隠れマルコフの落ち着いた／荒れた）
  × 市場の上げ下げ（そのまま／引いて＝同じ金額で全銘柄の平均を売っておく）→ 約6,800 パターン
  相場の条件には、隠れマルコフで推定した「落ち着いた相場／荒れた相場」も入れる（シモンズのやり方の①②を③につなぐ）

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
import gzip
import json
import math

from .s3lab import INDEX_PROXY, _is_etf, available_days, minute_day, s3_dir

VERSION = 4
MIN_VALUE = 3e8          # 前の日の売買代金が3億円以上の全銘柄（ETF は除く）
CAPITAL = 1_000_000
TIMES = [9 * 60 + 30, 10 * 60, 10 * 60 + 30, 11 * 60, 12 * 60 + 30, 13 * 60, 13 * 60 + 30, 14 * 60, 14 * 60 + 30]
FEATURES = (("r5", "直前5分の値動き"), ("r30", "直前30分の値動き"), ("r60", "直前60分の値動き"), ("ropen", "寄り付きからの値動き"),
            ("gap", "朝の窓（前の日の引けから寄り付き）"), ("act", "直前30分の出来高の多さ（その日の平均とくらべて）"),
            ("pos", "その日の高値・安値の中の位置"), ("vwap", "VWAPからの離れ"), ("rel30", "直前30分の値動き（日経225とくらべて）"),
            ("vola", "直前30分の値動きの荒さ"))
BUCKETS = (("hi", "上位2割"), ("lo", "下位2割"))
HOLDS = (("f30", "30分持つ"), ("fc", "引けまで持つ"))
MKTS = (("all", ""), ("up", "日経が寄りから上げている日"), ("dn", "日経が寄りから下げている日"),
        ("calm", "隠れマルコフで「落ち着いた相場」のとき"), ("rough", "隠れマルコフで「荒れた相場」のとき"))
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
        p = _at(mins, bars, t - 1 - back)
        f[key] = c / p - 1 if p and p > 0 and t - back > mins[0] else None
    f["ropen"] = c / op - 1
    f["gap"] = op / prev_close - 1 if prev_close else None
    vol_all = sum(bars[m][2] for m in mins)
    vol30 = sum(bars[m][2] for m in mins if m >= t - 30)
    span = max(1, len(mins))
    f["act"] = vol30 / (vol_all / span * 30) if vol_all > 0 else None
    closes = [bars[m][1] for m in mins]
    hi, lo = max(closes), min(closes)
    f["pos"] = (c - lo) / (hi - lo) if hi > lo else None
    val = sum(bars[m][1] * bars[m][2] for m in mins)
    f["vwap"] = c / (val / vol_all) - 1 if vol_all > 0 else None
    f["rel30"] = f["r30"] - mkt30 if f["r30"] is not None and mkt30 is not None else None
    last = [bars[m][1] for m in mins if m >= t - 30]
    rs = [last[i] / last[i - 1] - 1 for i in range(1, len(last)) if last[i - 1] > 0]
    if len(rs) >= 10:
        mu = sum(rs) / len(rs)
        f["vola"] = math.sqrt(sum((x - mu) ** 2 for x in rs) / len(rs))
    else:
        f["vola"] = None
    return f


def day_patterns(data: dict, prev_close: dict, universe: list, hstate: dict | None = None) -> dict:
    """1日分。{パターンの番号: [回数, 合計, 勝ち]}（費用を引く前・向きを掛けたあと）。"""
    out: dict = {}
    idx = data.get(INDEX_PROXY) or {}
    imins = sorted(idx)
    i_open = idx[imins[0]][0] if imins else None
    for t in TIMES:
        ic = _at(imins, idx, t - 1) if imins else None
        mkt = None
        if ic and i_open:
            r = ic / i_open - 1
            mkt = "up" if r >= MKT_LINE else "dn" if r <= -MKT_LINE else None
        p30 = _at(imins, idx, t - 31) if imins else None
        mkt30 = ic / p30 - 1 if ic and p30 else None
        rows = []
        for code in universe:
            bars = data.get(code)
            if not bars:
                continue
            f = features(bars, t, prev_close.get(code), mkt30)
            if f is None:
                continue
            mins = sorted(bars)
            c = _at(mins, bars, t - 1)
            later = _at(mins, bars, t + 29)
            last = bars[mins[-1]][1]
            if not c or mins[-1] < t + 29:
                continue
            rows.append((f, later / c - 1, last / c - 1))
        if len(rows) < 20:
            continue
        # 市場の上げ下げを引く用：その時刻の全銘柄の平均（同じ金額で平均を売っておく＝相場全体の動きに左右されない）
        avg = {1: sum(r[1] for r in rows) / len(rows), 2: sum(r[2] for r in rows) / len(rows)}
        for fi, (fk, _fn) in enumerate(FEATURES):
            vals = sorted((r[0][fk], k) for k, r in enumerate(rows) if r[0].get(fk) is not None)
            if len(vals) < 20:
                continue
            q = len(vals) // 5
            groups = (("hi", [k for _v, k in vals[-q:]]), ("lo", [k for _v, k in vals[:q]]))
            for bk, ks in groups:
                for hk, hi in (("f30", 1), ("fc", 2)):
                    for hedge in ("r", "h"):
                        xs = [rows[k][hi] - (avg[hi] if hedge == "h" else 0.0) for k in ks]
                        for mk in ("all", mkt, (hstate or {}).get(t)):
                            if mk is None:
                                continue
                            for side, _sn in SIDES:
                                key = f"{fk}|{bk}|{t}|{hk}|{mk}|{side}|{hedge}"
                                g = out.setdefault(key, [0, 0.0, 0])
                                for x in xs:
                                    g[0] += 1
                                    g[1] += side * x
                                    g[2] += 1 if side * x > 0 else 0
    return out


def _stat(days: list, cost: float) -> dict:
    """days = [(回数, 合計, 勝ち)]（日ごと）。1回の平均・勝率・日ごとにまとめた t。"""
    n = sum(d[0] for d in days)
    if n == 0:
        return dict(n=0, avg=None, net=None, win=None, t=None, days=0)
    s = sum(d[1] for d in days)
    w = sum(d[2] for d in days)
    per = [d[1] / d[0] - cost / 100 for d in days if d[0]]
    t = None
    if len(per) >= 5:
        m = sum(per) / len(per)
        sd = math.sqrt(sum((x - m) ** 2 for x in per) / (len(per) - 1)) or 1e-12
        t = round(m / (sd / math.sqrt(len(per))), 2)
    return dict(n=n, avg=round(s / n * 100, 4), net=round(s / n * 100 - cost, 4), win=round(w / n * 100, 1), t=t, days=len(per))


def name_of(key: str) -> str:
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


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    cost = float(p.get("cost", 0.05))
    progress("S3にある日付を調べています")
    days = available_days("minute")
    if len(days) < 60:
        return dict(error=f"日数が足りません（{len(days)}日）")
    cache = s3_dir(cfg.data_dir) / "mine"
    cache.mkdir(parents=True, exist_ok=True)
    hmm_states, hmm_note = market_states(cfg.data_dir, days, progress)
    per_day: dict = {}
    prev_close: dict = {}
    prev_top: list = []
    used = wanted = 0
    for i, d in enumerate(days):
        path = cache / f"{d}.json"
        got = None
        if path.exists():
            try:
                got = json.loads(path.read_text(encoding="utf-8"))
                if got.get("v") != VERSION:
                    got = None
            except (OSError, ValueError):
                got = None
        if got is None:
            progress(f"{d} を S3 から読んでいます（{i + 1}/{len(days)}日。全銘柄なので初めての日は1日1〜2分。"
                     f"途中で止めても、読んだ日は次から速い）")
            try:
                from .scan import read_day as read_all
                uni = prev_top
                value, lastc, raw = read_all(cfg.data_dir, d, set(uni))
                data = {c: {m: (b[0], b[3], b[4]) for m, b in bm.items()} for c, bm in raw.items()}
                pats = day_patterns(data, prev_close, uni, hmm_states.get(d)) if uni else {}
                top = sorted((c for c, v in value.items() if v >= MIN_VALUE and not _is_etf(c)), key=lambda c: -value[c])
                got = dict(v=VERSION, pats=pats, top=top, closes={c: lastc[c] for c in top if c in lastc},
                           used=sum(1 for c in uni if c in data), wanted=len(uni))
                path.write_text(json.dumps(got, separators=(",", ":")), encoding="utf-8")
            except Exception as e:
                progress(f"{d} を読めませんでした（{e}）")
                prev_top, prev_close = [], {}
                continue
        per_day[d] = got["pats"]
        used += got.get("used", 0)
        wanted += got.get("wanted", 0)
        prev_top, prev_close = got["top"], got["closes"]
    ds = [d for d in days if d in per_day and per_day[d]]
    if len(ds) < 40:
        return dict(error=f"計算できた日が足りません（{len(ds)}日）")
    mid = ds[len(ds) // 2]
    first = [d for d in ds if d < mid]
    second = [d for d in ds if d >= mid]
    keys = set()
    for d in ds:
        keys.update(per_day[d])
    rows = []
    for k in keys:
        a = _stat([per_day[d][k] for d in first if k in per_day[d]], cost)
        b = _stat([per_day[d][k] for d in second if k in per_day[d]], cost)
        picked = a["n"] >= MIN_N and (a["net"] or 0) > 0 and (a["win"] or 0) >= 51 and (a["t"] or 0) >= 2
        rows.append(dict(key=k, name=name_of(k), first=a, second=b, picked=picked,
                         both=picked and (b["net"] or 0) > 0))
    picked = [r for r in rows if r["picked"]]
    years = len(second) / 245
    # 選んだパターンを全部まとめて後半に回す（日ごとの損益も出す）
    book_days = []
    for d in second:
        n = s = w = 0
        for r in picked:
            g = per_day[d].get(r["key"])
            if g:
                n += g[0]
                s += g[1] - g[0] * cost / 100
                w += g[2]
        if n:
            book_days.append((n, s, w))
    bn = sum(x[0] for x in book_days)
    book = dict(patterns=len(picked), n=bn)
    if bn:
        bs = sum(x[1] for x in book_days)
        per = [x[1] / x[0] for x in book_days]
        m = sum(per) / len(per)
        sd = math.sqrt(sum((x - m) ** 2 for x in per) / (len(per) - 1)) if len(per) > 1 else 0
        book.update(net=round(bs / bn * 100, 4), win=round(sum(x[2] for x in book_days) / bn * 100, 1),
                    per_day=round(bn / len(second), 1), plus_days=sum(1 for x in book_days if x[1] > 0), days=len(book_days),
                    t=round(m / (sd / math.sqrt(len(per))), 2) if sd else None,
                    # 100万円を、その日の売買全部に同じ金額ずつ分けたとき（同時に持つ分も含めて、資金は100万円まで）
                    yen_day=round(sum(per) * CAPITAL / len(second)),
                    yen_year=round(sum(per) * CAPITAL / years) if years else None)
    for r in rows:
        # 100万円を、そのパターンのその日の売買に同じ金額ずつ分けたときの、後半の1年あたりの円
        g = [per_day[d][r["key"]] for d in second if r["key"] in per_day[d]]
        r["yen_year"] = round(sum(x[1] / x[0] - cost / 100 for x in g if x[0]) * CAPITAL / years) if g and years else None
    picked.sort(key=lambda r: -(r["yen_year"] if r["yen_year"] is not None else -1e18))
    hedged = [r for r in rows if r["key"].endswith("|h")]
    chance = round(len(rows) * 0.025)                   # 偏りが全く無くても、t が2以上になるのは約2.5%
    return dict(title=f"小さな偏りさがし {ds[0]}〜{ds[-1]}", cost=cost, patterns=len(rows), picked=len(picked), chance=chance,
                picked_hedged=sum(1 for r in hedged if r["picked"]), passed_hedged=sum(1 for r in hedged if r["both"]),
                passed=sum(1 for r in picked if r["both"]), book=book, rows=picked[:400], half=[ds[0], mid, ds[-1]],
                days=len(ds), coverage=round(used / wanted * 100, 1) if wanted else None, hmm_note=hmm_note, min_value=MIN_VALUE, capital=CAPITAL)
