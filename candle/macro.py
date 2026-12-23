"""株以外のデータ（研究専用）：海外の株価指数・先物・金利・為替・商品・暗号資産を Yahoo の日足で取り、
日本の取引日ごとに「前の夜までに分かっていた値」として並べる。カレンダー（SQ・月末など）も作る。

先読みしないための決まり：日本の取引日 D には、日付（日本時間）が D より前の日足だけを使う。
アメリカの D-1 の日足は日本時間 D の朝5〜6時に終わるので、D の寄り付き前に分かっている。
"""
from __future__ import annotations

import json
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from .bars import JST

from datetime import timezone

# Windows cannot convert timestamps before 1970 with fromtimestamp (Errno 22).
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

URL = "https://query1.finance.yahoo.com/v8/finance/chart/{code}"

# (Yahooの番号, 名前, 種類)  ret=騰落率  diff=値の差（金利など）  vix=水準と差
SERIES = (
    ("^GSPC", "S&P500", "ret"), ("^IXIC", "ナスダック", "ret"), ("^DJI", "NYダウ", "ret"),
    ("^RUT", "ラッセル2000（米小型株）", "ret"), ("^SOX", "SOX（米半導体）", "ret"),
    ("ES=F", "S&P500先物", "ret"), ("NQ=F", "ナスダック先物", "ret"), ("NKD=F", "日経平均先物（シカゴ・ドル建て）", "ret"),
    ("^VIX", "VIX（米国の恐怖指数）", "vix"),
    ("^IRX", "米3か月金利", "diff"), ("^FVX", "米5年金利", "diff"), ("^TNX", "米10年金利", "diff"), ("^TYX", "米30年金利", "diff"),
    ("JPY=X", "ドル円", "ret"), ("EURJPY=X", "ユーロ円", "ret"), ("AUDJPY=X", "豪ドル円", "ret"),
    ("CNY=X", "人民元（対ドル）", "ret"), ("DX-Y.NYB", "ドル指数", "ret"),
    ("CL=F", "原油", "ret"), ("GC=F", "金", "ret"), ("HG=F", "銅", "ret"), ("NG=F", "天然ガス", "ret"),
    ("^HSI", "香港ハンセン", "ret"), ("000001.SS", "上海総合", "ret"), ("^KS11", "韓国KOSPI", "ret"),
    ("^TWII", "台湾加権", "ret"), ("^GDAXI", "ドイツDAX", "ret"), ("^FTSE", "イギリスFTSE", "ret"),
    ("BTC-USD", "ビットコイン", "ret"),
)
# 大きく動いた翌日だけ規則性が強くなるかを見る相手（多すぎると偶然が混ざるので絞る）
KEY = ("^GSPC", "^SOX", "JPY=X", "^VIX", "^TNX", "NKD=F")


def parse(payload: dict) -> list[tuple]:
    res = (payload.get("chart", {}).get("result") or [None])[0]
    if not res or not res.get("timestamp"):
        return []
    q = res["indicators"]["quote"][0]
    out = {}
    for i, ts in enumerate(res["timestamp"]):
        c = q["close"][i]
        if c is None:
            continue
        d = (EPOCH + timedelta(seconds=ts)).astimezone(JST).strftime("%Y-%m-%d")
        out[d] = (d, float(c))
    return [out[d] for d in sorted(out)]


def fetch(code: str) -> list[tuple]:
    import requests
    r = requests.get(URL.format(code=code), params={"interval": "1d", "period1": int(time.time()) - 10 * 366 * 86400, "period2": int(time.time()) + 86400},
                     headers={"User-Agent": "Mozilla/5.0"}, timeout=60)
    r.raise_for_status()
    from .seasonal import daily
    bars = parse(r.json())
    if bars and not daily(bars):
        raise RuntimeError(f"日足ではないデータが返りました（{len(bars)}本）")
    return bars


def load_all(data_dir, progress=lambda m: None) -> tuple[dict, list[str]]:
    """全部の系列 {番号: [(日付, 終値)]}。1日1回だけ取り直す。取れなかったものは一覧で返す。"""
    d = Path(data_dir) / "macro"
    d.mkdir(parents=True, exist_ok=True)
    out, failed = {}, []
    for n, (code, name, _k) in enumerate(SERIES, 1):
        p = d / (code.replace("^", "_").replace("=", "_").replace(".", "_") + ".json")
        try:
            if time.time() - p.stat().st_mtime < 20 * 3600:
                from .seasonal import daily
                cached = [tuple(x) for x in json.loads(p.read_text(encoding="utf-8"))]
                if daily(cached):
                    out[code] = cached
                    continue
        except (OSError, ValueError):
            pass
        progress(f"株以外のデータを取っています {name}（{n}/{len(SERIES)}）")
        try:
            bars = fetch(code)
            if bars:
                p.write_text(json.dumps(bars), encoding="utf-8")
                out[code] = bars
            else:
                failed.append(name)
        except Exception as e:
            if p.exists():
                out[code] = [tuple(x) for x in json.loads(p.read_text(encoding="utf-8"))]
            failed.append(f"{name}（{str(e)[:60]}）")
        time.sleep(0.4)
    return out, failed


def features(days: list[str], data: dict) -> dict:
    """日本の取引日ごとの、株以外の特徴 {日付: {名前: 値}}。前の夜までに分かっている値だけ。"""
    kind = {c: k for c, _n, k in SERIES}
    out = {d: {} for d in days}
    for code, bars in data.items():
        if len(bars) < 3:
            continue
        ds = [b[0] for b in bars]
        j = 0
        for d in days:
            while j < len(ds) and ds[j] < d:
                j += 1
            k = j - 1                        # d より前の最後の日足
            if k < 1:
                continue
            gap_days = (date.fromisoformat(d) - date.fromisoformat(ds[k])).days
            if gap_days > 5:
                continue                     # 長く止まっている（祝日の連続など）ときは使わない
            c0, c1 = bars[k - 1][1], bars[k][1]
            if kind[code] == "diff":
                out[d][code] = c1 - c0
            elif kind[code] == "vix":
                out[d][code] = c1 - c0
                out[d]["^VIX_level"] = c1
            elif c0:
                out[d][code] = c1 / c0 - 1
    for d in days:
        out[d].update(calendar(d, days))
    return out


def _second_friday(y: int, m: int) -> date:
    x = date(y, m, 1)
    x += timedelta(days=(4 - x.weekday()) % 7)
    return x + timedelta(days=7)


def calendar(d: str, days: list[str]) -> dict:
    """カレンダーの特徴（1/0）。取引日の一覧から、月末・月初などを決める。"""
    x = date.fromisoformat(d)
    i = days.index(d) if d in days else -1
    nxt = days[i + 1] if 0 <= i < len(days) - 1 else None
    prv = days[i - 1] if i > 0 else None
    sq = _second_friday(x.year, x.month)
    return {
        "cal_sq": 1.0 if x == sq else 0.0,
        "cal_bigsq": 1.0 if x == sq and x.month in (3, 6, 9, 12) else 0.0,
        "cal_sqweek": 1.0 if 0 <= (sq - x).days <= 4 else 0.0,
        "cal_monthend": 1.0 if nxt and nxt[:7] != d[:7] else 0.0,
        "cal_monthstart": 1.0 if prv and prv[:7] != d[:7] else 0.0,
        "cal_gotobi": 1.0 if x.day % 5 == 0 else 0.0,
        "cal_monday": 1.0 if x.weekday() == 0 else 0.0,
        "cal_friday": 1.0 if x.weekday() == 4 else 0.0,
    }


NAMES = dict({c: n for c, n, _k in SERIES}, **{
    "^VIX_level": "VIXの水準", "cal_sq": "SQの日", "cal_bigsq": "メジャーSQの日（3・6・9・12月）",
    "cal_sqweek": "SQの週", "cal_monthend": "月末の最後の取引日", "cal_monthstart": "月初の最初の取引日",
    "cal_gotobi": "5・10日（ゴトー日）", "cal_monday": "月曜日", "cal_friday": "金曜日"})
