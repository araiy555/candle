"""保存してある足で、「割安ゾーンの押し目」のルールどおりに売買していたらどうなったかを出す。

  py -m candle dipcheck 5803 20261127   … フジクラの11/27
  py -m candle dipcheck 5803            … フジクラの、保存してある全部の日
  py -m candle dipcheck                 … 全銘柄・全部の日（まとめだけ）

その時点までの足だけで判定する（後から見た上昇の範囲は使わない）。買いは合図の足の終値、
損切りは押しの安値、利確は上昇の高値。同じ足で両方に届いたら損切りが先とみなす。
どちらにも届かなければ15:20の手前の終値で手じまい。1回の買いは50万円以内（100株単位）。
手数料・すべりは含まない。
"""
from __future__ import annotations

import sqlite3
from collections import defaultdict
from datetime import datetime

from . import discount
from .bars import JST, Bar

BUDGET = 500_000


def _load(db_path, minutes: int, symbol: str | None, day: str | None) -> dict:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    sql = ("SELECT symbol, start, open, high, low, close, volume, complete FROM bars WHERE minutes=? "
           "AND source!='history'")
    args: list = [minutes]
    if symbol:
        sql += " AND symbol=?"
        args.append(symbol)
    if day:
        sql += " AND substr(start,1,10)=?"
        args.append(f"{day[:4]}-{day[4:6]}-{day[6:]}")
    days: dict = defaultdict(list)
    for r in conn.execute(sql + " ORDER BY symbol, start", args):
        st = datetime.fromisoformat(r[1]).astimezone(JST)
        days[(r[0], st.date().isoformat())].append(Bar(r[0], st, minutes, r[2], r[3], r[4], r[5], r[6], 0, bool(r[7])))
    names = dict(conn.execute("SELECT symbol, name FROM watchlist WHERE name IS NOT NULL"))
    conn.close()
    return days, names


def _near_target(bars: list[Bar], entry: float, fallback: float) -> float:
    """すぐ上の流動性（まだ抜かれていない高値）。無ければ fallback（上昇の高値）。"""
    from .sweep import SweepParams, liquidity_levels
    ups = [x["level"] for x in liquidity_levels(bars, SweepParams(), max_internal=99)
           if x["side"] == "high" and x["level"] > entry * 1.001]
    return min(ups) if ups else fallback


def _htf_down(past: list[Bar], today: list[Bar]) -> bool:
    """1時間足（前の日の足もつなげる）が下降か。"""
    from . import mtf
    hourly = mtf.aggregate(list(past) + list(today), 60)
    return mtf.trend(hourly) == "down"


def simulate(bars: list[Bar], exit_after: str = "15:20", target: str = "leg", htf: bool = False,
             past: list[Bar] = ()) -> list[dict]:
    """1日分の足で、合図が出るたびに買って、利確・損切り・引けのどれかで手じまう。

    target="near" なら利確をすぐ上の流動性に、htf=True なら1時間足が下降のときは見送る（past は前の日の足）。
    """
    out, done, busy_until = [], set(), -1
    for i in range(10, len(bars)):
        if bars[i].start.strftime("%H:%M") >= exit_after or i <= busy_until:
            continue
        sig = discount.detect(bars[:i + 1])
        if sig is None or sig.metrics["leg_time"] in done:
            continue
        done.add(sig.metrics["leg_time"])
        if htf and _htf_down(past, bars[:i + 1]):
            continue
        entry, stop, target_px = sig.price, sig.low, sig.target
        if target == "near":
            target_px = _near_target(bars[:i + 1], entry, target_px)
        target_v = target_px
        qty = int(BUDGET // entry // 100 * 100)
        if qty <= 0:
            continue
        result, price, k = "引け", None, i
        for k in range(i + 1, len(bars)):
            b = bars[k]
            if b.start.strftime("%H:%M") >= exit_after:
                k -= 1
                break
            if b.low <= stop:
                result, price = "損切り", stop
                break
            if b.high >= target_v:
                result, price = "利確", target_v
                break
        if price is None:
            price = bars[min(k, len(bars) - 1)].close
        busy_until = k
        out.append(dict(time=sig.time, entry=entry, stop=stop, target=target_v,
                        rr=(target_v - entry) / (entry - stop) if entry > stop else 0.0, qty=qty,
                        result=result, exit=price, exit_time=bars[min(k, len(bars) - 1)].end,
                        pnl=(price - entry) * qty, r=(price - entry) / (entry - stop) if entry > stop else 0.0))
    return out


def run(cfg, symbol: str | None = None, day: str | None = None) -> int:
    days, names = _load(cfg.db_path, cfg.bar_minutes, symbol, day)
    if not days:
        print("その条件の足が保存されていません。")
        return 1
    detail = symbol is not None
    allt = []
    print("=== 割安ゾーンの押し目：保存してある足で、ルールどおりに売買していたら ===")
    print("（その時点までの足だけで判定。買い＝合図の足の終値、損切り＝押しの安値、利確＝上昇の高値。"
          "1回50万円以内。手数料・すべりは含まない）")
    for (sym, d), bars in sorted(days.items(), key=lambda x: (x[0][1], x[0][0])):
        trades = simulate(bars)
        allt += trades
        if detail and (trades or day):
            print(f"\n{d}  {sym} {names.get(sym, '')}  足 {len(bars)}本  合図 {len(trades)}回")
            for t in trades:
                print(f"  {t['time']:%H:%M} 買い {t['entry']:,.1f} ×{t['qty']}株  損切り {t['stop']:,.1f}  利確 {t['target']:,.1f}"
                      f"（1:{t['rr']:.1f}） → {t['exit_time']:%H:%M} {t['result']} {t['exit']:,.1f}  "
                      f"{t['pnl']:+,.0f}円（{t['r']:+.2f}R）")
    n = len(allt)
    print("\n--- まとめ ---")
    if not n:
        print("合図は1回も出ませんでした。")
        return 0
    win = sum(1 for t in allt if t["pnl"] > 0)
    gain = sum(t["pnl"] for t in allt if t["pnl"] > 0)
    loss = -sum(t["pnl"] for t in allt if t["pnl"] < 0)
    print(f"日数 {len({t['time'].date() for t in allt})}日／合図 {n}回／勝ち {win}回（勝率 {win / n * 100:.0f}%）")
    print(f"合計 {sum(t['pnl'] for t in allt):+,.0f}円／1回あたり {sum(t['pnl'] for t in allt) / n:+,.0f}円"
          f"／期待値 {sum(t['r'] for t in allt) / n:+.2f}R／PF {gain / loss:.2f}" if loss else
          f"合計 {sum(t['pnl'] for t in allt):+,.0f}円／負けなし")
    by = defaultdict(int)
    for t in allt:
        by[t["result"]] += 1
    print("手じまい：" + "／".join(f"{k} {v}回" for k, v in by.items()))
    print("=== ここまで。この画面をそのまま貼り付けてください ===")
    return 0


VARIANTS = [("今のルール", dict()),
            ("1時間足が下降なら見送る", dict(htf=True)),
            ("利確をすぐ上の流動性に", dict(target="near")),
            ("両方", dict(htf=True, target="near"))]


def _summary(trades: list[dict]) -> str:
    n = len(trades)
    if not n:
        return "合図 0回"
    win = sum(1 for t in trades if t["pnl"] > 0)
    gain = sum(t["pnl"] for t in trades if t["pnl"] > 0)
    loss = -sum(t["pnl"] for t in trades if t["pnl"] < 0)
    pf = f"{gain / loss:.2f}" if loss else "負けなし"
    return (f"{n:>4}回  勝率 {win / n * 100:>3.0f}%  合計 {sum(t['pnl'] for t in trades):>+10,.0f}円  "
            f"1回あたり {sum(t['pnl'] for t in trades) / n:>+7,.0f}円  期待値 {sum(t['r'] for t in trades) / n:>+.2f}R  PF {pf}")


def compare(days: dict, label: str) -> None:
    """同じ足で、ルールの違い（VARIANTS）ごとの成績を並べる。"""
    by_sym: dict = defaultdict(list)
    for (sym, d), bars in days.items():
        by_sym[sym].append((d, bars))
    print(f"\n--- {label}：{len({d for _, d in days})}日・{len(by_sym)}銘柄 ---")
    for name, opt in VARIANTS:
        trades = []
        for sym, lst in by_sym.items():
            lst.sort()
            for k, (d, bars) in enumerate(lst):
                past = [b for _, bb in lst[max(0, k - 5):k] for b in bb]
                trades += simulate(bars, past=past, **opt)
        print(f"  {name:<14} {_summary(trades)}")


def fetch_and_compare(cfg, symbols: list[str] | None = None) -> int:
    """Yahoo Finance から過去の足（1分足 約1か月・5分足 約2か月）を取り込んで、ルールごとの成績を比べる。"""
    import time as _time
    from datetime import timedelta

    from .store import Store
    from .yahoo import URL, parse_chart
    import requests

    store = Store(cfg.db_path)
    if not symbols:
        wl = store.latest_watchlist()
        symbols = [r["symbol"] for r in wl[1]] if wl else []
    if not symbols:
        print("銘柄がありません。銘柄コードを指定してください。例: py -m candle dipbt 5803 6479")
        return 1
    now = int(datetime.now(JST).timestamp())
    print(f"{len(symbols)}銘柄の過去の足を取り込んでいます（1銘柄で数秒。止めるときは Ctrl+C）")
    ok = 0
    for n, sym in enumerate(symbols, 1):
        got = 0
        try:
            for k in range(4):                         # 1分足は1回に7日分まで。約1か月分を4回に分けて取る
                p2 = now - k * 7 * 86400
                r = requests.get(URL.format(code=sym), params={"interval": "1m", "period1": p2 - 7 * 86400,
                                 "period2": p2}, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
                if r.status_code == 200:
                    bars = parse_chart(sym, r.json(), 1)
                    store.save_bars(bars, source="yahoo", replace=False)
                    got += len(bars)
                _time.sleep(0.4)
            r = requests.get(URL.format(code=sym), params={"interval": "5m", "range": "60d"},
                             headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
            if r.status_code == 200:
                bars = parse_chart(sym, r.json(), 5)
                store.save_bars(bars, source="yahoo", replace=False)
                got += len(bars)
            ok += got > 0
        except Exception as e:
            print(f"  {sym}: 取り込めませんでした（{e}）")
        print(f"  {n}/{len(symbols)} {sym}: {got:,}本", flush=True)
        _time.sleep(0.4)
    store.conn.commit()
    store.close()
    if not ok:
        print("過去の足を1本も取り込めませんでした。")
        return 1
    print("\n=== 割安ゾーンの押し目：過去の足で、ルールどおりに売買していたら ===")
    print("（買い＝確認した足の終値、損切り＝押しの安値の少し下、1回50万円以内、引けは15:20。手数料・すべりは含まない）")
    for minutes, label in ((1, "1分足（約1か月）"), (5, "5分足（約2か月）")):
        days, _ = _load(cfg.db_path, minutes, None, None)
        days = {k: v for k, v in days.items() if k[0] in symbols}
        if days:
            compare(days, label)
    print("\n=== ここまで。この画面をそのまま貼り付けてください ===")
    return 0
