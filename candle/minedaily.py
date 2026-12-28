"""小さな偏りさがし（何日も持つ）。研究専用。売買のルールは変えない。

ルネサンス式の③を、日足（全銘柄・5年分）でやる：
- 毎日、朝の時点で分かっている特徴で全銘柄を並べ、上位2割・下位2割を、寄り付きで買う（または売る）
- 持つ日数：1日・5日・20日（その日数目の引けで閉じる）
- 特徴：前の日の値動き・寄りのすき間・5/20/60日の値動き・25日平均からの離れ・1年の高値からの離れ・20日の荒さ・
  出来高の増え方・決算（営業利益の前年比）・信用残（買い残の重さ・信用倍率）・空売り比率・時価総額・同じ業種とのくらべ・
  会社予想の修正の大きさ
- 適時開示（S3 の disclosure.json）：表題で良し悪しを読み分けた種類ごとに、開示の次の取引日の寄りで買う／売る
- 相場の条件：全部・前の日に日経（1321）が上げ／下げ・前の夜の日経先物（CME）が上げ／下げ・
  隠れマルコフ（1321の日足・状態2つ）の落ち着いた／荒れた・カレンダー（SQの週・月末・月初・ゴトー日・月曜・金曜・FOMC・雇用統計）
- 市場の上げ下げをそのまま／引いて（同じ金額で全銘柄の平均を売っておく）
- 前半で選び（回数50以上・費用を引いてプラス・勝率51%以上・t 2以上）、後半で本当に試し、選んだものを全部まとめて回す

正直に数えるための決まり：
- 毎日入る（条件のある日を取りこぼさないため）。持つ期間が重なるので、t は「持つ日数ごとのかたまり」の平均で数える
  （20日なら20日ごとのかたまり。重なったまま数えると t が大きく出すぎる）
- 前半の売買は、前半のうちに閉じるものだけ
- 費用：1回 cost%（手数料はゼロ・すべり分）。売りは貸株料（年1.15%）を持つ日数ぶん引く
"""
from __future__ import annotations

import math
from array import array

from .mine import (CAPITAL, MIN_N, calendar_tags, daily_features, daily_tables, night_moves)
from .mine import MKTS as _MINUTE_MKTS

HOLDS = ((1, "1日（次の引けまで）"), (5, "5日"), (20, "20日"))
LEND = 1.15              # 売りの貸株料（年 %）
MIN_TV = 3e8             # 前の20日の平均売買代金が3億円以上
WARM = 250
FEATS = (("d1", "前の日の値動き"), ("gap", "寄り付きのすき間（前の日の終値から）"), ("d5", "5日の値動き"),
         ("d20", "20日の値動き"), ("d60", "60日の値動き"), ("ma25", "25日平均からの離れ"), ("hi52", "1年の高値からの離れ"),
         ("vol20", "20日の値動きの荒さ"), ("tvr", "前の日の売買代金（20日平均とくらべて）"),
         ("esurp", "決算（3日以内に発表）の営業利益の前年比"), ("mlong", "信用買い残の重さ（1日の出来高の何日分）"),
         ("mratio", "信用倍率（買い残÷売り残）"), ("short", "空売り比率（売買内訳）"), ("size", "時価総額"),
         ("sd5", "5日の値動き（同じ業種の平均とくらべて）"), ("sd20", "20日の値動き（同じ業種の平均とくらべて）"),
         ("rev", "会社予想（営業利益）の修正の大きさ（3日以内に発表）"))
MAX_CATS = 20            # 開示の分類（S3 の category）は、多いものからこの数まで
BUCKETS = (("hi", "上位2割"), ("lo", "下位2割"))
MKTS = (("all", "どの日も"), ("nkup", "前の日に日経（1321）が上げた日"), ("nkdn", "前の日に日経（1321）が下げた日"),
        ("calm", "隠れマルコフ（歪みで学習）で「落ち着いた相場」"), ("normal", "隠れマルコフ（歪みで学習）で「ふつうの相場」"),
        ("storm", "隠れマルコフ（歪みで学習）で「嵐」"), ("nostorm", "隠れマルコフ（歪みで学習）で「嵐」の日を除く（ノイズ除去）")) + \
    tuple(x for x in _MINUTE_MKTS if x[0] in ("nup", "ndn", "sqweek", "mend", "mstart", "gotobi", "mon", "fri", "fomc", "nfp"))


def name_of(key: str) -> str:
    fk, bk, h, mk, side, hd = key.split("|")
    if fk.startswith("ev:"):
        what = fk[3:]
        what = f"開示の分類が「{what[3:]}」" if what.startswith("分類:") else f"「{what}」の開示"
        head = f"前の取引日の朝〜引け後に{what}が出た株"
        if bk == "so":
            head += "（空売りできた株だけ：その週に信用売り残があった）"
    else:
        head = f"「{dict(FEATS)[fk]}」が{dict(BUCKETS)[bk]}の株"
    s = f"{head}を、寄り付きで{'買い' if side == '1' else '売り'}・{dict(HOLDS)[int(h)]}持つ"
    if mk != "all":
        s += f"（{dict(MKTS)[mk]}）"
    if hd == "h":
        s += "・市場の上げ下げを引く"
    return s


def _cost(h: int, side: int, cost: float) -> float:
    """1回の費用（%）。売りは貸株料を、持つ日数（暦の日数 ≒ 営業日×7/5）ぶん足す。"""
    return cost + (LEND * h * 7 / 5 / 365 if side < 0 else 0.0)


def bench_states(cal: list[str], bench: list, mid: str) -> tuple[dict, dict, str]:
    """1321 の日足から、{日付: "nkup"/"nkdn"}（前の日の動き）と、隠れマルコフの状態 {日付: "calm"/"rough"}。
    モデルは前半だけで決め、その日の朝の状態は前の日までの値動きだけで推定する。"""
    from .hmm import filtered, fit
    by = {b[0]: b[4] for b in bench}
    rets, ds = [], []
    for j in range(1, len(cal)):
        a, b = by.get(cal[j - 1]), by.get(cal[j])
        if a and b and a > 0:
            rets.append(b / a - 1)
            ds.append(cal[j])
    nk, hs = {}, {}
    for j in range(len(ds) - 1):                     # ds[j] の動きは、次の取引日の朝に分かっている
        nk[ds[j + 1]] = "nkup" if rets[j] > 0 else "nkdn"
    first = [r for r, d in zip(rets, ds) if d < mid]
    if len(first) < 200:
        return nk, hs, "隠れマルコフ（日足）を作れませんでした（1321の日足が足りません）"
    p = fit(first, 2, 60)
    calm = min(range(2), key=lambda j: p["var"][j])
    pr = filtered(rets, p)
    for j in range(len(ds) - 1):
        hs[ds[j + 1]] = "calm" if max(range(2), key=lambda q: pr[j][q]) == calm else "rough"
    return nk, hs, ""


def weather_states(cal: list[str], data: dict, bench: list, mid_i: int) -> tuple[dict, str]:
    """④と同じ天気予報。「歪み」4つ（日経の荒さ・荒さの変化・全銘柄と日経の強弱の差・25日平均からの離れ）で、
    前半だけで学習。その日の朝の状態は、前の日の引けまでのデータだけで推定する。{日付: "calm"/"normal"/"storm"}"""
    from .fundamental import _avg_tv
    from .hmmfilter import weather, weather_inputs
    memo: dict = {}

    def codes_tv(j):
        if j not in memo:
            memo[j] = [c for c in data if (_avg_tv(data[c][2], j) or 0) >= MIN_TV]
        return memo[j]
    idx, xs = weather_inputs(cal, data, bench, codes_tv)
    if sum(1 for j in idx if j < mid_i) < 200:
        return {}, "隠れマルコフ（歪み）を作れませんでした（日足が足りません）"
    wx, _info = weather(idx, xs, mid_i)
    return {cal[j + 1]: s for j, s in wx.items() if j + 1 < len(cal)}, ""


def disclosure_events(data_dir, cal: list[str], codes, progress=lambda m: None) -> tuple[dict, dict, str]:
    """適時開示（S3 の disclosure.json・数年分）を表題で読み分ける。
    {銘柄: {使える日の番号: {種類…}}}（種類は「上方修正」「下方修正」「自己株式の取得」…と「良い開示」「悪い開示」、
    それと S3 の分類）、会社予想の修正の大きさ {銘柄: [(使える日の番号, 修正率)]}（earnings.json）、説明。
    使える日 = 開示の日より後の最初の取引日（その日の寄りで入る。時刻が分からないので、開示の当日には使わない）"""
    import bisect
    import json
    from pathlib import Path
    from .company import _rows
    from .fundamental import earnings_events
    from .s3data import BUCKET, _run
    from .tdnet import classify
    dest = Path(data_dir) / "s3" / "stocks"
    try:
        dest.mkdir(parents=True, exist_ok=True)
        progress("S3から適時開示のファイルを取っています（初回は数分〜十数分）")
        _run(["sync", f"{BUCKET}/stocks-production/", str(dest), "--no-progress", "--exclude", "*",
              "--include", "*/disclosure.json", "--include", "*/earnings.json"], timeout=7200)
    except Exception as e:
        return {}, {}, f"適時開示を取れませんでした（{e}）"
    progress("適時開示を読んでいます")
    raw: dict = {}
    cats: dict = {}
    revs: dict = {}
    first = last = ""
    n_all = n_lab = 0
    for code in codes:
        try:
            rows = _rows(json.loads((dest / code / "disclosure.json").read_text(encoding="utf-8")))
        except (OSError, ValueError):
            rows = []
        for r in rows:
            d = str(r.get("disclosure_date") or r.get("date") or "")[:10]
            if len(d) != 10:
                continue
            i = bisect.bisect_right(cal, d)
            if i >= len(cal):
                continue
            n_all += 1
            first, last = min(first or d, d), max(last, d)
            labs = set()
            c = classify(str(r.get("title") or ""))
            if c:
                labs |= {c[1], dict(good="良い開示", bad="悪い開示", watch="向きが表題では分からない開示")[c[0]]}
                n_lab += 1
            cat = str(r.get("category") or "").replace("|", "／").strip()
            if cat:
                labs.add("分類:" + cat)
                cats[cat] = cats.get(cat, 0) + 1
            if labs:
                raw.setdefault(code, {}).setdefault(i, set()).update(labs)
        try:
            er = json.loads((dest / code / "earnings.json").read_text(encoding="utf-8"))
            ev = [(x["i"], x["f"].get("rev")) for x in earnings_events(er if isinstance(er, list) else [], cal)]
            ev = [x for x in ev if x[1] is not None]
            if ev:
                revs[code] = ev
        except (OSError, ValueError):
            pass
    keep = {"分類:" + c for c, _n in sorted(cats.items(), key=lambda x: -x[1])[:MAX_CATS]}
    for per in raw.values():
        for i in per:
            per[i] = {x for x in per[i] if not x.startswith("分類:") or x in keep}
    if not n_all:
        return {}, revs, "適時開示のファイルが読めませんでした"
    return raw, revs, f"適時開示 {n_all:,}件（{first}〜{last}・表題で良し悪しが分かったもの {n_lab:,}件）"


def day_groups(i: int, cal: list[str], data: dict, codes: list[str], dfeat: dict, conds: list[str],
               hold: int, last: int) -> dict:
    """i 日目の寄りに入って hold 日目の引けで閉じる。{特徴|上下|日数|相場|市場を引くか: [回数, 合計, 上がった, 動かなかった]}
    last：使ってよい最後の日の番号（前半は前半の中で閉じる）。"""
    j = i + hold - 1
    if j > last:
        return {}
    rows = []
    for code in codes:
        o, c, _t = data[code]
        a, b = o[i], c[j]
        if not (a == a and b == b and a > 0 and b > 0):
            continue
        f = dfeat.get(code)
        if f:
            rows.append((f, b / a - 1))
    if len(rows) < 50:
        return {}
    avg = sum(r[1] for r in rows) / len(rows)
    out = {}
    for fk, _n in FEATS:
        # 値だけで並べる（同じ値のときに、あとの値動きで並ばないように。並ぶと先読みになる）
        xs = sorted(((r[0][fk], r[1]) for r in rows if r[0].get(fk) is not None), key=lambda x: x[0])
        if len(xs) < 50:
            continue
        q = len(xs) // 5
        for bk, part in (("lo", xs[:q]), ("hi", xs[-q:])):
            for hd in ("r", "h"):
                rs = [r if hd == "r" else r - avg for _v, r in part]
                n, tot = len(rs), sum(rs)
                up, zero = sum(1 for x in rs if x > 0), sum(1 for x in rs if x == 0)
                for mk in conds:
                    g = out.setdefault(f"{fk}|{bk}|{hold}|{mk}|{hd}", [0, 0.0, 0, 0])
                    g[0] += n
                    g[1] += tot
                    g[2] += up
                    g[3] += zero
    evr: dict = {}
    for f, r in rows:
        for lab in f.get("_ev", ()):
            evr.setdefault(lab, []).append(r)
    for f, r in rows:
        if f.get("_so"):
            for lab in f.get("_ev", ()):
                evr.setdefault((lab, "so"), []).append(r)
    for lab, rs0 in evr.items():
        lab, bk = lab if isinstance(lab, tuple) else (lab, "on")
        for hd in ("r", "h"):
            rs = [r if hd == "r" else r - avg for r in rs0]
            n, tot = len(rs), sum(rs)
            up, zero = sum(1 for x in rs if x > 0), sum(1 for x in rs if x == 0)
            for mk in conds:
                g = out.setdefault(f"ev:{lab}|{bk}|{hold}|{mk}|{hd}", [0, 0.0, 0, 0])
                g[0] += n
                g[1] += tot
                g[2] += up
                g[3] += zero
    return out


def _new():
    # [回数, 合計, 勝ち, かたまりの数, かたまりの平均の合計, その2乗の合計, 今のかたまり, その合計, その日数, 入った日数, 日ごとの平均の合計]
    return [0, 0.0, 0, 0, 0.0, 0.0, None, 0.0, 0, 0, 0.0]


def _flush(acc):
    if acc[8]:
        v = acc[7] / acc[8]
        acc[3] += 1
        acc[4] += v
        acc[5] += v * v
    acc[7], acc[8] = 0.0, 0


def _add(acc, g, side, cpct, block):
    """毎日入るので、持つ期間が重なる。t は「持つ日数ごとのかたまり」の平均で数える（重なりで t が大きく出すぎないように）。"""
    n = g[0]
    if not n:
        return
    s = g[1] * side
    w = g[2] if side > 0 else n - g[2] - g[3]
    v = s / n - cpct / 100
    if acc[6] != block:
        _flush(acc)
        acc[6] = block
    acc[0] += n
    acc[1] += s
    acc[2] += w
    acc[7] += v
    acc[8] += 1
    acc[9] += 1
    acc[10] += v


def _stat(acc, cpct):
    _flush(acc)
    n, s, w, k, sv, sv2 = acc[:6]
    if not n:
        return dict(n=0, avg=None, net=None, win=None, t=None, days=0)
    t = None
    if k >= 5:
        m = sv / k
        sd = math.sqrt(max((sv2 - k * m * m) / (k - 1), 0.0)) or 1e-12
        t = round(m / (sd / math.sqrt(k)), 2)
    return dict(n=n, avg=round(s / n * 100, 4), net=round(s / n * 100 - cpct, 4), win=round(w / n * 100, 1), t=t,
                days=acc[9], blocks=k)


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    from .fundamental import _avg_tv
    cost = float(p.get("cost", 0.05))
    cal, data, earn, marg, notes, info, short, bench = daily_tables(cfg.data_dir, progress)
    if len(cal) < WARM + 300:
        return dict(error=f"日足の日数が足りません（{len(cal)}日）")
    cal_idx = {d: i for i, d in enumerate(cal)}
    days = list(range(WARM, len(cal)))
    mid_i = days[len(days) // 2]
    mid = cal[mid_i]
    nk, _old, n1 = bench_states(cal, bench, mid)
    progress("隠れマルコフ（歪み）を前半だけで学習しています")
    hs, n3 = weather_states(cal, data, bench, mid_i)
    nights, n2 = night_moves(cfg.data_dir, cal[WARM:], progress)
    tags = calendar_tags(cal)
    evs, revs, n4 = disclosure_events(cfg.data_dir, cal, list(data), progress)
    notes = list(notes) + [x for x in (n1, n2, n3, n4) if x]
    # 適時開示は S3 に数年分しかない（日足より短い）。開示のパターンは、開示のある期間の中で前半・後半に分ける
    ev_is = sorted({i for per in evs.values() for i in per})
    ev_mid = max(mid_i, (ev_is[0] + ev_is[-1]) // 2) if ev_is else mid_i
    if ev_mid > mid_i:
        notes.append(f"開示のパターンは、開示のある期間の中で分けます：前半 {cal[ev_is[0]]}〜{cal[ev_mid]}の前の日・後半 {cal[ev_mid]}〜{cal[-1]}")

    def prepare(i):
        codes = [s for s, (_o, _c, t) in data.items() if (_avg_tv(t, i) or 0) >= MIN_TV]
        df = daily_features(cal_idx, data, earn, marg, cal[i], codes, info, short)
        sec: dict = {}
        for code, f in df.items():
            o, c, t = data[code]
            p0, p1, p2 = c[i - 1], c[i - 2], c[i - 61] if i >= 61 else float("nan")
            f["d1"] = p0 / p1 - 1 if p1 == p1 and p1 > 0 else None
            f["gap"] = o[i] / p0 - 1 if o[i] == o[i] and o[i] > 0 else None
            f["d60"] = p0 / p2 - 1 if p2 == p2 and p2 > 0 else None
            rs = [c[k] / c[k - 1] - 1 for k in range(i - 20, i) if c[k] == c[k] and c[k - 1] == c[k - 1] and c[k - 1] > 0]
            if len(rs) >= 15:
                m = sum(rs) / len(rs)
                f["vol20"] = math.sqrt(sum((x - m) ** 2 for x in rs) / (len(rs) - 1))
            a = _avg_tv(t, i)
            f["tvr"] = t[i - 1] / a if a and t[i - 1] == t[i - 1] else None
            e = evs.get(code, {}).get(i)
            if e:
                f["_ev"] = e
                # 空売りできたか：その朝に分かっていた最新の週で信用売り残があった（売り残÷0 で倍率が無いときは無し）
                mg = [m for m in marg.get(code, ()) if m[0] <= i]
                f["_so"] = bool(mg) and mg[-1][2] is not None
            rv = [y for j, y in revs.get(code, ()) if i - 3 <= j <= i]
            f["rev"] = rv[-1] if rv else None
            if f.get("_sec"):
                sec.setdefault(f["_sec"], []).append(f)
        for fs in sec.values():
            if len(fs) < 3:
                continue
            for k, ok in (("d5", "sd5"), ("d20", "sd20")):
                xs = [x[k] for x in fs if x.get(k) is not None]
                if len(xs) >= 3:
                    m = sum(xs) / len(xs)
                    for x in fs:
                        if x.get(k) is not None:
                            x[ok] = x[k] - m
        d = cal[i]
        conds = ["all"] + [x for x in (nk.get(d), hs.get(d), nights.get(d)) if x] + \
            (["nostorm"] if hs.get(d) in ("calm", "normal") else []) + \
            [x for x in tags.get(d, ()) if x in dict(MKTS)]
        return list(df), df, conds

    acc: dict = {}
    bad_ev: list = []                       # 悪い開示の空売りをくわしく見る：(日, 株, 種類, 空売りできたか, 金曜か, 前の20日の売買代金)
    for step, i in enumerate(days):
        if step % 50 == 0:
            progress(f"{cal[i]} を計算しています（{step + 1}/{len(days)}日）")
        codes, df, conds = prepare(i)
        for cd in codes:
            e = df[cd].get("_ev")
            if e and "悪い開示" in e:
                bad_ev.append((i, cd, frozenset(e), bool(df[cd].get("_so")), "fri" in conds, _avg_tv(data[cd][2], i) or 0.0))
        h2 = 0 if i < mid_i else 1
        e2 = 0 if i < ev_mid else 1
        last = mid_i - 1 if h2 == 0 else len(cal) - 1
        if e2 == 0:
            last = max(last, ev_mid - 1)
        for h, _n in HOLDS:
            blk = (i - WARM) // h
            for k, x in day_groups(i, cal, data, codes, df, conds, h, last).items():
                if k.startswith("ev:"):
                    hh = e2
                    if hh == 0 and i + h - 1 > ev_mid - 1:
                        continue
                else:
                    hh = h2
                    if hh == 0 and i + h - 1 > mid_i - 1:
                        continue
                a = acc.get(k)
                if a is None:
                    a = acc[k] = [[_new(), _new()], [_new(), _new()]]
                _add(a[0][hh], x, 1, _cost(h, 1, cost), blk)
                _add(a[1][hh], x, -1, _cost(h, -1, cost), blk)
    years = (len(cal) - mid_i) / 245
    ev_years = (len(cal) - ev_mid) / 245
    rows = []
    for k, a in acc.items():
        fk, bk, h, mk, hd = k.split("|")
        for si, side in enumerate((1, -1)):
            if bk == "so" and side > 0:
                continue
            cp = _cost(int(h), side, cost)
            fa, fb = _stat(a[si][0], cp), _stat(a[si][1], cp)
            picked = fa["n"] >= MIN_N and (fa["net"] or 0) > 0 and (fa["win"] or 0) >= 51 and (fa["t"] or 0) >= 2
            full = f"{fk}|{bk}|{h}|{mk}|{side}|{hd}"
            rows.append(dict(key=full, base=k, side=side, hold=int(h), name=name_of(full), first=fa, second=fb, picked=picked,
                             both=picked and (fb["net"] or 0) > 0,
                             # 100万円をこのパターンだけに使う：持つ日数ぶんに分けて毎日入れ替える。後半の1年あたりの円
                             yen_year=round(a[si][1][10] * CAPITAL / int(h) / (ev_years if fk.startswith("ev:") else years))
                             if a[si][1][9] and years else None))
    del acc
    picked = [r for r in rows if r["picked"]]
    want = {}
    for r in picked:
        # 開示の売りは、まとめでは「空売りできた株だけ」の方だけを使う（空売りできない株は実際には売れない）
        if r["side"] < 0 and r["base"].startswith("ev:") and r["base"].split("|")[1] == "on":
            continue
        want.setdefault(r["hold"], set()).add((r["base"], r["side"]))
    # 2回目：後半だけ計算し直して、選んだものを全部まとめて回す。
    # 100万円を3つの持つ日数に同じだけ分け、さらに持つ日数ぶんに分けて毎日入れ替える。
    # 「全部」と「市場の上げ下げを引いたものだけ」の2通り（後半は上げ相場だったので、買いは上げに乗っただけのことがある）
    per = {(v, h): [] for v in ("all", "h") for h, _n in HOLDS}
    cnt = {v: [0, 0] for v in ("all", "h")}
    trades: dict = {}
    for step, i in enumerate(d for d in days if d >= min(mid_i, ev_mid)):
        if not want:
            break
        if step % 50 == 0:
            progress(f"選んだパターンを後半に回しています（{cal[i]}）")
        codes, df, conds = prepare(i)
        for h in want:
            g = day_groups(i, cal, data, codes, df, conds, h, len(cal) - 1)
            got = {v: [0, 0.0, 0] for v in ("all", "h")}
            for base, side in want[h]:
                if i < (ev_mid if base.startswith("ev:") else mid_i):
                    continue
                x = g.get(base)
                if not x or not x[0]:
                    continue
                for v in ("all", "h") if base.endswith("|h") else ("all",):
                    got[v][0] += x[0]
                    got[v][1] += x[1] * side - x[0] * _cost(h, side, cost) / 100
                    got[v][2] += x[2] if side > 0 else x[0] - x[2] - x[3]
            for v, (n, sm, w) in got.items():
                if n:
                    per[(v, h)].append((i, sm / n))
                    trades[(v, h)] = trades.get((v, h), 0) + n
                    cnt[v][0] += n
                    cnt[v][1] += w

    def make_book(v):
        npat = {h: sum(1 for base, _s in want.get(h, ()) if v == "all" or base.endswith("|h")) for h, _n in HOLDS}
        out = dict(patterns=sum(npat.values()), n=cnt[v][0])
        by_hold = []
        for h, _n in HOLDS:
            xs = per[(v, h)]
            if not xs:
                continue
            blocks: dict = {}
            for i, x in xs:
                blocks.setdefault((i - WARM) // h, []).append(x)
            bm = [sum(x) / len(x) for x in blocks.values()]
            m = sum(bm) / len(bm)
            sd = math.sqrt(sum((x - m) ** 2 for x in bm) / (len(bm) - 1)) if len(bm) > 1 else 0
            by_hold.append(dict(hold=h, name=dict(HOLDS)[h], periods=len(bm), avg=round(sum(x for _i, x in xs) / len(xs) * 100, 4),
                                plus=sum(1 for x in bm if x > 0), t=round(m / (sd / math.sqrt(len(bm))), 2) if sd else None,
                                yen_year=round(sum(x for _i, x in xs) * CAPITAL / h / years) if years else None, patterns=npat[h],
                                trades=trades.get((v, h), 0)))
        sleeves = [h for h, _n in HOLDS if per[(v, h)]]
        if sleeves:
            eq: dict = {}
            for h in sleeves:
                for i, x in per[(v, h)]:
                    eq[i] = eq.get(i, 0.0) + x * CAPITAL / h / len(sleeves)
            cur = peak = dd = 0.0
            yearly: dict = {}
            for i in sorted(eq):
                cur += eq[i]
                peak = max(peak, cur)
                dd = max(dd, peak - cur)
                yearly[cal[i][:4]] = yearly.get(cal[i][:4], 0.0) + eq[i]
            out.update(win=round(cnt[v][1] / cnt[v][0] * 100, 1) if cnt[v][0] else None, max_dd=round(dd),
                       worst=round(min(eq.values())), yen_year=round(cur / years) if years else None, by_hold=by_hold,
                       yearly={y: round(x) for y, x in sorted(yearly.items())})
        return out
    book, book_h = make_book("all"), make_book("h")
    ixs, ix_name = index_series(cfg.data_dir, cal, bench)
    exits = exit_pass(cal, data, days, prepare, picked, cost, mid_i, ev_mid, progress, ixs, ix_name)
    progress("悪い開示の空売りをくわしく見ています")
    deep = bad_deep(cal, data, bad_ev, ev_mid, [(ix_name, ixs), ("2516", index_one(cfg.data_dir, cal, "2516"))])
    picked.sort(key=lambda r: -(r["yen_year"] if r["yen_year"] is not None else -1e18))
    for r in picked:
        r.pop("base", None)
    hedged = [r for r in rows if r["key"].endswith("|h")]
    return dict(title=f"小さな偏りさがし（何日も持つ） {cal[WARM]}〜{cal[-1]}", cost=cost, lend=LEND, patterns=len(rows),
                picked=len(picked), chance=round(len(rows) * 0.025), passed=sum(1 for r in picked if r["both"]),
                picked_hedged=sum(1 for r in hedged if r["picked"]), passed_hedged=sum(1 for r in hedged if r["both"]),
                book=book, book_h=book_h, rows=picked[:400], half=[cal[WARM], mid, cal[-1]], days=len(days), note="　".join(notes),
                min_tv=MIN_TV, capital=CAPITAL, exits=exits, deep=deep)


# ---------------------------------------------------------------- 出方を自動で選ぶ（前半で選んで、後半で試す）
# 毎日の引けで見て、出ると決めたら次の日の寄りで出る（引けの値段を見てから、その引けでは出られない）。
# 「理由が消えたら」は、毎朝その特徴で並べ直して、上位2割・下位2割から外れていたら、その寄りで出る。
# どれも起きなければ、入ってから20日目の引けで出る（いちばん長く持つのは20日まで）。
CAP = 20
XMODES = (("h1", "1日目の引け（今の決まり）"), ("h5", "5日目の引け（今の決まり）"), ("h20", "20日目の引け（今の決まり）"),
          ("why", "理由が消えたら（上位・下位2割から外れたら次の寄り）"),
          ("sl3", "損切り−3%"), ("sl5", "損切り−5%"), ("tp3", "利確+3%"), ("tp5", "利確+5%"),
          ("tp5sl3", "利確+5%・損切り−3%"), ("tr3", "トレーリング3%（いちばん良い引けから3%戻ったら）"),
          ("tr5", "トレーリング5%"), ("whysl5", "理由が消えたら・損切り−5%"), ("whytr5", "理由が消えたら・トレーリング5%"))
XRULE = {"h1": (None, None, None, 1), "h5": (None, None, None, 5), "h20": (None, None, None, 20),
         "sl3": (0.03, None, None, CAP), "sl5": (0.05, None, None, CAP), "tp3": (None, 0.03, None, CAP),
         "tp5": (None, 0.05, None, CAP), "tp5sl3": (0.03, 0.05, None, CAP), "tr3": (None, None, 0.03, CAP),
         "tr5": (None, None, 0.05, CAP), "why": (None, None, None, CAP), "whysl5": (0.05, None, None, CAP),
         "whytr5": (None, None, 0.05, CAP)}
WHY = {"why", "whysl5", "whytr5"}


def _ok(x) -> bool:
    return x == x and x > 0


def sim_exits(o, c, i: int, side: int, last: int, inside=None) -> dict:
    """i 日目の寄りに入る。{出方: (損益（費用の前）, 出た日の番号, 出た値段の種類 "o"/"c")}。
    inside(j)：j 日目の朝も、まだ上位・下位2割にいるか（None なら「理由が消えたら」は数えない）。"""
    e = o[i]
    if not _ok(e):
        return {}
    out: dict = {}
    best = e
    modes = [m for m, _n in XMODES if inside is not None or m not in WHY]
    for j in range(i, min(i + CAP - 1, last) + 1):
        cj = c[j]
        if not _ok(cj):
            continue
        best = max(best, cj) if side > 0 else min(best, cj)
        r = side * (cj / e - 1)
        nxt = o[j + 1] if j + 1 <= last and _ok(o[j + 1]) else None
        gone = inside is not None and j + 1 <= last and j + 1 < i + CAP and not inside(j + 1)
        for m in modes:
            if m in out:
                continue
            sl, tp, tr, cap = XRULE[m]
            if j - i + 1 >= cap:                            # 最長の日数（時間の決まりはここで出る）
                out[m] = (r, j, "c")
                continue
            hit = (sl and r <= -sl) or (tp and r >= tp) or (tr and side * (cj / best - 1) <= -tr) or (m in WHY and gone)
            if hit:
                out[m] = (side * (nxt / e - 1), j + 1, "o") if nxt else (r, j, "c")
        if len(out) == len(modes):
            break
    for m in modes:                                          # データが途中で終わった：最後の引け
        if m not in out:
            js = [j for j in range(i, min(i + CAP - 1, last) + 1) if _ok(c[j])]
            if js:
                out[m] = (side * (c[js[-1]] / e - 1), js[-1], "c")
    return out


IX_JUMP = 0.25         # 相場（ETF）の値段が1日でこれより大きく動いたら、分割か値段の誤りとみなす


def fix_jumps(o, c):
    """相場（ETF）の日足の、分割（値段が何分の1になる）と1日だけの誤った値段を直す（その場で書き換えて o を返す）。
    前の日の終値から寄り値・終値が IX_JUMP より大きく動いたとき：次の日も同じ水準なら分割として、それより前の値段をその比で直す。
    次の日に元に戻るなら、その日だけの誤りとして消す。"""
    nan = float("nan")
    ks = [k for k in range(len(c)) if _ok(o[k]) and _ok(c[k])]
    prev = None
    for n_, k in enumerate(ks):
        if prev is not None:
            r = o[k] / c[prev]
            if abs(r - 1) > IX_JUMP or abs(c[k] / c[prev] - 1) > IX_JUMP:
                nx = ks[n_ + 1] if n_ + 1 < len(ks) else None
                if nx is not None and abs(o[nx] / c[prev] - 1) <= IX_JUMP:
                    o[k] = c[k] = nan                      # その日だけおかしい
                    continue
                if abs(r - 1) <= IX_JUMP:                  # 寄りは前の日と同じ水準で、引けだけ飛んだ：その日は使わない
                    o[k] = c[k] = nan
                    continue
                for j in range(k):                         # 分割：それより前を今の値段にそろえる
                    if _ok(o[j]):
                        o[j] *= r
                    if _ok(c[j]):
                        c[j] *= r
        prev = k
    return o


def _index_arrays(cal: list[str], bars):
    nan = float("nan")
    idx = {d: i for i, d in enumerate(cal)}
    o, c = array("d", [nan]) * len(cal), array("d", [nan]) * len(cal)
    for b in bars:
        i = idx.get(b[0])
        if i is not None:
            o[i], c[i] = b[1], b[4]
    return fix_jumps(o, c), c


def index_one(data_dir, cal: list[str], code: str):
    """相場の ETF（1306・2516 など）の日足を、暦にそろえた (始値, 終値) で。無ければ None。"""
    from pathlib import Path
    from . import turtle
    try:
        bars, _tv = turtle.parse_csv_tv((Path(data_dir) / "s3" / "daily" / f"{code}.csv").read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None
    return _index_arrays(cal, bars) if len(bars) >= 60 else None


def index_series(data_dir, cal: list[str], bench: list) -> tuple:
    """相場の日足（暦にそろえた (始値, 終値)）と、その名前。TOPIX（1306）。無ければ日経（1321）。
    日足の全銘柄（data）からは ETF を外しているので、ここで別に読む。"""
    from pathlib import Path
    from . import turtle
    nan = float("nan")
    idx = {d: i for i, d in enumerate(cal)}

    def arrays(bars):
        o, c = array("d", [nan]) * len(cal), array("d", [nan]) * len(cal)
        for b in bars:
            i = idx.get(b[0])
            if i is not None:
                o[i], c[i] = b[1], b[4]
        return fix_jumps(o, c), c
    try:
        bars, _tv = turtle.parse_csv_tv((Path(data_dir) / "s3" / "daily" / "1306.csv").read_text(encoding="utf-8", errors="replace"))
        if len(bars) >= 60:
            return arrays(bars), "1306"
    except (OSError, ValueError):
        pass
    if bench:
        return arrays(bench), "1321"
    return None, None


X_COST = 0.15          # 出方の結果で、1回の費用をこれ（%・売りの貸株料は別に日数分）にした成績も出す
SLOT_YEN = 50_000      # 1銘柄に入れる金額（負け方を出す）
MAX_OPEN = 30          # 現実に持てる数：前半で同時に持った銘柄がこれ以下の入り方だけを別に出す（30銘柄×5万円＝150万円）


def _max_open(opn, upto: int) -> int:
    """upto 日目より前で、同時に持っていた銘柄の数のいちばん多いとき。"""
    held = mx = 0
    for k in range(min(upto, len(opn))):
        held += opn[k]
        mx = max(mx, held)
    return mx


def _slot_risk(pnl, opn, cal) -> dict:
    """1銘柄 SLOT_YEN 円ずつ。損益は出た日にまとめて数える。同時に持っていた銘柄の数×SLOT_YEN＝必要なお金。"""
    eq = peak = dd = best = 0.0
    worst, wday = 0.0, None
    days = held = mx = 0
    for k in range(len(cal)):
        held += opn[k]
        mx = max(mx, held)
        v = pnl[k]
        if v:
            days += 1
            eq += v
            peak = max(peak, eq)
            dd = max(dd, peak - eq)
            if v < worst:
                worst, wday = v, cal[k]
            best = max(best, v)
    if not days:
        return dict(days=0)
    return dict(days=days, total=round(eq), worst_day=round(worst), worst_date=wday, best_day=round(best), max_dd=round(dd),
                max_open=mx, need_yen=mx * SLOT_YEN)


def exit_pass(cal, data, days, prepare, picked, cost, mid_i, ev_mid, progress=lambda m: None, ix=None, ix_name=None) -> dict:
    """前半で選んだパターン（入り方）ごとに、出方を XMODES の中から前半の成績で1つ選び、後半で試す。
    ix：相場の (始値, 終値)。「相場の上げ下げを引く」は、同じ日の寄りから出た時までの相場の動きを引く。"""
    entries: dict = {}
    for r in picked:
        fk, bk, _h, mk, side, hd = r["key"].split("|")
        if int(side) < 0 and fk.startswith("ev:") and bk == "on":
            continue
        entries.setdefault((fk, bk, mk, int(side), hd), r["name"].split("を、寄り付きで")[0])
    if not entries:
        return dict(rows=[], modes=dict(XMODES))
    need = {(fk, bk) for fk, bk, *_x in entries}
    memb: dict = {}
    conds_of: dict = {}
    for step, i in enumerate(days):
        if step % 100 == 0:
            progress(f"出方をくらべる準備（毎朝の上位・下位2割）：{cal[i]}（{step + 1}/{len(days)}日）")
        codes, df, conds = prepare(i)
        conds_of[i] = set(conds)
        ok = [cd for cd in codes if _ok(data[cd][0][i]) and df.get(cd)]
        m: dict = {}
        for fk, bk in need:
            if fk.startswith("ev:"):
                lab = fk[3:]
                m[(fk, bk)] = frozenset(cd for cd in ok if lab in df[cd].get("_ev", ()) and (bk != "so" or df[cd].get("_so")))
                continue
            xs = sorted(((df[cd][fk], cd) for cd in ok if df[cd].get(fk) is not None), key=lambda x: x[0])
            if len(xs) < 50:
                m[(fk, bk)] = frozenset()
                continue
            q = len(xs) // 5
            m[(fk, bk)] = frozenset(cd for _v, cd in (xs[:q] if bk == "lo" else xs[-q:]))
        memb[i] = m
    last = len(cal) - 1
    # acc[入り方][出方][前半・後半][生／相場を引く] = _new()
    acc = {e: {mo: [[_new(), _new()], [_new(), _new()]] for mo, _n in XMODES} for e in entries}
    # 費用を X_COST にした成績（その行の「生／相場を引く」だけ）と、1銘柄 SLOT_YEN 円にした負け方（出た日にまとめて数える）
    acc_c = {e: {mo: [[_new(), _new()], [_new(), _new()]] for mo, _n in XMODES} for e in entries}   # [前半・後半][生／相場を引く]
    nd = len(cal) + 1
    pnl = {e: {mo: array("f", bytes(4 * nd)) for mo, _n in XMODES} for e in entries}
    opn = {e: {mo: array("i", bytes(4 * nd)) for mo, _n in XMODES} for e in entries}
    for step, i in enumerate(days):
        if step % 100 == 0:
            progress(f"出方をくらべています：{cal[i]}（{step + 1}/{len(days)}日）")
        blk = (i - days[0]) // CAP
        sims: dict = {}
        day: dict = {}
        day_c: dict = {}
        for e in entries:
            fk, bk, mk, side, hd = e
            if mk not in conds_of[i]:
                continue
            split = ev_mid if fk.startswith("ev:") else mid_i
            half = 0 if i < split else 1
            members = memb[i].get((fk, bk), ())
            is_ev = fk.startswith("ev:")
            for cd in members:
                key = (cd, side, None if is_ev else (fk, bk))
                res = sims.get(key)
                if res is None:
                    o, c, _t = data[cd]
                    res = sims[key] = sim_exits(o, c, i, side, last,
                                                None if is_ev else (lambda j, k=(fk, bk), cd=cd: cd in memb.get(j, {}).get(k, ())))
                for mo, (r, j, kind) in res.items():
                    if half == 0 and j >= split:
                        continue                              # 前半の売買は、前半のうちに閉じるものだけ
                    held = j - i + 1
                    net = r - cost / 100 - (LEND / 100 * held * 7 / 5 / 365 if side < 0 else 0.0)
                    ir = None                                 # 相場の値段が無い日は「相場を引く」に数えない
                    if ix is not None and _ok(ix[0][i]):
                        xp = ix[0][j] if kind == "o" else ix[1][j]
                        ir = xp / ix[0][i] - 1 if _ok(xp) else None
                    for hv, v in ((0, net), (1, None if ir is None else net - side * ir)):
                        if v is None:
                            continue
                        g = day.setdefault((e, mo, half, hv), [0, 0.0, 0, 0])
                        g[0] += 1
                        g[1] += v
                        g[2] += v > 0
                        vc = v + cost / 100 - X_COST / 100
                        g = day_c.setdefault((e, mo, half, hv), [0, 0.0, 0, 0])
                        g[0] += 1
                        g[1] += vc
                        g[2] += vc > 0
                        if hv == (1 if e[4] == "h" else 0):
                            pnl[e][mo][j] += v * SLOT_YEN
                            opn[e][mo][i] += 1
                            opn[e][mo][j + 1] -= 1
        for (e, mo, half, hv), g in day.items():
            _add(acc[e][mo][half][hv], g, 1, 0.0, blk)
        for (e, mo, half, hv), g in day_c.items():
            _add(acc_c[e][mo][half][hv], g, 1, 0.0, blk)
    rows = []
    for e, head in entries.items():
        fk, bk, mk, side, hd = e
        hv = 1 if hd == "h" else 0
        st = {mo: (_stat(acc[e][mo][0][hv], 0.0), _stat(acc[e][mo][1][hv], 0.0)) for mo, _n in XMODES}
        good = [mo for mo, (a, _b) in st.items() if a["n"] >= MIN_N and (a["net"] or 0) > 0 and (a["t"] or 0) >= 2]
        pool = good or [mo for mo, (a, _b) in st.items() if a["n"]]
        if not pool:
            continue
        best = max(pool, key=lambda mo: st[mo][0]["t"] if st[mo][0]["t"] is not None else -99)
        name = f"{head}を{'買い' if side > 0 else '売り'}" + (f"（{dict(MKTS)[mk]}）" if mk != "all" else "") + \
            ("・相場の上げ下げを引く" if hd == "h" else "")
        rows.append(dict(name=name, side=side, best=best, best_name=dict(XMODES)[best], ok=bool(good),
                         first=st[best][0], second=st[best][1], both=bool(good) and (st[best][1]["net"] or 0) > 0,
                         cost_x=[_stat(acc_c[e][best][0][hv], 0.0), _stat(acc_c[e][best][1][hv], 0.0)],
                         cost_xh=[_stat(acc_c[e][best][0][1], 0.0), _stat(acc_c[e][best][1][1], 0.0)],
                         hedged=[_stat(acc[e][best][0][1], 0.0), _stat(acc[e][best][1][1], 0.0)],
                         risk=_slot_risk(pnl[e][best], opn[e][best], cal),
                         open_first=_max_open(opn[e][best], ev_mid if fk.startswith("ev:") else mid_i),
                         modes={mo: [a["net"], a["t"], b["net"], b["t"], a["n"]] for mo, (a, b) in st.items()}))
    rows.sort(key=lambda r: (not r["both"], -(r["second"]["t"] or -99)))
    # 現実に持てる数：前半だけで数えて、同時に持つ銘柄が MAX_OPEN 以下の入り方（後半の数は選ぶのに使わない）
    small = [r for r in rows if r["open_first"] <= MAX_OPEN and r["ok"]]
    pick_count = {}
    for r in rows:
        pick_count[r["best"]] = pick_count.get(r["best"], 0) + 1
    return dict(rows=rows[:300], small=small[:50], max_open=MAX_OPEN, modes=dict(XMODES), n=len(rows),
                chosen_ok=sum(1 for r in rows if r["ok"]), x_cost=X_COST, slot=SLOT_YEN,
                both=sum(1 for r in rows if r["both"]), pick_count=sorted(pick_count.items(), key=lambda x: -x[1]),
                index=ix_name)


# ---------------------------------------------------------------- 悪い開示の空売りを、くわしく見る
# 「前の取引日に悪い開示が出た株を、寄りで空売りする」を、入る日（金曜だけ／毎日）・開示の種類・1日に入る数・出方・費用で分けて、
# 前半で選んで後半で試す。どれも空売りできた株だけ（その朝に分かっていた最新の週に信用売り残があった）。
# 実際に売れない株は数えない：寄りが付かなかった株と、寄りが前の日の終値から −10% 以上（ストップ安の近く。
# 空売りの値段の規制にもかかり、成行で売れないことがある）。同じ株を持っている間は、次の開示が出ても重ねて売らない。
DEEP_COSTS = (0.15, 0.30, 0.50)       # 1回の費用（%）。売りの貸株料（年 LEND%）は別に持つ日数ぶん引く。逆日歩はここで見る
DEEP_GAP = -0.10                      # 寄りがこれより下げた株は売れないとして外す
DEEP_OPEN = 30                        # 「同時に30銘柄まで」（1銘柄5万円で150万円）


def _deep_groups():
    from .tdnet import BAD
    lab = dict(BAD)
    g = (("perf", "業績（下方修正・減配・無配・特別損失）", ("下方修正", "減配", "無配", "特別損失")),
         ("fin", "お金集め（新株・新株予約権・行使価額修正・第三者割当）", ("新株式発行", "新株予約権の発行", "行使価額修正", "第三者割当")),
         ("risk", "存続（継続企業の前提・債務超過）", ("継続企業の前提", "債務超過")))
    return (("all", "悪い開示ぜんぶ", frozenset(["悪い開示"])),) + tuple((k, n, frozenset(lab[w] for w in ws)) for k, n, ws in g)


DEEP_DAYS = (("fri", "金曜の寄りだけ（木曜に出た開示）"), ("every", "毎日（開示の次の取引日の寄り）"))
DEEP_SLOTS = (("all", "全部"), ("d2", "1日2銘柄まで（前の20日の売買代金の大きい順）"), ("d1", "1日1銘柄まで（同じ順）"),
              ("o30", f"同時に{DEEP_OPEN}銘柄まで（売買代金の大きい順）"))
DEEP_EXITS = tuple(m for m, _n in XMODES if m not in WHY)


def _deep_trades(cal, data, evs, ev_mid, gfilter, dayk, slot, mode, sims):
    """方針どおりに順に売っていく。[(入った日, 出た日, 出た値段の種類, 株, 損益（費用の前）, 寄りの窓, 種類)]"""
    last = len(cal) - 1
    by_day: dict = {}
    for ev in evs:
        i, cd, labs, so, fri, tv = ev
        if not so or not (labs & gfilter) or (dayk == "fri" and not fri):
            continue
        by_day.setdefault(i, []).append(ev)
    busy: dict = {}
    opened: list = []                       # 持っている売りの出る日
    out = []
    for i in sorted(by_day):
        opened = [j for j in opened if j >= i]
        cands = sorted(by_day[i], key=lambda x: -x[5])
        took = 0
        for _i, cd, labs, _so, _f, _tv in cands:
            if busy.get(cd, -1) >= i:
                continue
            o, c, _t = data[cd]
            if not (_ok(o[i]) and _ok(c[i - 1])):
                continue
            gap = o[i] / c[i - 1] - 1
            if gap <= DEEP_GAP:
                continue
            key = (cd, i)
            res = sims.get(key)
            if res is None:
                res = sims[key] = sim_exits(o, c, i, -1, last)
            if mode not in res:
                continue
            r, j, kind = res[mode]
            if i < ev_mid <= j:
                continue                    # 前半の売買は前半のうちに閉じるものだけ
            if slot == "d2" and took >= 2 or slot == "d1" and took >= 1 or slot == "o30" and len(opened) >= DEEP_OPEN:
                continue
            took += 1
            busy[cd] = j
            opened.append(j)
            out.append((i, j, kind, cd, r, gap, labs))
    return out


def _deep_eval(cal, trades, ev_mid, ixs, days0):
    """費用 DEEP_COSTS × （そのまま／相場を引く）× 前半・後半の成績。t は20日ずつのかたまりで数える（持つ期間が重なるため）。"""
    out = {}
    for cost in DEEP_COSTS:
        row = {}
        for hn, ix in [("raw", None)] + [(n, x) for n, x in ixs]:
            if hn != "raw" and ix is None:
                continue
            acc = [_new(), _new()]
            day: dict = {}
            for i, j, kind, _cd, r, _g, _l in trades:
                held = j - i + 1
                v = r - cost / 100 - LEND / 100 * held * 7 / 5 / 365
                if ix is not None:
                    xp = ix[0][j] if kind == "o" else ix[1][j]
                    if not (_ok(ix[0][i]) and _ok(xp)):
                        continue
                    v += xp / ix[0][i] - 1           # 売りなので、相場の上げは足す（下げは引く）
                g = day.setdefault((0 if i < ev_mid else 1, i), [0, 0.0, 0, 0])
                g[0] += 1
                g[1] += v
                g[2] += v > 0
            for (h, i), g in sorted(day.items(), key=lambda x: x[0][1]):
                _add(acc[h], g, 1, 0.0, (i - days0) // CAP)
            row[hn] = [_stat(acc[0], 0.0), _stat(acc[1], 0.0)]
        out[str(cost)] = row
    return out


def _deep_money(cal, trades, cost=0.15):
    """1銘柄 SLOT_YEN 円（そのまま・費用 cost%）。負け方・同時に持つ数・年ごと（出た日の年）。"""
    nd = len(cal) + 1
    pnl, opn = array("f", bytes(4 * nd)), array("i", bytes(4 * nd))
    yearly: dict = {}
    for i, j, _k, _cd, r, _g, _l in trades:
        v = (r - cost / 100 - LEND / 100 * (j - i + 1) * 7 / 5 / 365) * SLOT_YEN
        pnl[j] += v
        opn[i] += 1
        opn[j + 1] -= 1
        yearly[cal[j][:4]] = yearly.get(cal[j][:4], 0.0) + v
    risk = _slot_risk(pnl, opn, cal)
    risk["yearly"] = {y: round(v) for y, v in sorted(yearly.items())}
    return risk


def bad_deep(cal, data, evs, ev_mid, ixs) -> dict:
    """悪い開示の空売り（空売りできた株だけ）を、入る日 × 種類 × 1日の数 × 出方 × 費用で。出方は前半の成績で選ぶ。"""
    if not evs:
        return dict(rows=[])
    days0 = min(e[0] for e in evs)
    ixs = [(n, x) for n, x in ixs if n and x is not None]
    sims: dict = {}
    rows = []
    groups = _deep_groups()
    base = {}
    for gk, gname, gf in groups:
        for dk, dname in DEEP_DAYS:
            for sk, sname in DEEP_SLOTS:
                st = {}
                for mo in DEEP_EXITS:
                    tr = _deep_trades(cal, data, evs, ev_mid, gf, dk, sk, mo, sims)
                    st[mo] = (tr, _deep_eval(cal, tr, ev_mid, ixs, days0))
                    if (gk, sk, mo) == ("all", "all", "h20"):
                        base[dk] = tr
                # 出方は前半だけで選ぶ：費用0.15%・相場（1つ目）を引いた前半の t がいちばん大きいもの（売買50回以上）
                hn = ixs[0][0] if ixs else "raw"
                ok = [mo for mo in DEEP_EXITS if st[mo][1]["0.15"].get(hn, st[mo][1]["0.15"]["raw"])[0]["n"] >= MIN_N]
                best = max(ok or DEEP_EXITS, key=lambda mo: st[mo][1]["0.15"].get(hn, st[mo][1]["0.15"]["raw"])[0]["t"] or -99)
                tr, ev = st[best]

                def pick(mo, h):
                    x = st[mo][1]["0.15"].get(hn, st[mo][1]["0.15"]["raw"])[h]
                    return x["net"], x["t"]
                rows.append(dict(group=gk, gname=gname, days=dk, dname=dname, slot=sk, sname=sname, best=best,
                                 best_name=dict(XMODES)[best], stats=ev, risk=_deep_money(cal, tr),
                                 exits={mo: [*pick(mo, 0), *pick(mo, 1)] for mo in DEEP_EXITS}))
    # 種類ごと・寄りの窓ごと（毎日・全部・20日目の引け）
    every = base.get("every", [])
    from .tdnet import BAD
    known = [v for _k, v in BAD]
    labs = [x for x in known if any(x in t[6] for t in every)]
    by_lab = [dict(name=lab, stats=_deep_eval(cal, [t for t in every if lab in t[6]], ev_mid, ixs, days0)) for lab in labs]
    gaps = (("up", "寄りが上げた（0%より上）", 0.0, 9.0), ("g3", "0〜−3%", -0.03, 0.0), ("g6", "−3〜−6%", -0.06, -0.03),
            ("g10", "−6〜−10%", DEEP_GAP, -0.06))
    by_gap = [dict(name=n, stats=_deep_eval(cal, [t for t in every if lo < t[5] <= hi], ev_mid, ixs, days0)) for _k, n, lo, hi in gaps]
    skipped = sum(1 for i, cd, _l, so, _f, _t in evs if so and _ok(data[cd][0][i]) and _ok(data[cd][1][i - 1])
                  and data[cd][0][i] / data[cd][1][i - 1] - 1 <= DEEP_GAP)
    trades = {dk: [[cal[i], cal[j], kind, cd, round(r * 100, 3), round(g * 100, 2), [x for x in known if x in l]]
                   for i, j, kind, cd, r, g, l in tr] for dk, tr in base.items()}
    return dict(rows=rows, by_lab=by_lab, by_gap=by_gap, costs=list(DEEP_COSTS), index=[n for n, _x in ixs], slot=SLOT_YEN,
                skipped_gap=skipped, gap=DEEP_GAP, half=[cal[days0], cal[ev_mid], cal[-1]], trades=trades,
                modes=dict(XMODES), n_events=len(evs), n_short=sum(1 for e in evs if e[3]))
