"""アルゴリズムの次の動きを予想する（検証だけ。売買には使わない）。

アルゴの中身を当てるのではなく、板・歩み値・値段の変化から「次に取りそうな行動」を予想して、
本当にその通りになったかを数える。同じことが「ふだん」どれくらい起きるかと比べて、予想に意味があるかを見る。

  観測できること                         → 予想（次の動き）                         当たりの判定
  分 分割執行：小さい約定が同じ向きに連続 → 大口が残りも同じ向きで続けて執行する       次の60秒も同じ向きの約定が6割以上
  継 継続補充：売り板が食べられても同じ値段に出し直す → 売りを続ける（上値が重い）   次の60秒、売り気配がその値段より上がらない
  支 価格維持：大量の売りを吸収して買い気配が割れない → 大口の買いが続く（下で支える） 次の60秒、買い気配がその値段より下がらない
  周 一定間隔：同じ株数が同じ間隔で約定   → 次も同じ株数が、同じ間隔で出る             予想の時刻の前後に同じ株数・同じ向きの約定
  撤 流動性撤退：板が急に消えた           → 値段が飛ぶ（大きく動く）                     次の60秒の値動きの幅が4ティック以上
  往 マーケットメイク：狭い範囲を往復     → この範囲の中で往復を続ける                   次の2分、この5分の範囲の中にいる

どれも、その時点までのデータだけで判定する（先のデータは使わない）。
"""
from __future__ import annotations

import bisect
import math
import statistics
from collections import defaultdict

from .boardread import AUCTION, END, hms, series, _mid
from .boardsim import days as board_days, load_board, load_trades
from .trade import tick_size

KINDS = {
    "split": ("分", "分割執行", "小さい約定が同じ向きに連続（大口が小分けに執行）", "次の60秒も同じ向きの約定が続く",
              "その向きについていく（買いの分割なら押し目で買う）"),
    "refill": ("継", "継続補充（売り）", "売り板が食べられても同じ値段に出し直す", "次の60秒、売り気配がその値段より上がらない",
               "上値が重い。抜けるまで買わない／抜けたら買い"),
    "hold": ("支", "価格維持（買い）", "大量の売りを吸収して買い気配が割れない", "次の60秒、買い気配がその値段より下がらない",
             "下で支えがある。その値段の少し上で買い、割れたら損切り"),
    "period": ("周", "一定間隔の執行", "同じ株数が同じ間隔で約定（機械的な執行）", "予想の時刻の前後に、同じ株数・同じ向きの約定が出る",
               "その向きの大口がまだ残っている"),
    "pull": ("撤", "流動性撤退", "板（5段目まで）が急に消えた", "次の60秒で値段が大きく動く（4ティック以上）",
             "値が飛びやすい。成行は避ける"),
    "mm": ("往", "マーケットメイク", "狭い範囲（3ティック以内）を何度も往復", "次の2分、この範囲の中にいる",
           "範囲の下で買い、上で売る。範囲を抜けたら手じまい"),
    # 行動の変化（それまで続いていた動きが、急に変わった瞬間）。予想は5分後の向き
    "c_support_end": ("終", "支えの終わり", "5分間、売りを吸収して買い気配を守っていたのに、買い板が減って割れた", "次の5分で下がる",
                      "買っていたら手じまい。ここでは買わない"),
    "c_cap_end": ("抜", "重しの終わり", "5分間、買いを受け止めて売り気配を抑えていたのに、売り板が減って上に抜けた", "次の5分で上がる",
                  "抜けたところで買う"),
    "c_buy_stop": ("鈍", "買いの勢いが止まった", "2分間、買いが続いて上がっていたのに、直近30秒で約定が細り、買いが半分を割った",
                   "次の5分で下がる", "買っていたら利益確定"),
    "c_sell_stop": ("底", "売りの勢いが止まった", "2分間、売りが続いて下がっていたのに、直近30秒で約定が細り、売りが半分を割った",
                    "次の5分で上がる", "下げ止まりを確かめて買う"),
}
CHANGE_DIR = {"c_support_end": -1, "c_cap_end": 1, "c_buy_stop": -1, "c_sell_stop": 1}
COOL = {"mm": 300}
HORIZON = 60


def _prints(board, trades):
    """約定1つずつに向きをつける（まとめない）。[(時刻, 値段, 株数, 向き)]。向きの決め方は歩み値の表示と同じ。"""
    ts = [r[0] for r in board]
    out, last_px, last_side = [], None, 0
    for t, px, q in trades:
        i = bisect.bisect_left(ts, int(t)) - 1
        ask, bid = (board[i][1], board[i][2]) if i >= 0 else (0, 0)
        if ask and px >= ask:
            side = 1
        elif bid and px <= bid:
            side = -1
        elif last_px is not None and px != last_px:
            side = 1 if px > last_px else -1
        else:
            side = last_side
        last_px, last_side = px, side
        out.append((t, px, q, side))
    return out


def _outcome(kind, rows, k, ctx) -> bool | None:
    """予想が当たったか。先が足りなければ None。"""
    n = len(rows)
    h = 120 if kind == "mm" else 300 if kind in CHANGE_DIR else HORIZON
    if k + h >= n or rows[k + h]["t"] >= AUCTION:
        return None
    fut = rows[k + 1:k + h + 1]
    if kind == "split":
        b = sum(x["buy"] for x in fut)
        s = sum(x["sell"] for x in fut)
        if b + s <= 0:
            return False
        return (b if ctx["side"] > 0 else s) >= 0.6 * (b + s)
    if kind == "refill":
        return max(x["ask"] for x in fut) <= ctx["ask"]
    if kind == "hold":
        return min(x["bid"] for x in fut if x["bid"] > 0) >= ctx["bid"] if any(x["bid"] > 0 for x in fut) else None
    if kind == "pull":
        ms = [m for m in (_mid(x) for x in fut) if m]
        return bool(ms) and (max(ms) - min(ms)) >= 4 * ctx["tick"]
    if kind == "mm":
        ms = [m for m in (_mid(x) for x in fut) if m]
        return bool(ms) and min(ms) >= ctx["lo"] and max(ms) <= ctx["hi"]
    if kind in CHANGE_DIR:
        m0, m1 = _mid(rows[k]), _mid(rows[k + h])
        return None if not m0 or not m1 else (m1 - m0) * CHANGE_DIR[kind] > 0
    return None


def _move(rows, k, h):
    m0 = _mid(rows[k])
    if not m0 or k + h >= len(rows) or rows[k + h]["t"] >= AUCTION or not _mid(rows[k + h]):
        return None
    return (_mid(rows[k + h]) / m0 - 1) * 100


def detect(board: list, trades: list, base_out: dict | None = None) -> list[dict]:
    """アルゴの動きを見つけて、予想と当たり外れを返す。base_out を渡すと「ふだん」の当たりの数も数える。"""
    prints = _prints(board, trades)
    pt = [p[0] for p in prints]
    sizes = sorted(p[2] for p in prints) or [100]
    med_size = sizes[len(sizes) // 2]
    events: list[dict] = []
    cum_vol, elapsed = 0.0, 0
    for rows in series(board, trades):
        n = len(rows)
        last: dict = {}
        cb, cs, cbq, caq = [0.0], [0.0], [0.0], [0.0]      # 累計（窓の合計をすばやく出すため）
        for x in rows:
            cb.append(cb[-1] + x["buy"])
            cs.append(cs[-1] + x["sell"])
            cbq.append(cbq[-1] + x["bq5"])
            caq.append(caq[-1] + x["aq5"])
        span = lambda c, i, j: c[j] - c[i]                  # rows[i:j] の合計
        for k in range(n):
            r = rows[k]
            cum_vol += r["buy"] + r["sell"]
            elapsed += 1
            if k < 300 or elapsed < 300 or r["t"] > END:
                continue
            m = _mid(r)
            if not m:
                continue
            tick = tick_size(m)
            avg60 = cum_vol / elapsed * 60
            found = []
            w = rows[k - 59:k + 1]
            buy60, sell60 = sum(x["buy"] for x in w), sum(x["sell"] for x in w)
            # ふだん（10秒おき）：同じ判定を、形が無くても行う
            if base_out is not None and r["t"] % 10 == 0:
                side = 1 if buy60 >= sell60 else -1
                ms = [x for x in (_mid(y) for y in rows[k - 299:k + 1]) if x]
                ctxs = dict(split=dict(side=side), refill=dict(ask=r["ask"]), hold=dict(bid=r["bid"]), pull=dict(tick=tick),
                            mm=dict(lo=min(ms), hi=max(ms)) if ms else None, **{c: {} for c in CHANGE_DIR})
                for kk, c in ctxs.items():
                    if c is None:
                        continue
                    o = _outcome(kk, rows, k, c)
                    if o is not None:
                        b = base_out.setdefault(kk, [0, 0])
                        b[0] += 1
                        b[1] += int(o)
            # 分 分割執行
            i0, i1 = bisect.bisect_left(pt, r["t"] - 59), bisect.bisect_right(pt, r["t"] + 0.999)
            win = prints[i0:i1]
            for side, vol in ((1, buy60), (-1, sell60)):
                same = [p for p in win if p[3] == side]
                if (len(same) >= 15 and vol >= 0.7 * (buy60 + sell60) and vol >= 1.5 * avg60
                        and statistics.median(p[2] for p in same) <= 1.5 * med_size):
                    found.append(("split", dict(side=side),
                                  f"60秒で{'買い' if side > 0 else '売り'}の約定が {len(same)}回（1回 {statistics.median(p[2] for p in same):,.0f}株前後）・"
                                  f"合計 {vol:,.0f}株（ふだんの{vol / avg60:.1f}倍）"))
            # 継 継続補充（売り）／支 価格維持（買い）
            r0 = rows[k - 59]
            if r0["ask"] > 0 and r0["aq1"] > 0 and all(x["ask"] == r0["ask"] for x in w) and buy60 >= 2 * r0["aq1"] \
                    and buy60 >= 1.5 * avg60 and buy60 >= 0.6 * (buy60 + sell60) and r["aq1"] >= 0.5 * r0["aq1"]:
                found.append(("refill", dict(ask=r0["ask"]),
                              f"売り気配 {r0['ask']:,.1f} に {buy60:,.0f}株の買いが当たったが、売り板は {r0['aq1']:,.0f}株 → {r['aq1']:,.0f}株と出し直された"))
            if r0["bid"] > 0 and r0["bq1"] > 0 and all(x["bid"] == r0["bid"] for x in w) and sell60 >= 2 * r0["bq1"] \
                    and sell60 >= 1.5 * avg60 and sell60 >= 0.6 * (buy60 + sell60):
                found.append(("hold", dict(bid=r0["bid"]),
                              f"買い気配 {r0['bid']:,.1f} に {sell60:,.0f}株の売りが当たったが割れない（見えていた買い板は {r0['bq1']:,.0f}株）"))
            # 周 一定間隔（5秒ごとに調べる）
            if r["t"] % 5 == 0:
                i2 = bisect.bisect_left(pt, r["t"] - 119)
                groups = defaultdict(list)
                for p in prints[i2:i1]:
                    if p[2] >= 2 * med_size:
                        groups[(p[2], p[3])].append(p[0])
                for (q, side), ts in groups.items():
                    if len(ts) < 5:
                        continue
                    gaps = [b - a for a, b in zip(ts, ts[1:])]
                    mg = statistics.fmean(gaps)
                    if mg >= 2 and statistics.pstdev(gaps) <= 0.35 * mg:
                        nxt = ts[-1] + mg
                        while nxt - 0.5 * mg <= r["t"]:
                            nxt += mg                 # 予想は、いまより後の時刻だけ（過去を当てない）
                        found.append(("period", dict(q=q, side=side, at=nxt, gap=mg),
                                      f"{q:,.0f}株の{'買い' if side > 0 else '売り'}が {len(ts)}回、約{mg:.0f}秒おき → 次は {hms(nxt)} ごろ"))
                        break
            # 行動の変化
            if k >= 330:
                pb, ps = span(cb, k - 330, k - 30), span(cs, k - 330, k - 30)
                if (avg60 > 0 and 0 < r["bid"] < rows[k - 1]["bid"] and ps >= 0.55 * (pb + ps) and ps >= 5 * avg60
                        and r["bq5"] <= 0.6 * span(cbq, k - 330, k - 30) / 300):
                    bids = [x["bid"] for x in rows[k - 330:k - 30]]
                    lv = min(bids)
                    if lv > 0 and max(bids) - lv <= 2 * tick and r["bid"] < lv:
                        bq = span(cbq, k - 330, k - 30) / 300
                        found.append(("c_support_end", {}, f"5分間 {ps:,.0f}株の売りを受けても買い気配 {lv:,.1f} を守っていたが、"
                                                           f"買い板（5段目まで）{bq:,.0f}株 → {r['bq5']:,.0f}株に減り、{r['bid']:,.1f} に割れた"))
                if (avg60 > 0 and r["ask"] > rows[k - 1]["ask"] > 0 and pb >= 0.55 * (pb + ps) and pb >= 5 * avg60
                        and r["aq5"] <= 0.6 * span(caq, k - 330, k - 30) / 300):
                    asks = [x["ask"] for x in rows[k - 330:k - 30]]
                    lv = max(asks)
                    if min(asks) > 0 and lv - min(asks) <= 2 * tick and r["ask"] > lv:
                        aq = span(caq, k - 330, k - 30) / 300
                        found.append(("c_cap_end", {}, f"5分間 {pb:,.0f}株の買いを受けても売り気配 {lv:,.1f} で抑えていたが、"
                                                       f"売り板（5段目まで）{aq:,.0f}株 → {r['aq5']:,.0f}株に減り、{r['ask']:,.1f} に抜けた"))
                b2, s2 = span(cb, k - 150, k - 30), span(cs, k - 150, k - 30)
                rb, rs = span(cb, k - 29, k + 1), span(cs, k - 29, k + 1)
                if avg60 > 0 and b2 + s2 > 0 and b2 + s2 >= 3 * avg60 and (rb + rs) <= 0.5 * (b2 + s2) / 4:
                    m_a, m_b = _mid(rows[k - 150]), _mid(rows[k - 31])
                    if m_a and m_b and b2 >= 0.65 * (b2 + s2) and m_b - m_a >= 3 * tick and (rb + rs == 0 or rb < 0.5 * (rb + rs)):
                        found.append(("c_buy_stop", {}, f"2分間 買い {b2:,.0f}株（{b2 / (b2 + s2):.0%}）で {(m_b - m_a) / tick:.0f}ティック上がったが、"
                                                        f"直近30秒は約定 {rb + rs:,.0f}株・買い {rb:,.0f}株に細った"))
                    if m_a and m_b and s2 >= 0.65 * (b2 + s2) and m_a - m_b >= 3 * tick and (rb + rs == 0 or rs < 0.5 * (rb + rs)):
                        found.append(("c_sell_stop", {}, f"2分間 売り {s2:,.0f}株（{s2 / (b2 + s2):.0%}）で {(m_a - m_b) / tick:.0f}ティック下がったが、"
                                                         f"直近30秒は約定 {rb + rs:,.0f}株・売り {rs:,.0f}株に細った"))
            # 撤 流動性撤退
            r5 = rows[k - 5]
            d0, d1 = r5["aq5"] + r5["bq5"], r["aq5"] + r["bq5"]
            exe5 = sum(x["buy"] + x["sell"] for x in rows[k - 4:k + 1])
            if d0 > 0 and d1 <= 0.5 * d0 and exe5 < 0.3 * (d0 - d1) and d0 >= avg60:
                found.append(("pull", dict(tick=tick), f"板（5段目まで・売り買い合計）が5秒で {d0:,.0f}株 → {d1:,.0f}株。約定は {exe5:,.0f}株だけ"))
            # 往 マーケットメイク
            if r["t"] % 5 == 0:
                ms = [x for x in (_mid(y) for y in rows[k - 299:k + 1]) if x]
                if ms and max(ms) - min(ms) <= 3 * tick:
                    turns, dirn, prev = 0, 0, ms[0]
                    for x in ms[1:]:
                        if x != prev:
                            d = 1 if x > prev else -1
                            if dirn and d != dirn:
                                turns += 1
                            dirn, prev = d, x
                    b5 = sum(y["buy"] for y in rows[k - 299:k + 1])
                    s5 = sum(y["sell"] for y in rows[k - 299:k + 1])
                    if turns >= 6 and b5 + s5 > 0 and min(b5, s5) >= 0.3 * (b5 + s5):
                        found.append(("mm", dict(lo=min(ms), hi=max(ms)),
                                      f"5分間、{min(ms):,.1f}〜{max(ms):,.1f}（{(max(ms) - min(ms)) / tick:.0f}ティック）の中を {turns}回 往復"))
            for kind, ctx, text in found:
                if r["t"] - last.get(kind, -10 ** 9) < COOL.get(kind, 60):
                    continue
                last[kind] = r["t"]
                if kind == "period":
                    j = bisect.bisect_left(pt, ctx["at"] - 0.5 * ctx["gap"])
                    end = ctx["at"] + 0.5 * ctx["gap"]
                    k2 = bisect.bisect_right(pt, end)
                    hit = None if end >= AUCTION or end > rows[-1]["t"] else \
                        any(p[2] == ctx["q"] and p[3] == ctx["side"] for p in prints[j:k2])
                    if hit is not None and base_out is not None:
                        # ふだん：同じ株数・同じ向きの約定が、直近10分のペースで偶然その幅に入る確率
                        i10 = bisect.bisect_left(pt, r["t"] - 600)
                        cnt = sum(1 for p in prints[i10:i1] if p[2] == ctx["q"] and p[3] == ctx["side"])
                        bp = base_out.setdefault("period", [0, 0.0])
                        bp[0] += 1
                        bp[1] += 1 - math.exp(-cnt / 600 * ctx["gap"])
                else:
                    hit = _outcome(kind, rows, k, ctx)
                sign = (ctx.get("side", 0) if kind in ("split", "period") else CHANGE_DIR[kind] if kind in CHANGE_DIR
                        else {"refill": -1, "hold": 1}.get(kind, 0))
                events.append(dict(t=r["t"], time=hms(r["t"]), kind=kind, price=round(m, 2), text=text, hit=hit, sign=sign,
                                   m60=_move(rows, k, 60), m300=_move(rows, k, 300), **({"at": ctx["at"]} if kind == "period" else {})))
    return events


def summarize(events: list[dict], base: dict) -> list[dict]:
    out = []
    for key, (ch, name, obs, pred, use) in KINDS.items():
        evs = [e for e in events if e["kind"] == key]
        hs = [e["hit"] for e in evs if e["hit"] is not None]
        b = base.get(key)
        row = dict(key=key, ch=ch, name=name, obs=obs, pred=pred, use=use, n=len(evs), symbols=len({e["symbol"] for e in evs}),
                   hit=sum(hs) / len(hs) if hs else None, base=(b[1] / b[0]) if b and b[0] else None)
        for h in (60, 300):          # 予想した向きに動いた量（向きのない形は、動いた幅）
            v = [(e[f"m{h}"] * e["sign"]) if e["sign"] else abs(e[f"m{h}"]) for e in evs if e[f"m{h}"] is not None]
            row[f"m{h}"] = sum(v) / len(v) if v else None
        if (row["n"] or 0) < 30 or row["hit"] is None:
            row["verdict"] = "件数が少なく、まだ判断できない"
        elif row["base"] is None:
            row["verdict"] = f"当たり {row['hit'] * 100:.0f}%（比べる基準なし）"
        else:
            d = (row["hit"] - row["base"]) * 100
            row["verdict"] = (f"予想に意味がある（当たり {row['hit'] * 100:.0f}%、ふだんより {d:+.0f}ポイント）" if d >= 5 else
                              f"ふだんと変わらない（{d:+.0f}ポイント）" if d > -5 else f"予想と逆になりやすい（{d:+.0f}ポイント）")
        out.append(row)
    return out


def run(cfg, p: dict, progress=lambda m: None) -> dict:
    from .s3lab import top_symbols

    data_dir = cfg.data_dir
    progress("板データのある日を確かめています")
    have = board_days(data_dir)
    d_from, d_to = p.get("from") or "0000", p.get("to") or "9999"
    sel = [d for d in have if d_from <= d <= d_to][-max(1, min(20, int(p.get("ndays", 5) or 5))):]
    if not sel:
        return dict(title="アルゴの予想", error=f"その期間の板データはありません（ある日：{have[0]}〜{have[-1]}）", summary=dict(n=0))
    want = [c for c in p.get("symbols", []) if c.isalnum() and len(c) == 4]
    top = max(1, min(50, int(p.get("top", 10) or 10)))
    events, base, used = [], {}, set()
    for n, day in enumerate(sel, 1):
        codes = want or [c for c in top_symbols(data_dir, day) if len(c) == 4][:top]
        progress(f"{day}（{n}/{len(sel)}日）の板と歩み値を読んでいます（{len(codes)}銘柄。初回は数分）")
        boards = load_board(data_dir, day, codes, progress)
        trades = load_trades(data_dir, day, [c for c in codes if boards.get(c)], progress)
        for c in codes:
            if not boards.get(c) or not trades.get(c):
                continue
            used.add(c)
            progress(f"{day}（{n}/{len(sel)}日）{c} のアルゴの動きを調べています")
            for e in detect(boards[c], trades[c], base):
                e.update(day=day, symbol=c)
                events.append(e)
    kinds = summarize(events, base)
    ex = sorted(events, key=lambda e: (e["day"], e["t"]), reverse=True)[:400]
    span = sel[0] if len(sel) == 1 else f"{sel[0]}〜{sel[-1]}"
    return dict(title=f"アルゴの予想 {span}（{len(sel)}日・{len(used)}銘柄）",
                summary=dict(n=len(events), days=len(sel), symbols=len(used)), kinds=kinds, events=ex)
