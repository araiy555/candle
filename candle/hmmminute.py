"""隠れマルコフ（分足・研究専用）：シモンズのやり方を数分ごとの動きで。S3 の分足（1321 日経225・1306 TOPIX）の
5分ごとの「値動き・出来高・日経とTOPIXの差」を同時に見て、見えない相場の状態を推定し、
状態ごとに 5分後・30分後・引けまで の値動きに偏りがあるかを調べる。

先読みしないための決まり
- モデルの数字は前半の日だけで決める。後半はそのまま当てはめた本当の試し
- 状態は、その5分足が終わった時点までのデータだけで推定する（前向き）
- 出来高は「前の20日の同じ時間帯」とくらべた大きさ（その日より後は使わない）
- 「どの状態で売買するか」も前半だけで決める（前半で、ほかの時間より はっきり上がりやすい／下がりやすい状態。差の t が2以上）
- t は日ごとにまとめて計算する（同じ日の5分足どうしは似ているので、そのまま数えると t が大きく出すぎる）
"""
from __future__ import annotations

import math
from pathlib import Path

from .hmm import filteredv, fitv, scale, scaler
from .s3lab import INDEX_PROXY, TOPIX_PROXY, available_days, cached_minute_bars, minute_day, s3_dir

KS = (2, 3, 4)
HOLD_T = 2.0
VOL_DAYS = 20
HORIZONS = (("f5", "5分後", 1), ("f30", "30分後", 6), ("fc", "引け", None))
OBS = ("値動き（1321）", "出来高（前の20日の同じ時間とくらべて）", "日経とTOPIXの差")


def _five(rows: list) -> dict:
    """1分足 [時刻, 始, 高, 安, 終, 出来高] → {5分の番号: (終値, 出来高)}。番号 = 9:00 からの5分の数。"""
    out = {}
    for t, _o, _h, _l, c, v in rows:
        hh, mm = int(t[:2]), int(t[3:5])
        m = hh * 60 + mm - 540
        if m < 0:
            continue
        k = m // 5
        c0, v0 = out.get(k, (c, 0.0))
        out[k] = (c, v0 + v)
    return out


def load_days(data_dir, days: list[str], progress=lambda m: None) -> dict:
    """{日付: (1321 の5分足, 1306 の5分足)}。保存した分足が無い日は S3 から取る。"""
    out = {}
    for i, d in enumerate(days):
        if not (s3_dir(data_dir) / "minute" / f"{d}.csv.gz").exists():
            progress(f"{d} の分足を S3 から取っています（{i + 1}/{len(days)}日）")
            try:
                minute_day(data_dir, d, 1)
            except Exception:
                continue
        elif i % 50 == 0:
            progress(f"分足を読んでいます（{i + 1}/{len(days)}日）")
        a, b = _five(cached_minute_bars(data_dir, INDEX_PROXY, d)), _five(cached_minute_bars(data_dir, TOPIX_PROXY, d))
        if len(a) >= 30 and len(b) >= 30:
            out[d] = (a, b)
    return out


def build(data: dict) -> tuple[list, list]:
    """観測データの並びと、各5分足の情報 [(日付, その日の何番目, 5分後, 30分後, 引けまで)]。"""
    days = sorted(data)
    hist: dict = {}                      # 5分の番号 → 前の日々の log(出来高+1)
    obs, info = [], []
    for d in days:
        a, b = data[d]
        ks = sorted(k for k in a if k in b)
        closes = [a[k][0] for k in ks]
        last = closes[-1]
        for n, k in enumerate(ks):
            if n == 0:
                continue
            pa, pb = a[ks[n - 1]][0], b[ks[n - 1]][0]
            if pa <= 0 or pb <= 0:
                continue
            ra = math.log(a[k][0] / pa)
            rb = math.log(b[k][0] / pb)
            lv = math.log(a[k][1] + 1)
            h = hist.get(k, [])
            if len(h) < 10:
                continue
            vr = lv - sum(h) / len(h)
            c = closes[n]
            f5 = closes[n + 1] / c - 1 if n + 1 < len(ks) else None
            f30 = closes[min(n + 6, len(ks) - 1)] / c - 1 if n + 1 < len(ks) else None
            fc = last / c - 1 if n + 1 < len(ks) else None
            obs.append([ra, vr, ra - rb])
            info.append((d, n, f5, f30, fc))
        for k in ks:                     # この日の出来高は、次の日からの比べる相手に入れる
            hist.setdefault(k, []).append(math.log(a[k][1] + 1))
            if len(hist[k]) > VOL_DAYS:
                hist[k].pop(0)
    return obs, info


def _day_diff(info, state, j, key, days: set):
    """日ごとに（その状態の平均 − ほかの平均）を出し、その平均と t。日ごとにまとめるので t が大きく出すぎない。"""
    per: dict = {}
    for (d, _n, *f), s in zip(info, state):
        if d not in days:
            continue
        x = dict(zip(("f5", "f30", "fc"), f))[key]
        if x is None:
            continue
        g = per.setdefault(d, ([], []))
        g[0 if s == j else 1].append(x)
    diffs = [sum(p) / len(p) - sum(q) / len(q) for p, q in per.values() if p and q]
    ins = [x for p, _q in per.values() for x in p]
    if len(diffs) < 5:
        return dict(diff=None, t=None, days=len(diffs), n=len(ins), avg=None)
    m = sum(diffs) / len(diffs)
    sd = math.sqrt(sum((x - m) ** 2 for x in diffs) / (len(diffs) - 1)) or 1e-12
    return dict(diff=round(m * 100, 4), t=round(m / (sd / math.sqrt(len(diffs))), 2), days=len(diffs), n=len(ins),
                avg=round(sum(ins) / len(ins) * 100, 4) if ins else None)


def _slot_diff(info, state, j, key, days: set):
    """時間帯をそろえた差：その状態の5分足のあとの値動き − ほかの日も含めた同じ時間帯の平均。日ごとにまとめた平均と t。
    （朝と午後では引けまでの長さが違うので、状態が朝に多いだけで差が出ることがある。それを消す）"""
    ki = ("f5", "f30", "fc").index(key)
    base: dict = {}
    for d, n, *f in info:
        if d in days and f[ki] is not None:
            b = base.setdefault(n, [0.0, 0])
            b[0] += f[ki]
            b[1] += 1
    per: dict = {}
    for (d, n, *f), s in zip(info, state):
        if d in days and s == j and f[ki] is not None:
            per.setdefault(d, []).append(f[ki] - base[n][0] / base[n][1])
    xs = [sum(v) / len(v) for v in per.values()]
    if len(xs) < 5:
        return dict(diff=None, t=None)
    m = sum(xs) / len(xs)
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1)) or 1e-12
    return dict(diff=round(m * 100, 4), t=round(m / (sd / math.sqrt(len(xs))), 2))


def _trades(info, state, side: dict, key, days: set, cost: float) -> dict:
    """その状態になった5分足の終わりに、side の向きで入り、key の時間だけ持つ。重ならないように、持っている間は入らない。"""
    hold = dict(f5=1, f30=6, fc=10 ** 6)[key]
    res, busy_until = [], (None, -1)
    for (d, n, *f), s in zip(info, state):
        if d not in days or s not in side:
            continue
        if busy_until[0] == d and n < busy_until[1]:
            continue
        x = dict(zip(("f5", "f30", "fc"), f))[key]
        if x is None:
            continue
        res.append(side[s] * x)
        busy_until = (d, n + hold)
    if not res:
        return dict(n=0, avg=None, win=None, net=None)
    m = sum(res) / len(res)
    return dict(n=len(res), avg=round(m * 100, 4), win=round(sum(1 for x in res if x > 0) / len(res) * 100, 1),
                net=round(m * 100 - cost, 4))


def study(obs, info, k: int, cost: float, iters: int = 30) -> dict:
    days = sorted({x[0] for x in info})
    mid = days[len(days) // 2]
    first = {d for d in days if d < mid}
    second = {d for d in days if d >= mid}
    tr = [o for o, x in zip(obs, info) if x[0] in first]
    sc = scaler(tr)
    p = fitv(scale(tr, sc), k=k, iters=iters)
    state = filteredv(scale(obs, sc), p)
    names = _names(k)
    rows = []
    for j in range(k):
        r = dict(state=j, name=names[j], share=round(sum(1 for s in state if s == j) / len(state) * 100, 1),
                 stay=round(p["a"][j][j], 3),
                 look=[round(p["mu"][j][dd] * sc[1][dd] + sc[0][dd], 5) for dd in range(len(OBS))])
        r["look"][0] = round(r["look"][0] * 100, 4)
        r["look"][2] = round(r["look"][2] * 100, 4)
        for key, _hn, _h in HORIZONS:
            r[key] = dict(first=_day_diff(info, state, j, key, first), second=_day_diff(info, state, j, key, second))
            r[key]["first"]["slot"] = _slot_diff(info, state, j, key, first)
            r[key]["second"]["slot"] = _slot_diff(info, state, j, key, second)
        rows.append(r)
    strat = []
    for key, hname, _h in HORIZONS:
        side = {}
        for r in rows:
            t = r[key]["first"]["t"] or 0
            if t >= HOLD_T:
                side[r["state"]] = 1
            elif t <= -HOLD_T:
                side[r["state"]] = -1
        if not side:
            strat.append(dict(key=key, hname=hname, rule="前半ではっきりした偏りのある状態が無い", first=None, second=None))
            continue
        rule = "・".join(f"{names[s]}で{'買い' if v > 0 else '売り'}" for s, v in sorted(side.items()))
        strat.append(dict(key=key, hname=hname, rule=rule, first=_trades(info, state, side, key, first, cost),
                          second=_trades(info, state, side, key, second, cost)))
    return dict(k=k, trans=[[round(v * 100, 1) for v in row] for row in p["a"]], rows=rows, strat=strat, half=[days[0], mid, days[-1]], days=len(days), bars=len(obs))


def _names(k: int) -> list[str]:
    if k == 2:
        return ["落ち着いた相場", "荒れた相場"]
    if k == 3:
        return ["落ち着いた相場", "ふつうの相場", "荒れた相場"]
    return ["とても落ち着いた相場", "落ち着いた相場", "荒れた相場", "とても荒れた相場"]


def run(cfg, params: dict, progress=lambda m: None) -> dict:
    cost = float(params.get("cost", 0.1))
    progress("S3にある日付を調べています")
    days = available_days("minute")
    data = load_days(cfg.data_dir, days, progress)
    if len(data) < 60:
        return dict(error=f"分足を読めた日が足りません（{len(data)}日）")
    progress("5分ごとのデータを作っています")
    obs, info = build(data)
    out = []
    for k in KS:
        progress(f"隠れマルコフ（分足）：状態 {k} 個で当てはめています（数分かかります）")
        out.append(study(obs, info, k, cost))
    try:
        save_live_model(cfg.data_dir, data, obs, out, progress)
    except Exception as e:
        out_err = f"画面に出すためのモデルを保存できませんでした：{e}"
    else:
        out_err = None
    return dict(title=f"隠れマルコフ（分足） {out[0]['half'][0]}〜{out[0]['half'][2]}", results=out, cost=cost,
                obs=list(OBS), days=len(data), live_error=out_err)


LIVE_MODEL = "hmm_live_model.json"


def save_live_model(data_dir, data: dict, obs: list, results: list, progress=lambda m: None) -> None:
    """candle を動かしている間に今の状態を出すためのモデル。全部の日で当てはめ直す（研究の前半・後半の試しとは別）。
    状態ごとの「調べた結果」（後半の本当の試しの数字）も一緒に保存する。"""
    import json
    from datetime import datetime
    from .bars import JST
    days = sorted(data)
    hist: dict = {}
    for d in days[-VOL_DAYS:]:                       # 出来高をくらべる相手：最後の20日の同じ時間帯
        for k, (_c, v) in data[d][0].items():
            hist.setdefault(str(k), []).append(math.log(v + 1))
    models = {}
    for r in results:
        k = r["k"]
        progress(f"画面に出すためのモデルを作っています（状態 {k} 個）")
        sc = scaler(obs)
        p = fitv(scale(obs, sc), k=k, iters=30)
        notes = []
        for row in r["rows"]:
            n = {}
            for key, hn in (("f30", "30分後"), ("fc", "引けまで")):
                g = row[key]["second"]
                f = row[key]["first"]
                n[key] = dict(hname=hn, first=f.get("diff"), first_t=f.get("t"), second=g.get("diff"), second_t=g.get("t"))
            notes.append(dict(name=row["name"], **n))
        models[str(k)] = dict(p=p, sc=sc, names=_names(k), notes=notes)
    out = dict(saved=datetime.now(JST).strftime("%Y-%m-%d %H:%M"), days=[days[0], days[-1]], vol=hist, models=models, obs=list(OBS))
    from .lab import lab_dir
    lab_dir(data_dir).joinpath(LIVE_MODEL).write_text(json.dumps(out), encoding="utf-8")
