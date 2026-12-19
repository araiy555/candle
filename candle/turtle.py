"""タートルズ手法（研究専用）：日足のブレイクアウトで買い（空売り）、反対側のブレイクで手じまう。

ルール（1983年のタートルズの原典に近い形。細かいところは簡単にしている）
- N ＝ 20日の平均の値幅（真の値幅の20日平均。ワイルダー式）
- 1単位 ＝ 「1N 動くと資金の1%が動く」株数（100株単位に切り下げ）
- システム1：20日の高値を超えたら買い、10日の安値を割ったら売る
- システム2：55日の高値を超えたら買い、20日の安値を割ったら売る
- 損切り：最後に買った値段から 2N 下（買い増すたびに、全部の損切りを引き上げる）
- 買い増し：最後に買った値段から 0.5N 上がるたびに1単位（1銘柄で最大4単位）
- 空売りは、全部を上下逆にしたもの（「買いと空売り」の行だけ）

レンジ（もみ合い）を避ける条件（前の日までのデータだけで判定）
- ADX（トレンドの強さ）が25以上のときだけ入る
- 移動平均：買いは終値が200日線より上で50日線が200日線より上のとき、空売りはその逆のときだけ入る

日足は S3 の5年分（japan-stocks-5years-chart。調整済みの列があればそれを使う）か、Yahoo Finance（10年・分割調整あり）。
どちらも、1日で40%以上動いた日がある銘柄は、データがおかしい疑いがあるので使わない（一覧に出す）。手数料・金利・貸株料は入れない。
お金のやりくり：持っている株の金額の合計は、そのときの資産（元手＋損益）まで（借金しない）。
同じ日に損切りの値段にも届いたときは、損切りしたとみなす（厳しめ）。
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

from .bars import JST

RISK = 0.01            # 1単位で、1N動くと資産の何%が動くか
MAX_UNITS = 4          # 1銘柄で最大何単位
ADD_STEP = 0.5         # 何N上がるごとに買い増すか
STOP_N = 2.0           # 損切りは何N
ADX_MIN = 25.0
SYSTEMS = (("s1", "システム1（20日の高値で買い・10日の安値で売り）", 20, 10),
           ("s2", "システム2（55日の高値で買い・20日の安値で売り）", 55, 20))
FILTERS = (("none", "レンジでも入る（条件なし）"),
           ("adx", "ADXが25以上のときだけ入る"),
           ("ma", "移動平均の向きに合うときだけ入る（200日線・50日線）"),
           ("both", "ADX25以上＋移動平均の向き（いちばん厳しい）"))
SIDES = (("long", "買いだけ"), ("both", "買いと空売り"))
WARMUP = 200           # 200日線が出るまでは売買しない
BENCH = "1321"         # 比較用：日経225連動ETFを買って持ち続けた場合

LARGE = ("7203 9984 6758 8306 6861 8035 9983 6098 4063 7974 8316 8058 6501 9432 7267 6367 4502 8001 "
         "8766 6902 7741 6954 6981 4568 9433 8411 6503 6702 7011 6752").split()


# --- 日足 -------------------------------------------------------------------------
def fetch_daily(symbol: str, years: int = 10) -> list[tuple]:
    """Yahoo の日足 [(日付, 始値, 高値, 安値, 終値)]（古い順）。"""
    import requests
    from .yahoo import URL
    rng = "2y" if years <= 2 else "5y" if years <= 5 else "10y" if years <= 10 else "max"   # Yahoo が受け付ける長さ
    r = requests.get(URL.format(code=symbol), params={"interval": "1d", "range": rng},
                     headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
    r.raise_for_status()
    bars = parse_daily(r.json())
    if bars:                                    # 欲しい年数＋200日線の分だけ残す
        y0 = int(bars[-1][0][:4]) - years
        cut = f"{y0}{bars[-1][0][4:]}"
        keep = [b for b in bars if b[0] >= cut]
        bars = bars[max(0, len(bars) - len(keep) - WARMUP):]
    return bars


def parse_daily(payload: dict) -> list[tuple]:
    res = (payload.get("chart", {}).get("result") or [None])[0]
    if not res or not res.get("timestamp"):
        return []
    q = res["indicators"]["quote"][0]
    out, seen = [], set()
    for i, ts in enumerate(res["timestamp"]):
        o, h, lo, c, v = (q[k][i] for k in ("open", "high", "low", "close", "volume"))
        if None in (o, h, lo, c) or not v or min(o, h, lo, c) <= 0:
            continue
        d = datetime.fromtimestamp(ts, JST).strftime("%Y-%m-%d")
        if d in seen:
            continue
        seen.add(d)
        out.append((d, float(o), float(h), float(lo), float(c)))
    return out


def load_daily(data_dir, symbols: list[str], years: int, progress=lambda m: None) -> dict:
    """銘柄ごとの日足。その日に取ったものは保存しておき、同じ日はそれを使う。"""
    d = Path(data_dir) / "lab" / "turtle"
    d.mkdir(parents=True, exist_ok=True)
    today = datetime.now(JST).strftime("%Y-%m-%d")
    out = {}
    for i, s in enumerate(symbols, 1):
        p = d / f"{s}_{years}y.json"
        try:
            c = json.loads(p.read_text(encoding="utf-8"))
            if c.get("day") == today:
                out[s] = [tuple(x) for x in c["bars"]]
                continue
        except (OSError, ValueError, KeyError):
            pass
        progress(f"日足を取っています {i}/{len(symbols)}（{s}）")
        try:
            bars = fetch_daily(s, years)
        except Exception:            # 取れない銘柄は飛ばす
            bars = []
        if bars:
            p.write_text(json.dumps(dict(day=today, bars=bars)), encoding="utf-8")
            out[s] = bars
        time.sleep(0.3)
    return out


# --- S3 の5年分の日足（japan-stocks-5years-chart/stocks/{コード}.csv） ---------------------------
S3_DAILY = "japan-stocks-5years-chart/stocks/"
COLS = {   # 列の名前の候補（調整済みの値を優先）
    "date": ("date", "Date", "日付", "datetime", "Datetime", "timestamp"),
    "open": ("AdjustmentOpen", "adj_open", "AdjOpen", "open", "Open", "始値"),
    "high": ("AdjustmentHigh", "adj_high", "AdjHigh", "high", "High", "高値"),
    "low": ("AdjustmentLow", "adj_low", "AdjLow", "low", "Low", "安値"),
    "close": ("AdjustmentClose", "adj_close", "AdjClose", "Adj Close", "close", "Close", "終値"),
}
TV_COLS = ("TurnoverValue", "turnover_value", "turnover", "売買代金")       # 売買代金そのもの
RAW_CLOSE = ("Close", "close", "終値")                                    # 調整していない終値
VOL_COLS = ("Volume", "volume", "出来高")                                 # 調整していない出来高


def parse_csv(text: str) -> list[tuple]:
    """S3 の日足CSV → [(日付, 始値, 高値, 安値, 終値)]（古い順）。列の名前が分からなければ ValueError（先頭を付ける）。"""
    return parse_csv_tv(text)[0]


def parse_csv_tv(text: str) -> tuple[list[tuple], dict]:
    """parse_csv と同じ日足に加えて、日ごとの売買代金 {日付: 円}（分かるときだけ）。"""
    import csv
    import io
    rows = list(csv.reader(io.StringIO(text.lstrip("\ufeff"))))
    if not rows:
        return [], {}
    head = [h.strip() for h in rows[0]]
    pos = {}
    for k, names in COLS.items():
        pos[k] = next((head.index(n) for n in names if n in head), None)
    if None in pos.values():
        raise ValueError("日足の列が分かりません：" + ",".join(head)[:300])
    tv_i = next((head.index(n) for n in TV_COLS if n in head), None)
    rc_i = next((head.index(n) for n in RAW_CLOSE if n in head), pos["close"])
    vo_i = next((head.index(n) for n in VOL_COLS if n in head), None)
    out, tv = {}, {}
    for r in rows[1:]:
        try:
            d = r[pos["date"]].strip()[:10].replace("/", "-")
            if len(d) == 8 and d.isdigit():
                d = f"{d[:4]}-{d[4:6]}-{d[6:]}"
            o, h, lo, c = (float(r[pos[k]]) for k in ("open", "high", "low", "close"))
        except (ValueError, IndexError):
            continue
        if min(o, h, lo, c) > 0:
            out[d] = (d, o, h, lo, c)
            try:
                if tv_i is not None:
                    tv[d] = float(r[tv_i])
                elif vo_i is not None:
                    tv[d] = float(r[vo_i]) * float(r[rc_i])
            except (ValueError, IndexError):
                pass
    return [out[d] for d in sorted(out)], tv


def load_s3_daily(data_dir, symbols: list[str], progress=lambda m: None) -> dict:
    """S3 の5年分の日足。保存しておき、3日以内に取ったものはそれを使う。"""
    return {s: v[0] for s, v in load_s3_daily_tv(data_dir, symbols, progress).items()}


def load_s3_daily_tv(data_dir, symbols: list[str], progress=lambda m: None) -> dict:
    """load_s3_daily と同じだが {銘柄: (日足, 売買代金)}。"""
    from .s3data import _download_to
    d = Path(data_dir) / "s3" / "daily"
    d.mkdir(parents=True, exist_ok=True)
    out = {}
    for i, s in enumerate(symbols, 1):
        p = d / f"{s}.csv"
        if not p.exists() or time.time() - p.stat().st_mtime > 3 * 86400:
            progress(f"S3から日足を取っています {i}/{len(symbols)}（{s}）")
            try:
                _download_to(f"{S3_DAILY}{s}.csv", p)
            except Exception:
                continue
        try:
            bars, tv = parse_csv_tv(p.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        if bars:
            out[s] = (bars, tv)
    return out


def sync_s3_daily(data_dir, progress=lambda m: None) -> Path:
    """S3 の5年分の日足を全銘柄まとめて取る（最初は約800MB・時間がかかる。2回目からは変わった分だけ）。"""
    from .s3data import sync
    d = Path(data_dir) / "s3" / "daily"
    mark = d / ".synced"
    if not mark.exists() or time.time() - mark.stat().st_mtime > 3 * 86400:
        progress("S3から全銘柄の日足を取っています（最初は数分〜十数分かかります）")
        sync(S3_DAILY, d)
        mark.write_text(time.strftime("%Y-%m-%d %H:%M"), encoding="utf-8")
    return d


def pick_universe(days: list[str], files, top: int) -> tuple[list[str], str, str]:
    """試す期間の最初の日（暦で WARMUP 日目）の前20営業日の平均売買代金が多い順に top 銘柄。ETFは除く。
    days: 営業日の暦。files: (銘柄, 日足, 売買代金) を1つずつ出すもの（全部を一度に持たないため）。
    戻り値：(銘柄, 期間の最初の日, 売買代金を数えた期間)"""
    from .s3lab import _is_etf
    days = sorted(days)
    if len(days) <= WARMUP:
        return [], "", ""
    start = days[WARMUP]
    win = days[WARMUP - 20:WARMUP]
    score = {}
    for s, _bars, tv in files:
        if _is_etf(s) or not tv:
            continue
        v = [tv[d] for d in win if d in tv]
        if len(v) >= 15:
            score[s] = sum(v) / len(v)
    got = sorted(score, key=lambda s: -score[s])[:top]
    return got, start, f"{win[0]}〜{win[-1]}"


def suspicious(bars: list[tuple], jump: float = 0.4) -> list[str]:
    """前の日の終値から1日で40%以上動いた日（分割の直し漏れ・おかしい値段の疑い）。"""
    return [b[0] for a, b in zip(bars, bars[1:]) if abs(b[4] / a[4] - 1) >= jump]


def clean(bars: list[tuple], jump: float = 0.4, back: float = 0.2, look: int = 5) -> tuple[list[tuple], list[str]]:
    """1日で40%以上動いた日を直す。
    ・5日以内に元の値段（前の日の終値から20%以内）に戻る → その間の日は値段の間違いとして消す。
    ・戻らない → 分割などの直し漏れとして、それより前の値段を割り合いで直す。
    戻り値：(直した日足, 直した内容の説明)"""
    b = list(bars)
    notes = []
    i = 1
    while i < len(b):
        prev, c = b[i - 1][4], b[i][4]
        if abs(c / prev - 1) < jump:
            i += 1
            continue
        j = next((k for k in range(i + 1, min(len(b), i + 1 + look)) if abs(b[k][4] / prev - 1) <= back), None)
        if j is not None:
            span = b[i][0] if j == i + 1 else f"{b[i][0]}〜{b[j - 1][0]}"
            notes.append(f"{span} を消した（値段の間違い：{prev:g}→{c:g}→{b[j][4]:g}）")
            del b[i:j]
        else:
            r = c / prev
            notes.append(f"{b[i][0]} より前を {r:.4g} 倍にした（分割などの直し漏れ：{prev:g}→{c:g}）")
            b[:i] = [(x[0], x[1] * r, x[2] * r, x[3] * r, x[4] * r) for x in b[:i]]
            i += 1
    return b, notes


# --- 指標（その日の終わりまでのデータで計算。売買には前の日の値を使う） -------------------------
def indicators(bars: list[tuple]) -> dict:
    n = len(bars)
    hi = [b[2] for b in bars]
    lo = [b[3] for b in bars]
    cl = [b[4] for b in bars]
    tr = [hi[0] - lo[0]] + [max(hi[i] - lo[i], abs(hi[i] - cl[i - 1]), abs(lo[i] - cl[i - 1])) for i in range(1, n)]
    atr = [None] * n
    if n >= 20:
        a = sum(tr[:20]) / 20
        atr[19] = a
        for i in range(20, n):
            a = (19 * a + tr[i]) / 20
            atr[i] = a
    # ADX（14日・ワイルダー式）
    adx = [None] * n
    if n >= 30:
        pdm = [0.0] + [max(hi[i] - hi[i - 1], 0) if hi[i] - hi[i - 1] > lo[i - 1] - lo[i] else 0.0 for i in range(1, n)]
        mdm = [0.0] + [max(lo[i - 1] - lo[i], 0) if lo[i - 1] - lo[i] > hi[i] - hi[i - 1] else 0.0 for i in range(1, n)]
        s_tr, s_p, s_m = sum(tr[1:15]), sum(pdm[1:15]), sum(mdm[1:15])
        dx = []
        for i in range(15, n):
            s_tr = s_tr - s_tr / 14 + tr[i]
            s_p = s_p - s_p / 14 + pdm[i]
            s_m = s_m - s_m / 14 + mdm[i]
            pdi, mdi = (100 * s_p / s_tr, 100 * s_m / s_tr) if s_tr > 0 else (0.0, 0.0)
            dx.append(100 * abs(pdi - mdi) / (pdi + mdi) if pdi + mdi > 0 else 0.0)
            if len(dx) == 14:
                a = sum(dx) / 14
                adx[i] = a
            elif len(dx) > 14:
                a = (adx[i - 1] * 13 + dx[-1]) / 14
                adx[i] = a

    def sma(k):
        out, s = [None] * n, 0.0
        for i in range(n):
            s += cl[i]
            if i >= k:
                s -= cl[i - k]
            if i >= k - 1:
                out[i] = s / k
        return out
    return dict(atr=atr, adx=adx, sma50=sma(50), sma200=sma(200), hi=hi, lo=lo, cl=cl)


def _chan(vals, i, k, fn):
    """i 日目の前の k 日（i を含まない）の最大・最小。"""
    return fn(vals[i - k:i]) if i >= k else None


def _ok(filt: str, side: int, ind: dict, i: int) -> bool:
    """i 日目に入ってよいか（前の日 i-1 までのデータで判定）。"""
    j = i - 1
    if filt in ("adx", "both"):
        a = ind["adx"][j]
        if a is None or a < ADX_MIN:
            return False
    if filt in ("ma", "both"):
        s50, s200, c = ind["sma50"][j], ind["sma200"][j], ind["cl"][j]
        if s50 is None or s200 is None:
            return False
        if side > 0 and not (c > s200 and s50 > s200):
            return False
        if side < 0 and not (c < s200 and s50 < s200):
            return False
    return True


# --- 売買の再現 ---------------------------------------------------------------------
def simulate(data: dict, capital: float, entry_n: int, exit_n: int, filt: str, shorts: bool) -> dict:
    """全銘柄で元手を使い回して、毎日の資産と売買を出す。"""
    days = sorted({b[0] for bars in data.values() for b in bars})
    syms = sorted(data)
    idx = {s: {b[0]: i for i, b in enumerate(data[s])} for s in syms}
    ind = {s: indicators(data[s]) for s in syms}
    cash, pos, trades, curve = capital, {}, [], []
    skip_cash = skip_size = 0
    start = None
    for day in days:
        live = [s for s in syms if day in idx[s]]
        last_close = {s: data[s][idx[s][day]][4] for s in live}
        if start is None:
            if not any(idx[s][day] >= WARMUP for s in live):
                continue
            start = day

        def equity():
            return cash + sum(p["side"] * p["qty"] * last_px.get(s, p["px"]) for s, p in pos.items())
        last_px = {s: data[s][idx[s][day] - 1][4] if idx[s][day] > 0 else data[s][idx[s][day]][1]
                   for s in live}
        last_px.update({s: p["last"] for s, p in pos.items() if s not in last_px})
        eq0 = equity()                                  # 朝の資産（前の日の終値で）
        for s in live:
            i = idx[s][day]
            _d, o, h, lo, c = data[s][i]
            x = ind[s]
            n_ = x["atr"][i - 1] if i > 0 else None
            p = pos.get(s)
            if p:                                       # 持っている銘柄：損切り・手じまい・買い増し
                side = p["side"]
                ch = _chan(x["lo"] if side > 0 else x["hi"], i, exit_n, min if side > 0 else max)
                lvl = p["stop"] if ch is None else (max(p["stop"], ch) if side > 0 else min(p["stop"], ch))
                hit = lo <= lvl if side > 0 else h >= lvl
                if hit:
                    px = min(o, lvl) if side > 0 else max(o, lvl)
                    cash += side * p["qty"] * px
                    trades.append(dict(sym=s, side=side, entry=p["entry_day"], exit=day, units=p["units"],
                                       pnl=side * (p["qty"] * px - p["cost"]), why="stop" if lvl == p["stop"] else "exit"))
                    del pos[s]
                    continue
                while p["units"] < MAX_UNITS and p["n"]:
                    nxt = p["last_add"] + side * ADD_STEP * p["n"]
                    if not (h >= nxt if side > 0 else lo <= nxt):
                        break
                    px = max(o, nxt) if side > 0 else min(o, nxt)
                    q = p["unit"]
                    if _gross(pos, last_px) + q * px > equity():
                        skip_cash += 1
                        break
                    cash -= side * q * px
                    p["qty"] += q
                    p["cost"] += q * px
                    p["units"] += 1
                    p["last_add"] = px
                    p["stop"] = px - side * STOP_N * p["n"]
                p["last"] = c
                continue
            if i < WARMUP or not n_ or n_ <= 0:
                continue
            for side in ((1, -1) if shorts else (1,)):
                ch = _chan(x["hi"] if side > 0 else x["lo"], i, entry_n, max if side > 0 else min)
                if ch is None or not (h > ch if side > 0 else lo < ch):
                    continue
                if not _ok(filt, side, x, i):
                    continue
                px = max(o, ch) if side > 0 else min(o, ch)
                q = int(eq0 * RISK / n_ // 100) * 100
                if q <= 0:
                    skip_size += 1
                    break
                if _gross(pos, last_px) + q * px > equity():
                    skip_cash += 1
                    break
                cash -= side * q * px
                stop = px - side * STOP_N * n_
                pos[s] = dict(side=side, qty=q, unit=q, cost=q * px, px=px, units=1, last_add=px, stop=stop, n=n_,
                              entry_day=day, last=c)
                if lo <= stop if side > 0 else h >= stop:      # 同じ日に損切りの値段に届いた（厳しめに、損切りしたとみなす）
                    cash += side * q * stop
                    trades.append(dict(sym=s, side=side, entry=day, exit=day, units=1, pnl=side * (q * stop - q * px), why="stop"))
                    del pos[s]
                break
        last_px.update(last_close)
        curve.append((day, cash + sum(p["side"] * p["qty"] * last_px.get(s, p["last"]) for s, p in pos.items())))
    return dict(curve=curve, trades=trades, skip_cash=skip_cash, skip_size=skip_size, open=len(pos))


def _gross(pos, px):
    return sum(p["qty"] * px.get(s, p["last"]) for s, p in pos.items())


def stats(curve: list, trades: list, capital: float) -> dict:
    if not curve:
        return dict(n=0)
    mid = curve[len(curve) // 2][0]
    hi, dd, flat, longest, prev = capital, 0.0, 0, 0, capital
    years: dict = {}
    for d, v in curve:
        y = d[:4]
        years.setdefault(y, [prev, v])
        years[y][1] = v
        prev = v
        if v >= hi:
            hi, flat = v, 0
        else:
            flat += 1
            longest = max(longest, flat)
            dd = min(dd, v / hi - 1)
    end = curve[-1][1]
    first_end = next(v for d, v in reversed(curve) if d < mid) if curve[0][0] < mid else capital
    nyear = max(1e-9, len(curve) / 245)
    wins = [t["pnl"] for t in trades if t["pnl"] > 0]
    loss = [t["pnl"] for t in trades if t["pnl"] <= 0]
    return dict(n=len(trades), win=round(len(wins) / len(trades), 3) if trades else None,
                total=round(end - capital), cagr=round(((end / capital) ** (1 / nyear) - 1) * 100, 2) if end > 0 else None,
                dd=round(dd * 100, 2), first=round(first_end - capital), second=round(end - first_end),
                avg_win=round(sum(wins) / len(wins)) if wins else None, avg_loss=round(sum(loss) / len(loss)) if loss else None,
                flat_days=longest, years={y: round(b - a) for y, (a, b) in years.items()},
                from_=curve[0][0], to=curve[-1][0], mid=mid)


def bench(bars: list[tuple], capital: float, start: str) -> dict | None:
    b = [x for x in bars if x[0] >= start]
    if len(b) < 2:
        return None
    q = capital / b[0][1]
    curve = [(x[0], capital - q * b[0][1] + q * x[4]) for x in b]
    return stats(curve, [], capital)


def by_symbol(trades: list) -> dict:
    """銘柄ごとの損益（決まった売買だけ）。儲けの多い順10と少ない順3、上位3銘柄を除いた合計。"""
    agg = {}
    for t in trades:
        a = agg.setdefault(t["sym"], [0, 0.0])
        a[0] += 1
        a[1] += t["pnl"]
    rows = sorted(([s, n, round(v)] for s, (n, v) in agg.items()), key=lambda x: -x[2])
    top3 = sum(x[2] for x in rows[:3] if x[2] > 0)
    return dict(best=[x for x in rows if x[2] > 0][:10], worst=[x for x in rows[::-1] if x[2] < 0][:3], top3=top3, count=len(rows))


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    data_dir = cfg.data_dir
    years = max(3, min(20, int(p.get("years") or 10)))
    top = max(1, min(300, int(p.get("top") or 50)))
    capital = max(100_000, float(p.get("capital") or 1_000_000))
    source = "yahoo" if p.get("source") == "yahoo" else "s3"
    universe = "now" if p.get("universe") == "now" else "start"
    want = [c for c in p.get("symbols", []) if c.isalnum() and len(c) == 4]
    how = "指定した銘柄"
    if source == "s3" and not want and universe == "start":
        try:
            d = sync_s3_daily(data_dir, progress)
        except Exception as e:
            return dict(title="タートルズ", error=f"S3から日足を取れませんでした：{e}", summary=dict(n=0))
        names = sorted(x.stem for x in d.glob("*.csv"))

        def read(s):
            try:
                return parse_csv_tv((d / f"{s}.csv").read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValueError):
                return [], {}
        cal = set()
        for s in [BENCH] + LARGE[:5]:                    # 営業日の暦は、ずっとある銘柄から作る
            cal.update(b[0] for b in read(s)[0])

        def each():
            for i, s in enumerate(names, 1):
                if i % 200 == 0:
                    progress(f"銘柄を選んでいます {i}/{len(names)}")
                bars, tv = read(s)
                if bars:
                    yield s, bars, tv
        want, ustart, uwin = pick_universe(sorted(cal), each(), top)
        if not want:
            return dict(title="タートルズ", error="売買代金の列が日足に見つからず、銘柄を選べませんでした", summary=dict(n=0))
        how = f"期間の最初（{ustart}）の前20営業日（{uwin}）の売買代金の上位{len(want)}銘柄（ETFは除く）"
        data = {s: read(s)[0] for s in want + [BENCH]}
        data = {s: v for s, v in data.items() if v}
    else:
        if not want:
            tops = sorted((Path(data_dir) / "s3" / "top").glob("*.txt"))
            got = tops[-1].read_text(encoding="utf-8").split() if tops else []
            want = [c for c in got if len(c) == 4][:top] or LARGE[:top]
            how = f"今の売買代金の上位{len(want)}銘柄（昔から強かった銘柄に偏ります）"
        if source == "s3":
            try:
                data = load_s3_daily(data_dir, want + [BENCH], progress)
            except ValueError as e:
                return dict(title="タートルズ", error=str(e), summary=dict(n=0))
        else:
            data = load_daily(data_dir, want + [BENCH], years, progress)
    bdata = data.pop(BENCH, None)
    fixed = {}
    for s in list(data):
        data[s], notes = clean(data[s])
        if notes:
            fixed[s] = notes
    bench_fixed = []
    if bdata:
        bdata, bench_fixed = clean(bdata)
    data = {s: b for s, b in data.items() if len(b) > WARMUP + 20}
    if not data:
        return dict(title="タートルズ", error=("日足が取れませんでした（S3につながるか確かめてください）" if source == "s3"
                                                 else "日足が取れませんでした（ネットにつながっているか確かめてください）"), summary=dict(n=0))
    rows = []
    k = 0
    total = len(SYSTEMS) * len(FILTERS) * len(SIDES)
    for sk, sname, en, ex in SYSTEMS:
        for fk, fname in FILTERS:
            for dk, dname in SIDES:
                k += 1
                progress(f"計算しています {k}/{total}（{sname[:5]}・{fname[:10]}・{dname}）")
                r = simulate(data, capital, en, ex, fk, dk == "both")
                st = stats(r["curve"], r["trades"], capital)
                bs = by_symbol(r["trades"])
                rows.append(dict(system=sk, system_name=sname, filter=fk, filter_name=fname, side=dk, side_name=dname,
                                 skip_cash=r["skip_cash"], skip_size=r["skip_size"], by_sym=bs,
                                 ex_top3=(st.get("total") or 0) - bs["top3"], **st))
    start = next((r["from_"] for r in rows if r.get("from_")), None)
    b = bench(bdata, capital, start) if bdata and start else None
    first = rows[0] if rows else {}
    span = f"{first.get('from_', '')}〜{first.get('to', '')}"
    return dict(title=f"タートルズ {span}（{len(data)}銘柄・{'S3' if source == 's3' else 'Yahoo'}）", summary=dict(n=len(data)),
                rows=rows, bench=b, source=source, universe=how, fixed=fixed, bench_fixed=bench_fixed,
                bench_bad=suspicious(bdata)[:5] if bdata else [],
                symbols=sorted(data), capital=capital, half=[first.get("from_"), first.get("mid")], second_half=[first.get("mid"), first.get("to")])
