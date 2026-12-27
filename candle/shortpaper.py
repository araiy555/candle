"""空売りのテスト売買（窓売り・VWAP売り）を管理画面に出す。中身は gapfwd・vwapfwd の記録そのもの。売買はしない。
1銘柄 LOT 円ずつ空売りしたとして、含み損益・確定損益を円で出す。今の値段は prices（記録が引け待ちの間に読む）から。"""
from __future__ import annotations

import sqlite3

LOT = 100_000


def _r(entry, px, cost, lend):
    if not entry or not px:
        return None
    return round((-(px / entry - 1) - cost - lend) * LOT)


def rows(db_path, prices: dict, days: int = 5) -> dict:
    from .gapfwd import COST, LEND, SCHEMA as GS
    from .vwapfwd import SCHEMA as VS
    out = []
    c = sqlite3.connect(str(db_path), timeout=5)
    try:
        c.executescript(GS)
        c.executescript(VS)
        ds = [r[0] for r in c.execute(
            "SELECT day FROM (SELECT day FROM gapfwd UNION SELECT day FROM vwapfwd) ORDER BY day DESC LIMIT ?", (days,))]
        if ds:
            q = ",".join("?" * len(ds))
            for d, s, nm, tm, bid, last, cl, sh in c.execute(
                    f"SELECT day,symbol,name,entry_time,entry_bid,entry_last,close,shortable FROM gapfwd WHERE day IN ({q})", ds):
                out.append(dict(kind="窓売り", day=d, symbol=s, name=nm, time=tm, entry=bid or last, close=cl, shortable=sh))
            for d, s, nm, tm, bid, last, cl, sh in c.execute(
                    f"SELECT day,symbol,name,time,bid,last,close,shortable FROM vwapfwd WHERE day IN ({q})", ds):
                out.append(dict(kind="VWAP売り", day=d, symbol=s, name=nm, time=tm, entry=bid or last, close=cl, shortable=sh))
        st = {}
        for tb in ("gapfwd_days", "vwapfwd_days"):
            r = c.execute(f"SELECT day,status,note FROM {tb} ORDER BY day DESC LIMIT 1").fetchone()
            st["窓売り" if tb.startswith("gap") else "VWAP売り"] = dict(day=r[0], status=r[1], note=r[2]) if r else None
    finally:
        c.close()
    for x in out:
        px = prices.get(x["symbol"])
        x["price"] = px
        x["pnl"] = _r(x["entry"], x["close"], COST, LEND) if x["close"] else None
        x["unreal"] = None if x["close"] else _r(x["entry"], px, 0, 0)
    out.sort(key=lambda x: (x["day"], x["time"] or ""), reverse=True)
    today = out[0]["day"] if out else None
    tot = {}
    for k in ("窓売り", "VWAP売り"):
        xs = [x for x in out if x["kind"] == k and x["day"] == today]
        tot[k] = dict(n=len(xs), pnl=sum(x["pnl"] or 0 for x in xs), unreal=sum(x["unreal"] or 0 for x in xs),
                      win=sum(1 for x in xs if (x["pnl"] or 0) > 0), done=sum(1 for x in xs if x["pnl"] is not None))
    return dict(lot=LOT, today=today, total=tot, status=st, rows=out[:300])
