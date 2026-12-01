"""割安ゾーンの押し目（上昇の後、割高ゾーンから割安ゾーンまで押して、止まって戻した）。通知と記録のみ。

  1. その日の上昇（安値→高値）がある（値幅0.4%以上）
  2. 高値の後、割高ゾーン（上半分）から割安ゾーン（下半分）に落ちてきた
  3. 割安ゾーンの中で、内部流動性（まだ割られていない安値）か、割安ゾーンのFVGにタッチした
  4. 止まって戻し始めた：押しの安値の後、終値が直前の足の高値より上で終わった
  5. 上昇の起点（いちばん下）は割っていない
  6. 割安ゾーンの中の押し安値（内部流動性）を、下に残さず食っている
  7. 14:30 より前

損切りは押しの安値の少し下、利確は上昇の高値（上の流動性）。リスクリワードも出す。
しきい値は初期値で、検証はこれから。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Sequence

from .bars import Bar
from .fvg import FvgParams, find_fvgs, find_leg


@dataclass(frozen=True)
class DipParams:
    min_leg: float = 0.004       # 上昇とみなす最小の値幅（安値比）
    recent: int = 5              # 押しの安値から、この本数以内に戻し始めたこと
    touch_tol: float = 0.0005    # 「タッチした」とみなす余裕（価格比）
    last_entry: str = "14:30"    # これより後は買わない（引けまでに目標まで届く時間がない）
    stop_buffer: float = 0.0005  # 損切りは、押しの安値のさらにこの割合だけ下（流動性の真下に置かない）


@dataclass
class DipSignal:
    symbol: str
    time: datetime
    price: float
    low: float                   # 損切り（押しの安値）
    target: float
    note: str
    conditions: list = field(default_factory=list)
    metrics: dict = field(default_factory=dict)


def leg_lows(bars: Sequence[Bar], il: int, ih: int) -> list[float]:
    """上昇の途中にできた押し安値（内部流動性）。直前の足より安く、その後2本より安い足の安値。

    上昇中は、左右3本で比べる普通の押し安値がほとんどできないので、左は1本だけで比べる。
    """
    out = []
    for i in range(il + 1, ih - 1):
        if bars[i].low <= bars[i - 1].low and all(bars[i].low < bars[k].low for k in (i + 1, i + 2)):
            out.append(bars[i].low)
    return out


def detect(bars: Sequence[Bar], p: DipParams | None = None) -> DipSignal | None:
    """最後の足が確定した時点で、割安ゾーンの押し目から戻し始めたかを判定する。bars は当日の足。"""
    p = p or DipParams()
    n = len(bars)
    if n < 10:
        return None
    cur, before = bars[-1], bars[-2]
    # 上昇は、押しの手前までで探す（押しの最中に高値が変わらないよう、最後の数本は除く）
    leg = find_leg(bars[:-1], FvgParams(leg_lookback=400, min_leg=p.min_leg))
    if leg is None:
        return None
    il, ih = leg
    low, high = min(b.low for b in bars[il:ih + 1]), bars[ih].high
    mid = (low + high) / 2
    after = bars[ih + 1:]
    if len(after) < 2:
        return None
    # 押しの安値（高値の後のいちばん安い足）。そこから recent 本以内に戻し始めていること
    j = min(range(ih + 1, n), key=lambda i: (bars[i].low, -i))
    dip = bars[j].low
    if not (low < dip < mid) or n - 1 - j > p.recent or j == n - 1:
        return None
    if not any(b.high > mid for b in bars[ih:j]):
        return None                                   # 割高ゾーンから落ちてきたこと
    if not cur.close > before.high:
        return None                                   # 戻し始めた（直前の足の高値より上で終わった）
    if any(bars[k].close > bars[k - 1].high for k in range(j + 1, n - 1)):
        return None                                   # すでに戻し始めていた（そのとき判定済み）
    if cur.start.strftime("%H:%M") >= p.last_entry:
        return None
    # 割安ゾーンの中の、上昇の途中にできた押し安値（内部流動性）が、まだ下に残っていれば見送る
    # （下の流動性を食い切ってから上へ向かう、という考え方。残っていれば、まだ下へ行く途中）
    left = [lv for lv in leg_lows(bars, il, ih) if lv < dip and lv > low and lv <= mid
            and not any(b.low < lv for b in bars[ih:])]
    if left:
        return None
    tol = dip * p.touch_tol
    # タッチしたもの：割安ゾーンの内部流動性（押しの前にできた、まだ割られていなかった安値）か、FVG
    pool = [lv for lv in leg_lows(bars, il, ih) if lv <= mid and dip <= lv + tol]
    fvgs = [(b, t) for _, b, t in find_fvgs(bars, il, ih, FvgParams().min_gap) if (b + t) / 2 <= mid and dip <= t + tol]
    if not pool and not fvgs:
        return None
    what = (f"内部流動性 {max(pool):,.1f}" if pool else "") + ("・" if pool and fvgs else "") + \
           (f"FVG {fvgs[-1][0]:,.1f}〜{fvgs[-1][1]:,.1f}" if fvgs else "")
    stop = dip * (1 - p.stop_buffer)
    risk = cur.close - stop
    if risk <= 0:
        return None
    rr = (high - cur.close) / risk
    note = (f"上昇 {low:,.1f}→{high:,.1f} の割安ゾーン（{mid:,.1f}以下）まで押して、{what} にタッチ。"
            f"押しの安値 {dip:,.1f} から戻し始めた。買い {cur.close:,.1f}／損切り {stop:,.1f}／利確 {high:,.1f}"
            f"（リスクリワード 1:{rr:.1f}{'' if rr >= 2 else '※2未満'}）")
    conditions = [
        dict(key="leg", label="その日の上昇", ok=True,
             text=f"{bars[il].start:%H:%M} の {low:,.1f}円から {bars[ih].start:%H:%M} の {high:,.1f}円まで。真ん中は {mid:,.1f}円。"),
        dict(key="drop", label="割高ゾーンから割安ゾーンへ", ok=True,
             text=f"高値の後、真ん中の {mid:,.1f}円を割って、{bars[j].start:%H:%M} に {dip:,.1f}円まで押した。"),
        dict(key="touch", label="内部流動性かFVGにタッチ", ok=True, text=f"{what} にタッチした。"),
        dict(key="cleared", label="割安ゾーンの下の流動性を食った", ok=True,
             text="上昇の途中にできた押し安値のうち、押しの安値より下に残っているものは無い。"),
        dict(key="turn", label="戻し始めた", ok=True,
             text=f"終値 {cur.close:,.1f}円が、直前の足の高値 {before.high:,.1f}円より上で終わった。"),
        dict(key="rr", label="リスクリワード1:2以上", ok=rr >= 2,
             text=f"損切りまで {risk:,.1f}円、利確（上昇の高値）まで {high - cur.close:,.1f}円。1:{rr:.1f}。"),
    ]
    metrics = dict(entry=cur.close, stop=stop, dip=dip, target=high, rr=round(rr, 2), leg_low=low, leg_high=high, mid=mid,
                   pool=max(pool) if pool else None, fvg=list(fvgs[-1]) if fvgs else None,
                   leg_time=bars[ih].start.isoformat(), outcome=None, outcome_label="判定中", result_seconds=None)
    return DipSignal(cur.symbol, cur.end, cur.close, stop, high, note, conditions, metrics)
