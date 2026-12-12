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
from datetime import datetime, timedelta
from pathlib import Path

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


def _htf_down(past: list[Bar], today: list[Bar], need_up: bool = False) -> bool:
    """1時間足（前の日の足もつなげる）が下降か。need_up=True なら「上昇ではない」か。"""
    from . import mtf
    hourly = mtf.aggregate(list(past) + list(today), 60)
    t = mtf.trend(hourly)
    return t != "up" if need_up else t == "down"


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
    from .store import Store

    store = Store(cfg.db_path)
    symbols = _symbols(store, symbols)
    if not symbols:
        print("銘柄がありません。銘柄コードを指定してください。例: py -m candle dipbt 5803 6479")
        return 1
    if not fetch(store, symbols):
        return 1
    store.close()
    print("\n=== 割安ゾーンの押し目：過去の足で、ルールどおりに売買していたら ===")
    print("（買い＝確認した足の終値、損切り＝押しの安値の少し下、1回50万円以内、引けは15:20。手数料・すべりは含まない）")
    for minutes, label in ((1, "1分足（約1か月）"), (5, "5分足（約2か月）")):
        days, _ = _load(cfg.db_path, minutes, None, None)
        days = {k: v for k, v in days.items() if k[0] in symbols}
        if days:
            compare(days, label)
    print("\n=== ここまで。この画面をそのまま貼り付けてください ===")
    return 0


def _symbols(store, symbols):
    if symbols:
        return symbols
    wl = store.latest_watchlist()
    return [r["symbol"] for r in wl[1]] if wl else []


def fetch(store, symbols: list[str]) -> bool:
    """Yahoo Finance から、1分足（約1か月）と5分足（約2か月）を取り込む。今日すでに取り込んだ銘柄は飛ばす。"""
    import json as _json
    import time as _time

    import requests

    from .yahoo import URL, parse_chart
    mark = store.path.parent / "yahoo_fetched.json" if store.path else None
    try:
        done = _json.loads(mark.read_text(encoding="utf-8")) if mark and mark.exists() else {}
    except (OSError, ValueError):
        done = {}
    today = datetime.now(JST).strftime("%Y-%m-%d")
    todo = [s for s in symbols if done.get(s) != today]
    if not todo and done.get(INDEX) == today:
        print("今日はもう過去の足を取り込んであります。")
        return True
    now = int(datetime.now(JST).timestamp())
    print(f"{len(todo)}銘柄の過去の足を取り込んでいます（1銘柄で数秒。止めるときは Ctrl+C）")
    ok = len(symbols) - len(todo)          # 今日すでに取り込んだ銘柄
    for n, sym in enumerate(todo, 1):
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
        print(f"  {n}/{len(todo)} {sym}: {got:,}本", flush=True)
        if got:
            done[sym] = today
        _time.sleep(0.4)
    if done.get(INDEX) != today:
        got = fetch_index(store, now)
        print(f"  日経平均（地合いの判定用）: {got:,}本", flush=True)
        if got:
            done[INDEX] = today
    store.conn.commit()
    if mark:
        try:
            mark.write_text(_json.dumps(done), encoding="utf-8")
        except OSError:
            pass
    if not ok:
        print("過去の足を1本も取り込めませんでした。")
        return False
    return True


INDEX = "N225"   # 日経平均（先物の過去の1分足は取れないので、代わりに使う）
TOPIX = "TOPIX"  # TOPIX（S3では 1306＝TOPIX連動型ETF の足を使う）


def fetch_index(store, now: int) -> int:
    """日経平均の1分足（約1か月）を取り込む。地合い（始値からの下げ）の判定に使う。"""
    import time as _time

    import requests

    from .yahoo import URL, parse_chart
    got = 0
    for k in range(4):
        p2 = now - k * 7 * 86400
        try:
            r = requests.get(URL.replace("{code}.T", "%5EN225"), params={"interval": "1m", "period1": p2 - 7 * 86400,
                             "period2": p2}, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
        except Exception:
            continue
        if r.status_code == 200:
            bars = parse_chart(INDEX, r.json(), 1, index=True)
            store.save_bars(bars, source="yahoo", replace=False)
            got += len(bars)
        _time.sleep(0.4)
    return got


# --- 毛抜き底：実際のプログラム（テストモード）に、過去の足を1本ずつ流して確かめる -------------------------

def replay_engine(days: dict, settings, htf: bool = False, strategy: str = "tweezer",
                  index: dict | None = None, dip_params=None, topix: dict | None = None,
                  signals_out: list | None = None, trace_out: dict | None = None) -> list:
    """保存した足を、時刻順に、テストモードのエンジンへ流す。設定画面の内容で売買した結果（取引の一覧）を返す。

    足の中の値動きは「始値→（陽線なら安値→高値、陰線なら高値→安値）→終値」の順とみなす。
    VWAP は足から計算する。地合い（先物・TOPIX）は過去の分が無いので見ない。
    htf=True なら、1時間足が下降のときは見送る。htf="up" なら、1時間足が上昇のときだけ買う。
    strategy="dip" なら、割安ゾーンの押し目だけで売買する（毛抜き底は売買しない）。
    index に日経平均の足（日付 → 足の並び）を渡すと、地合い（先物の急落・始値からの下げ）の判定もする。
    topix にTOPIXの足を渡すと、TOPIXの下げも地合いの判定に入れる。監視銘柄の下落（その日の銘柄の7割以上が
    5分前より安い）は、いつも判定に入れる（テスト自動売買と同じ）。
    """
    from dataclasses import replace as _replace

    from .engine import PaperEngine
    from .risk import RiskLimits, RiskManager
    from .store import Store

    import logging
    logging.getLogger("candle").setLevel(logging.WARNING)   # 1回ごとのサイン・売買の記録は画面に出さない（結果だけ出す）
    dip = strategy == "dip"
    st = _replace(settings, tweezer_trade="off" if dip else "on", dip_trade="on" if dip else "off", paper_strategy="dip_buy" if dip else "tweezer_bottom")
    rm = RiskManager(RiskLimits())
    rm.feed_ok = True
    eng = PaperEngine(Store(":memory:"), rm, enabled=set() if dip else {"tweezer_bottom"}, trade_enabled=True,
                      settings=st, notify=None, notify_ids=set())
    # 速さのため、売買に関係しない判定と画面用の集計は止める
    eng.build_snapshot = lambda now: {}
    eng.sweep_on, eng.fvg_kinds, eng.va_on, eng.dip_on, eng.walls, eng.opening = False, set(), False, dip, None, None
    if dip_params is not None:
        eng.dip_params = dip_params
    if trace_out is not None:
        eng.dip_trace = trace_out        # 足ごとの押し目買いの判定（買わない理由）を残す
    if index or topix:
        src = ({INDEX: "fut"} if index else {}) | ({TOPIX: "topix"} if topix else {})
        eng.market.set_sources(src, {"fut": "日経平均", "topix": "TOPIX"}, {})
    by_day: dict = defaultdict(list)
    for (sym, d), bars in days.items():
        by_day[d].append((sym, bars))
    past: dict = defaultdict(list)
    for d in sorted(by_day):
        vw: dict = defaultdict(lambda: [0.0, 0.0])
        eng.watchlist = [sym for sym, _ in by_day[d]]      # 監視銘柄の下落（地合い）の判定用
        stream = sorted(((b.start, sym, b) for sym, bars in by_day[d] for b in bars), key=lambda x: (x[0], x[1]))
        stream = sorted(stream + [(b.start, INDEX, b) for b in (index or {}).get(d, [])]
                        + [(b.start, TOPIX, b) for b in (topix or {}).get(d, [])],
                        key=lambda x: (x[0], x[1] not in (INDEX, TOPIX)))
        last_clock = None
        for _, sym, b in stream:
            if sym in (INDEX, TOPIX):                        # 日経平均・TOPIXは地合いの判定にだけ使う
                eng.on_price(sym, b.open, b.start + timedelta(seconds=1))
                eng.on_price(sym, b.close, b.start + timedelta(seconds=59))
                continue
            pv = vw[sym]
            pv[0] += (b.high + b.low + b.close) / 3 * b.volume
            pv[1] += b.volume
            eng.quotes[sym] = {"VWAP": pv[0] / pv[1] if pv[1] else None}
            t0 = b.start
            path = [b.open] + ([b.low, b.high] if b.close >= b.open else [b.high, b.low]) + [b.close]
            for k, px in enumerate(path):
                eng.on_price(sym, px, t0 + timedelta(seconds=10 + k * 12))
            eng.on_bar(b)
            if htf and sym in eng.pending and _htf_down(past[sym][-5 * 330:], list(eng.history.get(sym, [])), htf == "up"):
                eng.pending.pop(sym, None)                  # 1時間足が下降なら、この合図では買わない
            if b.end != last_clock:
                eng.on_clock(b.end)                          # 時刻ごとに1回（時間での決済のため）
                last_clock = b.end
        end = datetime.fromisoformat(d + "T15:31:00+09:00")
        eng.on_clock(end)
        for sym, bars in by_day[d]:
            past[sym] += bars
    if signals_out is not None:      # 合図（買ったもの・見送ったものと理由）。シミュレーションの画面に出す
        signals_out += [x for x in eng.store.recent_signals("paper", 1_000_000)
                        if x["strategy_id"] == ("dip_buy" if dip else "tweezer_bottom")]
    return [t for t in eng.store.load_trades("paper") if not t.is_open]


def _trade_summary(trades: list) -> str:
    n = len(trades)
    if not n:
        return "取引 0回"
    pnls = [t.pnl() for t in trades]
    win = sum(1 for x in pnls if x > 0)
    gain, loss = sum(x for x in pnls if x > 0), -sum(x for x in pnls if x < 0)
    pf = f"{gain / loss:.2f}" if loss else "負けなし"
    return (f"{n:>4}回  勝率 {win / n * 100:>3.0f}%  合計 {sum(pnls):>+10,.0f}円  1回あたり {sum(pnls) / n:>+7,.0f}円  "
            f"期待値 {sum(t.r_multiple() for t in trades) / n:>+.2f}R  PF {pf}")


def tweezer_backtest(cfg, symbols: list[str] | None = None) -> int:
    """過去の足を取り込んで、毛抜き底を今の設定のまま売買していたらどうなったかを出す。"""
    from .settings import TradeSettings
    from .store import Store

    store = Store(cfg.db_path)
    symbols = _symbols(store, symbols)
    if not symbols:
        print("銘柄がありません。銘柄コードを指定してください。例: py -m candle tweezerbt 5803 6479")
        return 1
    if not fetch(store, symbols):
        return 1
    store.close()
    settings = TradeSettings.load(cfg.data_dir / "settings.json")
    print("\n=== 毛抜き底：過去の足で、今の設定のまま売買していたら ===")
    print(f"（損切り {settings.stop_mode}:{settings.stop_value:g}、トレーリング {settings.trail_mode}:{settings.trail_value:g}、"
          f"VWAPの条件 {settings.vwap_rule}、足の平均値幅率の下限 {settings.min_range_pct:g}%、"
          f"寄り付き後に待つ {settings.quiet_open_min:g}分。地合いの判定は無し。買いは0.05%のすべり込み、手数料は含まない）")
    for minutes, label in ((1, "1分足（約1か月）"), (5, "5分足（約2か月）")):
        days, _ = _load(cfg.db_path, minutes, None, None)
        days = {k: v for k, v in days.items() if k[0] in symbols}
        if not days:
            continue
        print(f"\n--- {label}：{len({d for _, d in days})}日・{len({s for s, _ in days})}銘柄 ---")
        for name, htf in (("今の設定", False), ("1時間足が下降なら見送る", True)):
            trades = replay_engine(days, settings, htf=htf)
            print(f"  {name:<14} {_trade_summary(trades)}")
            if not htf and trades:
                by = defaultdict(int)
                for t in trades:
                    by[t.exit_reason] += 1
                print("    手じまい：" + "／".join(f"{k} {v}回" for k, v in by.items()))
    print("\n=== ここまで。この画面をそのまま貼り付けてください ===")
    return 0


def dip_backtest(cfg, symbols: list[str] | None = None) -> int:
    """過去の1分足を取り込んで、割安ゾーンの押し目を今のルールのまま売買していたらどうなったかを出す。

    実際のプログラム（テストモード）に足を流すので、割高では買わない・リスクリワード1:2以上・
    損切りの引き上げ・15時以降は買わない・VWAPの条件・値幅の下限・地合い（日経平均が始値から下げている間は買わない）
    がすべて入った結果になる。
    """
    from dataclasses import replace as _replace

    from .settings import TradeSettings
    from .store import Store

    store = Store(cfg.db_path)
    symbols = [s for s in _symbols(store, symbols) if s != INDEX]
    if not symbols:
        print("銘柄がありません。銘柄コードを指定してください。例: py -m candle dipbt 5803 6479")
        return 1
    if not fetch(store, symbols):
        return 1
    store.close()
    settings = TradeSettings.load(cfg.data_dir / "settings.json")
    days, _ = _load(cfg.db_path, 1, None, None)
    index = {d: bars for (sym, d), bars in days.items() if sym == INDEX}
    days = {k: v for k, v in days.items() if k[0] in symbols}
    if not days:
        print("1分足がありません。")
        return 1
    print("\n=== 割安ゾーンの押し目：過去の1分足で、今のルールのまま売買していたら ===")
    print(f"（{len({d for _, d in days})}日・{len({s for s, _ in days})}銘柄。11:30までに買う、損切り＝押しの安値の0.3%下、利確＝上昇の高値、+2Rで買値へ・以後1Rごとに損切りを引き上げ、"
          f"その日に負けた銘柄は買わない、1時間足が上向きのときだけ、VWAPの条件は使わない、11:25に利益が出ていない分は売る、値幅の下限 {settings.min_range_pct:g}%、"
          f"地合い：日経平均が始値から{settings.mkt_day_drop:g}%以上下げている間は買わない"
          f"{'' if index else '（日経平均の足が無いので、この判定は無し）'}。買いは0.05%のすべり込み、手数料は含まない）")
    from .discount import DipParams
    new = DipParams()
    rows = [("今のルール", dict(index=index), new),
            ("今のルール（午後も買う：14:30まで）", dict(index=index), _replace(new, last_entry="14:30")),
            ("今のルール（+1Rで買値へ上げる）", dict(index=index), _replace(new, be_at=1.0)),
            ("利確で売らず、高値の0.3%下に追従", dict(index=index), _replace(new, runner_pct=0.3)),
            ("利確で売らず、高値の0.5%下に追従", dict(index=index), _replace(new, runner_pct=0.5)),
            ("利確で売らず、高値の1.0%下に追従", dict(index=index), _replace(new, runner_pct=1.0)),
            ("今のルール（昼休み前の決済なし）", dict(index=index), _replace(new, lunch_exit="")),
            ("今のルール（1時間足の条件なし）", dict(index=index), _replace(new, htf_up=False)),
            ("今のルール（地合いの判定なし）", dict(index=None), new),
            ("前のルール", dict(index=index), DipParams(stop_buffer=0.0005, htf_up=False, use_vwap=True, lunch_exit="",
                                                     last_entry="14:30", be_at=1.0, no_retry=False))]
    results = {}
    for name, opt, dp in rows:
        trades = replay_engine(days, settings, strategy="dip", dip_params=dp, **opt)
        results[name] = trades
        print(f"  {name:<22} {_trade_summary(trades)}")
    best = max((k for k in results if results[k] and k != "前のルール"),
               key=lambda k: sum(t.pnl() for t in results[k]), default="今のルール")
    for name in dict.fromkeys(["今のルール", best]):
        trades = results[name]
        if not trades:
            continue
        print(f"\n  「{name}」の取引：")
        by = defaultdict(int)
        for t in trades:
            by[t.exit_reason] += 1
        print("    手じまい：" + "／".join(f"{k} {v}回" for k, v in by.items()))
        for t in sorted(trades, key=lambda t: t.entry_time):
            print(f"    {t.entry_time:%m/%d %H:%M} {t.symbol} 買 {t.entry_price:,.1f} → {t.exit_time:%H:%M} "
                  f"{t.exit_reason} {t.exit_price:,.1f}  {t.pnl():+,.0f}円")
    if not index:
        print("  ※日経平均の1分足を取り込めなかったので、地合いの判定は入っていません")
    print("\n=== ここまで。この画面をそのまま貼り付けてください ===")
    return 0
