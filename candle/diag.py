"""受信の調査（その日の受信記録と、保存された足を確かめる）。

  py -m candle diag            … 今日
  py -m candle diag 20261130   … 日付を指定

受信記録（data/raw/日付.jsonl）を読み、個別株の配信が届いていたか、時刻ごとの件数、
その記録から足が作られるか（作り直し）、データベースに足が保存されているかを表示する。
"""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from datetime import datetime

from .bars import JST, BarBuilder
from .collector import _parse_time


def run(cfg, day: str | None = None) -> int:
    day = day or datetime.now(JST).strftime("%Y%m%d")
    iso = f"{day[:4]}-{day[4:6]}-{day[6:]}"
    path = cfg.data_dir / "raw" / f"{day}.jsonl"
    print(f"=== {iso} の受信の調査 ===")
    print(f"受信記録: {path}")
    if not path.exists():
        print("  → 受信記録がありません（その日はプログラムが動いていなかったか、記録がオフです）")
        return 1
    size = path.stat().st_size
    print(f"  大きさ: {size / 1e6:.1f} MB")
    by_hour, kinds, syms = Counter(), Counter(), Counter()
    first_stock = last_stock = None
    samples, bad_time = {}, 0
    builder, bars, n = BarBuilder(cfg.bar_minutes), [], 0
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                m = json.loads(line)
            except ValueError:
                continue
            n += 1
            sym = str(m.get("Symbol") or "")
            recv = m.get("recv", "")[11:13]
            stock = sym.isalnum() and len(sym) == 4
            kinds["個別株" if stock else "先物・指数など"] += 1
            if stock:
                by_hour[recv] += 1
                syms[sym] += 1
                first_stock = first_stock or m
                last_stock = m
                if recv in ("09", "10", "13") and len(samples) < 3 and sym not in samples:
                    samples[sym] = m
            ts = _parse_time(m.get("CurrentPriceTime"))
            if ts is None:
                bad_time += stock
                continue
            if stock:
                bars += builder.on_tick(sym, ts, m.get("CurrentPrice"), m.get("TradingVolume"),
                                        m.get("HighPrice"), m.get("LowPrice"), m.get("VWAP"))
    bars += builder.close_all()
    today_bars = [b for b in bars if b.start.strftime("%Y%m%d") == day]
    print(f"  件数: 全部 {n:,} 件（個別株 {kinds['個別株']:,} 件、先物・指数など {kinds['先物・指数など']:,} 件）")
    print(f"  個別株の銘柄数: {len(syms)}")
    print("  個別株の、受信した時刻（時）ごとの件数:")
    for h in sorted(by_hour):
        print(f"    {h}時台  {by_hour[h]:>8,} 件")
    if first_stock:
        print(f"  個別株の最初の受信: {first_stock.get('recv', '')[11:19]}  {first_stock.get('Symbol')} "
              f"現在値 {first_stock.get('CurrentPrice')} 現在値時刻 {first_stock.get('CurrentPriceTime')} "
              f"出来高 {first_stock.get('TradingVolume')}")
        print(f"  個別株の最後の受信: {last_stock.get('recv', '')[11:19]}  {last_stock.get('Symbol')} "
              f"現在値 {last_stock.get('CurrentPrice')} 現在値時刻 {last_stock.get('CurrentPriceTime')} "
              f"出来高 {last_stock.get('TradingVolume')}")
    for sym, m in samples.items():
        print(f"  例 {m.get('recv', '')[11:19]} {sym}: 現在値 {m.get('CurrentPrice')} 時刻 {m.get('CurrentPriceTime')} "
              f"出来高 {m.get('TradingVolume')}")
    if bad_time:
        print(f"  現在値時刻が読めない個別株の配信: {bad_time:,} 件")
    print(f"受信記録から足を作り直すと: {len(today_bars):,} 本（{len({b.symbol for b in today_bars})} 銘柄）")
    try:
        conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
        saved = conn.execute("SELECT COUNT(*), COUNT(DISTINCT symbol) FROM bars WHERE substr(start,1,10)=? "
                             "AND minutes=?", (iso, cfg.bar_minutes)).fetchone()
        conn.close()
        print(f"データベースに保存されている、その日の{cfg.bar_minutes}分足: {saved[0]:,} 本（{saved[1]} 銘柄）")
    except sqlite3.Error as e:
        print(f"データベースを読めませんでした: {e}")
    print("=== ここまで。この画面をそのまま貼り付けてください ===")
    return 0
