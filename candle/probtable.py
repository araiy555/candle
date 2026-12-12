"""確率予測：前半の日のデータから「板の状態 → その後 上昇・下落・変化なし の割合」の表を作り、
後半の日の各場面に当てはめて、実際の結果と照合する（検証だけ。売買には使わない）。

学習モデル（重み）は使わない。数えるだけ。XTX の内部モデルの再現ではなく、XTX のような確率予測を
手元のデータから作り直して、当たり具合と、確率の信頼性（予測した確率どおりに起きたか）を測る。

  板の状態（30秒おきに、その時点までのデータだけで決める。特徴は「組み合わせ予想」と同じ）
    ・1段目の板の偏り      買い板（1段目）÷（買い板＋売り板）
    ・5段目までの板の偏り  同じく5段目までの合計
    ・約定の向き（30秒）   (買い−売り)÷(買い＋売り)
    ・1段目の板の偏り × 約定の向き
  結果：10秒後・1分後・5分後の仲値が 上昇／下落／変化なし
  予測：その状態の前半の割合のうち一番大きいもの。正解率は後半の日だけで数える
  ふだん：状態を見ずに、前半全体で一番多かった結果をいつも言った場合の正解率
"""
from __future__ import annotations

import re
from collections import defaultdict

from .boardsim import days as board_days, load_board, load_futures, load_trades
from .combo import HORIZONS, compact, samples

OUT = ("up", "down", "flat")
OUT_NAME = {"up": "上昇", "down": "下落", "flat": "変化なし"}


def _imb(v):
    # 偏りは -0.5（売り板だけ）〜 +0.5（買い板だけ）
    return ("1 売り板がとても厚い" if v < -0.3 else "2 売り板が厚い" if v < -0.1 else "3 同じくらい" if v <= 0.1
            else "4 買い板が厚い" if v <= 0.3 else "5 買い板がとても厚い")


def _flow(v):
    return "1 売りが多い" if v < -0.3 else "2 同じくらい" if v <= 0.3 else "3 買いが多い"


FACTORS = (
    ("imb1", "1段目の板の偏り", lambda x: _imb(x[3])),
    ("imb5", "5段目までの板の偏り", lambda x: _imb(x[2])),
    ("flow", "約定の向き（30秒）", lambda x: _flow(x[4])),
    ("imb1_flow", "1段目の板の偏り × 約定の向き", lambda x: _imb(x[3]) + "｜" + _flow(x[4])),
)
MIN_N = 30                     # 前半でこれより少ない状態は、前半全体の割合を使う（たまたまの偏りを避ける）


def outcome(r: float) -> str:
    return "up" if r > 0 else "down" if r < 0 else "flat"


def _new():
    return {o: 0 for o in OUT}


def probs(c: dict) -> dict | None:
    n = sum(c.values())
    return {o: c[o] / n for o in OUT} if n else None


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    from .s3lab import top_symbols

    data_dir = cfg.data_dir
    progress("板データのある日を確かめています")
    have = board_days(data_dir)
    d_from, d_to = p.get("from") or "0000", p.get("to") or "9999"
    sel = [d for d in have if d_from <= d <= d_to][-max(2, min(20, int(p.get("ndays", 20) or 20))):]
    if len(sel) < 2:
        return dict(title="確率予測", error="2日以上の板データが要ります（前半で確率表を作り、後半で確かめるため）", summary=dict(n=0))
    want = [c for c in p.get("symbols", []) if c.isalnum() and len(c) == 4]
    top = max(2, min(50, int(p.get("top", 40) or 40)))
    half = len(sel) // 2
    train_days, test_days = sel[:half], sel[half:]
    # 前半：状態ごとの数 cnt[因子][h][状態][結果]、全体 tot[h][結果]
    cnt = {f: {h: defaultdict(_new) for h in HORIZONS} for f, _, _ in FACTORS}
    tot = {h: _new() for h in HORIZONS}
    table = None                                           # 後半に当てはめる確率表（前半が終わったら作る）
    # 後半：実際の数 act[因子][h][状態][結果]、正解 hit[因子][h]、日ごと day_hit[因子][h][日] = [正解, ふだん正解, 件数]
    act = {f: {h: defaultdict(_new) for h in HORIZONS} for f, _, _ in FACTORS}
    hit = {f: {h: [0, 0, 0] for h in HORIZONS} for f, _, _ in FACTORS}
    day_hit = {f: {h: defaultdict(lambda: [0, 0, 0]) for h in HORIZONS} for f, _, _ in FACTORS}
    calib = {f: {h: defaultdict(lambda: [0, 0.0, 0]) for h in HORIZONS} for f, _, _ in FACTORS}   # 予測確率の帯 → [件数, 確率の合計, 当たり]
    scenes, used, n_train, n_test = [], set(), 0, 0
    for n, day in enumerate(sel, 1):
        first = day in train_days
        if not first and table is None:
            table = _table(cnt, tot)
        codes = want or [c for c in top_symbols(data_dir, day) if len(c) == 4][:top]
        progress(f"{day}（{n}/{len(sel)}日・{'確率表を作る' if first else '当てはめて照合'}）の板・歩み値を読んでいます（{len(codes)}銘柄）")
        boards = load_board(data_dir, day, codes, progress)
        trades = load_trades(data_dir, day, [c for c in codes if boards.get(c)], progress)
        fut = load_futures(data_dir, day, progress)
        sym = {}
        for c in codes:
            if boards.get(c) and trades.get(c):
                sym[c] = compact(boards[c], trades[c])
                used.add(c)
        progress(f"{day}（{n}/{len(sel)}日）数えています（{len(sym)}銘柄）")
        for code, t, x, ans, _spr in samples(sym, fut):
            res = {h: outcome(ans[h]) for h in HORIZONS}
            if first:
                n_train += 1
                for h in HORIZONS:
                    tot[h][res[h]] += 1
                for f, _nm, fn in FACTORS:
                    st = fn(x)
                    for h in HORIZONS:
                        cnt[f][h][st][res[h]] += 1
                continue
            n_test += 1
            scene = None
            for f, _nm, fn in FACTORS:
                st = fn(x)
                for h in HORIZONS:
                    pr = table[f][h].get(st) or table["_all"][h]
                    guess = max(OUT, key=lambda o: pr[o])
                    usual = table["_usual"][h]
                    ok, uok = guess == res[h], usual == res[h]
                    act[f][h][st][res[h]] += 1
                    hh = hit[f][h]
                    hh[0] += ok
                    hh[1] += uok
                    hh[2] += 1
                    dh = day_hit[f][h][day]
                    dh[0] += ok
                    dh[1] += uok
                    dh[2] += 1
                    b = calib[f][h][min(9, int(pr[guess] * 10))]
                    b[0] += 1
                    b[1] += pr[guess]
                    b[2] += ok
                if f == "imb1":
                    scene = dict(day=day, t=t, symbol=code, state=st, p={str(h): table[f][h].get(st) or table["_all"][h]
                                                                         for h in HORIZONS},
                                 actual={str(h): res[h] for h in HORIZONS}, move={str(h): ans[h] for h in HORIZONS})
            if scene and day == test_days[-1]:
                scenes.append(scene)
    if table is None:
        table = _table(cnt, tot)
    out_f = []
    for f, name, _fn in FACTORS:
        row = dict(key=f, name=name, h={})
        for h in HORIZONS:
            states = sorted(set(cnt[f][h]) | set(act[f][h]))
            rows = []
            for st in states:
                c, a = cnt[f][h].get(st, _new()), act[f][h].get(st, _new())
                pr = table[f][h].get(st)
                guess = max(OUT, key=lambda o: pr[o]) if pr else None
                na = sum(a.values())
                rows.append(dict(state=re.sub(r"(^|｜)\d ", r"\1", st),
                                 n_train=sum(c.values()), p=pr, guess=guess, n_test=na, actual=probs(a),
                                 acc=(a[guess] / na) if guess and na else None))
            hh = hit[f][h]
            days = day_hit[f][h]
            cal = [dict(lo=k / 10, n=v[0], p=v[1] / v[0], actual=v[2] / v[0]) for k, v in sorted(calib[f][h].items()) if v[0]]
            row["h"][str(h)] = dict(rows=rows, n=hh[2], acc=hh[0] / hh[2] if hh[2] else None,
                                    usual=hh[1] / hh[2] if hh[2] else None, usual_guess=table["_usual"][h],
                                    days=sum(1 for v in days.values() if v[0] > v[1]), ndays=len(days), calib=cal)
        out_f.append(row)
    base = {str(h): dict(p=probs(tot[h]), usual=table["_usual"][h]) for h in HORIZONS}
    span = f"{sel[0]}〜{sel[-1]}"
    scenes.sort(key=lambda s: (s["t"], s["symbol"]), reverse=True)
    return dict(title=f"確率予測 {span}（{len(sel)}日・{len(used)}銘柄）",
                summary=dict(n=n_train + n_test, train=n_train, test=n_test, days=len(sel), symbols=len(used)),
                train_days=train_days, test_days=test_days, factors=out_f, base=base, scenes=scenes[:400], step=30)


def _table(cnt, tot) -> dict:
    """前半の数から確率表を作る。少ない状態は使わない（前半全体の割合で予測する）。"""
    table = {"_all": {h: probs(tot[h]) or {o: 1 / 3 for o in OUT} for h in HORIZONS},
             "_usual": {h: max(OUT, key=lambda o: tot[h][o]) for h in HORIZONS}}
    for f, _nm, _fn in FACTORS:
        table[f] = {h: {st: probs(c) for st, c in cnt[f][h].items() if sum(c.values()) >= MIN_N} for h in HORIZONS}
    return table
