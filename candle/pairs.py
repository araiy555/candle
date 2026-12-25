"""ペアトレード（サヤ取り・研究専用）：同じ業種で一緒に動く2銘柄の値段の差（歪み）が開いたら、戻るほうに賭ける。

1. 20営業日ごとに、それまでの FORM 日の日足だけで、同じ業種（33業種）の中から「一緒に動いてきた2銘柄」を選ぶ
   （値動きを積み上げた線どうしの離れの2乗の合計が小さい順。1つの銘柄は1つのペアにだけ使う）
2. 毎日の引けで、2銘柄の値段の比（対数）の差が、直前 L 日の平均から何σ離れたか（z）を出す
3. |z| が入る線以上になったら、次の日の寄りで「高いほうを売り・安いほうを買い」（同じ金額）
4. |z| が出る線まで戻った次の日の寄り、または H 日たった次の日の寄りで閉じる
- 売りは信用なので、費用（1回の売買ごと・2銘柄とも）と貸株料（年1.15%・持つ日数ぶん）を引く
- 100万円で、同時に持つのは MAX_POS ペアまで（1ペアに10万円＝1銘柄5万円。100株の単位は考えていない）。
  入りたいペアが多い日は |z| の大きい順
- 入る線・出る線・L・業種ごとのペアの数・H の組み合わせを全部回し、前半の成績だけで1つ選んで、後半で試す
  （全部の組み合わせの前半・後半も隠さずに出す）
- どの値も、その日の引けまでに分かっている値だけ（入るのは次の日の寄り）。業種は今の業種を使う
"""
from __future__ import annotations

import math

CAPITAL = 1_000_000
FORM = 250              # ペアを選ぶのに使う日数
REFORM = 20             # 何日ごとにペアを選び直すか
MIN_TV = 3e8            # 前の20日の平均売買代金
MAX_POS = 10
LEND = 1.15
ENTRY = (1.5, 2.0, 2.5)
EXIT = (0.0, 0.5)
LOOK = (20, 60)
PER_SECTOR = (1, 3)
HOLD = (10, 20)


def _ok(x) -> bool:
    return x == x and x > 0


def choose_pairs(cal_i: int, data: dict, codes: list, sectors: dict, k: int) -> list:
    """cal_i 日目の前の日までの FORM 日で、業種ごとに離れの小さい順に k ペア。"""
    lo = cal_i - FORM
    by: dict = {}
    for c in codes:
        cl = data[c][1]
        w = cl[lo:cal_i]
        if len(w) < FORM or not all(_ok(x) for x in w):
            continue
        base = math.log(w[0])
        # 5日おきの点で比べる（速さのため。一緒に動いてきたかを見るには十分）
        by.setdefault(sectors.get(c), []).append((c, [math.log(x) - base for x in w[::5]]))
    out = []
    for sec, xs in by.items():
        if not sec or len(xs) < 2:
            continue
        cands = []
        for a in range(len(xs)):
            ca, la = xs[a]
            for b in range(a + 1, len(xs)):
                cb, lb = xs[b]
                cands.append((sum((p - q) ** 2 for p, q in zip(la, lb)), ca, cb))
        cands.sort()
        used: set = set()
        for _d, ca, cb in cands:
            if ca in used or cb in used:
                continue
            out.append((ca, cb))
            used.update((ca, cb))
            if len(used) >= 2 * k:
                break
    return out


def zscore(ca: list, cb: list, i: int, look: int):
    """i 日目の引けの z（直前 look 日の、対数の値段の差の平均とσから）。"""
    if i < look:
        return None
    xs = []
    for j in range(i - look + 1, i + 1):
        if not (_ok(ca[j]) and _ok(cb[j])):
            return None
        xs.append(math.log(ca[j]) - math.log(cb[j]))
    m = sum(xs) / look
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (look - 1))
    return (xs[-1] - m) / sd if sd > 0 else None


def simulate(cal: list, data: dict, pairs_at: dict, start: int, end: int, ze: float, zx: float, look: int, hold: int,
             cost: float, memo: dict | None = None, allow=None) -> tuple[dict, list]:
    """{日の番号: その日の100万円あたりの損益の割合}, [売買ごとの (入った日の番号, 損益の割合)]。
    pairs_at：{選び直した日の番号: ペアの並び}（その日から次に選び直すまで使う）"""
    daily: dict = {}
    trades = []
    pos = []          # [ca, cb, 向き(+1=a を買い b を売り), 入った日, 損益の合計, "hold"/"close"]
    pending: list = []
    keys = sorted(pairs_at)
    cur: list = []
    slot = 1.0 / MAX_POS
    lend_day = LEND / 100 / 365 * 7 / 5
    memo = memo if memo is not None else {}

    def zs(a, b, i):
        k = (a, b, i, look)
        if k not in memo:
            memo[k] = zscore(data[a][1], data[b][1], i, look)
        return memo[k]
    for i in range(start, end):
        if i in pairs_at:
            cur = pairs_at[i]
        # 1) 朝：前の日の引けで決めた入る・閉じる を寄りで行う（前の日に決めたものは pending にある）
        if i > start:
            for p in list(pos):
                if p[5] == "close":
                    ca, cb, s = data[p[0]], data[p[1]], p[2]
                    ra = ca[0][i] / ca[1][i - 1] - 1 if _ok(ca[0][i]) and _ok(ca[1][i - 1]) else 0.0
                    rb = cb[0][i] / cb[1][i - 1] - 1 if _ok(cb[0][i]) and _ok(cb[1][i - 1]) else 0.0
                    r = (s * ra - s * rb) / 2
                    p[4] += r
                    daily[i] = daily.get(i, 0.0) + r * slot
                    trades.append((p[3], p[4]))
                    pos.remove(p)
        opened = []
        for p in pending:
            if len(pos) >= MAX_POS:
                break
            ca, cb = data[p[0]], data[p[1]]
            if not (_ok(ca[0][i]) and _ok(cb[0][i])):
                continue
            c0 = 2 * cost / 100 / 2          # 2銘柄とも1回の売買の費用（100万円の半分ずつ）
            np_ = [p[0], p[1], p[2], i, -c0, "hold"]
            pos.append(np_)
            daily[i] = daily.get(i, 0.0) - c0 * slot
            opened.append(np_)
        pending = []
        # 2) 日中：持っているものの値動き（入った日は寄りから、それ以外は前の日の引けから）
        for p in pos:
            ca, cb, s = data[p[0]], data[p[1]], p[2]
            if p in opened:
                pa, pb = ca[0][i], cb[0][i]
            else:
                pa, pb = ca[1][i - 1], cb[1][i - 1]
            ra = ca[1][i] / pa - 1 if _ok(ca[1][i]) and _ok(pa) else 0.0
            rb = cb[1][i] / pb - 1 if _ok(cb[1][i]) and _ok(pb) else 0.0
            r = (s * ra - s * rb) / 2 - lend_day / 2
            p[4] += r
            daily[i] = daily.get(i, 0.0) + r * slot
        # 3) 引け：閉じるか、入るかを決める（実際に動くのは次の日の寄り）
        held = {(p[0], p[1]) for p in pos}
        for p in pos:
            z = zs(p[0], p[1], i)
            # a を買った（a が安かった＝z がマイナス）なら、z が -出る線 まで戻ったら閉じる。売りはその逆
            if z is None or (p[2] > 0 and z >= -zx) or (p[2] < 0 and z <= zx) or i - p[3] + 1 >= hold:
                p[5] = "close"
        want = []
        for a, b in cur:
            if (a, b) in held or (allow is not None and (i + 1) not in allow):   # 入るのは次の日の寄り
                continue
            z = zs(a, b, i)
            if z is not None and abs(z) >= ze:
                want.append((-abs(z), a, b, -1 if z > 0 else 1))    # z が大きい＝a が高い → a を売り b を買い
        want.sort()
        pending = [(a, b, s) for _z, a, b, s in want]
    # 終わりに持っているものは、最後の日の引けで閉じたことにする
    for p in pos:
        trades.append((p[3], p[4]))
    return daily, trades


def stats(daily: dict, trades: list, lo: int, hi: int) -> dict:
    xs = [daily.get(i, 0.0) for i in range(lo, hi)]
    tr = [r for d, r in trades if lo <= d < hi]
    if not xs:
        return dict(days=0)
    m = sum(xs) / len(xs)
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1)) if len(xs) > 1 else 0
    # 20日ずつのかたまりでも t を出す（持つ期間が重なるので、こちらが控えめ）
    blocks = [sum(xs[k:k + 20]) for k in range(0, len(xs) - 19, 20)]
    bm = sum(blocks) / len(blocks) if blocks else 0
    bsd = math.sqrt(sum((x - bm) ** 2 for x in blocks) / (len(blocks) - 1)) if len(blocks) > 1 else 0
    eq = peak = dd = 0.0
    for x in xs:
        eq += x
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    years = len(xs) / 245
    return dict(days=len(xs), trades=len(tr), per_month=round(len(tr) / len(xs) * 20, 1),
                win=round(sum(1 for r in tr if r > 0) / len(tr) * 100, 1) if tr else None,
                avg=round(sum(tr) / len(tr) * 100, 3) if tr else None,
                t=round(m / (sd / math.sqrt(len(xs))), 2) if sd else None,
                t20=round(bm / (bsd / math.sqrt(len(blocks))), 2) if bsd else None,
                plus_blocks=sum(1 for b in blocks if b > 0), blocks=len(blocks),
                yen_year=round(sum(xs) * CAPITAL / years) if years else None, max_dd=round(dd * CAPITAL))


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    from .fundamental import _avg_tv
    from .mine import daily_tables
    cost = float(p.get("cost", 0.05))
    cal, data, _earn, _marg, notes, info, _short, _bench = daily_tables(cfg.data_dir, progress)
    sectors = {c: (inf or {}).get("sector") for c, inf in info.items()}
    if sum(1 for v in sectors.values() if v) < 4:
        return dict(error="業種の情報（stats.json）がほとんど読めませんでした")
    start = FORM + 1
    if len(cal) < start + 300:
        return dict(error=f"日足の日数が足りません（{len(cal)}日）")
    end = len(cal)
    mid = start + (end - start) // 2
    pairs_at: dict = {k: {} for k in PER_SECTOR}
    forms = list(range(start, end, REFORM))
    for n, i in enumerate(forms):
        if n % 5 == 0:
            progress(f"ペアを選んでいます（{cal[i]}・{n + 1}/{len(forms)}回目）")
        codes = [c for c in data if sectors.get(c) and (_avg_tv(data[c][2], i) or 0) >= MIN_TV]
        best = choose_pairs(i, data, codes, sectors, max(PER_SECTOR))
        # 業種ごとの上位 k ペア（choose_pairs は業種ごとに順に並んでいる）
        for k in PER_SECTOR:
            got, seen = [], {}
            for a, b in best:
                s = sectors.get(a)
                if seen.get(s, 0) < k:
                    got.append((a, b))
                    seen[s] = seen.get(s, 0) + 1
            pairs_at[k][i] = got
    rows = []
    combos = [(ze, zx, lk, k, h) for ze in ENTRY for zx in EXIT for lk in LOOK for k in PER_SECTOR for h in HOLD]
    memo: dict = {}
    for n, (ze, zx, lk, k, h) in enumerate(combos):
        progress(f"売買を回しています（{n + 1}/{len(combos)}通り）")
        daily, trades = simulate(cal, data, pairs_at[k], start, end, ze, zx, lk, h, cost, memo)
        rows.append(dict(entry=ze, exit=zx, look=lk, per_sector=k, hold=h,
                         first=stats(daily, trades, start, mid), second=stats(daily, trades, mid, end)))
    rows.sort(key=lambda r: -(r["first"].get("t") or -99))
    best = rows[0]
    return dict(title=f"ペアトレード {cal[start]}〜{cal[end - 1]}", cost=cost, half=[cal[start], cal[mid], cal[end - 1]],
                combos=len(rows), best=best, rows=rows, pairs_now=sum(len(v) for v in pairs_at[max(PER_SECTOR)].values()) // max(1, len(forms)),
                max_pos=MAX_POS, capital=CAPITAL, notes="　".join(notes))
