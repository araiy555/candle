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


def simulate(bars: list[Bar], exit_after: str = "15:20") -> list[dict]:
    """1日分の足で、合図が出るたびに買って、利確・損切り・引けのどれかで手じまう。"""
    out, done, busy_until = [], set(), -1
    for i in range(10, len(bars)):
        if bars[i].start.strftime("%H:%M") >= exit_after or i <= busy_until:
            continue
        sig = discount.detect(bars[:i + 1])
        if sig is None or sig.metrics["leg_time"] in done:
            continue
        done.add(sig.metrics["leg_time"])
        entry, stop, target = sig.price, sig.low, sig.target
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
            if b.high >= target:
                result, price = "利確", target
                break
        if price is None:
            price = bars[min(k, len(bars) - 1)].close
        busy_until = k
        out.append(dict(time=sig.time, entry=entry, stop=stop, target=target, rr=sig.metrics["rr"], qty=qty,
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
