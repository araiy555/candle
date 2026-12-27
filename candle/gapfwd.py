"""窓売りを、これからのデータで確かめる（前向きの検証）。売買はしない。記録だけ。

⑤（窓売りを分足で確かめる）と同じ条件を、FIXED_SINCE の日に固定した。あとから変えない。
  - 前の日に日経（1321）が下げた日だけ（前の日の終値 < その前の日の終値）
  - 9:00〜9:05 に kabu の値上がり率ランキングに出た株を集め、9:05 の時点で寄っている株から、
    寄りの窓（寄り値 ÷ 前の日の終値 − 1）の大きい順に 10 銘柄
  - 前の日の終値が300円より安い株・寄りでストップ高の株・前の20日の平均売買代金が3億円より少ない株は外す
  - 9:05 すぎの値段で売り、引け（15:30）の値段で買い戻す。費用 0.05% と貸株料（年1.15%）を引く
  - 売る値段は2通り記録する：その時の値段（⑤と同じ）と、最良買い気配（実際に成行で売ると、ここで売れる）。
    2つの差が、寄りのあとのスプレッドの費用
  - 空売りできるか：kabu の銘柄情報（制度信用・一般信用の売り）で記録し、「空売りできる株だけ」の10銘柄も出す
"""
from __future__ import annotations

import logging
import math
import sqlite3
import threading
import time as _time
from datetime import datetime, time

from .bars import JST

log = logging.getLogger(__name__)

FIXED_SINCE = "2026-12-26"
N = 10
MIN_PX = 300
MIN_TV = 3e8
COST = 0.05 / 100
LEND = 1.15 / 100 / 365 * 7 / 5
START = time(8, 55)
COLLECT_FROM, PICK_AT = time(9, 0), time(9, 5)
CLOSE_AT, CLOSE_UNTIL = time(15, 31), time(15, 50)
RESEARCH = dict(all=0.697, short=0.579, t_all=3.27, t_short=2.9)   # ⑤の後半・寄りから3分後（1回あたり%）
MIN_DAYS = 30

SCHEMA = """
CREATE TABLE IF NOT EXISTS gapfwd_days (
    day TEXT PRIMARY KEY, status TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', nk1 REAL, nk2 REAL);
CREATE TABLE IF NOT EXISTS gapfwd (
    day TEXT NOT NULL, symbol TEXT NOT NULL, name TEXT, prev REAL, open REAL, open_time TEXT, gap REAL,
    tv20 REAL, shortable INTEGER, unit INTEGER, entry_time TEXT, entry_last REAL, entry_bid REAL, close REAL,
    PRIMARY KEY (day, symbol));
"""


def _f(x):
    try:
        v = float(x)
        return v if v == v and v > 0 else None
    except (TypeError, ValueError):
        return None


def nikkei_down(daily, today) -> tuple[bool | None, float | None, float | None]:
    """前の日に日経が下げたか。daily：1321 の日足（Bar）。今日より前に終わった足だけを使う。"""
    done = [b for b in daily if b.start.astimezone(JST).date() < today and _f(b.close)]
    if len(done) < 2:
        return None, None, None
    c2, c1 = done[-2].close, done[-1].close
    return c1 < c2, c1, c2


def avg_tv(daily, today, n=20):
    done = [b for b in daily if b.start.astimezone(JST).date() < today and _f(b.close) and b.volume]
    xs = [b.close * b.volume for b in done[-n:]]
    return sum(xs) / len(xs) if len(xs) >= 10 else None


def shortable(info: dict):
    """kabu の銘柄情報から空売りできるか。制度信用の売り（MarginSell）か一般信用の売り（KCMarginSell）。"""
    vals = [info.get(k) for k in ("MarginSell", "KCMarginSell") if k in info]
    if not vals:
        return None
    return int(any(bool(v) for v in vals))


def pick(cands: list[dict]) -> list[dict]:
    """候補（寄っている株）から条件に合うものを窓の大きい順に並べる。"""
    from .mine import limit_of
    out = []
    for c in cands:
        pc, op = _f(c.get("prev")), _f(c.get("open"))
        if not pc or not op or pc < MIN_PX:
            continue
        if op >= pc + limit_of(pc) * 0.98:          # 寄りでストップ高
            continue
        if (c.get("tv20") or 0) < MIN_TV:
            continue
        out.append(dict(c, gap=op / pc - 1))
    out.sort(key=lambda x: -x["gap"])
    return out


class GapForward:
    """candle を動かしている間、1日1回だけ別スレッドで記録する。client() は kabu の窓口（無ければ None）。"""

    def __init__(self, db_path, client, daily=None, sleep=_time.sleep, clock=None, exchange="T", notify=None):
        from .yahoo import fetch_history
        self.db_path = str(db_path)
        self.client = client
        self.daily = daily or (lambda s: fetch_history(s, 1440))
        self.sleep = sleep
        self.clock = clock or (lambda: datetime.now(JST))
        self.exchange = exchange
        self._day = None
        self.prices: dict = {}                     # 持っている株の今の値段（管理画面の含み損益用）
        self.notify = notify
        with self._conn() as c:
            c.executescript(SCHEMA)

    def _conn(self):
        return sqlite3.connect(self.db_path, timeout=10)

    def _say(self, title, body):
        if self.notify:
            try:
                self.notify(title, body, None)
            except Exception:
                log.exception("通知を送れませんでした")

    def _hold_until(self, day: str, t: time):
        """引けまで待つ間、持っている株の今の値段を1分ごとに読む。"""
        while self.clock().time() < t:
            cl = self.client()
            if cl is not None:
                with self._conn() as c:
                    syms = [r[0] for r in c.execute("SELECT symbol FROM gapfwd WHERE day=?", (day,))]
                for s in syms:
                    try:
                        px = _f(cl.board(s).get("CurrentPrice"))
                    except Exception:
                        px = None
                    if px:
                        self.prices[s] = px
                    self.sleep(0.2)
            self.sleep(60)

    def on_clock(self, now: datetime) -> bool:
        now = now.astimezone(JST)
        if now.weekday() >= 5 or now.time() < START or now.time() > CLOSE_UNTIL or self._day == now.date():
            return False
        self._day = now.date()
        with self._conn() as c:
            row = c.execute("SELECT status FROM gapfwd_days WHERE day=?", (now.date().isoformat(),)).fetchone()
        if row and row[0] in ("done", "skip"):
            return False
        threading.Thread(target=self._safe_run, daemon=True).start()
        return True

    def _safe_run(self):
        try:
            self.run_day()
        except Exception:
            log.exception("窓売りの前向きの検証でエラーが発生しました")

    def _set_day(self, day, status, note="", nk1=None, nk2=None):
        with self._conn() as c:
            c.execute("INSERT INTO gapfwd_days (day,status,note,nk1,nk2) VALUES (?,?,?,?,?) ON CONFLICT(day) DO UPDATE "
                      "SET status=excluded.status, note=excluded.note, nk1=COALESCE(excluded.nk1,nk1), "
                      "nk2=COALESCE(excluded.nk2,nk2)", (day, status, note, nk1, nk2))

    def _wait_until(self, t: time):
        while self.clock().time() < t:
            self.sleep(5)

    def run_day(self):
        now = self.clock()
        day = now.date().isoformat()
        down, c1, c2 = nikkei_down(self.daily("1321"), now.date())
        if down is None:
            self._set_day(day, "error", "日経（1321）の日足が取れませんでした")
            return
        if not down:
            self._set_day(day, "skip", "前の日に日経が上げたので休み", c1, c2)
            self._say("【テスト・空売り】窓売りは今日は休み", "前の日に日経が上げたので、今日は売りません")
            return
        with self._conn() as c:
            have = c.execute("SELECT COUNT(*) FROM gapfwd WHERE day=?", (day,)).fetchone()[0]
        if not have:
            if now.time() > time(9, 30):
                self._set_day(day, "missed", "9:05 に candle が動いていなかったので記録できませんでした", c1, c2)
                return
            self._set_day(day, "picking", "", c1, c2)
            self.collect_and_pick(day)
        self._hold_until(day, CLOSE_AT)
        self.record_close(day)

    def collect_and_pick(self, day: str):
        cl = self.client()
        if cl is None:
            self._set_day(day, "error", "kabuステーションにつながっていませんでした")
            return
        self._wait_until(COLLECT_FROM)
        seen: dict = {}
        while True:
            try:
                for r in cl.ranking(1, self.exchange) or []:
                    s = str(r.get("Symbol") or "")
                    if s and s not in seen:
                        seen[s] = r.get("SymbolName") or ""
            except Exception as e:
                log.info("値上がり率ランキングを取れませんでした: %s", e)
            if self.clock().time() >= PICK_AT:
                break
            self.sleep(20)
        cands = []
        today = self.clock().date()
        for s, name in seen.items():
            try:
                b = cl.board(s)
            except Exception as e:
                log.info("板を取れませんでした %s: %s", s, e)
                continue
            op, pc = _f(b.get("OpeningPrice")), _f(b.get("PreviousClose"))
            if not op or not pc or pc < MIN_PX:
                continue
            cands.append(dict(symbol=s, name=name, prev=pc, open=op, open_time=str(b.get("OpeningPriceTime") or ""),
                              board=b))
        # 窓の大きいものから、売買代金と空売りを確かめる（全部は見ない：上位 3*N まで）
        rough = sorted(cands, key=lambda c: -(c["open"] / c["prev"]))
        checked = []
        for c in rough:
            if len([x for x in checked if (x.get("tv20") or 0) >= MIN_TV]) >= 3 * N:
                break
            try:
                c["tv20"] = avg_tv(self.daily(c["symbol"]), today)
            except Exception as e:
                log.info("日足を取れませんでした %s: %s", c["symbol"], e)
                c["tv20"] = None
            checked.append(c)
        rows = pick(checked)
        from .flow import best_quotes
        out = []
        for c in rows:
            try:
                info = cl.symbol_info(c["symbol"])
            except Exception:
                info = {}
            try:
                b = cl.board(c["symbol"])             # 売る値段は、選び終わった今の値段
            except Exception:
                b = c["board"]
            _a, _q, bid = best_quotes(b)
            unit = info.get("TradingUnit")
            out.append((day, c["symbol"], c["name"], c["prev"], c["open"], c["open_time"], c["gap"], c["tv20"],
                        shortable(info), int(unit) if unit else None, self.clock().strftime("%H:%M:%S"),
                        _f(b.get("CurrentPrice")), bid))
        with self._conn() as cn:
            cn.executemany("INSERT OR REPLACE INTO gapfwd (day,symbol,name,prev,open,open_time,gap,tv20,shortable,unit,"
                           "entry_time,entry_last,entry_bid) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", out)
        self._set_day(day, "holding", f"候補 {len(seen)}銘柄・条件に合った {len(out)}銘柄")
        lines = [f"{o[1]} {o[2] or ''} 窓+{o[6] * 100:.1f}% {o[12] or o[11] or '-'}円で売り"
                 f"{'' if o[8] == 1 else '（空売りできない）' if o[8] == 0 else ''}" for o in out[:N]]
        self._say(f"【テスト・空売り】窓売り {min(len(out), N)}銘柄を売りました（記録だけ）",
                  "\n".join(lines) + "\n引け（15:30）で買い戻します。1銘柄10万円で数えます。" if lines else "条件に合う株がありませんでした")

    def record_close(self, day: str):
        with self._conn() as c:
            syms = [r[0] for r in c.execute("SELECT symbol FROM gapfwd WHERE day=? AND close IS NULL", (day,))]
        cl = self.client()
        while syms and cl is not None:
            got = []
            for s in syms:
                try:
                    b = cl.board(s)
                except Exception:
                    continue
                t = str(b.get("CurrentPriceTime") or "")
                px = _f(b.get("CurrentPrice"))
                if px and (t[11:16] >= "15:25" or self.clock().time() >= time(15, 45)):
                    got.append((px, day, s))
            with self._conn() as c:
                c.executemany("UPDATE gapfwd SET close=? WHERE day=? AND symbol=?", got)
            syms = [s for s in syms if s not in {g[2] for g in got}]
            if not syms or self.clock().time() >= CLOSE_UNTIL:
                break
            self.sleep(60)
        self._set_day(day, "done" if not syms else "incomplete",
                      "" if not syms else f"引けの値段が取れなかった銘柄 {len(syms)}件")
        self._say_result(day)

    def _say_result(self, day):
        with self._conn() as c:
            rs = c.execute("SELECT symbol,name,entry_bid,entry_last,close FROM gapfwd WHERE day=? AND close IS NOT NULL "
                           "ORDER BY gap DESC LIMIT ?", (day, N)).fetchall()
        if not rs:
            return
        ys = [(s, nm, round(_ret(b or l, cl) * 100_000)) for s, nm, b, l, cl in rs if _ret(b or l, cl) is not None]
        tot = sum(y for *_x, y in ys)
        self._say(f"【テスト・空売り】窓売りの結果 {tot:+,}円（{sum(1 for *_x, y in ys if y > 0)}勝{sum(1 for *_x, y in ys if y <= 0)}敗）",
                  "\n".join(f"{s} {nm or ''} {y:+,}円" for s, nm, y in ys) + "\n1銘柄10万円・費用と貸株料を引いて")


def _ret(entry, close):
    if not entry or not close:
        return None
    return -(close / entry - 1) - COST - LEND


def _book(per_day: list[list[float]]) -> dict:
    days = [x for x in per_day if x]
    allx = [v for x in days for v in x]
    if not allx:
        return dict(days=0, trades=0)
    dm = [sum(x) / len(x) for x in days]
    n = len(dm)
    m = sum(dm) / n
    sd = math.sqrt(sum((v - m) ** 2 for v in dm) / (n - 1)) if n > 1 else 0
    return dict(days=n, trades=len(allx), win=round(sum(1 for v in allx if v > 0) / len(allx) * 100, 1),
                avg=round(sum(allx) / len(allx) * 100, 3), t=round(m / (sd / math.sqrt(n)), 2) if sd and n >= 5 else None,
                yen=round(sum(dm) * 1_000_000))


def summary(conn) -> dict:
    conn.executescript(SCHEMA)
    days = conn.execute("SELECT day,status,note,nk1,nk2 FROM gapfwd_days ORDER BY day").fetchall()
    rows = conn.execute("SELECT day,symbol,name,prev,open,gap,shortable,unit,entry_time,entry_last,entry_bid,close "
                        "FROM gapfwd ORDER BY day, gap DESC").fetchall()
    by: dict = {}
    for r in rows:
        by.setdefault(r[0], []).append(r)
    books = {k: [] for k in ("last", "bid", "s_last", "s_bid")}
    per_day = []
    for d, st, note, _a, _b in days:
        rs = [r for r in by.get(d, []) if r[11]]
        top = rs[:N]
        stop = [r for r in rs if r[6] == 1][:N]
        if st == "done" or rs:
            books["last"].append([v for v in (_ret(r[9], r[11]) for r in top) if v is not None])
            books["bid"].append([v for v in (_ret(r[10], r[11]) for r in top) if v is not None])
            books["s_last"].append([v for v in (_ret(r[9], r[11]) for r in stop) if v is not None])
            books["s_bid"].append([v for v in (_ret(r[10], r[11]) for r in stop) if v is not None])
        x = books["last"][-1] if (st == "done" or rs) else []
        per_day.append(dict(day=d, status=st, note=note, n=len(top), avg=round(sum(x) / len(x) * 100, 3) if x else None))
    res = {k: _book(v) for k, v in books.items()}
    n = res["last"].get("days", 0)
    if n < MIN_DAYS:
        verdict = f"まだ {n}日。{MIN_DAYS}日たまるまで判断しない（日経が下げた日だけなので、だいたい3か月）"
    else:
        a = res["s_bid"].get("avg") or 0
        verdict = (f"空売りできる株・最良買い気配で売っても 1回 {a:+.3f}%。" +
                   ("研究（+0.58%）に近い。本物の可能性が高い" if a >= 0.3 else
                    "プラスだが研究より小さい" if a > 0 else "マイナス。研究の結果は再現していない"))
    return dict(title="これからのデータで確かめる（窓売り）", fixed_since=FIXED_SINCE, research=RESEARCH, verdict=verdict,
                books=res, days=list(reversed(per_day)),
                trades=[dict(day=r[0], symbol=r[1], name=r[2], prev=r[3], open=r[4], gap=r[5], shortable=r[6], unit=r[7],
                             time=r[8], last=r[9], bid=r[10], close=r[11], ret=_ret(r[9], r[11]), ret_bid=_ret(r[10], r[11]))
                        for r in reversed(rows[-300:])])
