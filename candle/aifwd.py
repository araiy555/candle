"""開示AIの判定で買うテスト売買。お金は動かさない。記録と通知だけ。

開示AI（disclosure_ai）が判定を付けた開示を、判定が分かった後の最初の寄りで買ったことにする。
  - 判定が分かった時刻 ＝ 開示の時刻と、AIが読み終わった時刻の遅いほう。その後の最初の取引日の寄り値で買う
    （場中に分かったら次の日の寄り。未来の情報は使わない）
  - 寄りでストップ高（前の日の終値＋値幅制限の98%以上）なら買えないとして外す
  - 同じ銘柄・同じ買う日の開示が2件以上あれば、点数の高いほう1件だけ
  - 売り方をいくつも同時に記録してくらべる（利確・損切り・両方・トレーリングストップ・持ち続ける）。
    どれにも当たらなければ、買ってから MAX_DAYS 取引日目の引けで売る（引けと同じ、最後の手じまい）
  - 日足（Yahoo・分割を直した値段）で数える。同じ日に利確と損切りの両方に届いたら損切りが先とする（甘くしない）。
    窓を開けて利確・損切りの値段を飛び越えたら、寄り値で売れたとする
  - 費用 0.1%（往復）を引く。相場（1306・2516）の同じ期間の上げ下げを引いた成績も出す
  - 有望だけでなく、様子見・見送りも同じように記録して、判定で差があるかをくらべる

毎日 16:30 すぎに、まだ売り終わっていない分だけ日足を取り直して計算する。
"""
from __future__ import annotations

import json
import logging
import math
import sqlite3
import threading
from datetime import datetime, time
from pathlib import Path

from .bars import JST

log = logging.getLogger(__name__)

FIXED_SINCE = "2026-12-30"
COST = 0.1 / 100
LOT = 100_000
MAX_DAYS = 60
RUN_AT = time(16, 30)
INDEXES = ("1306", "2516")
VERDICTS = ("有望", "様子見", "見送り")
MAIN = "tp20_sl10"
# 名前, 利確, 損切り, トレーリング（高値からの下げ）
EXITS = (
    ("tp10_sl5", 0.10, 0.05, None, "+10%で利確・−5%で損切り"),
    ("tp20_sl10", 0.20, 0.10, None, "+20%で利確・−10%で損切り"),
    ("tp30_sl15", 0.30, 0.15, None, "+30%で利確・−15%で損切り"),
    ("tp10", 0.10, None, None, "+10%で利確だけ"),
    ("tp20", 0.20, None, None, "+20%で利確だけ"),
    ("sl10", None, 0.10, None, "−10%で損切りだけ"),
    ("trail10", None, None, 0.10, "高値から−10%で売る"),
    ("trail20", None, None, 0.20, "高値から−20%で売る"),
    ("tp30_trail10", 0.30, None, 0.10, "+30%で利確・高値から−10%で売る"),
    ("hold", None, None, None, f"持ち続ける（{MAX_DAYS}日目の引けで売る）"),
)
LABEL = {k: lb for k, *_x, lb in EXITS}

SCHEMA = """
CREATE TABLE IF NOT EXISTS aifwd (
    key TEXT PRIMARY KEY, day TEXT, time TEXT, known TEXT, symbol TEXT, name TEXT, title TEXT,
    verdict TEXT, score INTEGER, mine INTEGER, url TEXT,
    entry_day TEXT, entry REAL, skip TEXT, ix_entry TEXT, exits TEXT, done INTEGER NOT NULL DEFAULT 0,
    last_day TEXT, last REAL);
CREATE TABLE IF NOT EXISTS aifwd_runs (day TEXT PRIMARY KEY, at TEXT, note TEXT);
"""


def _d(b) -> str:
    return b.start.astimezone(JST).date().isoformat()


def known_at(rec: dict) -> str:
    """判定が分かった時刻（'YYYY-MM-DD HH:MM'）。開示の時刻とAIが読み終わった時刻の遅いほう。"""
    a = f"{rec.get('day', '')} {(rec.get('time') or '00:00')[:5]}"
    b = (rec.get("analyzed_at") or "")[:16]
    return max(a, b)


def entry_index(bars: list, known: str) -> int | None:
    """known の後の最初の寄り（その日の 9:00 が known より後）の足の番号。"""
    for i, b in enumerate(bars):
        if f"{_d(b)} 09:00" > known:
            return i
    return None


def simulate(bars: list, i0: int, tp, sl, trail, max_days: int = MAX_DAYS):
    """i0 の寄りで買ってから、(売った日, 売値, 理由) か、まだ持っていれば None。"""
    e = bars[i0].open
    peak = e
    for k in range(i0, min(len(bars), i0 + max_days)):
        b = bars[k]
        stops = [(e * (1 - sl), "損切り")] if sl else []
        if trail:
            stops.append((peak * (1 - trail), "トレーリング"))
        stop, sw = max(stops) if stops else (None, "")
        tgt = e * (1 + tp) if tp else None
        o = b.open if k > i0 else None             # 買った日の寄りは買い値そのもの
        if stop is not None and o is not None and o <= stop:
            return _d(b), o, sw
        if tgt is not None and o is not None and o >= tgt:
            return _d(b), o, "利確"
        if stop is not None and b.low <= stop:     # 同じ日に両方届いたら損切りが先
            return _d(b), stop, sw
        if tgt is not None and b.high >= tgt:
            return _d(b), tgt, "利確"
        peak = max(peak, b.high)
        if k == i0 + max_days - 1:
            return _d(b), b.close, f"{max_days}日目の引け"
    return None


def _limit(pc: float) -> float:
    from .mine import limit_of
    return limit_of(pc)


def evaluate(rec: dict, bars: list, ix: dict) -> dict:
    """1件の開示の、買い値・売り方ごとの結果。bars は日足（古い順）。ix は {指数: 日足}。"""
    out = dict(entry_day=None, entry=None, skip=None, ix_entry=None, exits={}, done=0, last_day=None, last=None)
    known = known_at(rec)
    i0 = entry_index(bars, known) if bars else None
    if i0 is None:
        out["skip"] = "まだ寄っていない"
        return out
    b0 = bars[i0]
    out.update(entry_day=_d(b0), entry=b0.open, last_day=_d(bars[-1]), last=bars[-1].close)
    if i0 > 0:
        pc = bars[i0 - 1].close
        if b0.open >= pc + _limit(pc) * 0.98:
            out.update(skip="寄りでストップ高（買えない）", done=1)
            return out
    ie = {}
    for s, ib in ix.items():
        m = {_d(b): b for b in ib}
        if out["entry_day"] in m:
            ie[s] = m[out["entry_day"]].open
    out["ix_entry"] = ie
    done = True
    for name, tp, sl, trail, _lb in EXITS:
        r = simulate(bars, i0, tp, sl, trail)
        if r is None:
            done = False
            xd, xp, why = out["last_day"], out["last"], "持っている"
        else:
            xd, xp, why = r
        ret = xp / b0.open - 1 - COST
        h = {}
        for s, ib in ix.items():
            m = {_d(b): b for b in ib}
            if s in ie and xd in m:
                h[s] = ret - (m[xd].close / ie[s] - 1)
        out["exits"][name] = dict(day=xd, px=round(xp, 2), why=why, ret=ret, h1=h.get(INDEXES[0]),
                                  h2=h.get(INDEXES[1]), open=r is None)
    out["done"] = int(done)
    return out


def pick(records: list[dict]) -> list[dict]:
    """AIが判定を付けた開示。同じ銘柄・同じ日の開示は点数の高い1件だけ。"""
    best: dict = {}
    for r in records:
        if r.get("verdict") not in VERDICTS or not r.get("symbol"):
            continue
        k = (r["symbol"], r.get("day"))
        if k not in best or (r.get("score") or 0) > (best[k].get("score") or 0):
            best[k] = r
    return list(best.values())


def _key(r: dict) -> str:
    return f"{r.get('day')}|{r.get('symbol')}"


class AiForward:
    def __init__(self, db_path, data_dir, daily=None, records=None, notify=None, clock=None):
        from .yahoo import fetch_history
        self.db_path = str(db_path)
        self.data_dir = Path(data_dir)
        self.daily = daily or (lambda s: fetch_history(s, 1440))
        self.records = records or self._read_records
        self.notify = notify
        self.clock = clock or (lambda: datetime.now(JST))
        self._ran = None
        self._lock = threading.Lock()
        with self._conn() as c:
            c.executescript(SCHEMA)

    def _conn(self):
        return sqlite3.connect(self.db_path, timeout=10)

    def _read_records(self) -> list[dict]:
        p = self.data_dir / "disclosures.jsonl"
        out = []
        if p.exists():
            for line in p.read_text(encoding="utf-8").splitlines():
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
        return out

    def on_clock(self, now: datetime) -> bool:
        now = now.astimezone(JST)
        if now.weekday() >= 5 or now.time() < RUN_AT or self._ran == now.date():
            return False
        self._ran = now.date()
        with self._conn() as c:
            if c.execute("SELECT 1 FROM aifwd_runs WHERE day=?", (now.date().isoformat(),)).fetchone():
                return False
        threading.Thread(target=self._safe, daemon=True).start()
        return True

    def _safe(self):
        try:
            self.update()
        except Exception:
            log.exception("開示AIのテスト売買の計算でエラーが発生しました")

    def update(self) -> dict:
        """まだ売り終わっていない開示だけ日足を取り直して計算し、今日の分を通知する。"""
        with self._lock:
            today = self.clock().date().isoformat()
            recs = pick(self.records())
            with self._conn() as c:
                c.row_factory = sqlite3.Row
                old = {r["key"]: dict(r) for r in c.execute("SELECT * FROM aifwd")}
            todo = [r for r in recs if not (old.get(_key(r)) or {}).get("done")]
            cache: dict = {}

            def get(s):
                if s not in cache:
                    try:
                        cache[s] = self.daily(s) or []
                    except Exception as e:
                        log.warning("日足を取れませんでした %s: %s", s, e)
                        cache[s] = None
                return cache[s]
            ix = {s: get(s) or [] for s in INDEXES} if todo else {}
            new_buys, new_sells, n = [], [], 0
            for r in todo:
                bars = get(r["symbol"])
                if bars is None:
                    continue
                res = evaluate(r, bars, ix)
                k = _key(r)
                prev = old.get(k) or {}
                pex = json.loads(prev.get("exits") or "{}")
                if r.get("verdict") == "有望" and res["entry_day"] == today and not res["skip"]:
                    new_buys.append((r, res))
                m = res["exits"].get(MAIN)
                if (r.get("verdict") == "有望" and m and not m["open"] and m["day"] == today
                        and (pex.get(MAIN) or {}).get("open", True)):
                    new_sells.append((r, res, m))
                with self._conn() as c:
                    c.execute("INSERT OR REPLACE INTO aifwd VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                              (k, r.get("day"), r.get("time"), known_at(r), r["symbol"], r.get("name"), r.get("title"),
                               r.get("verdict"), r.get("score"), int(bool(r.get("mine"))), r.get("url"),
                               res["entry_day"], res["entry"], res["skip"], json.dumps(res["ix_entry"] or {}),
                               json.dumps(res["exits"], ensure_ascii=False), res["done"], res["last_day"], res["last"]))
                n += 1
            with self._conn() as c:
                c.execute("INSERT OR REPLACE INTO aifwd_runs VALUES (?,?,?)",
                          (today, self.clock().strftime("%H:%M"), f"計算した開示 {n}件"))
            self._say(new_buys, new_sells)
            return dict(n=n, buys=len(new_buys), sells=len(new_sells))

    def _say(self, buys, sells):
        if not self.notify or not (buys or sells):
            return
        lines = []
        for r, res in buys:
            lines.append(f"買い {r['symbol']} {r.get('name') or ''} 寄り {res['entry']:g}円（{r.get('score')}/5）")
        for r, res, m in sells:
            lines.append(f"売り {r['symbol']} {r.get('name') or ''} {m['why']} {m['px']:g}円 "
                         f"{m['ret'] * 100:+.1f}%（{round(m['ret'] * LOT):+,}円）")
        try:
            self.notify("【テスト・買い】開示AI 有望の株（記録だけ）",
                        "\n".join(lines) + f"\n売りは「{LABEL[MAIN]}」の形で表示（ほかの売り方も記録してくらべます）。1銘柄10万円で数えます",
                        None)
        except Exception:
            log.exception("通知を送れませんでした")


def _stat(xs: list[float]) -> dict:
    xs = [x for x in xs if x is not None]
    n = len(xs)
    if not n:
        return dict(n=0, avg=None, t=None, win=None, yen=None)
    m = sum(xs) / n
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1)) if n > 1 else 0
    return dict(n=n, avg=round(m * 100, 2), t=round(m / (sd / math.sqrt(n)), 2) if sd > 0 else None,
                win=round(sum(1 for x in xs if x > 0) / n * 100), yen=round(sum(xs) * LOT))


def portfolio(rs: list[dict]) -> dict:
    """全部を1銘柄10万円ずつ買って持ち続けた場合（売り方「持ち続ける」）。同じお金で TOPIX（1306）を買った場合もくらべる。"""
    xs = [(r, r["exits"].get("hold")) for r in rs if r["exits"].get("hold")]
    if not xs:
        return dict(n=0)
    paid = LOT * len(xs)
    val = sum(LOT * (1 + x["ret"]) for _r, x in xs)
    ixv = [LOT * (1 + x["ret"] - x["h1"]) for _r, x in xs if x.get("h1") is not None]
    ev = sorted([(r["entry_day"], 1) for r, _x in xs] + [(x["day"], -1) for _r, x in xs if not x["open"]],
                key=lambda z: (z[0], -z[1]))
    cur = mx = 0
    for _d, k in ev:
        cur += k
        mx = max(mx, cur)
    best = max(xs, key=lambda z: z[1]["ret"])
    worst = min(xs, key=lambda z: z[1]["ret"])
    return dict(n=len(xs), holding=sum(1 for _r, x in xs if x["open"]), paid=paid, value=round(val),
                pnl=round(val - paid), pct=round((val / paid - 1) * 100, 2),
                topix_pnl=round(sum(ixv) - LOT * len(ixv)) if ixv else None,
                win=round(sum(1 for _r, x in xs if x["ret"] > 0) / len(xs) * 100), max_open=mx, capital=mx * LOT,
                best=dict(symbol=best[0]["symbol"], name=best[0]["name"], ret=round(best[1]["ret"] * 100, 1)),
                worst=dict(symbol=worst[0]["symbol"], name=worst[0]["name"], ret=round(worst[1]["ret"] * 100, 1)))


def summary(conn) -> dict:
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT * FROM aifwd ORDER BY day DESC, time DESC")]
    for r in rows:
        r["exits"] = json.loads(r["exits"] or "{}")
    bought = [r for r in rows if r["entry_day"] and not r["skip"]]
    groups = [("有望", lambda r: r["verdict"] == "有望"), ("有望（5点）", lambda r: r["verdict"] == "有望" and r["score"] == 5),
              ("様子見", lambda r: r["verdict"] == "様子見"), ("見送り", lambda r: r["verdict"] == "見送り")]
    table = []
    for gname, f in groups:
        rs = [r for r in bought if f(r)]
        for name, *_x, lb in EXITS:
            ex = [r["exits"].get(name) for r in rs if r["exits"].get(name)]
            closed = [x for x in ex if not x["open"]]
            table.append(dict(group=gname, exit=name, label=lb, n=len(ex), holding=len(ex) - len(closed),
                              all=_stat([x["ret"] for x in ex]), closed=_stat([x["ret"] for x in closed]),
                              h1=_stat([x["h1"] for x in ex]), h2=_stat([x["h2"] for x in ex])))
    trades = []
    for r in rows:
        if r["verdict"] != "有望":
            continue
        m = r["exits"].get(MAIN) or {}
        trades.append(dict(day=r["day"], time=r["time"], symbol=r["symbol"], name=r["name"], title=r["title"],
                           score=r["score"], entry_day=r["entry_day"], entry=r["entry"], skip=r["skip"],
                           last=r["last"], exit_day=m.get("day"), exit_px=m.get("px"), why=m.get("why"),
                           ret=m.get("ret"), holding=m.get("open")))
    runs = [dict(day=d, at=a, note=n) for d, a, n in conn.execute("SELECT day, at, note FROM aifwd_runs ORDER BY day DESC LIMIT 10")]
    pf = {g: portfolio([r for r in bought if f(r)]) for g, f in groups[:2]}
    return dict(portfolio=pf, fixed_since=FIXED_SINCE, main=MAIN, main_label=LABEL[MAIN], max_days=MAX_DAYS, lot=LOT,
                counts={v: sum(1 for r in rows if r["verdict"] == v) for v in VERDICTS},
                bought=len(bought), table=table, trades=trades, runs=runs)
