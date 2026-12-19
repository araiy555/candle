"""板読み：板の厚さではなく「約定したあと、値段がどう反応したか」を見る（検証だけ。売買には使わない）。

S3 の板データ（2026年6月・1秒ごと）と歩み値から、次の形を見つけて、その後の値動き（30秒・1分・3分・5分後）を比べる。
  上がりそう（買いの形）
  - 売り吸収型：大量の売りが約定しても、買い気配が割れない（板に見えない買いが吸収している）
  - 買い連続型：買いの約定が続いて、売り板を食べながら値段が上がった
  - 売り枯れ型：売り板（5段目まで）が減って、少ない出来高でも値段が上がった
  下がりそう（売りの形・参考）
  - 売り板の補充：大量に買われても、売り気配が上がらない（板に見えない売りが補充している）
  - 買い板が消えた：約定していないのに、買い板（5段目まで）が急に減った（支えが消えた）

「大量」は、その日のそれまでの出来高の平均（30秒あたり）の3倍以上（吸収・補充は2倍以上で、さらに見えていた1段目の板の2倍以上が約定）。
同じ銘柄・同じ形は60秒に1回まで。寄り付き5分と15:20より後（引けの板寄せの前）は見ない。
どれも、その時点までのデータだけで判定する（先のデータは使わない）。
"""
from __future__ import annotations

import bisect
import math
import statistics
from collections import defaultdict

from .boardsim import CLOSE, LUNCH, OPEN, days as board_days, groups, load_board, load_futures, load_trades, tape
from . import passive
from .trade import tick_size

W = 30                         # 約定を見る長さ（秒）
BIG = 3.0                      # 「大量」＝ふだんの30秒の出来高の何倍（買い連続型）
ABSORB = 2.0                   # 吸収・補充：ふだんの何倍の約定で、見えていた板の何倍が約定したか
END = 15 * 3600 + 20 * 60      # 15:20 より後は見ない（15:25 から引けの板寄せ）
AUCTION = 15 * 3600 + 25 * 60
COOL = 60                      # 同じ形を出さない間隔（秒）
HORIZONS = (30, 60, 180, 300)
PATH = tuple(range(0, 301, 10))
SESSIONS = ((OPEN, LUNCH[0]), (LUNCH[1], CLOSE))

KINDS = {
    "absorb": ("売り吸収型", "大量の売りが約定しても買い気配が割れない（見えない買いが吸収）", 1),
    "sweep": ("買い連続型", "買いの約定が続き、売り板を食べて値段が上がった", 1),
    "dryup": ("売り枯れ型", "売り板が減り、少ない出来高で値段が上がった", 1),
    "refill": ("売り板の補充", "大量に買われても売り気配が上がらない（見えない売りが補充）", -1),
    "pull": ("買い板が消えた", "約定していないのに買い板が急に減った（支えが消えた）", -1),
    "stack": ("買い板の積み上がり", "約定がほとんどないのに、同じ値段あたりで買い板が続けて増えた（買い支え）", 1),
    "askpull": ("売り板が消えた", "約定していないのに売り板が急に減った（売りが引いた）", 1),
}


# 「連（買い連続型）」で実際に売買したら：形が出た1秒後の売り気配で買い、買い気配で売る（スプレッド込み・手数料なし）
# (名前, 持つ最大秒, 利確%, 損切%)
EXITS = (
    ("1分たったら売る", 60, None, None),
    ("5分たったら売る", 300, None, None),
    ("+0.3%で利確・-0.3%で損切（最大5分）", 300, 0.3, -0.3),
    ("+0.5%で利確・-0.3%で損切（最大10分）", 600, 0.5, -0.3),
)
DELAYS = (1, 3, 5)             # 連が出てから買えるまでの秒数（注文の遅れ）
YEN = 1_000_000                # 元手（ふつうは100万円。画面で変えられる）
BANDS = (("9:05〜10:00", 9 * 3600, 10 * 3600), ("10:00〜11:30", 10 * 3600, LUNCH[0]),
         ("12:30〜12:35（後場の寄り）", LUNCH[1], LUNCH[1] + 300), ("12:35〜15:20", LUNCH[1] + 300, CLOSE))


def hms(t: float) -> str:
    t = int(t)
    return f"{t // 3600:02d}:{t // 60 % 60:02d}:{t % 60:02d}"


def series(board: list, trades: list) -> list[dict]:
    """取引時間の1秒ごとの値（前場・後場それぞれ）。板は前の値を引き継ぐ。約定は買い／売りに分ける。"""
    buy, sell, pv, vol = defaultdict(float), defaultdict(float), defaultdict(float), defaultdict(float)
    for t, px, q, side in tape(board, trades):
        pv[int(t)] += px * q          # VWAP（その日の売買代金÷出来高）を出すため
        vol[int(t)] += q
        if side > 0:
            buy[int(t)] += q
        elif side < 0:
            sell[int(t)] += q
    ts = [int(r[0]) for r in board]
    out = []
    for a, b in SESSIONS:
        i = bisect.bisect_right(ts, a) - 1
        cur = board[i] if i >= 0 else None
        rows = []
        for t in range(a, b):
            while i + 1 < len(board) and ts[i + 1] <= t:
                i += 1
                cur = board[i]
            ask, bid = (cur[1], cur[2]) if cur else (0.0, 0.0)
            rows.append(dict(t=t, ask=ask, bid=bid, aq1=cur[3] if cur else 0.0, bq1=cur[4] if cur else 0.0,
                             aq5=cur[5] if cur else 0.0, bq5=cur[6] if cur else 0.0, buy=buy.get(t, 0.0),
                             sell=sell.get(t, 0.0), pv=pv.get(t, 0.0), vol=vol.get(t, 0.0)))
        out.append(rows)
    return out


def _mid(r):
    return (r["ask"] + r["bid"]) / 2 if r["ask"] > 0 and r["bid"] > 0 and r["ask"] >= r["bid"] else None


def detect(board: list, trades: list, fut: list | None = None, impact=None) -> list[dict]:
    """その日の板読みの形を見つける。[{t, kind, price, text, after:{30:%,…}, path:[…], trade60, trade300}]
    fut（先物 [秒, 値段]）を渡すと、連の「買うときの先物の動き」も記録する（連を磨くため）。
    impact（関数）を渡すと、10秒おきに価格インパクトの材料を渡す（impact(t, x, dm, ratio, after60, after300, trade300)）。"""
    events: list[dict] = []
    sxy, sxx, nimp = 0.0, 0.0, 0                              # その日のそれまでの価格インパクト（傾き）の材料
    fts = [int(x[0]) for x in fut or []]

    def fut_at(t):
        i = bisect.bisect_right(fts, t) - 1
        return fut[i][1] if i >= 0 else None
    cum_vol, elapsed = 0.0, 0
    day_pv, day_q = 0.0, 0.0                                  # 前場の分（後場のVWAPに引き継ぐ）
    day_hi = 0.0                                              # その日の高値（仲値。後場に引き継ぐ）
    fut_open = next((x[1] for x in fut or [] if x[0] >= OPEN and x[1]), None)   # 先物のその日の始値
    for rows in series(board, trades):
        n = len(rows)
        cb, cs, ca, cpv, cq = [0.0], [0.0], [0.0], [day_pv], [day_q]
        for r in rows:
            cb.append(cb[-1] + r["buy"])
            cs.append(cs[-1] + r["sell"])
            ca.append(ca[-1] + r["aq5"])
            cpv.append(cpv[-1] + r.get("pv", 0.0))
            cq.append(cq[-1] + r.get("vol", 0.0))
        day_pv, day_q = cpv[-1], cq[-1]
        hi = []                                               # hi[x] = x 秒目までのその日の高値
        for r in rows:
            day_hi = max(day_hi, _mid(r) or 0.0)
            hi.append(day_hi)

        def vwap_at(x):
            x = min(x, n - 1)
            return cpv[x + 1] / cq[x + 1] if cq[x + 1] > 0 else None
        last: dict = {}
        for k in range(n):
            r = rows[k]
            cum_vol += r["buy"] + r["sell"]
            elapsed += 1
            if k < W or elapsed < 300 or r["t"] > END:
                continue
            m = _mid(r)
            j = k - W
            r0 = rows[j]
            m0 = _mid(r0)
            if m is None or m0 is None:
                continue
            avg = cum_vol / elapsed * W                      # ふだんの30秒の出来高（ここまでの平均）
            if avg <= 0:
                continue
            buy, sell = cb[k + 1] - cb[j + 1], cs[k + 1] - cs[j + 1]
            tot = buy + sell
            tick = tick_size(m)
            # 価格インパクト：30秒の（買い−売り）を「ふだんの30秒の出来高」で割った量 x に対して、仲値が何%動いたか
            x_imp = (buy - sell) / avg
            dm_imp = (m / m0 - 1) * 100
            lam = sxy / sxx if nimp >= IMP_MIN_N and sxx > 0 else None   # その日のそれまでの傾き（今の分は入れない）
            ratio = (dm_imp / x_imp) / lam if lam and lam > 0 and abs(x_imp) >= IMP_MIN_X else None
            if k % IMP_STEP == 0:
                if impact is not None:
                    ok_ = lambda h: k + h < n and rows[k + h]["t"] < AUCTION and _mid(rows[k + h])
                    a60 = (_mid(rows[k + 60]) / m - 1) * 100 if ok_(60) else None
                    a300 = (_mid(rows[k + 300]) / m - 1) * 100 if ok_(300) else None
                    t300 = ((rows[k + 300]["bid"] / r["ask"] - 1) * 100
                            if ok_(300) and rows[k + 300]["bid"] > 0 and r["ask"] > 0 else None)
                    impact(r["t"], x_imp, dm_imp, ratio, a60, a300, t300)
                sxy += dm_imp * x_imp
                sxx += x_imp * x_imp
                nimp += 1
            found = []
            # 売り吸収：見えていた買い板（1段目）の2倍以上の売りが約定したのに、買い気配が1ティックより下がらない
            if (sell >= ABSORB * avg and sell >= 0.55 * tot and r0["bq1"] > 0 and sell >= ABSORB * r0["bq1"]
                    and min(x["bid"] for x in rows[j:k + 1]) >= r0["bid"] - tick):
                hidden = max(0.0, sell - r0["bq1"])
                found.append(("absorb", f"{W}秒で売り {sell:,.0f}株（ふだんの{sell / avg:.1f}倍）が約定。買い気配 {r0['bid']:,.1f} → {r['bid']:,.1f}（割れず）。"
                                        f"最初に見えていた買い板は {r0['bq1']:,.0f}株 → 板に見えない買いが 約{hidden:,.0f}株 吸収"))
            if buy >= BIG * avg and buy >= 0.7 * tot and r["ask"] >= r0["ask"] + 2 * tick:
                found.append(("sweep", f"{W}秒で買い {buy:,.0f}株（ふだんの{buy / avg:.1f}倍）。"
                                       f"売り気配 {r0['ask']:,.1f} → {r['ask']:,.1f}（{(r['ask'] - r0['ask']) / tick:.0f}ティック）と売り板を食べた"))
            # 売りの連（連の逆）：売りの約定が続き、買い板を食べて値段が下がった（空売りを試すため。研究専用）
            if sell >= BIG * avg and sell >= 0.7 * tot and 0 < r["bid"] <= r0["bid"] - 2 * tick:
                found.append(("ssweep", f"{W}秒で売り {sell:,.0f}株（ふだんの{sell / avg:.1f}倍）。"
                                        f"買い気配 {r0['bid']:,.1f} → {r['bid']:,.1f}（{(r0['bid'] - r['bid']) / tick:.0f}ティック）と買い板を食べた"))
            if k >= 300:
                a5 = (ca[k] - ca[k - 300]) / 300
                if a5 > 0 and r["aq5"] <= 0.5 * a5 and 0 < tot <= avg and buy >= 0.6 * tot and m >= m0 + 2 * tick:
                    found.append(("dryup", f"売り板（5段目まで）{a5:,.0f}株（5分の平均）→ {r['aq5']:,.0f}株。"
                                           f"{W}秒の出来高は {tot:,.0f}株（ふだん以下）でも {(m - m0) / tick:.0f}ティック上がった"))
            if (buy >= ABSORB * avg and buy >= 0.55 * tot and r0["aq1"] > 0 and buy >= ABSORB * r0["aq1"]
                    and max(x["ask"] for x in rows[j:k + 1]) <= r0["ask"] + tick):
                hidden = max(0.0, buy - r0["aq1"])
                found.append(("refill", f"{W}秒で買い {buy:,.0f}株（ふだんの{buy / avg:.1f}倍）が約定。売り気配 {r0['ask']:,.1f} は上がらず。"
                                        f"最初に見えていた売り板は {r0['aq1']:,.0f}株 → 板に見えない売りが 約{hidden:,.0f}株"))
            p10 = rows[k - 10]
            drop = p10["bq5"] - r["bq5"]
            s10 = cs[k + 1] - cs[k - 9]
            if p10["bq5"] >= avg and r["bq5"] <= 0.5 * p10["bq5"] and s10 < 0.3 * drop:
                found.append(("pull", f"買い板（5段目まで）が10秒で {p10['bq5']:,.0f}株 → {r['bq5']:,.0f}株。"
                                      f"その間の売りの約定は {s10:,.0f}株だけ（取り消された）"))
            # 売り板の取消：買いの約定がほとんどないのに、売り板（5段目まで）が10秒で半分以下に減った（「消」の売り側）
            adrop = p10["aq5"] - r["aq5"]
            b10 = cb[k + 1] - cb[k - 9]
            if p10["aq5"] >= avg and r["aq5"] <= 0.5 * p10["aq5"] and b10 < 0.3 * adrop:
                found.append(("askpull", f"売り板（5段目まで）が10秒で {p10['aq5']:,.0f}株 → {r['aq5']:,.0f}株。"
                                         f"その間の買いの約定は {b10:,.0f}株だけ（取り消された）"))
            # 買い板の積み上がり：30秒で買い板（5段目まで）が2倍以上・ふだんの30秒の出来高以上に増え、
            # 10秒ごとに3回続けて増えた。買い気配はほぼ動かず（1ティック以内）、売りの約定は増えた分の3割未満
            q = [rows[j + x]["bq5"] for x in (0, 10, 20, 30)]
            add = q[3] - q[0]
            if (q[0] > 0 and q[1] > q[0] and q[2] > q[1] and q[3] > q[2] and q[3] >= 2 * q[0] and add >= avg
                    and abs(r["bid"] - r0["bid"]) <= tick and sell < 0.3 * add):
                found.append(("stack", f"買い板（5段目まで）が30秒で {q[0]:,.0f} → {q[1]:,.0f} → {q[2]:,.0f} → {q[3]:,.0f}株と続けて増えた。"
                                       f"買い気配 {r0['bid']:,.1f} → {r['bid']:,.1f}。その間の売りの約定は {sell:,.0f}株だけ"))
            for kind, text in found:
                if r["t"] - last.get(kind, -10 ** 9) < COOL:
                    continue
                last[kind] = r["t"]
                ev = dict(t=r["t"], time=hms(r["t"]), kind=kind, price=round(m, 2), text=text)
                ok = lambda h: k + h < n and rows[k + h]["t"] < AUCTION and _mid(rows[k + h])
                ev["after"] = {h: (round((_mid(rows[k + h]) / m - 1) * 100, 4) if ok(h) else None) for h in HORIZONS}
                ev["path"] = [round((_mid(rows[k + h]) / m - 1) * 100, 4) if ok(h) else None for h in PATH]
                for h in (60, 300):        # 売り気配で買って、h 秒後に買い気配で売ると（スプレッド込み）
                    ev[f"trade{h}"] = (round((rows[k + h]["bid"] / r["ask"] - 1) * 100, 4)
                                       if ok(h) and rows[k + h]["bid"] > 0 else None)
                if kind == "sweep":
                    ev["ratio"] = round(buy / avg, 2)
                    ev["fills"] = {d: dict(entry=rows[k + d]["ask"] if k + d < n else None, exits=_exits(rows, k, d))
                                   for d in DELAYS}
                    ev["exits"], ev["entry"] = ev["fills"][1]["exits"], ev["fills"][1]["entry"]
                    ev["feat"] = _feat(rows, k, buy, tot, fut_at if fut else None, vwap_at(k + POLISH_DELAY))
                    ev["feat"]["newhi"] = bool(j > 0 and hi[j - 1] > 0 and
                                               (_mid(rows[min(k + POLISH_DELAY, n - 1)]) or 0) > hi[j - 1])
                    fe = fut_at(rows[min(k + POLISH_DELAY, n - 1)]["t"]) if fut else None
                    ev["feat"]["futday"] = (fe / fut_open - 1) * 100 if fe and fut_open else None
                    ev["feat"]["imp"] = ratio        # この連のインパクト（同じ量で、その日のふだんの何倍動いたか）
                    # 待っている5秒（連が出た次の秒〜買う秒）の約定：買う時点で分かっている
                    wr = rows[k + 1:min(k + POLISH_DELAY, n - 1) + 1]
                    wb, ws = sum(x["buy"] for x in wr), sum(x["sell"] for x in wr)
                    usual = avg / W * POLISH_DELAY                  # ふだんの5秒の出来高
                    ev["feat"]["buyw"] = wb / usual if usual > 0 else None
                    ev["feat"]["sellw"] = ws / usual if usual > 0 else None
                    ev["alt"] = _alt_exits(rows, k, POLISH_DELAY)
                    ev["waits"] = {}                         # 待つ秒数を変えたとき（今の売り方だけ）
                    for d in WAITS:
                        x = k + d
                        if x < n and rows[x]["ask"] > 0 and _mid(rows[x]):
                            ev["waits"][d] = dict(entry=rows[x]["ask"],
                                                  spr=(rows[x]["ask"] - rows[x]["bid"]) / _mid(rows[x]) * 100,
                                                  exit=_alt_exits(rows, k, d, (SETTING_EXIT,)).get(SETTING_EXIT))
                if kind in ("sweep", "ssweep"):              # 連で買う／売りの連で空売り（同じやり方で比べる）
                    side = 1 if kind == "sweep" else -1
                    ev["sim"] = {key: _simple_trade(rows, k, POLISH_DELAY, side, hold, stop) for key, _n, hold, stop in SIMPLE_EXITS}
                if kind in ("stack", "askpull"):            # 積・引も、テスト売買と同じ買い方・売り方で（5秒待って買い、10分＋-2%）
                    ev["alt"] = _alt_exits(rows, k, POLISH_DELAY, (SETTING_EXIT,))
                events.append(ev)
    # 連の前60秒（同じ秒も含む）に、同じ銘柄で「引」（売り板が消えた）が出ていたか（買う時点で分かっている）
    pulls = [e["t"] for e in events if e["kind"] == "askpull"]
    for e in events:
        if e["kind"] == "sweep" and e.get("feat") is not None:
            e["feat"]["askpull60"] = any(0 <= e["t"] - t <= MIX_WIN for t in pulls)
    # その日、同じ銘柄で何回目の連か（それより前の連の数＋1。買う時点で分かっている）
    sw = sorted((e for e in events if e["kind"] == "sweep" and e.get("feat") is not None), key=lambda e: e["t"])
    for i, e in enumerate(sw):
        e["feat"]["nth"] = i + 1
    return events


def _exits(rows: list, k: int, delay: int = 1) -> list:
    """形が出た delay 秒後に売り気配で買い、EXITS のそれぞれのやり方で買い気配で売る。[[損益%, 売った時刻(秒)] or None, …]"""
    e = k + delay
    if e >= len(rows) or rows[e]["ask"] <= 0 or rows[e]["t"] > END:
        return [None] * len(EXITS)
    px = rows[e]["ask"]
    out = []
    for _name, hold, tp, sl in EXITS:
        res = None
        for i in range(e + 1, min(len(rows), e + hold + 1)):
            r = rows[i]
            if r["t"] >= AUCTION:
                break
            if r["bid"] <= 0:
                continue
            pnl = (r["bid"] / px - 1) * 100
            res = [round(pnl, 4), r["t"]]
            if (tp is not None and pnl >= tp) or (sl is not None and pnl <= sl):
                break
        out.append(res)
    return out


POLISH_DELAY = 5                # 連を磨くときの、買うまでの秒数（テスト売買と同じ）
IMP_STEP = 10                   # 価格インパクトを見る間隔（秒）
IMP_MIN_N = 30                  # その日の傾きを使うのに要る回数（それより前は「ふだんの何倍」を出さない）
IMP_MIN_X = 0.5                 # 「ふだんの何倍」を出すのは、買いと売りの差がふだんの30秒の出来高の半分以上のときだけ
WAITS = (1, 10, 30)             # 待つ秒数を変えて比べる（今の5秒のほかに）


def _imb(r) -> float | None:
    q = r["bq1"] + r["aq1"]
    return r["bq1"] / q if q > 0 else None


def _feat(rows: list, k: int, buy: float, tot: float, fut_at, vwap: float | None = None) -> dict:
    """連が出たとき・買うときに分かっていること（先のデータは使わない）。
    mid5・fut5 は買ったあとの5分の動き（負けた原因を調べるためだけに使う。条件には使わない）。"""
    e = min(k + POLISH_DELAY, len(rows) - 1)
    f = {"imb": _imb(rows[k]), "imb_e": _imb(rows[e]), "share": buy / tot if tot else None, "fut1": None,
         "spr": None, "pre5": None, "mid5": None, "fut5": None, "vw": None, "wait": None}
    me = _mid(rows[e])
    if me and _mid(rows[k]):
        f["wait"] = (me / _mid(rows[k]) - 1) * 100          # 待っている間（連が出てから買うまで）の値動き
    if me:
        f["spr"] = (rows[e]["ask"] - rows[e]["bid"]) / me * 100
        if vwap:
            f["vw"] = (me / vwap - 1) * 100                  # 買うときの値段がVWAPから何%上か（マイナスは下）
        if k >= 300 and _mid(rows[k - 300]):
            f["pre5"] = (_mid(rows[k]) / _mid(rows[k - 300]) - 1) * 100
        x = e + 300
        if x < len(rows) and rows[x]["t"] < AUCTION and _mid(rows[x]):
            f["mid5"] = (_mid(rows[x]) / me - 1) * 100
    if fut_at:
        a, b = fut_at(rows[e]["t"] - 60), fut_at(rows[e]["t"])
        f["fut1"] = (b / a - 1) * 100 if a and b else None
        c = fut_at(rows[e]["t"] + 300)
        f["fut5"] = (c / b - 1) * 100 if b and c and rows[e]["t"] + 300 < AUCTION else None
    return f


# 連を磨く：売り方の工夫（買ってから最大10分。それぞれ、その時点までのデータだけで売るかを決める）
ALT_EXITS = (
    ("10分たったら売る", "hold10"),
    ("買いの勢いが止まったら売る（直近30秒で売りの約定が多くなった）", "flow"),
    ("1段目の板が売りに傾いたら売る（買い板が3割未満）", "board"),
    ("高値から0.3%下がったら売る", "trail"),
    # 利益を逃さない売り方（損切りはなし。届かなければ10分で売る。利益は買い気配で売ったときの値）
    ("利益が+0.1%になったらすぐ売る（届かなければ10分）", "tp01"),
    ("利益が+0.2%になったらすぐ売る（届かなければ10分）", "tp02"),
    ("一度+0.1%の利益が出たら、買値まで戻ったところで売る（最大10分）", "be01"),
    ("一度+0.2%の利益が出たら、利益が+0.1%まで減ったところで売る（最大10分）", "lock02"),
    # 10分たったら売る＋広い損切り（細かい上下ではかからず、急に下げたときだけ売る）
    ("10分たったら売る＋-0.5%で損切り", "stop05"),
    ("10分たったら売る＋-1%で損切り", "stop10"),
    ("10分たったら売る＋-2%で損切り", "stop20"),
    # もっと長く持つと（-2%の損切りは今の設定と同じ）
    ("15分たったら売る＋-2%で損切り", "h15s20"),
    ("20分たったら売る＋-2%で損切り", "h20s20"),
)
STOPS = {"stop05": -0.5, "stop10": -1.0, "stop20": -2.0, "h15s20": -2.0, "h20s20": -2.0}
HOLDS = {"h15s20": 900, "h20s20": 1200}       # 持つ秒数（書いていないものは10分）


def _alt_exits(rows: list, k: int, delay: int, keys: tuple | None = None) -> dict:
    e = k + delay
    if e >= len(rows) or rows[e]["ask"] <= 0 or rows[e]["t"] > END:
        return {}
    px = rows[e]["ask"]
    out = {}
    for _name, key in ALT_EXITS:
        if keys and key not in keys:
            continue
        res, hi, b30, s30, best = None, px, 0.0, 0.0, -1e9
        for i in range(e + 1, min(len(rows), e + HOLDS.get(key, 600) + 1)):
            r = rows[i]
            if r["t"] >= AUCTION:
                break
            b30 += r["buy"]
            s30 += r["sell"]
            if i - 30 > e:
                b30 -= rows[i - 30]["buy"]
                s30 -= rows[i - 30]["sell"]
            if r["bid"] <= 0:
                continue
            res = [round((r["bid"] / px - 1) * 100, 4), r["t"]]
            m = _mid(r)
            hi = max(hi, m or hi)
            held = i - e
            if key == "flow" and held >= 30 and s30 > b30:
                break
            if key == "board" and held >= 10 and (_imb(r) or 1) < 0.3:
                break
            if key == "trail" and m and m <= hi * (1 - 0.003):
                break
            g = res[0]                                   # 今売ったら（買い気配で）何%か
            best = max(best, g)
            if key == "tp01" and g >= 0.1 or key == "tp02" and g >= 0.2:
                break
            if key == "be01" and best >= 0.1 and g <= 0:
                break
            if key == "lock02" and best >= 0.2 and g <= 0.1:
                break
            if key in STOPS and g <= STOPS[key]:
                break
        out[key] = res
    return out


OPEN_ONLY = ((9 * 3600 + 5 * 60, 10 * 3600), (LUNCH[1], LUNCH[1] + 300))   # 寄りのあとだけ：9:05〜10:00 と 12:30〜12:35


def sweep_trades(events: list[dict], days: list[str], capital: float = YEN, per: float | None = None,
                 only: tuple | None = None, delay: int = 1, day_loss: float | None = None,
                 day_gain: float | None = None, min_ratio: float | None = None, no_retry: bool = False) -> dict:
    """「連」で売買したらいくらになったか。元手 capital 円を全銘柄で使い回す（100株単位）。

    「連」が出たら、そのとき空いているお金（1回 per 円まで）で買えるだけ買う（100株単位）。
    お金が足りない・100株でも高すぎるときは見送る。売ったらお金が戻る。同じ銘柄は、売るまで次を買わない。
    損益は毎日の終わりに元手へ足さず、毎日 capital 円から始める（日ごとに比べやすくする）。
    """
    per = min(capital, per or capital)
    events = [dict(e, exits=e["fills"][delay]["exits"], entry=e["fills"][delay]["entry"])
              if e.get("fills") and delay in e["fills"] else e for e in events]
    half = set(days[:max(1, len(days) // 2)])
    ev = sorted((e for e in events if e["kind"] == "sweep" and e.get("exits") and e.get("entry")
                 and (not only or any(lo <= e["t"] < hi for lo, hi in only))
                 and (not min_ratio or (e.get("ratio") or 0) >= min_ratio)),
                key=lambda e: (e["day"], e["t"], e["symbol"]))
    out = []
    for i, (name, _hold, _tp, _sl) in enumerate(EXITS):
        trades, skip_cash, skip_price, max_used = [], 0, 0, 0.0
        for day in days:
            open_: list = []                                  # [売る時刻, 使ったお金, 銘柄]
            done: list = []                                   # その日の [売った時刻, 損益]
            lost: list = []                                   # その日の [売った時刻, 損益, 銘柄]
            for e in (x for x in ev if x["day"] == day):
                x = e["exits"][i]
                if x is None:
                    continue
                real = sum(y for t_, y in done if t_ <= e["t"])   # その時点で確定している、その日の損益
                if (day_loss and real <= -day_loss) or (day_gain and real >= day_gain):
                    continue                                  # その日はもうやめる
                open_ = [o for o in open_ if o[0] >= e["t"]]   # 売ったものはお金が戻る
                if any(o[2] == e["symbol"] for o in open_):
                    continue
                if no_retry and any(sym == e["symbol"] and t_ <= e["t"] and y < 0 for t_, y, sym in lost):
                    continue                                  # その日に負けた銘柄は、もう買わない
                lot = e["entry"] * 100
                if lot > per:
                    skip_price += 1
                    continue
                free = min(per, capital - sum(o[1] for o in open_))
                n_lot = int(free // lot)
                if n_lot < 1:
                    skip_cash += 1
                    continue
                cost = n_lot * lot
                open_.append([x[1], cost, e["symbol"]])
                max_used = max(max_used, sum(o[1] for o in open_))
                trades.append(dict(day=day, t=e["t"], pct=x[0], yen=cost * x[0] / 100, cost=cost))
                done.append((x[1], cost * x[0] / 100))
                lost.append((x[1], cost * x[0] / 100, e["symbol"]))
        per_day = {d: 0.0 for d in days}
        for t in trades:
            per_day[t["day"]] += t["yen"]
        run_, peak, dd = 0.0, 0.0, 0.0
        for d in days:
            run_ += per_day[d]
            peak = max(peak, run_)
            dd = min(dd, run_ - peak)
        n = len(trades)
        tot = sum(t["yen"] for t in trades)
        out.append(dict(
            name=name, n=n, wins=sum(1 for t in trades if t["pct"] > 0), skip_cash=skip_cash, skip_price=skip_price,
            total=round(tot), ret=round(tot / capital * 100, 2),
            gain=round(sum(t["yen"] for t in trades if t["yen"] > 0)), loss=round(sum(t["yen"] for t in trades if t["yen"] < 0)), avg=round(tot / n) if n else None,
            avg_cost=round(sum(t["cost"] for t in trades) / n) if n else None, max_used=round(max_used),
            best=round(max((t["yen"] for t in trades), default=0)), worst=round(min((t["yen"] for t in trades), default=0)),
            first=round(sum(t["yen"] for t in trades if t["day"] in half)),
            second=round(sum(t["yen"] for t in trades if t["day"] not in half)),
            n_first=sum(1 for t in trades if t["day"] in half), n_second=sum(1 for t in trades if t["day"] not in half),
            wins_first=sum(1 for t in trades if t["day"] in half and t["pct"] > 0),
            wins_second=sum(1 for t in trades if t["day"] not in half and t["pct"] > 0),
            plus_days=sum(1 for d in days if per_day[d] > 0), minus_days=sum(1 for d in days if per_day[d] < 0),
            worst_day=round(min(per_day.values(), default=0)), drawdown=round(dd),
            days={d: round(v) for d, v in per_day.items()},
            bands=[dict(name=b, n=len(v := [t for t in trades if lo <= t["t"] < hi]), total=round(sum(t["yen"] for t in v)),
                        wins=sum(1 for t in v if t["pct"] > 0)) for b, lo, hi in BANDS]))
    return dict(capital=round(capital), per=round(per), delay=delay, exits=out)


def baseline(board: list, trades: list, step: int = 10) -> list[dict]:
    """ふだん（10秒おきのどの時点でも）の、その後の値動き。比べるための基準。"""
    out = []
    for rows in series(board, trades):
        for k in range(0, len(rows), step):
            m = _mid(rows[k])
            if m is None or rows[k]["t"] > END or rows[k]["t"] < OPEN + 300:
                continue
            out.append(dict(after={h: ((_mid(rows[k + h]) / m - 1) * 100 if k + h < len(rows) and _mid(rows[k + h]) else None)
                                   for h in HORIZONS},
                            trade60=(rows[k + 60]["bid"] / rows[k]["ask"] - 1) * 100
                            if k + 60 < len(rows) and rows[k + 60]["bid"] > 0 and rows[k]["ask"] > 0 else None,
                            trade300=(rows[k + 300]["bid"] / rows[k]["ask"] - 1) * 100
                            if k + 300 < len(rows) and rows[k + 300]["bid"] > 0 and rows[k]["ask"] > 0 else None))
    return out


class Agg:
    """形のあとの値動きを、1件ずつ足していく（全部をメモリに持たなくてよいように）。"""

    def __init__(self):
        self.n = 0
        self.a = {h: [0.0, 0, 0, 0] for h in HORIZONS}       # 合計, 件数, 上がった, 下がった
        self.t = {h: [0.0, 0] for h in (60, 300)}
        self.p = [[0.0, 0] for _ in PATH]
        self.syms: set = set()

    def add(self, e: dict) -> None:
        self.n += 1
        for h in HORIZONS:
            x = e["after"].get(h)
            if x is not None:
                s = self.a[h]
                s[0] += x
                s[1] += 1
                s[2] += x > 0
                s[3] += x < 0
        for h in (60, 300):
            x = e.get(f"trade{h}")
            if x is not None:
                self.t[h][0] += x
                self.t[h][1] += 1
        for i, x in enumerate(e.get("path") or ()):
            if x is not None:
                self.p[i][0] += x
                self.p[i][1] += 1
        if e.get("symbol"):
            self.syms.add(e["symbol"])

    def out(self) -> dict:
        o: dict = dict(n=self.n)
        for h, (sm, c, u, d) in self.a.items():
            o[f"a{h}"], o[f"u{h}"], o[f"d{h}"] = (sm / c, u / c, d / c) if c else (None, None, None)
        for h, (sm, c) in self.t.items():
            o[f"t{h}"] = sm / c if c else None
        return o

    def path(self) -> list:
        return [round(sm / c, 4) if c else None for sm, c in self.p]


def _agg(evs: list[dict]) -> dict:
    a = Agg()
    for e in evs:
        a.add(e)
    return a.out()


class Summary:
    """形ごと（全部・前半の日・後半の日）と「ふだん」を、1件ずつ足していく。"""

    def __init__(self, days: list[str]):
        self.half = set(days[:max(1, len(days) // 2)])
        self.kind = {k: (Agg(), Agg(), Agg()) for k in KINDS}
        self.base = Agg()

    def add(self, e: dict) -> None:
        a, f, s = self.kind[e["kind"]]
        a.add(e)
        (f if e["day"] in self.half else s).add(e)

    def out(self) -> dict:
        kinds = []
        for key, (name, desc, sign) in KINDS.items():
            a, f, s = self.kind[key]
            o = a.out()
            o.update(key=key, name=name, desc=desc, sign=sign, first=f.out(), second=s.out(), path=a.path(),
                     symbols=len(a.syms))
            kinds.append(o)
        return dict(kinds=kinds, base=self.base.out(), path_x=list(PATH))


def summarize(events: list[dict], base: list[dict], days: list[str]) -> dict:
    sm = Summary(days)
    for e in events:
        sm.add(e)
    for b in base:
        sm.base.add(b)
    return sm.out()


def verdict(k: dict, base: dict) -> str:
    """ふつうの言葉で1行。"""
    if (k.get("n") or 0) < 30:
        return "件数が少なく、まだ判断できない"
    a, b = k.get("a300"), base.get("a300") or 0
    f, s = (k.get("first") or {}).get("a300"), (k.get("second") or {}).get("a300")
    if a is None:
        return "—"
    diff = (a - b) * k["sign"]
    same = f is not None and s is not None and (f - b) * k["sign"] > 0 and (s - b) * k["sign"] > 0
    if diff > 0.05 and same:
        return f"効いている（5分後 {a:+.2f}%。ふだんより{'上' if k['sign'] > 0 else '下'}。前半・後半の日どちらも同じ向き）"
    if diff > 0.05:
        return f"少し効いていそう（5分後 {a:+.2f}%）。ただし前半・後半の日で向きがそろわない"
    return f"ふだんと変わらない（5分後 {a:+.2f}%）"


def day_rules(events: list[dict], days: list[str], capital: float = YEN, per: float | None = None) -> list[dict]:
    """損が出る日を減らすやり方を比べる（遅れ5秒・5分たったら売る）。"""
    stop = round(capital * 0.01)
    man = f"{stop / 10000:g}万円"
    rules = [
        ("今のまま", {}),
        (f"1日の損が -{man}になったら、その日はやめる", dict(day_loss=stop)),
        (f"1日の利益が +{man}になったら、その日はやめる", dict(day_gain=stop)),
        (f"両方（-{man}か +{man}でやめる）", dict(day_loss=stop, day_gain=stop)),
        ("寄りのあとだけ（9:05〜10:00 と 12:30〜12:35）", dict(only=OPEN_ONLY)),
        ("強い連だけ（買いがふだんの5倍以上）", dict(min_ratio=5.0)),
        (f"寄りのあとだけ＋1日 -{man}でやめる", dict(only=OPEN_ONLY, day_loss=stop)),
    ]
    out = []
    for name, kw in rules:
        x = sweep_trades(events, days, capital, per, delay=5, **kw)["exits"][1]
        vals = list(x["days"].values())
        out.append(dict(name=name, n=x["n"], wins=x["wins"], total=x["total"], ret=x["ret"],
                        plus_days=x["plus_days"], minus_days=x["minus_days"],
                        zero_days=sum(1 for v in vals if v == 0), worst_day=x["worst_day"], drawdown=x["drawdown"],
                        first=x["first"], second=x["second"]))
    return out


# 案2「売りの連で空売り」を、連で買うのと同じやり方で比べる（研究専用。お金のやりくりは簡単にしたもの）
SIMPLE_EXITS = (("h5", "5分たったら決済", 300, None), ("h10", "10分たったら決済", 600, None),
                ("h10s2", "10分たったら決済＋-2%で損切り（今の設定と同じ形）", 600, -2.0))


def _simple_trade(rows: list, k: int, delay: int, side: int, hold: int, stop: float | None):
    """delay 秒待って、買い（side=1：売り気配で買い、買い気配で売る）か空売り（side=-1：買い気配で売り、売り気配で買い戻す）。
    hold 秒たったら決済。stop（%。-2 なら2%不利になったら）で損切り。前場・後場をまたがない（またぐ分はその場の終わりで決済）。"""
    n = len(rows)
    e = k + delay
    if e >= n or rows[e]["t"] > END or rows[e]["ask"] <= 0 or rows[e]["bid"] <= 0:
        return None
    m = _mid(rows[e])
    if not m:
        return None
    entry = rows[e]["ask"] if side > 0 else rows[e]["bid"]
    spr = (rows[e]["ask"] - rows[e]["bid"]) / m * 100
    last = min(e + hold, n - 1)
    x = last
    for j in range(e + 1, last + 1):
        if rows[j]["t"] >= AUCTION:
            x = j
            break
        if stop is not None:
            px = rows[j]["bid"] if side > 0 else rows[j]["ask"]
            if px > 0 and side * (px / entry - 1) * 100 <= stop:
                x = j
                break
    out = rows[x]["bid"] if side > 0 else rows[x]["ask"]
    if out <= 0:
        return None
    return dict(entry=entry, exit=out, t_in=rows[e]["t"], t_out=rows[x]["t"], spr=spr,
                pct=round(side * (out / entry - 1) * 100, 4))


def short_compare(events: list[dict], days: list[str], capital: float = YEN) -> dict:
    """連で買う（比較用）と、売りの連で空売り を、前半・後半で比べる。1回 capital 円まで・同時に1つだけ・100株単位。"""
    half = set(days[:max(1, len(days) // 2)])
    rows = []
    for kind, name in (("sweep", "連で買う（比較用）"), ("ssweep", "売りの連で空売り")):
        for only_setting in (False, True):
            label = name + ("：午後（12:35〜）はしない＋スプレッド0.1%未満" if only_setting else "：全部")
            for key, exit_name, _h, _s in SIMPLE_EXITS:
                res = {"first": [0, 0, 0.0], "second": [0, 0, 0.0]}
                for day in days:
                    busy = -1
                    evs = sorted((e for e in events if e.get("kind") == kind and e.get("day") == day
                                  and (e.get("sim") or {}).get(key)), key=lambda e: (e["t"], e.get("symbol", "")))
                    for e in evs:
                        x = e["sim"][key]
                        if only_setting and (x["t_in"] >= LUNCH[1] + 300 or x["spr"] >= 0.1):
                            continue
                        if x["t_in"] <= busy:
                            continue
                        lot = x["entry"] * 100
                        if lot > capital:
                            continue
                        sh = int(capital // lot) * 100
                        pnl = sh * (x["exit"] - x["entry"]) * (1 if kind == "sweep" else -1)
                        busy = x["t_out"]
                        r = res["first" if day in half else "second"]
                        r[0] += 1
                        r[1] += pnl > 0
                        r[2] += pnl
                f, s2 = res["first"], res["second"]
                rows.append(dict(label=label, exit=exit_name,
                                 first=dict(n=f[0], win=f[1] / f[0] if f[0] else None, yen=round(f[2])),
                                 second=dict(n=s2[0], win=s2[1] / s2[0] if s2[0] else None, yen=round(s2[2])),
                                 total=round(f[2] + s2[2])))
    return dict(rows=rows, half=[days[0], days[max(0, len(days) // 2 - 1)]],
                second_half=[days[len(days) // 2], days[-1]] if len(days) > 1 else None)


def _f(e, key):
    return (e.get("feat") or {}).get(key)


# 連を磨く：買う条件の絞り込み（どれも、買う時点までに分かっていることだけ）
POLISH_FILTERS = (
    ("板", "買うとき、1段目の買い板が厚い（6割以上）", lambda e: (_f(e, "imb_e") or 0) >= 0.6),
    ("板", "買うとき、1段目の売り板が厚い（買い板4割未満）なら買わない", lambda e: (_f(e, "imb_e") or 0.5) >= 0.4),
    ("強さ", "強い連だけ（買いがふだんの5倍以上）", lambda e: (e.get("ratio") or 0) >= 5),
    ("強さ", "買いの割合が85%以上", lambda e: (_f(e, "share") or 0) >= 0.85),
    ("時間", "寄りのあとだけ（9:05〜10:00 と 12:30〜12:35）", lambda e: any(lo <= e["t"] < hi for lo, hi in OPEN_ONLY)),
    ("時間", "後場の寄り（12:30〜12:35）を除く（そこに頼っていないかの確認）",
     lambda e: not (LUNCH[1] <= e["t"] < LUNCH[1] + 300)),
    ("時間", "午後（12:35〜15:20）は買わない", lambda e: not (LUNCH[1] + 300 <= e["t"])),
    ("スプレッド", "買うときのスプレッドが0.1%未満", lambda e: _f(e, "spr") is not None and _f(e, "spr") < 0.1),
    ("スプレッド", "買うときのスプレッドが0.05%未満", lambda e: _f(e, "spr") is not None and _f(e, "spr") < 0.05),
    ("時間＋スプレッド", "午後（12:35〜15:20）は買わない＋スプレッド0.1%未満",
     lambda e: not (LUNCH[1] + 300 <= e["t"]) and _f(e, "spr") is not None and _f(e, "spr") < 0.1),
    ("VWAP", "VWAPより上のときだけ買う（買うときの値段がVWAP以上）", lambda e: _f(e, "vw") is not None and _f(e, "vw") >= 0),
    ("VWAP", "VWAPより下のときだけ買う（確認用。上と比べる）", lambda e: _f(e, "vw") is not None and _f(e, "vw") < 0),
    ("高値", "その日の高値を更新した連だけ（買うときの値段が、連の前までのその日の高値より上）", lambda e: bool(_f(e, "newhi"))),
    ("先物", "先物がその日の始値より上のときだけ", lambda e: _f(e, "futday") is not None and _f(e, "futday") > 0),
    ("引", "連の前60秒に「引」（売り板が消えた）が出ていた連だけ", lambda e: bool(_f(e, "askpull60"))),
    ("インパクト", "インパクトが大きい連だけ（同じ買いの量で、その日のふだんの2倍以上動いた）",
     lambda e: _f(e, "imp") is not None and _f(e, "imp") >= 2),
    ("インパクト", "インパクトが大きい連（ふだんの2倍以上動いた）は買わない（それ以外は今までどおり買う）",
     lambda e: _f(e, "imp") is None or _f(e, "imp") < 2),
    ("インパクト", "インパクトが小さい連だけ（ふだんの1倍未満しか動かなかった）",
     lambda e: _f(e, "imp") is not None and _f(e, "imp") < 1),
    ("待つ5秒", "待っている5秒の間も買いが続いた連だけ（買いの約定がふだんの5秒の出来高以上）",
     lambda e: _f(e, "buyw") is not None and _f(e, "buyw") >= 1),
    ("待つ5秒", "待っている5秒の間も強い買いが続いた連だけ（買いの約定がふだんの3倍以上）",
     lambda e: _f(e, "buyw") is not None and _f(e, "buyw") >= 3),
    ("待つ5秒", "待っている5秒の間、買いの約定が売りより多かった連だけ",
     lambda e: _f(e, "buyw") is not None and _f(e, "buyw") > (_f(e, "sellw") or 0)),
    ("待つ5秒", "待っている5秒の間に値段が下がった連は買わない",
     lambda e: _f(e, "wait") is None or _f(e, "wait") >= 0),
    ("回数", "その日、その銘柄で1回目の連だけ", lambda e: _f(e, "nth") == 1),
    ("回数", "その日、その銘柄で2回目以降の連だけ", lambda e: (_f(e, "nth") or 0) >= 2),
    ("先物", "先物が1分で下がっていないときだけ", lambda e: _f(e, "fut1") is None or _f(e, "fut1") >= 0),
    ("先物", "先物が1分で上がっているときだけ", lambda e: (_f(e, "fut1") or 0) > 0),
)
SETTING_FILTER = "午後（12:35〜15:20）は買わない＋スプレッド0.1%未満"
SETTING_EXIT = "stop20"        # 今のテスト売買の売り方：10分たったら売る＋-2%で損切り
MIN_FIRST = 20          # 前半でこれより回数が少ない条件は、組み合わせに選ばない（たまたまを避ける）


def _with_exit(events: list[dict], key: str | None) -> list[dict]:
    """売り方を差し替えた連（5秒待ち）。key が None なら今のまま（5分たったら売る）。"""
    if key is None:
        return events
    out = []
    for e in events:
        if e["kind"] == "sweep" and e.get("fills") and POLISH_DELAY in e["fills"]:
            alt = (e.get("alt") or {}).get(key)
            fl = dict(e["fills"])
            fl[POLISH_DELAY] = dict(fl[POLISH_DELAY], exits=[alt] * len(EXITS))
            e = dict(e, fills=fl)
        out.append(e)
    return out


def _with_wait(e: dict, d: int) -> dict:
    """待つ秒数を d 秒にした連（売り方は今の設定）。"""
    w = e["waits"][d]
    fl = dict(e.get("fills") or {})
    fl[d] = dict(entry=w["entry"], exits=[w["exit"]] * len(EXITS))
    return dict(e, fills=fl)


def polish(events: list[dict], days: list[str], capital: float = YEN, per: float | None = None) -> dict:
    """連を磨く：条件・売り方を変えて、前半の日と後半の日の損益を「今のまま」と比べる（5秒待ち）。
    組み合わせは、前半の日だけで一番良かった条件と売り方を選び、後半の日で確かめる。"""
    sweeps = [e for e in events if e["kind"] == "sweep"]

    def one(group, name, evs, key=None, no_retry=False, day_gain=None, delay=POLISH_DELAY):
        x = sweep_trades(_with_exit(evs, key) if delay == POLISH_DELAY else evs, days, capital, per,
                         delay=delay, no_retry=no_retry, day_gain=day_gain)["exits"][1]
        return dict(group=group, name=name, n=x["n"], wins=x["wins"], total=x["total"], first=x["first"],
                    second=x["second"], n_first=x["n_first"], n_second=x["n_second"], wins_first=x["wins_first"],
                    wins_second=x["wins_second"], plus_days=x["plus_days"], minus_days=x["minus_days"],
                    drawdown=x["drawdown"], days=x["days"], bands=x["bands"], gain=x["gain"], loss=x["loss"])

    base = one("今のまま", "今のまま（5秒待って買い、5分たったら売る）", sweeps)
    rows = [one(g, n, [e for e in sweeps if fn(e)]) for g, n, fn in POLISH_FILTERS]
    rows += [one("売り方", n, sweeps, key) for n, key in ALT_EXITS]
    for r in rows:
        r["d_first"], r["d_second"] = r["first"] - base["first"], r["second"] - base["second"]
        r["verdict"] = ("変わらない" if r["d_first"] == 0 and r["d_second"] == 0 else
                        "前半も後半も良くなった" if r["d_first"] > 0 and r["d_second"] > 0 else
                        "前半だけ良くなった（後半は悪くなった）" if r["d_first"] > 0 else
                        "後半だけ良くなった（前半は悪くなった）" if r["d_second"] > 0 else "前半も後半も悪くなった")
    # 組み合わせ：前半の日だけで選ぶ（後半の結果は見ない）
    filt = [(r, fn) for r, (_g, _n, fn) in zip(rows, POLISH_FILTERS) if r["n_first"] >= MIN_FIRST and r["d_first"] > 0]
    exits = [(r, key) for r, (_n, key) in zip(rows[len(POLISH_FILTERS):], ALT_EXITS) if r["n_first"] >= MIN_FIRST and r["d_first"] > 0]
    bf = max(filt, key=lambda x: x[0]["first"], default=None)
    be = max(exits, key=lambda x: x[0]["first"], default=None)
    combo = None
    if bf or be:
        evs = [e for e in sweeps if bf[1](e)] if bf else sweeps
        name = "＋".join(x[0]["name"] for x in (bf, be) if x)
        combo = one("組み合わせ", name, evs, be[1] if be else None)
        combo["d_first"], combo["d_second"] = combo["first"] - base["first"], combo["second"] - base["second"]
        combo["verdict"] = ("後半でも良かった（採用候補）" if combo["d_second"] > 0 else "後半では悪くなった（採用しない）")
    # 今のテスト売買の条件（午後は買わない＋スプレッド0.1%未満）で、売り方だけを変えて比べる
    am_spr = next(fn for _g, n, fn in POLISH_FILTERS if n == SETTING_FILTER)
    mine = [e for e in sweeps if am_spr(e)]
    setting = one("今の設定", "10分たったら売る＋-2%で損切り（今の設定）", mine, SETTING_EXIT)
    setting_exits = [setting, one("今の設定", "5分たったら売る", mine)] + \
        [one("今の設定", n, mine, key) for n, key in ALT_EXITS if key != SETTING_EXIT]
    # 今の設定（条件・売り方）のまま、買う条件をもう1つ足すと（利益を残して損だけ減らせるか）
    skip = {SETTING_FILTER, "午後（12:35〜15:20）は買わない", "買うときのスプレッドが0.1%未満"}
    setting_filters = []
    extra = [(g, n, [e for e in mine if fn(e)], {}) for g, n, fn in POLISH_FILTERS if n not in skip]
    extra.append(("銘柄", "その日に負けた銘柄は、もう買わない（押し目と同じ決まり）", mine, dict(no_retry=True)))
    extra.append(("待つ間", "5秒待つ間に値段が下がったら買わない", [e for e in mine if (_f(e, "wait") or 0) >= 0], {}))
    extra.append(("上がりすぎ", "買う前の5分で1.5%以上上がった連は買わない",
                  [e for e in mine if _f(e, "pre5") is None or _f(e, "pre5") < 1.5], {}))
    for g in (10000, 20000):
        extra.append(("1日の利益", f"その日の利益が+{g // 10000}万円になったら、その日はもう買わない", mine, dict(day_gain=g)))
    for d in WAITS:          # 待つ秒数を変える（スプレッドは買うときの値で見る）
        evs = [_with_wait(e, d) for e in sweeps
               if not (LUNCH[1] + 300 <= e["t"]) and d in (e.get("waits") or {}) and e["waits"][d]["spr"] < 0.1]
        extra.append(("待つ秒数", "すぐ買う（1秒）" if d == 1 else f"{d}秒待って買う（今は5秒）", evs, dict(delay=d)))
    for g, n, evs, kw in extra:
        r = one(g, n, evs, SETTING_EXIT, **kw)
        r["d_first"], r["d_second"] = r["first"] - setting["first"], r["second"] - setting["second"]
        r["d_gain"], r["d_loss"] = r["gain"] - setting["gain"], r["loss"] - setting["loss"]
        setting_filters.append(r)
    return dict(base=base, rows=rows, combo=combo, setting=setting, setting_exits=setting_exits, setting_filters=setting_filters, half=[days[0], days[max(0, len(days) // 2 - 1)]],
                second_half=[days[len(days) // 2], days[-1]] if len(days) > 1 else None)


def _fut_day(fut: list) -> float | None:
    """その日の先物の動き（9:00 の最初の値段 → 15:25 より前の最後の値段、%）。"""
    v = [x[1] for x in fut or [] if OPEN <= x[0] < AUCTION and x[1]]
    return (v[-1] / v[0] - 1) * 100 if len(v) >= 2 else None


def _cut(v, edges, labels):
    if v is None:
        return None
    for e, lab in zip(edges, labels):
        if v < e:
            return lab
    return labels[-1]


# 負けた原因をさがす：連（5秒待って買い、5分たったら売る）を、いろいろな見方で前半の日・後半の日に分ける
CAUSES = (
    ("相場全体（その日の先物）", ["先物が -0.5%より下げた日", "先物が ±0.5%の日", "先物が +0.5%より上げた日"],
     lambda e, fd: _cut(fd.get(e["day"]), [-0.5, 0.5], ["先物が -0.5%より下げた日", "先物が ±0.5%の日", "先物が +0.5%より上げた日"])),
    ("相場全体（持っている5分の先物）", ["先物が下がった（-0.05%より下）", "先物がほぼ横ばい", "先物が上がった（+0.05%より上）"],
     lambda e, fd: _cut(_f(e, "fut5"), [-0.05, 0.05], ["先物が下がった（-0.05%より下）", "先物がほぼ横ばい", "先物が上がった（+0.05%より上）"])),
    ("時間帯", [b[0] for b in BANDS], lambda e, fd: next((b for b, lo, hi in BANDS if lo <= e["t"] < hi), None)),
    ("買う前の5分で上がった幅", ["0.5%未満", "0.5〜1.5%", "1.5%以上"],
     lambda e, fd: _cut(_f(e, "pre5"), [0.5, 1.5], ["0.5%未満", "0.5〜1.5%", "1.5%以上"])),
    ("買うときのスプレッド（売り気配と買い気配の差）", ["0.05%未満", "0.05〜0.1%", "0.1%以上"],
     lambda e, fd: _cut(_f(e, "spr"), [0.05, 0.1], ["0.05%未満", "0.05〜0.1%", "0.1%以上"])),
    ("買うときの値段とVWAP", ["VWAPより下", "VWAPの上 0〜0.5%", "VWAPの上 0.5%以上"],
     lambda e, fd: _cut(_f(e, "vw"), [0, 0.5], ["VWAPより下", "VWAPの上 0〜0.5%", "VWAPの上 0.5%以上"])),
    ("連の強さ（買いがふだんの何倍）", ["3〜4倍", "4〜6倍", "6倍以上"],
     lambda e, fd: _cut(e.get("ratio"), [4, 6], ["3〜4倍", "4〜6倍", "6倍以上"])),
    ("株の値段（100株の金額）", ["3,000円未満（30万円未満）", "3,000〜10,000円（30〜100万円）", "10,000円以上（100万円では買えない）"],
     lambda e, fd: _cut(e["fills"][POLISH_DELAY]["entry"], [3000, 10000],
                        ["3,000円未満（30万円未満）", "3,000〜10,000円（30〜100万円）", "10,000円以上（100万円では買えない）"])),
    ("連のインパクト（同じ買いの量で、その日のふだんの何倍動いたか）", ["1倍未満", "1〜2倍", "2〜4倍", "4倍以上"],
     lambda e, fd: _cut(_f(e, "imp"), [1, 2, 4], ["1倍未満", "1〜2倍", "2〜4倍", "4倍以上"])),
)


def _stat(evs: list) -> dict:
    v = [e["_pct"] for e in evs]
    return dict(n=len(v), win=round(sum(1 for x in v if x > 0) / len(v), 3) if v else None,
                avg=round(statistics.fmean(v), 4) if v else None, sum=round(sum(v), 3))


MIX_WIN = 60          # 「一緒に出た」とみなす秒数（同じ銘柄で、その形が出る前の60秒以内）


def _near(ev: dict, kinds: dict, kind: str) -> bool:
    """同じ日・同じ銘柄で、ev の前 MIX_WIN 秒以内（ev と同時も含む）に kind が出ていたか。"""
    return any(0 <= ev["t"] - t <= MIX_WIN for t in kinds.get((ev["day"], ev["symbol"], kind), ()))


def mix(events: list[dict], days: list[str]) -> dict:
    """積・引・連を、単独と組み合わせで比べる（どれも、その形が出た時点までに分かっていることだけ）。
    1回ごとの%（お金のやりくりなし）。値動きは仲値、損益はスプレッド込み（売り気配で買って買い気配で売る）。"""
    half = set(days[:max(1, len(days) // 2)])
    seen: dict = defaultdict(list)
    for e in events:
        if e["kind"] in ("sweep", "stack", "askpull"):
            seen[(e["day"], e["symbol"], e["kind"])].append(e["t"])
    by = lambda kd: [e for e in events if e["kind"] == kd]
    stk, apl, swp = by("stack"), by("askpull"), by("sweep")
    rows = [
        ("積", "積（全部）", stk),
        ("積", "積だけ（前60秒に引がない）", [e for e in stk if not _near(e, seen, "askpull")]),
        ("引", "引（全部）", apl),
        ("引", "引だけ（前60秒に積がない）", [e for e in apl if not _near(e, seen, "stack")]),
        ("積＋引", "積と引が60秒以内に両方出た（後に出たほうの時点で数える）",
         [e for e in stk if _near(e, seen, "askpull")] + [e for e in apl if _near(e, seen, "stack")]),
        ("連", "連（全部）", swp),
        ("連", "連だけ（前60秒に積も引もない）", [e for e in swp if not _near(e, seen, "stack") and not _near(e, seen, "askpull")]),
        ("連＋積か引", "連の前60秒に、積か引のどちらかが出ていた", [e for e in swp if _near(e, seen, "stack") or _near(e, seen, "askpull")]),
        ("連＋積", "連の前60秒に積が出ていた", [e for e in swp if _near(e, seen, "stack")]),
        ("連＋引", "連の前60秒に引が出ていた", [e for e in swp if _near(e, seen, "askpull")]),
        ("連＋積＋引", "連の前60秒に、積と引の両方が出ていた", [e for e in swp if _near(e, seen, "stack") and _near(e, seen, "askpull")]),
    ]

    def stat(g):
        def mean(v):
            v = [x for x in v if x is not None]
            return round(statistics.fmean(v), 4) if v else None
        a5 = [(e.get("after") or {}).get(300) for e in g]
        a5 = [x for x in a5 if x is not None]
        s20 = [x[0] for x in (((e.get("alt") or {}).get(SETTING_EXIT)) for e in g) if x]
        return dict(n=len(g), a60=mean([(e.get("after") or {}).get(60) for e in g]), a300=mean(a5),
                    up5=round(sum(1 for x in a5 if x > 0) / len(a5), 3) if a5 else None,
                    t300=mean([e.get("trade300") for e in g]),
                    s20=mean(s20), s20_n=len(s20), s20_win=round(sum(1 for x in s20 if x > 0) / len(s20), 3) if s20 else None,
                    s20_gain=round(sum(x for x in s20 if x > 0), 3), s20_loss=round(sum(x for x in s20 if x < 0), 3))
    out = []
    for group, name, g in rows:
        out.append(dict(group=group, name=name, all=stat(g), first=stat([e for e in g if e["day"] in half]),
                        second=stat([e for e in g if e["day"] not in half])))
    return dict(rows=out, half=[days[0], days[max(0, len(days) // 2 - 1)]],
                second_half=[days[len(days) // 2], days[-1]] if len(days) > 1 else None)


IMP_RATIO = (("逆に動いた（買いが多いのに下がった・売りが多いのに上がった）", None, 0.0),
             ("ふだんの0.5倍未満（動きにくい）", 0.0, 0.5), ("ふだんの0.5〜1.5倍", 0.5, 1.5),
             ("ふだんの1.5〜3倍（動きやすい）", 1.5, 3.0), ("ふだんの3倍以上（とても動きやすい・板が薄い）", 3.0, None))


class Impact:
    """価格インパクトを、1件ずつ足していく（全部をメモリに持たない）。
    傾き（インパクト）＝ Σ(仲値の動き × 量) ÷ Σ(量²)。量 x は 30秒の（買い−売り）÷ ふだんの30秒の出来高。
    つまり「ふだんの30秒の出来高と同じ株数だけ、買いが売りより多かったら、仲値が何%動くか」。"""

    def __init__(self):
        self.sym = defaultdict(lambda: [0.0, 0.0, 0])          # (銘柄, 日) → [Σxy, Σxx, 回数]
        self.band = defaultdict(lambda: [0.0, 0.0, 0])         # (時間帯, 日)
        self.after = defaultdict(lambda: [0, 0.0, 0, 0.0, 0, 0.0, 0])   # (倍率の区分, 向き, 日) → 回数, 1分, 1分上, 5分, 5分上, 買って売る5分, その回数

    def adder(self, day: str, symbol: str):
        def add(t, x, dm, ratio, a60, a300, t300):
            for key, store in (((symbol, day), self.sym),
                               ((next((b for b, lo, hi in BANDS if lo <= t < hi), None), day), self.band)):
                if key[0] is None:
                    continue
                v = store[key]
                v[0] += dm * x
                v[1] += x * x
                v[2] += 1
            if ratio is None:
                return
            lab = next(name for name, lo, hi in IMP_RATIO if (lo is None or ratio >= lo) and (hi is None or ratio < hi))
            side = 1 if x > 0 else -1
            v = self.after[(lab, "買い" if side > 0 else "売り", day)]
            v[0] += 1
            if a60 is not None:
                v[1] += side * a60                               # 買いが多いときは上がれば、売りが多いときは下がれば「続いた」
                v[2] += side * a60 > 0
            if a300 is not None:
                v[3] += side * a300
                v[4] += side * a300 > 0
            if side > 0 and t300 is not None:
                v[5] += t300
                v[6] += 1
        return add

    def out(self, days: list[str]) -> dict:
        half = set(days[:max(1, len(days) // 2)])

        def lam(store, key, which):
            a = [store[(key, d)] for d in days if (d in half) == (which == 1) and (key, d) in store]
            sxy, sxx, n = sum(x[0] for x in a), sum(x[1] for x in a), sum(x[2] for x in a)
            return (round(sxy / sxx, 4) if sxx > 0 else None), n

        syms = sorted({k[0] for k in self.sym})
        srows = []
        for c in syms:
            (l1, n1), (l2, n2) = lam(self.sym, c, 1), lam(self.sym, c, 2)
            srows.append(dict(symbol=c, first=l1, n_first=n1, second=l2, n_second=n2))
        pairs = [(r["first"], r["second"]) for r in srows if r["first"] is not None and r["second"] is not None]
        corr = None
        if len(pairs) >= 3:
            ma, mb = statistics.fmean(p[0] for p in pairs), statistics.fmean(p[1] for p in pairs)
            va = sum((p[0] - ma) ** 2 for p in pairs)
            vb = sum((p[1] - mb) ** 2 for p in pairs)
            corr = round(sum((p[0] - ma) * (p[1] - mb) for p in pairs) / math.sqrt(va * vb), 3) if va > 0 and vb > 0 else None
        srows.sort(key=lambda r: -((r["first"] or 0) + (r["second"] or 0)))
        brows = []
        for b, _lo, _hi in BANDS:
            (l1, n1), (l2, n2) = lam(self.band, b, 1), lam(self.band, b, 2)
            brows.append(dict(band=b, first=l1, n_first=n1, second=l2, n_second=n2))
        arows = []
        for lab, _lo, _hi in IMP_RATIO:
            for side in ("買い", "売り"):
                row = dict(label=lab, side=side)
                for which, name in ((1, "first"), (2, "second")):
                    a = [self.after[(lab, side, d)] for d in days if (d in half) == (which == 1) and (lab, side, d) in self.after]
                    n = sum(x[0] for x in a)
                    tn = sum(x[6] for x in a)
                    row[name] = dict(n=n, a60=round(sum(x[1] for x in a) / n, 4) if n else None,
                                     up60=round(sum(x[2] for x in a) / n, 3) if n else None,
                                     a300=round(sum(x[3] for x in a) / n, 4) if n else None,
                                     up300=round(sum(x[4] for x in a) / n, 3) if n else None,
                                     t300=round(sum(x[5] for x in a) / tn, 4) if tn else None)
                arows.append(row)
        return dict(symbols=srows, corr=corr, bands=brows, after=arows, half=[days[0], days[max(0, len(days) // 2 - 1)]],
                    second_half=[days[len(days) // 2], days[-1]] if len(days) > 1 else None)


def causes(events: list[dict], days: list[str], fut_day: dict) -> dict:
    """連の損益（1回ごとの%。お金のやりくりなし）を、前半の日と後半の日で、いろいろな見方に分けて比べる。"""
    half = set(days[:max(1, len(days) // 2)])
    evs = []
    for e in events:
        fl = (e.get("fills") or {}).get(POLISH_DELAY)
        x = fl and fl.get("exits") and fl["exits"][1]
        if e["kind"] == "sweep" and x and fl.get("entry"):
            evs.append(dict(e, _pct=x[0], _h=1 if e["day"] in half else 2))
    a, b = [e for e in evs if e["_h"] == 1], [e for e in evs if e["_h"] == 2]

    def mean(v):
        v = [x for x in v if x is not None]
        return round(statistics.fmean(v), 4) if v else None

    def parts(g):
        h10 = [((e.get("alt") or {}).get("hold10") or [None])[0] for e in g]
        return dict(**_stat(g), avg10=mean(h10), mid5=mean([_f(e, "mid5") for e in g]),
                    spr=mean([_f(e, "spr") for e in g]), fut5=mean([_f(e, "fut5") for e in g]),
                    own5=mean([_f(e, "mid5") - _f(e, "fut5") for e in g
                               if _f(e, "mid5") is not None and _f(e, "fut5") is not None]))
    factors = []
    for name, labels, fn in CAUSES:
        rows = []
        for lab in labels:
            rows.append(dict(label=lab, first=_stat([e for e in a if fn(e, fut_day) == lab]),
                             second=_stat([e for e in b if fn(e, fut_day) == lab])))
        factors.append(dict(name=name, rows=rows))
    per_day = []
    for d in days:
        g = [e for e in evs if e["day"] == d]
        per_day.append(dict(day=d, half=1 if d in half else 2, fut=round(fut_day[d], 3) if fut_day.get(d) is not None else None,
                            **_stat(g)))
    syms = defaultdict(lambda: [[], []])
    for e in evs:
        syms[e["symbol"]][e["_h"] - 1].append(e)
    sym = sorted((dict(symbol=c, first=_stat(x), second=_stat(y)) for c, (x, y) in syms.items()),
                 key=lambda r: r["second"]["sum"])
    return dict(first=parts(a), second=parts(b), factors=factors, days=per_day,
                worst=sym[:8], best=sorted(sym, key=lambda r: -r["second"]["sum"])[:5])


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    """検証ページの「板読み」：数日分・数銘柄で形を見つけて、その後の値動きをまとめる。"""
    from .s3lab import top_symbols

    data_dir = cfg.data_dir
    progress("板データのある日を確かめています")
    have = board_days(data_dir)
    d_from, d_to = p.get("from") or "0000", p.get("to") or "9999"
    sel = [d for d in have if d_from <= d <= d_to][-max(1, min(20, int(p.get("ndays", 5) or 5))):]
    if not sel:
        return dict(title="板読み", error=f"その期間の板データはありません（ある日：{have[0]}〜{have[-1]}）", summary=dict(n=0))
    want = [c for c in p.get("symbols", []) if c.isalnum() and len(c) == 4]
    top = max(1, min(5000, int(p.get("top", 10) or 10)))
    events, used, fut_day, sig, shorts = [], set(), {}, [], []
    imp = Impact()
    from . import multisig
    ms = multisig.Collector(sel)                # ルネサンス式（弱い癖をまとめる・研究専用）
    sm = Summary(sel)
    book = passive.Book(sel)
    show = set(sel[-2:])                      # 一覧に出すのは新しい2日分だけ（銘柄が多いとメモリが足りなくなるため）
    for n, day in enumerate(sel, 1):
        codes = want or [c for c in top_symbols(data_dir, day, top) if len(c) == 4][:top]
        gmap = groups(data_dir, day)
        codes = sorted((c for c in codes if c in gmap), key=lambda c: (gmap[c], c))   # 板のある銘柄だけ。同じファイルの銘柄をまとめて読む
        progress(f"{day}（{n}/{len(sel)}日）の歩み値を読んでいます（{len(codes)}銘柄。初回は数分）")
        load_trades(data_dir, day, codes, progress, keep=False)
        fut = load_futures(data_dir, day, progress)
        fut_day[day] = _fut_day(fut)
        parts: dict = defaultdict(list)                 # 板のファイル（グループ）ごとに読む（同じファイルを何度も取らない）
        for c in codes:
            parts[gmap[c]].append(c)
        done_n = 0
        for part in parts.values():
            done_n += len(part)
            progress(f"{day}（{n}/{len(sel)}日）{done_n}/{len(codes)}銘柄を調べています")
            boards = load_board(data_dir, day, part, progress)
            trades = load_trades(data_dir, day, [c for c in part if boards.get(c)], progress)
            for c in part:
                if not boards.get(c) or not trades.get(c):
                    continue
                used.add(c)
                found = detect(boards[c], trades[c], fut, imp.adder(day, c))
                book.add(day, passive.simulate(boards[c], trades[c], found))
                ms.add(day, boards[c], trades[c], fut, found)
                for e in found:
                    e.update(day=day, symbol=c)
                    if e["kind"] == "ssweep":               # 売りの連（空売りの研究）は別にまとめる
                        e.pop("path", None)
                        shorts.append(e)
                        continue
                    sm.add(e)
                    e.pop("path", None)
                    if e["kind"] == "sweep" or day in show:
                        events.append(e)
                    elif e["kind"] in ("stack", "askpull"):
                        sig.append(e)
                for b in baseline(boards[c], trades[c]):
                    sm.base.add(b)
            boards = trades = None
    s = sm.out()
    for k in s["kinds"]:
        k["verdict"] = verdict(k, s["base"])
    cap = max(100_000, float(p.get("capital") or YEN))
    per = float(p.get("per") or 0) or None
    s["sweep_sets"] = {f"{d}_{w}": sweep_trades(events, sel, cap, per, OPEN_ONLY if w == "open" else None, d)
                       for d in DELAYS for w in ("all", "open")}
    s["sweep_trade"], s["sweep_trade_open"] = s["sweep_sets"]["1_all"], s["sweep_sets"]["1_open"]
    s["day_rules"] = day_rules(events, sel, cap, per)
    s["polish"] = polish(events, sel, cap, per)
    s["causes"] = causes(events, sel, fut_day)
    s["mix"] = mix(events + sig, sel)
    s["impact"] = imp.out(sel)
    s["short"] = short_compare(events + shorts, sel, cap)
    progress("ルネサンス式（弱い癖をまとめる）を計算しています")
    s["multi"] = ms.out()
    s["passive"] = dict(rows=book.out(), half=[sel[0], sel[max(0, len(sel) // 2 - 1)]],
                        second_half=[sel[len(sel) // 2], sel[-1]] if len(sel) > 1 else None)
    ex = sorted(events, key=lambda e: (e["day"], e["t"]), reverse=True)[:400]
    for e in ex:
        e.pop("path", None)
        e.pop("exits", None)
        e.pop("fills", None)
        e.pop("alt", None)
        e.pop("feat", None)
    span = sel[0] if len(sel) == 1 else f"{sel[0]}〜{sel[-1]}"
    return dict(title=f"板読み {span}（{len(sel)}日・{len(used)}銘柄）", summary=dict(n=sum(k["n"] for k in s["kinds"]), days=len(sel), symbols=len(used)),
                **s, events=ex)
