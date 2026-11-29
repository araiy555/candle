"""バリューエリア上抜け（出来高が少ないのに上に抜けた足を買う）。通知と記録のみ。

15分足で判断する手法。前のセッション（前日）で売買が集中した価格帯＝バリューエリアまで株価が
戻ってきた後、次の3つがそろった足を買いの合図とする。

  1. 終値が、直前の足の高値より上
  2. 終値が、前日のバリューエリアの上端（VAH）を一定以上（株価の0.1%）超えている
  3. 出来高が、直前の足より減っている、または過去20本の平均より少ない

その前に確かめること:
  ・上昇トレンド … 当日ここまでのバリューエリアが、前日のバリューエリアより上にずれている
  ・構造の安値 … 直近の上昇の途中で、いったん下げた場面の最安値。ここを割ったら、その日は見送る
  ・株価が前日のバリューエリアまで戻ってきた（ヒゲで触れるだけでもよい）

損切りは合図の足の安値、利確は損切り幅の2倍（ただし構造の高値＝直近の上昇の高値まで）。

用語:
  バリューエリア … その日の出来高のおよそ7割が集まった価格帯。上端が VAH、下端が VAL
  有効なローソク足 … 実体が、上下のヒゲのうち長いほうより長い足

「構造の安値」は、元の手法では人が目で決める部分があり、ここでは近い形で自動化している。
しきい値は元の記事の値で、こちらでの検証はこれから。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Sequence

from .bars import Bar


@dataclass(frozen=True)
class VaParams:
    share: float = 0.70          # バリューエリアに含める出来高の割合
    bin_pct: float = 0.0005      # 出来高分布の価格の刻み（価格比）
    over: float = 0.001          # VAHを何%以上超えたら「上に抜けた」とみなすか（株価の0.1%）
    vol_avg: int = 20            # 出来高の平均を取る本数
    rr: float = 2.0              # 利確は損切り幅の何倍か
    lookback: int = 40           # 構造の高値・安値を探す本数（15分足）


@dataclass
class VaSignal:
    symbol: str
    time: datetime
    price: float                 # 買う価格（合図の足の終値）
    low: float                   # 損切り（合図の足の安値）
    target: float
    note: str
    conditions: list = field(default_factory=list)
    metrics: dict = field(default_factory=dict)


RESULTS = {"target": "利確に到達", "stop": "損切りに到達", "timeout": "引けまで届かず"}


def value_area(bars: Sequence[Bar], p: VaParams | None = None) -> dict | None:
    """出来高のおよそ7割が集まった価格帯。POC から、出来高の多い側へ1段ずつ広げていく。"""
    p = p or VaParams()
    bars = [b for b in bars if b.volume > 0]
    if not bars:
        return None
    lo, hi = min(b.low for b in bars), max(b.high for b in bars)
    step = max(hi * p.bin_pct, 1e-9)
    n = max(1, int((hi - lo) / step) + 1)
    hist = [0.0] * n
    for b in bars:
        a, z = int((b.low - lo) / step), min(n - 1, int((b.high - lo) / step))
        share = b.volume / (z - a + 1)
        for i in range(a, z + 1):
            hist[i] += share
    total = sum(hist)
    top = bottom = poc = max(range(n), key=lambda i: hist[i])
    got = hist[poc]
    while got < total * p.share and (bottom > 0 or top < n - 1):
        up = hist[top + 1] if top < n - 1 else -1.0
        down = hist[bottom - 1] if bottom > 0 else -1.0
        if up >= down:
            top += 1
            got += up
        else:
            bottom -= 1
            got += down
    return dict(val=lo + bottom * step, vah=lo + (top + 1) * step, poc=lo + (poc + 0.5) * step)


def valid(b: Bar) -> bool:
    """有効なローソク足：実体が、上下のヒゲのうち長いほうより長い。"""
    body = abs(b.close - b.open)
    return body > max(b.high - max(b.open, b.close), min(b.open, b.close) - b.low)


def structure(bars: Sequence[Bar], p: VaParams | None = None) -> dict | None:
    """構造の高値と安値。

    高値：直近 lookback 本の最高値。
    安値：その高値に向かう上昇の途中で、いったん下げた場面（陰線の連続）のうち、有効な陰線を含む
          いちばん新しいものの最安値（下げ止まった次の足も含める）。見つからなければ None。
    """
    p = p or VaParams()
    seg = list(bars[-p.lookback:])
    if len(seg) < 3:
        return None
    ih = max(range(len(seg)), key=lambda i: (seg[i].high, i))
    j = next((i for i in range(ih - 1, -1, -1) if seg[i].close < seg[i].open and valid(seg[i])), None)
    if j is None:
        return None
    a = z = j
    while a > 0 and seg[a - 1].close < seg[a - 1].open:
        a -= 1
    while z + 1 < ih and seg[z + 1].close < seg[z + 1].open:
        z += 1
    low = min(b.low for b in seg[a:min(len(seg), z + 2)])
    return dict(high=seg[ih].high, high_time=seg[ih].start.isoformat(), low=low, low_time=seg[j].start.isoformat())


def detect(prev_day: Sequence[Bar], today: Sequence[Bar], today_base: Sequence[Bar],
           prev_base: Sequence[Bar], p: VaParams | None = None) -> VaSignal | None:
    """最後の15分足（today[-1]）が、買いの合図かを判定する。

    prev_day / today は15分足、prev_base / today_base は元の短い足（バリューエリアの計算用）。
    """
    p = p or VaParams()
    if len(today) < 2 or not prev_base:
        return None
    cur, before = today[-1], today[-2]
    pva, tva = value_area(prev_base, p), value_area(today_base, p)
    if pva is None or tva is None:
        return None
    allb = list(prev_day) + list(today)
    st = structure(allb[:-1], p)                       # 合図の足より前で決める
    trend = (tva["val"] + tva["vah"]) / 2 > (pva["val"] + pva["vah"]) / 2
    touched = any(b.low <= pva["vah"] and b.high >= pva["val"] for b in today[:-1]) or \
        (cur.low <= pva["vah"] and cur.high >= pva["val"])
    held = st is not None and min(b.low for b in today) >= st["low"]
    above_prev = cur.close > before.high
    over_vah = cur.close >= pva["vah"] * (1 + p.over)
    hist = allb[-(p.vol_avg + 1):-1]
    avg = sum(b.volume for b in hist) / len(hist) if hist else 0.0
    quiet_prev, quiet_avg = cur.volume < before.volume, cur.volume < avg
    conds = [
        dict(key="trend", label="上昇トレンド", ok=trend,
             text=f"当日のバリューエリア {tva['val']:,.1f}〜{tva['vah']:,.1f}円が、前日の "
                  f"{pva['val']:,.1f}〜{pva['vah']:,.1f}円より{'上' if trend else '上ではない'}。"),
        dict(key="structure", label="構造の安値を割っていない", ok=held,
             text=(f"構造の安値 {st['low']:,.1f}円。当日の安値は {min(b.low for b in today):,.1f}円。" if st
                   else "構造の安値を決められなかった（直近の上昇の中に、有効な陰線が無い）。")),
        dict(key="touch", label="前日のバリューエリアまで戻った", ok=touched,
             text=f"前日のバリューエリア {pva['val']:,.1f}〜{pva['vah']:,.1f}円に、当日の足が触れ"
                  f"{'た' if touched else 'ていない'}。"),
        dict(key="close", label="直前の足の高値より上で終わった", ok=above_prev,
             text=f"終値 {cur.close:,.1f}円、直前の足の高値 {before.high:,.1f}円。"),
        dict(key="vah", label="前日のVAHを超えた", ok=over_vah,
             text=f"終値 {cur.close:,.1f}円、前日のVAH {pva['vah']:,.1f}円"
                  f"（基準 {pva['vah'] * (1 + p.over):,.1f}円以上＝VAHの{p.over * 100:g}%上）。"),
        dict(key="volume", label="出来高が少ない", ok=quiet_prev or quiet_avg,
             text=f"出来高 {cur.volume:,.0f}株。直前の足 {before.volume:,.0f}株、過去{len(hist)}本の平均 {avg:,.0f}株。"
                  f"{'直前より減っている。' if quiet_prev else ''}{'平均より少ない。' if quiet_avg else ''}"),
    ]
    if not all(c["ok"] for c in conds):
        return None
    risk = cur.close - cur.low
    if risk <= 0:
        return None
    target = cur.close + risk * p.rr
    capped = st["high"] > cur.close and st["high"] < target
    if capped:
        target = st["high"]                              # 構造の高値より上は狙わない
    rr = (target - cur.close) / risk
    note = (f"買い {cur.close:,.1f}円／損切り {cur.low:,.1f}円／利確 {target:,.1f}円"
            f"（リスクリワード 1:{rr:.1f}{'。構造の高値まで' if capped else ''}）。"
            f"前日のVAH {pva['vah']:,.1f}円を上に抜けた。出来高は{'直前より減少' if quiet_prev else '平均より少ない'}")
    metrics = dict(entry=cur.close, stop=cur.low, target=target, rr=round(rr, 2), capped=capped,
                   prev_val=pva["val"], prev_vah=pva["vah"], prev_poc=pva["poc"],
                   today_val=tva["val"], today_vah=tva["vah"], structure_low=st["low"], structure_high=st["high"],
                   volume=cur.volume, prev_volume=before.volume, avg_volume=avg,
                   quiet_prev=quiet_prev, quiet_avg=quiet_avg, outcome=None, outcome_label="判定中",
                   result_seconds=None)
    return VaSignal(cur.symbol, cur.end, cur.close, cur.low, target, note, conds, metrics)
