"""流動性タッチの検出（下の流動性にタッチ→上へ、上の流動性にタッチ→下へ）。

買った人たちの損切り注文は、直近の目立つ安値の少し下にたまりやすい（流動性プール）。
株価がその安値を割ると損切りの売りが一斉に出て、大口の買い手はその売りを相手に買う。
売りが出尽くすと反転上昇する。板には見えないので、チャートから次の形を探す。

  流動性プール : 直近の押し安値（左右の足より安い安値）で、まだ割られていないもの
  スイープ     : その安値を下回った後、すぐに安値の上まで戻して引ける
  買いの裏付け : 割り込んだ足の出来高が、平均より大きく増えている

しきい値は初期値で、実データでの検証はこれから。通知と記録だけを行い、売買には使わない。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Sequence

from .bars import Bar


@dataclass(frozen=True)
class SweepParams:
    lookback: int = 330          # 流動性を探す本数（1分足で当日すべて）
    pivot: int = 3               # 押し安値と認める左右の本数
    min_age: int = 5             # 押し安値ができてから、これ以上の本数が経っていること
    reclaim_bars: int = 2        # 割り込んでから、この本数以内に安値の上へ戻すこと
    max_depth: float = 0.01      # 割り込みがこれより深い場合は対象外（急落であって、狩りではない）
    vol_avg: int = 10
    vol_mult: float = 2.0        # 平均の何倍で「出来高が増えた」とみなすか
    breakout_vol: float = 1.5    # ブレイクアウトの足の出来高が、平均の何倍以上なら「買いが入った」とみなすか
    major: int = 10              # 外部流動性とみなす大きな波：左右この本数の中で一番安い（高い）
    bos_lookback: int = 330      # 高値ブレイクと、上昇（安値→高値）を探す本数。当日すべて
    min_leg: float = 0.004       # 上昇とみなす最小の値幅（安値比）


@dataclass
class SweepSignal:
    symbol: str
    time: datetime
    price: float                 # 戻した足の終値
    level: float                 # 流動性プール（割られた押し安値）
    level_time: datetime
    low: float                   # 割り込んだ安値
    note: str
    conditions: list = field(default_factory=list)
    metrics: dict = field(default_factory=dict)


def pools(bars: Sequence[Bar], p: SweepParams | None = None, upto: int | None = None) -> list[tuple[int, float]]:
    """まだ割られていない押し安値を (足の位置, 安値) で返す。upto より前の足だけで判定する。"""
    p = p or SweepParams()
    n = len(bars) if upto is None else upto
    out = []
    for i in range(max(0, n - p.lookback), n - p.pivot):
        low = bars[i].low
        if any(bars[j].low < low for j in range(max(0, i - p.pivot), i + p.pivot + 1) if j != i):
            continue
        if any(bars[j].low < low for j in range(i + 1, n)):
            continue                                  # すでに割られた
        out.append((i, low))
    return out


def liquidity_levels(bars: Sequence[Bar], p: SweepParams | None = None, major: int | None = None,
                     max_internal: int = 3) -> list[dict]:
    """チャートに表示する流動性（損切りがたまりやすい価格）。まだ抜かれていない高値と安値。

      上の流動性 : まだ上に抜かれていない高値（この上に、売った人の損切りがたまりやすい）
      下の流動性 : まだ下に割られていない安値（この下に、買った人の損切りがたまりやすい）
      外部流動性 : 当日の高値・安値、または左右 major 本の中で一番高い（安い）大きな波の高値・安値
      内部流動性 : その内側にできた小さな波の高値・安値（左右 pivot 本）

    内部流動性は数が多くなるので、今の株価に近いものから上下 max_internal 本ずつに絞る。
    """
    p = p or SweepParams()
    major = major or p.major
    n = len(bars)
    if n < p.pivot * 2 + 1:
        return []
    last = bars[-1].close
    day_high, day_low = max(b.high for b in bars), min(b.low for b in bars)
    out = []
    for side, val, better in (("high", lambda b: b.high, lambda a, b: a > b),
                              ("low", lambda b: b.low, lambda a, b: a < b)):
        found = []
        for i in range(0, n - p.pivot):               # 始まりの足も対象にする（左側は、ある分だけで比べる）
            lv = val(bars[i])
            if any(better(val(bars[j]), lv) for j in range(max(0, i - p.pivot), i + p.pivot + 1) if j != i):
                continue
            if any(better(val(bars[j]), lv) for j in range(i + 1, n)):
                continue                              # すでに抜かれた（流動性は消化済み）
            if found and found[-1]["level"] == lv:
                continue                              # 同じ価格が続くときは最初の1本
            big = not any(better(val(bars[j]), lv) for j in range(max(0, i - major), min(n, i + major + 1)) if j != i)
            edge = lv == (day_high if side == "high" else day_low)
            found.append(dict(side=side, t=bars[i].start.isoformat(), level=lv,
                              kind="external" if (big and n - 1 - i >= major) or edge else "internal"))
        if side == "low":
            # ブレイクアウトでできた内部流動性には印を付ける（波の安値として拾えていなければ足す）
            for bp in breakout_pools(bars, p):
                hit = next((f for f in found if f["level"] == bp["level"]), None)
                if hit is None:
                    hit = dict(side="low", t=bp["t"], level=bp["level"], kind="internal")
                    found.append(hit)
                hit["breakout"] = True
        ext = [f for f in found if f["kind"] == "external"]
        inner = sorted((f for f in found if f["kind"] == "internal"),
                       key=lambda f: (not f.get("breakout"), abs(f["level"] - last)))    # ブレイクアウトのものを優先
        out += ext + inner[:max_internal]
    return out


def breakout_pools(bars: Sequence[Bar], p: SweepParams | None = None, upto: int | None = None) -> list[dict]:
    """ブレイクアウトでできた内部流動性。

    高値を終値で上に抜けた足が、陽線の連続で、出来高も急増していれば「買いが入った」とみなす。
    その買いの損切りは、ブレイクアウトの起点の安値（抜かれた高値から、抜けた足までの間の最安値）の下に
    たまる。その安値が、まだ割られていなければ内部流動性として返す。
    """
    p = p or SweepParams()
    n = len(bars) if upto is None else upto
    out, seen = [], set()
    for k in range(0, n - p.pivot):
        level = bars[k].high
        if any(bars[j].high > level for j in range(max(0, k - p.pivot), min(n, k + p.pivot + 1)) if j != k):
            continue
        j = next((j for j in range(k + 1, n) if bars[j].close > level), None)     # 最初に終値で抜けた足
        if j is None or j - k < 2:
            continue
        prev = bars[max(0, j - p.vol_avg):j]
        avg = sum(b.volume for b in prev) / len(prev) if prev else 0.0
        ratio = bars[j].volume / avg if avg > 0 else 0.0
        bull = bars[j].close > bars[j].open and (bars[j - 1].close > bars[j - 1].open
                                                  or (j + 1 < n and bars[j + 1].close > bars[j + 1].open))
        if ratio < p.breakout_vol or not bull:
            continue
        o = min(range(k + 1, j + 1), key=lambda i: (bars[i].low, -i))                # 起点の安値
        low = bars[o].low
        if any(bars[i].low < low for i in range(o + 1, n)) or (o, low) in seen:
            continue                                                             # すでに割られた
        seen.add((o, low))
        out.append(dict(index=o, t=bars[o].start.isoformat(), level=low, breakout_t=bars[j].start.isoformat(),
                        broke=level, volume_ratio=ratio))
    return out


def _clusters(levels: list[float], tol: float = 0.0015) -> list[float]:
    """ほぼ同じ価格（0.15%以内）の流動性を、1つのプールとして数える。"""
    out: list[float] = []
    for lv in sorted(levels):
        if not out or (lv - out[-1]) / out[-1] > tol:
            out.append(lv)
    return out


def targets(bars: Sequence[Bar], price: float, p: SweepParams | None = None, side: str = "low") -> dict:
    """流動性にタッチした後に、向かう先（反対側の流動性）を近い順に並べる。

    side='low'（下の流動性にタッチ）なら上を、side='high'（上の流動性にタッチ）なら下を見る。
      target    : 次のオーダーブロック ＝ 反対側の外部流動性のうち、いちばん近いもの
      waypoints : 途中にある内部流動性（目標より手前にあるもの。近い順）
    """
    want, sign = ("high", 1) if side == "low" else ("low", -1)
    ahead = sorted((x for x in liquidity_levels(bars, p, max_internal=99)
                    if x["side"] == want and (x["level"] - price) * sign > 0),
                   key=lambda x: abs(x["level"] - price))
    ext = next((x for x in ahead if x["kind"] == "external"), None)
    way = [x["level"] for x in ahead if x["kind"] == "internal"
           and (ext is None or abs(x["level"] - price) < abs(ext["level"] - price))]
    return dict(target=ext["level"] if ext else None, target_side=want,
                target_pct=(ext["level"] / price - 1) * 100 if ext else None, waypoints=way[:3])


def target_text(t: dict) -> str:
    where = "下" if t.get("target_side") == "low" else "上"
    if t.get("target") is None:
        return f"次のオーダーブロック：{where}の外部流動性は、まだ見つかっていません"
    way = "／途中の内部流動性 " + "・".join(f"{v:,.1f}" for v in t["waypoints"]) if t.get("waypoints") else ""
    return f"次のオーダーブロック：{where}の外部流動性 {t['target']:,.1f}（{t['target_pct']:+.2f}%）{way}"


def find_bos(bars: Sequence[Bar], upto: int, p: SweepParams) -> dict | None:
    """upto より前で、いちばん新しい「高値ブレイク」を探す。

    高値ブレイク: それまで抜かれていなかった戻り高値（左右の足より高い高値）を、終値で上に抜けた足。
    抜けたということは、そこで新しく買った人がいて、その損切りが下にたまる（内部流動性）。
    """
    start = max(p.pivot, upto - p.bos_lookback)
    highs = [k for k in range(start, upto - p.pivot)
             if all(bars[j].high <= bars[k].high for j in range(k - p.pivot, k + p.pivot + 1) if j != k)]
    best = None
    for k in highs:
        level = bars[k].high
        j = next((j for j in range(k + p.pivot + 1, upto) if bars[j].close > level), None)
        if j is None:
            continue
        if best is None or j > best["bos_index"] or (j == best["bos_index"] and level > best["bos_level"]):
            prev = bars[max(0, j - p.vol_avg):j]
            avg = sum(b.volume for b in prev) / len(prev) if prev else 0.0
            best = dict(bos_index=j, bos_high_index=k, bos_level=level, bos_time=bars[j].start.isoformat(),
                        bos_volume_ratio=bars[j].volume / avg if avg > 0 else None)
    return best


def context(bars: Sequence[Bar], s: int, i: int, level: float, low: float, p: SweepParams) -> dict:
    """スイープが起きた場面の分類（後で、どの場面のスイープが効くのかを比べるための印）。

      after_bos : 高値ブレイクの後で、割られた押し安値が、抜かれた高値より後にできたもの
      zone      : 直近の上昇（安値〜高値）の中での位置。discount=割安（下半分） / premium=割高 / below=範囲の下
      liquidity : external=当日安値を割った（外部流動性） / internal=当日安値より上の押し安値（内部流動性）
    """
    bos = find_bos(bars, s, p)
    after_bos = bool(bos and i > bos["bos_high_index"])
    day_low = min(b.low for b in bars[:s])
    seg = bars[max(0, s - p.bos_lookback):s]
    ih = max(range(len(seg)), key=lambda k: (seg[k].high, k))
    leg_high = seg[ih].high
    leg_low = min(b.low for b in seg[:ih + 1])
    zone = None
    if leg_low > 0 and (leg_high - leg_low) / leg_low >= p.min_leg:
        mid = (leg_low + leg_high) / 2
        zone = "below" if low < leg_low else "discount" if low < mid else "premium"
    # 外部流動性: 当日安値、または左右 major 本の中で一番安い大きな波の安値（チャートの表示と同じ決め方）
    big = not any(bars[j].low < level for j in range(max(0, i - p.major), min(s, i + p.major + 1)) if j != i)
    ext = "当日安値" if level <= day_low else "大きな波の安値" if big else None
    out = dict(after_bos=after_bos, zone=zone, liquidity="external" if ext else "internal", ext_kind=ext,
               leg_low=leg_low, leg_high=leg_high, bos_setup=after_bos and zone == "discount" and not ext)
    if bos:
        out.update(bos_level=bos["bos_level"], bos_time=bos["bos_time"], bos_volume_ratio=bos["bos_volume_ratio"])
    return out


ZONES = {"discount": "割安ゾーン", "premium": "割高ゾーン", "below": "上昇の起点より下", None: "判定できず"}


def context_conditions(c: dict) -> list:
    bos = (f"{c['bos_time'][11:16]} の足が、戻り高値 {c['bos_level']:,.1f}円を終値で上に抜けた"
           + (f"（出来高 平均の{c['bos_volume_ratio']:.1f}倍）" if c.get("bos_volume_ratio") else "") + "。"
           if c.get("bos_level") else "直近に、戻り高値を上に抜けた足は無い。")
    return [
        dict(key="bos", label="高値ブレイクの後", ok=c["after_bos"],
             text=bos + ("割られた押し安値は、その後にできたもの。" if c["after_bos"] else "")),
        dict(key="zone", label="割安ゾーン", ok=c["zone"] == "discount",
             text=f"直近の上昇 {c['leg_low']:,.1f}〜{c['leg_high']:,.1f}円の中で、{ZONES[c['zone']]}。"),
        dict(key="liquidity", label="内部流動性", ok=c["liquidity"] == "internal",
             text="大きな波の内側にできた、小さな波の押し安値を割った（内部流動性）。" if c["liquidity"] == "internal"
             else f"{c.get('ext_kind') or '外部の安値'}を割った（外部流動性）。"),
    ]


def _detect_low(bars: Sequence[Bar], p: SweepParams | None = None) -> SweepSignal | None:
    """下の流動性にタッチ：安値を割って、すぐ安値の上に戻したか。"""
    p = p or SweepParams()
    n = len(bars)
    if n < p.vol_avg + p.pivot * 2 + p.min_age:
        return None
    cur = bars[-1]
    for back in range(0, p.reclaim_bars):             # 割り込んだ足（今の足、または直前の足）
        s = n - 1 - back
        swept = [(i, lv) for i, lv in pools(bars, p, upto=s) if s - i >= p.min_age and bars[s].low < lv]
        if not swept:
            continue
        i, level = max(swept, key=lambda x: x[1])     # 割られた中で一番上のプール
        if any(bars[j].low < level for j in range(i + 1, s)):
            continue
        low = min(b.low for b in bars[s:])
        if cur.close <= level or (level - low) / level > p.max_depth:
            continue
        if back and bars[s].close > level:
            continue                                  # 直前の足ですでに戻していた（そのとき判定済み）
        prev = bars[max(0, s - p.vol_avg):s]
        avg = sum(b.volume for b in prev) / len(prev) if prev else 0.0
        vol = max(b.volume for b in bars[s:])
        ratio = vol / avg if avg > 0 else 0.0
        if ratio < p.vol_mult:
            continue
        depth = (level - low) / level * 100
        note = (f"押し安値 {level:,.1f}（{bars[i].start:%H:%M}）を {low:,.1f} まで割り込んだ後、"
                f"{cur.close:,.1f} まで回復。出来高 平均の{ratio:.1f}倍")
        conditions = [
            dict(key="pool", label="流動性プール", ok=True,
                 text=f"{bars[i].start:%H:%M} の押し安値 {level:,.1f}円。それ以降 {s - i}本、割られていなかった。"
                      "この少し下に、買った人たちの損切り注文がたまりやすい。"),
            dict(key="sweep", label="割り込みと回復", ok=True,
                 text=f"{bars[s].start:%H:%M} の足で {low:,.1f}円まで割り込み（{depth:.2f}%）、"
                      f"{'同じ足' if back == 0 else '次の足'}の終値 {cur.close:,.1f}円で安値の上に戻した。"),
            dict(key="volume", label="出来高の増加", ok=True,
                 text=f"割り込んだ足の出来高 {vol:,.0f}株は、直前{len(prev)}本の平均 {avg:,.0f}株の {ratio:.1f}倍"
                      f"（基準 {p.vol_mult:g}倍以上）。損切りの売りと、それを受けた買いが出た可能性。"),
        ]
        metrics = dict(level=level, level_time=bars[i].start.isoformat(), sweep_low=low,
                       depth_pct=depth, volume_ratio=ratio, sweep_volume=vol, avg_volume=avg,
                       bars_since_pool=s - i, reclaim_bars=back + 1)
        ctx = context(bars, s, i, level, low, p)
        metrics.update(ctx)
        metrics.update(targets(bars, cur.close, p))
        kind = f"下の外部流動性（{ctx['ext_kind']}）" if ctx["liquidity"] == "external" else "下の内部流動性"
        metrics["side"] = "low"
        bp = next((x for x in breakout_pools(bars, p, upto=s) if x["level"] == level), None)
        metrics["breakout_pool"] = bp is not None
        if bp:
            metrics.update(breakout_time=bp["breakout_t"], breakout_volume_ratio=bp["volume_ratio"])
            kind += "（ブレイクアウトの起点）"
            conditions.append(dict(key="breakout", label="ブレイクアウトでできた流動性", ok=True,
                                   text=f"{bp['breakout_t'][11:16]} の足が、高値 {bp['broke']:,.1f}円を陽線の連続・"
                                        f"出来高 平均の{bp['volume_ratio']:.1f}倍で上に抜けた。その起点の安値 {level:,.1f}円の下に、"
                                        "そこで買った人の損切りがたまっている。"))
        # このタッチで、下の流動性がすべて無くなったか（＝流動性が上にしか残っていない＝片側に偏った）
        left = _clusters([lv for _, lv in pools(bars, p, upto=s) if lv < low])
        metrics["cleared"], metrics["left_same_side"] = not left, len(left)
        one_sided = ("　下の流動性はこれで無くなり、上にしか残っていません（流動性が上に偏った）。" if not left
                     else f"　下にはまだ流動性が{len(left)}つ残っています。")
        zone = {"discount": "【割安ゾーン】", "premium": "【割高ゾーン】", "below": "【上昇の起点より下】"}.get(ctx["zone"], "")
        note = (f"{zone}{kind} {level:,.1f} にタッチ（{low:,.1f} まで）して {cur.close:,.1f} に回復。"
                f"出来高 平均の{ratio:.1f}倍　→ " + target_text(metrics) + one_sided)
        conditions.append(dict(key="cleared", label="下の流動性が無くなった", ok=not left,
                               text="このタッチで、当日の下の流動性はすべて使われた。残っているのは上だけ。" if not left
                               else f"下にまだ {len(left)}つ、割られていない安値が残っている。"))
        conditions += context_conditions(ctx)
        return SweepSignal(cur.symbol, cur.end, cur.close, level, bars[i].start, low, note,
                           conditions, metrics)
    return None


def _detect_high(bars: Sequence[Bar], p: SweepParams) -> SweepSignal | None:
    """上の流動性にタッチ：高値を上に抜いて、すぐ高値の下に戻したか（下の流動性へ向かう合図）。"""
    n = len(bars)
    if n < p.vol_avg + p.pivot * 2 + p.min_age:
        return None
    cur = bars[-1]
    for back in range(0, p.reclaim_bars):
        s = n - 1 - back
        tops = []
        for i in range(max(0, s - p.lookback), s - p.pivot):
            lv = bars[i].high
            if any(bars[j].high > lv for j in range(max(0, i - p.pivot), i + p.pivot + 1) if j != i):
                continue
            if any(bars[j].high > lv for j in range(i + 1, s)):
                continue                              # すでに抜かれた
            if s - i >= p.min_age and bars[s].high > lv:
                tops.append((i, lv))
        if not tops:
            continue
        i, level = min(tops, key=lambda x: x[1])      # 抜かれた中で一番下の高値
        high = max(b.high for b in bars[s:])
        if cur.close >= level or (high - level) / level > p.max_depth:
            continue
        if back and bars[s].close < level:
            continue                                  # 直前の足ですでに戻していた（そのとき判定済み）
        prev = bars[max(0, s - p.vol_avg):s]
        avg = sum(b.volume for b in prev) / len(prev) if prev else 0.0
        vol = max(b.volume for b in bars[s:])
        ratio = vol / avg if avg > 0 else 0.0
        if ratio < p.vol_mult:
            continue
        depth = (high - level) / level * 100
        day_high = max(b.high for b in bars[:s])
        big = not any(bars[j].high > level for j in range(max(0, i - p.major), min(s, i + p.major + 1)) if j != i)
        ext = "当日高値" if level >= day_high else "大きな波の高値" if big else None
        metrics = dict(side="high", level=level, level_time=bars[i].start.isoformat(), sweep_low=high,
                       depth_pct=depth, volume_ratio=ratio, sweep_volume=vol, avg_volume=avg,
                       bars_since_pool=s - i, reclaim_bars=back + 1, after_bos=False, zone=None, bos_setup=False,
                       liquidity="external" if ext else "internal", ext_kind=ext)
        metrics.update(targets(bars, cur.close, p, side="high"))
        left = _clusters([x["level"] for x in liquidity_levels(bars[:s], p, max_internal=99)
                          if x["side"] == "high" and x["level"] > high])
        metrics["cleared"], metrics["left_same_side"] = not left, len(left)
        one_sided = ("　上の流動性はこれで無くなり、下にしか残っていません（流動性が下に偏った）。" if not left
                     else f"　上にはまだ流動性が{len(left)}つ残っています。")
        kind = f"上の外部流動性（{ext}）" if ext else "上の内部流動性"
        note = (f"{kind} {level:,.1f} にタッチ（{high:,.1f} まで）して {cur.close:,.1f} に反落。"
                f"出来高 平均の{ratio:.1f}倍　→ " + target_text(metrics) + one_sided)
        conditions = [
            dict(key="pool", label="上の流動性", ok=True,
                 text=f"{bars[i].start:%H:%M} の高値 {level:,.1f}円。それ以降 {s - i}本、抜かれていなかった。"
                      "この少し上に、売った人たちの損切り注文がたまりやすい。"),
            dict(key="sweep", label="タッチと反落", ok=True,
                 text=f"{bars[s].start:%H:%M} の足で {high:,.1f}円まで上げ（{depth:.2f}%）、"
                      f"{'同じ足' if back == 0 else '次の足'}の終値 {cur.close:,.1f}円で高値の下に戻した。"),
            dict(key="volume", label="出来高の増加", ok=True,
                 text=f"タッチした足の出来高 {vol:,.0f}株は、直前{len(prev)}本の平均 {avg:,.0f}株の {ratio:.1f}倍"
                      f"（基準 {p.vol_mult:g}倍以上）。"),
            dict(key="liquidity", label="外部流動性", ok=bool(ext),
                 text=f"{ext}にタッチした（外部流動性）。" if ext else "大きな波の内側の、小さな波の高値にタッチした（内部流動性）。"),
        ]
        return SweepSignal(cur.symbol, cur.end, cur.close, level, bars[i].start, high, note, conditions, metrics)
    return None


def detect(bars: Sequence[Bar], p: SweepParams | None = None) -> SweepSignal | None:
    """最後の足が確定した時点で、流動性へのタッチが起きたかを判定する（下へのタッチを先に見る）。"""
    p = p or SweepParams()
    return _detect_low(bars, p) or _detect_high(bars, p)
