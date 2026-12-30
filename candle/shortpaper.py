"""空売りのテスト売買（窓売り・窓+3%・ストップ高の翌日・VWAP売り）を管理画面に出す。中身は gapfwd・gap3fwd・stopfwd・vwapfwd の記録そのもの。売買はしない。
1銘柄 LOT 円ずつ空売りしたとして、含み損益・確定損益を円で出す。今の値段は prices（記録が引け待ちの間に読む）から。"""
from __future__ import annotations

import sqlite3

LOT = 100_000


def _r(entry, px, cost, lend, lot=LOT):
    if not entry or not px:
        return None
    return round((-(px / entry - 1) - cost - lend) * lot)


def rows(db_path, prices: dict, days: int = 5) -> dict:
    from .gapfwd import COST, LEND, SCHEMA as GS
    from .vwapfwd import SCHEMA as VS
    from . import gap3fwd as G3
    from . import stopfwd as SF
    out = []
    c = sqlite3.connect(str(db_path), timeout=5)
    try:
        c.executescript(GS)
        c.executescript(VS)
        c.executescript(G3.SCHEMA)
        c.executescript(SF.SCHEMA)
        ds = [r[0] for r in c.execute(
            "SELECT day FROM (SELECT day FROM gapfwd UNION SELECT day FROM vwapfwd UNION SELECT day FROM gap3fwd UNION SELECT day FROM stopfwd) "
            "ORDER BY day DESC LIMIT ?", (days,))]
        if ds:
            q = ",".join("?" * len(ds))
            for d, s, nm, tm, bid, last, cl, sh in c.execute(
                    f"SELECT day,symbol,name,entry_time,entry_bid,entry_last,close,shortable FROM gapfwd WHERE day IN ({q})", ds):
                out.append(dict(kind="窓売り", day=d, symbol=s, name=nm, time=tm, entry=bid or last, close=cl, shortable=sh, xt="15:30:00"))
            for d, s, nm, tm, bid, last, cl, sh in c.execute(
                    f"SELECT day,symbol,name,time,bid,last,close,shortable FROM vwapfwd WHERE day IN ({q})", ds):
                out.append(dict(kind="VWAP売り", day=d, symbol=s, name=nm, time=tm, entry=bid or last, close=cl, shortable=sh, xt="15:30:00"))
            c.row_factory = sqlite3.Row
            g3 = [dict(r) for r in c.execute(f"SELECT * FROM gap3fwd WHERE day IN ({q})", ds)]
            c.row_factory = None
            by: dict = {}
            for r in g3:
                by.setdefault(r["day"], []).append(r)
            for d, rs in by.items():
                for r in G3.picked(rs):
                    if not r.get("entry_time"):
                        continue
                    out.append(dict(kind="窓+3%", day=d, symbol=r["symbol"], name=r["name"], time=r["entry_time"],
                                    entry=r["entry_bid"] or r["entry_last"], close=G3.exit_px(r),
                                    shortable=r["kshort"] if r["kshort"] is not None else r["s3short"],
                                    exit=("利確 " + (r["exit_time"] or "")) if r["exit_kind"] == "tp" else
                                    "引け" if r["exit_kind"] == "close" else "", lot=G3.LOT, cost=G3.COST,
                                    xt=r["exit_time"] if r["exit_kind"] == "tp" else "15:30:00"))
            c.row_factory = sqlite3.Row
            sf = [dict(r) for r in c.execute(f"SELECT * FROM stopfwd WHERE day IN ({q})", ds)]
            c.row_factory = None
            top = {d: {x["symbol"] for x in SF.picked([r for r in sf if r["day"] == d])} for d in {r["day"] for r in sf}}
            for r in sf:                     # 売らなかった株も出す（今日見ている株が分かるように）
                sold = r.get("entry_time") and r["symbol"] in top[r["day"]]
                note = r.get("skip") or ("" if sold else "売る条件に届かず" if r.get("open") else "まだ寄っていない")
                out.append(dict(kind="ストップ高の翌日", day=r["day"], symbol=r["symbol"], name=r["name"],
                                time=r["entry_time"] if sold else None,
                                entry=(r["entry_bid"] or r["entry_last"]) if sold else None,
                                close=SF.exit_px(r) if sold else None,
                                shortable=r["kshort"] if r["kshort"] is not None else r["s3short"], reg=r.get("kreg") == 1,
                                note=note,
                                exit=("利確 " + (r["exit_time"] or "")) if sold and r["exit_kind"] == "tp" else
                                "引け" if sold and r["exit_kind"] == "close" else "", lot=SF.LOT, cost=SF.COST,
                                xt=(r["exit_time"] if r["exit_kind"] == "tp" else "15:30:00") if sold else None))
        st = {}
        for tb, k in (("gapfwd_days", "窓売り"), ("gap3fwd_days", "窓+3%"), ("stopfwd_days", "ストップ高の翌日"), ("vwapfwd_days", "VWAP売り")):
            r = c.execute(f"SELECT day,status,note FROM {tb} WHERE day NOT LIKE 'eve:%' ORDER BY day DESC LIMIT 1").fetchone()
            st[k] = dict(day=r[0], status=r[1], note=r[2]) if r else None
    finally:
        c.close()
    for x in out:
        px = prices.get(x["symbol"])
        x["price"] = px
        lot = x.get("lot", LOT)
        x["pnl"] = _r(x["entry"], x["close"], x.get("cost", COST), LEND, lot) if x["close"] else None
        x["unreal"] = None if x["close"] else _r(x["entry"], px, 0, 0, lot)
    out.sort(key=lambda x: (x["day"], x["time"] or ""), reverse=True)
    today = out[0]["day"] if out else None
    tot = {}
    for k in ("窓売り", "窓+3%", "ストップ高の翌日", "VWAP売り"):
        xs = [x for x in out if x["kind"] == k and x["day"] == today and (x["entry"] or k != "ストップ高の翌日")]
        tot[k] = dict(n=len(xs), pnl=sum(x["pnl"] or 0 for x in xs), unreal=sum(x["unreal"] or 0 for x in xs),
                      win=sum(1 for x in xs if (x["pnl"] or 0) > 0), done=sum(1 for x in xs if x["pnl"] is not None))
    return dict(lot=LOT, today=today, total=tot, status=st, rows=out[:300])
