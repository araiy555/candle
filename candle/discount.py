"""割安ゾーンの押し目（上昇の後、割高ゾーンから割安ゾーンまで押して、止まって戻した）。通知と記録のみ。

  1. その日の上昇（安値→高値）がある（値幅0.4%以上）
  2. 高値の後、割高ゾーン（上半分）から割安ゾーン（下半分）に落ちてきた
  3. 割安ゾーンの中で、内部流動性（まだ割られていない安値）か、割安ゾーンのFVGにタッチした
  4. 上昇を確認：押しの途中の最後の戻り高値を、終値で上に抜けた
  5. 上昇の起点（いちばん下）は割っていない
  6. 11:30 より前（午前だけ）
  7. 買う値段がまだ割安ゾーンの中（真ん中より下）で、リスクリワードが1:2以上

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
    recent: int = 20             # 押しの安値から、この本数以内に上昇を確認したこと
    touch_tol: float = 0.0005    # 「タッチした」とみなす余裕（価格比）
    last_entry: str = "11:30"    # これより後は買わない。検証で午後の買いは負けが多かったので午前だけ（前は14:30）
    stop_buffer: float = 0.003   # 損切りは、押しの安値のさらにこの割合だけ下（流動性の真下に置かない）。検証で 0.05%→0.3%
    min_rr: float = 2.0          # リスクリワード（利確までの値幅÷損切りまでの値幅）がこれ未満なら買わない
    vol_mult: float = 0.0        # 0より大きいと、抜けた足の出来高が直前の平均のこの倍以上のときだけ（0は見ない）
    confirm_tf: int = 1          # 5 にすると、上昇の確認を5分足の戻り高値で見る（5分足の確定時に判定）
    # 以下は売買するとき（エンジン）の条件。過去データの検証（19日・48銘柄）で決めた
    htf_up: bool = True          # 1時間足が上向きのときだけ買う
    use_vwap: bool = False       # VWAPより下でも買う（設定画面の「VWAPの条件」はこの手法には使わない）
    lunch_exit: str = "11:25"    # 前場の終わりに、利益が出ていない分は売る（昼休みをまたがない）。"" なら売らない
    be_at: float = 2.0           # 損切りを買値へ上げる利益（R）。2.0 なら +2Rで買値、+3Rで+1R…（前は1.0）
    no_retry: bool = True        # その日に負けた銘柄は、もう買わない
    runner_pct: float = 0.0      # 0より大きいと、利確の値段に届いても売らず、そこから高値の runner_pct % 下に追従する
    # 以下は検証用の追加条件（初期値は使わない＝テスト売買は今までどおり）
    skip_open_leg_min: int = 0   # 0より大きいと、上昇の起点が寄り付きからこの分数以内なら使わない（寄り付きの急騰だけの上昇）
    max_entry_pos: float = 0.5   # 買う値段が、上昇の安値からこの割合より下のときだけ（0.5＝真ん中。0.4ならもっと深い押し）
    vwap_down_skip: bool = False # True なら、VWAPより下で、VWAPが下向き（10本前より下）のときは買わない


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


def _confirm_htf(bars: Sequence[Bar], ih: int, j: int, minutes: int, vol_mult: float = 0.0) -> float | None:
    """長い足（minutes 分足）で上昇を確認する。最後の足でその長い足が確定し、その終値が押しの途中の
    戻り高値を初めて上に抜けたら、その戻り高値を返す。そうでなければ None。"""
    from .mtf import aggregate
    if bars[-1].end.minute % minutes:
        return None                                   # 長い足がまだ確定していない
    big = aggregate(bars[ih + 1:], minutes)
    jt = bars[j].start.replace(minute=bars[j].start.minute - bars[j].start.minute % minutes, second=0, microsecond=0)
    J = next((k for k, b in enumerate(big) if b.start == jt), None)
    if J is None or J < 1 or J == len(big) - 1:
        return None
    ups = [k for k in range(J) if big[k].close > big[k].open]
    confirm = max(b.high for b in big[ups[-1]:J]) if ups else big[J - 1].high
    if not big[-1].close > confirm or any(b.close > confirm for b in big[J + 1:-1]):
        return None
    if vol_mult > 0:
        prev = [b.volume for b in big[-5:-1]]
        if not prev or big[-1].volume < vol_mult * sum(prev) / len(prev):
            return None
    return confirm


STAGES = ("上昇あり", "割安ゾーンまで押した", "割高ゾーンから落ちてきた", "戻り高値を終値で抜けた", "買える時刻（11:30まで）",
          "内部流動性かFVGにタッチ", "買う値段が割安ゾーンの中", "リスクリワードが足りる")


def _stop(trace, passed: int, why: str = ""):
    """判定をどこまで通ったか（trace["passed"]）と、特別な理由（trace["why"]）を残して None を返す。調査用。"""
    if trace is not None:
        trace["passed"], trace["why"] = passed, why
    return None


def detect(bars: Sequence[Bar], p: DipParams | None = None, trace: dict | None = None) -> DipSignal | None:
    """最後の足が確定した時点で、割安ゾーンの押し目から戻し始めたかを判定する。bars は当日の足。

    trace に dict を渡すと、条件をいくつ通ったか（STAGES の何番目まで）を passed に入れる（買える合図なら 8）。
    """
    p = p or DipParams()
    n = len(bars)
    if n < 10:
        return _stop(trace, 0)
    cur = bars[-1]
    # 上昇は、押しの手前までで探す（押しの最中に高値が変わらないよう、最後の数本は除く）
    leg = find_leg(bars[:-1], FvgParams(leg_lookback=400, min_leg=p.min_leg))
    if leg is None:
        return _stop(trace, 0)
    il, ih = leg
    low, high = min(b.low for b in bars[il:ih + 1]), bars[ih].high
    mid = (low + high) / 2
    if p.skip_open_leg_min > 0:
        st = bars[il].start
        if (st.hour - 9) * 60 + st.minute < p.skip_open_leg_min:
            return _stop(trace, 0, f"上昇の起点が寄り付きから{p.skip_open_leg_min}分以内（寄り付きの急騰）なので使わない")
    after = bars[ih + 1:]
    if len(after) < 2:
        return _stop(trace, 1)
    # 押しの安値（高値の後のいちばん安い足）。そこから recent 本以内に戻し始めていること
    j = min(range(ih + 1, n), key=lambda i: (bars[i].low, -i))
    dip = bars[j].low
    if not (low < dip < mid) or n - 1 - j > p.recent or j == n - 1:
        return _stop(trace, 1)
    if not any(b.high > mid for b in bars[ih:j]):
        return _stop(trace, 2)                                   # 割高ゾーンから落ちてきたこと
    # 上昇の確認：押しの途中の、最後の戻り高値を、終値で上に抜けた
    # 戻り高値＝押しの途中で最後に戻した（陽線の）足から、押しの安値の直前までの高値。
    # 一直線に下げた（陽線が無い）ときは、押しの安値の直前の足の高値
    if p.confirm_tf > 1:
        confirm = _confirm_htf(bars, ih, j, p.confirm_tf, p.vol_mult)
        if confirm is None:
            return _stop(trace, 3)
    else:
        ups = [k for k in range(ih + 1, j) if bars[k].close > bars[k].open]
        confirm = max(b.high for b in bars[ups[-1]:j]) if ups else bars[j - 1].high
        if not cur.close > confirm:
            return _stop(trace, 3)
        if any(b.close > confirm for b in bars[j + 1:-1]):
            return _stop(trace, 3, "戻り高値はすでに抜けた後（そのときに判定済み）")   # すでに抜けていた
        if p.vol_mult > 0:
            prev = [b.volume for b in bars[-21:-1]]
            if not prev or cur.volume < p.vol_mult * sum(prev) / len(prev):
                return _stop(trace, 3)                           # 抜けた足の出来高が少ない（買いが入っていない）
    if cur.start.strftime("%H:%M") >= p.last_entry:
        return _stop(trace, 4, f"{p.last_entry}を過ぎたので買わない（買うのは{p.last_entry}まで）")
    tol = dip * p.touch_tol
    # タッチしたもの：割安ゾーンの内部流動性（押しの前にできた、まだ割られていなかった安値）か、FVG
    pool = [lv for lv in leg_lows(bars, il, ih) if lv <= mid and dip <= lv + tol]
    fvgs = [(b, t) for _, b, t in find_fvgs(bars, il, ih, FvgParams().min_gap) if (b + t) / 2 <= mid and dip <= t + tol]
    if not pool and not fvgs:
        return _stop(trace, 5)
    what = (f"内部流動性 {max(pool):,.1f}" if pool else "") + ("・" if pool and fvgs else "") + \
           (f"FVG {fvgs[-1][0]:,.1f}〜{fvgs[-1][1]:,.1f}" if fvgs else "")
    if cur.close > mid:
        return _stop(trace, 6)                                   # 戻りすぎて、買う値段が割高ゾーン（真ん中より上）になった
    if p.max_entry_pos < 0.5 and cur.close > low + (high - low) * p.max_entry_pos:
        return _stop(trace, 6, f"買う値段が上昇の下から{p.max_entry_pos * 100:.0f}%より上（押しが浅い）")
    if p.vwap_down_skip:
        def _vw(bs):
            v = sum(b.volume for b in bs)
            return sum((b.high + b.low + b.close) / 3 * b.volume for b in bs) / v if v else None
        now, before = _vw(bars), _vw(bars[:-10])
        if now and before and cur.close < now and now < before:
            return _stop(trace, 6, f"VWAP（{now:,.1f}）より下で、VWAPが下向き")
    stop = dip * (1 - p.stop_buffer)
    risk = cur.close - stop
    if risk <= 0:
        return _stop(trace, 7)
    rr = (high - cur.close) / risk
    if rr < p.min_rr:
        return _stop(trace, 7)                                   # 利確までの値幅が、損切りまでの値幅の2倍に足りない
    note = (f"上昇 {low:,.1f}→{high:,.1f} の割安ゾーン（{mid:,.1f}以下）まで押して、{what} にタッチ。"
            f"押しの安値 {dip:,.1f} から上げて、戻り高値 {confirm:,.1f} を抜けた。買い {cur.close:,.1f}／損切り {stop:,.1f}／利確 {high:,.1f}"
            f"（リスクリワード 1:{rr:.1f}）")
    conditions = [
        dict(key="leg", label="その日の上昇", ok=True,
             text=f"{bars[il].start:%H:%M} の {low:,.1f}円から {bars[ih].start:%H:%M} の {high:,.1f}円まで。真ん中は {mid:,.1f}円。"),
        dict(key="drop", label="割高ゾーンから割安ゾーンへ", ok=True,
             text=f"高値の後、真ん中の {mid:,.1f}円を割って、{bars[j].start:%H:%M} に {dip:,.1f}円まで押した。"),
        dict(key="touch", label="内部流動性かFVGにタッチ", ok=True, text=f"{what} にタッチした。"),
        dict(key="turn", label="上昇を確認", ok=True,
             text=f"終値 {cur.close:,.1f}円が、押しの途中の戻り高値 {confirm:,.1f}円を上に抜けた。"),
        dict(key="in_zone", label="買う値段が割安ゾーンの中", ok=True,
             text=f"買う値段 {cur.close:,.1f}円は、真ん中の {mid:,.1f}円より下。"),
        dict(key="rr", label="リスクリワード1:2以上", ok=rr >= 2,
             text=f"損切りまで {risk:,.1f}円、利確（上昇の高値）まで {high - cur.close:,.1f}円。1:{rr:.1f}。"),
    ]
    if trace is not None:
        trace["passed"] = len(STAGES)
    metrics = dict(entry=cur.close, stop=stop, dip=dip, confirm=confirm, target=high, rr=round(rr, 2), leg_low=low, leg_high=high, mid=mid,
                   pool=max(pool) if pool else None, fvg=list(fvgs[-1]) if fvgs else None,
                   leg_time=bars[ih].start.isoformat(), outcome=None, outcome_label="判定中", result_seconds=None)
    return DipSignal(cur.symbol, cur.end, cur.close, stop, high, note, conditions, metrics)
