"""小型株のVWAP売りを、これからのデータで確かめる（前向きの検証）。売買はしない。記録だけ。

⑥（板の小さな偏りさがし・v4）で残った「時間帯が14:00〜15:20・VWAPからの離れが+1%より上 → 売り・引けまで」を
FIXED_SINCE の日に固定した。あとから変えない。
  - 銘柄：前の20営業日の平均売買代金で 301〜1000位（S3の日足。今日のことは使わない）。1億円より少ない株は外す
  - 14:00〜15:20 に板を順番に見て、今の値段が VWAP の +1% 以上になった最初の時に「売った」と記録する（1銘柄1日1回）
  - 約定が直前60秒に無い・現値でない（特別気配など）・ストップ高の近く は記録しない
  - 売る値段は2通り：その時の値段と、最良買い気配（成行で売るとここ）。引け（15:30）の値段で買い戻す
  - 費用 0.05% と貸株料（年1.15%）を引く。空売りできるか（制度・一般信用の売り）を記録し、できる株だけの成績も出す
  - 相場：グロース250（2516）の同じ時間の上げ下げも記録し、引いた成績も出す
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time as _time
from datetime import datetime, time

from .bars import JST
from .gapfwd import COST, LEND, _book, _f, shortable

log = logging.getLogger(__name__)

FIXED_SINCE = "2026-12-28"
LO, HI = 300, 1000            # 順位（0始まり）301〜1000位
MIN_TV = 1e8
DEV = 0.01
START = time(13, 0)
FROM, UNTIL = time(14, 0), time(15, 20)
CLOSE_AT, CLOSE_UNTIL = time(15, 31), time(15, 50)
INDEX = "2516"
GAP = 0.15                    # 板を1つ読むごとに待つ秒（kabu の情報系は1秒10回まで。売買の分を残す）
RESEARCH = dict(avg=0.834, avg_h=0.867, t=7.02, t_h=7.26)    # ⑥ v4 後半（成行・1回あたり%）
MIN_DAYS = 20
LOT = 100_000                 # 1回あたりの金額（円）。合計の円はこれで数える

SCHEMA = """
CREATE TABLE IF NOT EXISTS vwapfwd_days (
    day TEXT PRIMARY KEY, status TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', basis TEXT, n INTEGER, sweeps INTEGER);
CREATE TABLE IF NOT EXISTS vwapfwd (
    day TEXT NOT NULL, symbol TEXT NOT NULL, name TEXT, rank INTEGER, tv20 REAL, prev REAL, time TEXT,
    vwap REAL, last REAL, bid REAL, ask REAL, ix REAL, shortable INTEGER, close REAL, ix_close REAL,
    PRIMARY KEY (day, symbol));
"""


def universe(data_dir, today: str, progress=lambda m: None) -> tuple[list[tuple[str, int, float]], str]:
    """(銘柄, 順位, 前の20日の平均売買代金) の 301〜1000位と、数えた最後の日。今日より前の日だけを使う。"""
    from .reversal import load_all
    cal, data, _b, _f2 = load_all(data_dir, progress)
    i = len([d for d in cal if d < today])
    if i < 21:
        return [], ""
    ranked = []
    for s, (_o, c, t) in data.items():
        if len(s) != 4:
            continue
        vs = [v for v in t[i - 20:i] if v == v]
        if len(vs) < 15 or not (c[i - 1] == c[i - 1] and c[i - 1] > 0):
            continue
        tv = sum(vs) / len(vs)
        if tv >= MIN_TV:
            ranked.append((tv, s))
    ranked.sort(reverse=True)
    return [(s, r + 1, tv) for r, (tv, s) in enumerate(ranked) if LO <= r < HI], cal[i - 1]


def live_price(b: dict, now: datetime) -> float | None:
    """直前60秒に約定があり、現値（特別気配などではない）のときの値段。"""
    px = _f(b.get("CurrentPrice"))
    st = b.get("CurrentPriceStatus")
    t = str(b.get("CurrentPriceTime") or "")
    if not px or st not in (1, 2, None):
        return None
    try:
        tt = datetime.fromisoformat(t)
        if tt.tzinfo is None:
            tt = tt.replace(tzinfo=JST)
    except ValueError:
        return None
    return px if 0 <= (now - tt).total_seconds() <= 60 else None


def hit(b: dict, now: datetime) -> dict | None:
    """VWAP の +1% 以上で、売買できる状態なら、記録する中身。"""
    from .flow import best_quotes
    from .mine import limit_of
    px, vw, pc = live_price(b, now), _f(b.get("VWAP")), _f(b.get("PreviousClose"))
    if not px or not vw or px < vw * (1 + DEV):
        return None
    if pc and px >= pc + limit_of(pc) * 0.98:      # ストップ高の近く
        return None
    ask, _q, bid = best_quotes(b)
    return dict(last=px, vwap=vw, bid=bid, ask=ask, prev=pc)


class VwapForward:
    """candle を動かしている間、1日1回だけ別スレッドで記録する。"""

    def __init__(self, db_path, client, data_dir, sleep=_time.sleep, clock=None, uni=None, notify=None):
        self.db_path = str(db_path)
        self.client = client
        self.data_dir = data_dir
        self.sleep = sleep
        self.clock = clock or (lambda: datetime.now(JST))
        self.uni = uni or (lambda today: universe(self.data_dir, today))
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

    def on_clock(self, now: datetime) -> bool:
        now = now.astimezone(JST)
        if now.weekday() >= 5 or now.time() < START or now.time() > CLOSE_UNTIL or self._day == now.date():
            return False
        self._day = now.date()
        with self._conn() as c:
            row = c.execute("SELECT status FROM vwapfwd_days WHERE day=?", (now.date().isoformat(),)).fetchone()
        if row and row[0] in ("done", "missed"):
            return False
        threading.Thread(target=self._safe_run, daemon=True).start()
        return True

    def _safe_run(self):
        try:
            self.run_day()
        except Exception as e:
            log.exception("VWAP売りの前向きの検証でエラーが発生しました")
            self._set_day(self.clock().date().isoformat(), "error", f"エラー：{e}")

    def _set_day(self, day, status, note="", basis=None, n=None, sweeps=None):
        with self._conn() as c:
            c.execute("INSERT INTO vwapfwd_days (day,status,note,basis,n,sweeps) VALUES (?,?,?,?,?,?) ON CONFLICT(day) "
                      "DO UPDATE SET status=excluded.status, note=excluded.note, basis=COALESCE(excluded.basis,basis), "
                      "n=COALESCE(excluded.n,n), sweeps=COALESCE(excluded.sweeps,sweeps)",
                      (day, status, note, basis, n, sweeps))

    def _wait_until(self, t: time):
        while self.clock().time() < t:
            self.sleep(5)

    def run_day(self):
        now = self.clock()
        day = now.date().isoformat()
        if now.time() > UNTIL:
            with self._conn() as c:
                have = c.execute("SELECT COUNT(*) FROM vwapfwd WHERE day=?", (day,)).fetchone()[0]
            if not have:
                self._set_day(day, "missed", "14:00〜15:20 に candle が動いていなかったので記録できませんでした")
                return
        else:
            self._set_day(day, "picking", "銘柄を選んでいます（S3の日足を読んでいます）")
            syms, basis = self.uni(day)
            if not syms:
                self._set_day(day, "error", "銘柄を選べませんでした（S3の日足が読めない）")
                return
            self._set_day(day, "watching", f"301〜1000位 {len(syms)}銘柄（{basis}までの20日の売買代金）", basis, len(syms))
            self.watch(day, syms)
        self._wait_until(CLOSE_AT)
        self.record_close(day)

    def watch(self, day: str, syms: list):
        self._wait_until(FROM)
        with self._conn() as c:
            done = {r[0] for r in c.execute("SELECT symbol FROM vwapfwd WHERE day=?", (day,))}
        sweeps = 0
        while self.clock().time() < UNTIL:
            cl = self.client()
            if cl is None:
                self.sleep(30)
                continue
            try:
                ix = live_price(cl.board(INDEX), self.clock())
            except Exception:
                ix = None
            for s in list(done):                  # 持っている株の今の値段（管理画面用）
                try:
                    px = _f(cl.board(s).get("CurrentPrice"))
                except Exception:
                    px = None
                if px:
                    self.prices[s] = px
                self.sleep(GAP)
            for s, rank, tv in syms:
                if s in done:
                    continue
                if self.clock().time() >= UNTIL:
                    break
                try:
                    b = cl.board(s)
                except Exception as e:
                    log.info("板を取れませんでした %s: %s", s, e)
                    self.sleep(GAP)
                    continue
                self.sleep(GAP)
                now = self.clock()
                h = hit(b, now)
                if not h:
                    continue
                try:
                    info = cl.symbol_info(s)
                except Exception:
                    info = {}
                done.add(s)
                self.prices[s] = h["last"]
                sk = shortable(info)
                self._say(f"【テスト・空売り】VWAP売り {s} {b.get('SymbolName') or ''}（記録だけ）",
                          f"{now:%H:%M} {h['bid'] or h['last']}円で売り（VWAP {h['vwap']}円の"
                          f"+{(h['last'] / h['vwap'] - 1) * 100:.1f}%）{'' if sk == 1 else '・空売りできない株' if sk == 0 else ''}"
                          "\n引け（15:30）で買い戻します。10万円で数えます。")
                with self._conn() as c:
                    c.execute("INSERT OR IGNORE INTO vwapfwd (day,symbol,name,rank,tv20,prev,time,vwap,last,bid,ask,ix,"
                              "shortable) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                              (day, s, b.get("SymbolName") or "", rank, tv, h["prev"], now.strftime("%H:%M:%S"),
                               h["vwap"], h["last"], h["bid"], h["ask"], ix, sk))
            sweeps += 1
            self._set_day(day, "watching", f"301〜1000位 {len(syms)}銘柄を見ています（{sweeps}周・記録 {len(done)}件）",
                          sweeps=sweeps)
        self._set_day(day, "holding", f"301〜1000位 {len(syms)}銘柄を {sweeps}周見た・記録 {len(done)}件。引け待ち",
                      sweeps=sweeps)

    def record_close(self, day: str):
        with self._conn() as c:
            syms = [r[0] for r in c.execute("SELECT symbol FROM vwapfwd WHERE day=? AND close IS NULL", (day,))]
        cl = self.client()
        ixc = None
        while cl is not None:
            got = []
            for s in syms + ([INDEX] if ixc is None else []):
                try:
                    b = cl.board(s)
                except Exception:
                    continue
                self.sleep(GAP)
                t = str(b.get("CurrentPriceTime") or "")
                px = _f(b.get("CurrentPrice"))
                if px and (t[11:16] >= "15:25" or self.clock().time() >= time(15, 45)):
                    if s == INDEX:
                        ixc = px
                    else:
                        got.append((px, day, s))
            with self._conn() as c:
                c.executemany("UPDATE vwapfwd SET close=? WHERE day=? AND symbol=?", got)
                if ixc:
                    c.execute("UPDATE vwapfwd SET ix_close=? WHERE day=?", (ixc, day))
            syms = [s for s in syms if s not in {g[2] for g in got}]
            if (not syms and ixc) or self.clock().time() >= CLOSE_UNTIL:
                break
            self.sleep(60)
        with self._conn() as c:
            n = c.execute("SELECT COUNT(*) FROM vwapfwd WHERE day=?", (day,)).fetchone()[0]
        self._set_day(day, "done" if not syms else "incomplete",
                      f"記録 {n}件" + ("" if not syms else f"・引けの値段が取れなかった銘柄 {len(syms)}件"))
        with self._conn() as c:
            rs = c.execute("SELECT symbol,name,bid,last,close FROM vwapfwd WHERE day=? AND close IS NOT NULL ORDER BY time",
                           (day,)).fetchall()
        ys = [(s, nm, round(_ret(b or l, cl) * LOT)) for s, nm, b, l, cl in rs if _ret(b or l, cl) is not None]
        if ys:
            tot = sum(y for *_x, y in ys)
            self._say(f"【テスト・空売り】VWAP売りの結果 {tot:+,}円（{sum(1 for *_x, y in ys if y > 0)}勝{sum(1 for *_x, y in ys if y <= 0)}敗）",
                      "\n".join(f"{s} {nm or ''} {y:+,}円" for s, nm, y in ys[:40]) + "\n1銘柄10万円・費用と貸株料を引いて")


def _ret(entry, close, ix=None, ixc=None):
    if not entry or not close:
        return None
    r = -(close / entry - 1) - COST - LEND
    if ix is not None:
        if not ix or not ixc:
            return None
        r += ixc / ix - 1
    return r


def summary(conn) -> dict:
    conn.executescript(SCHEMA)
    days = conn.execute("SELECT day,status,note,basis,n,sweeps FROM vwapfwd_days ORDER BY day").fetchall()
    rows = conn.execute("SELECT day,symbol,name,rank,time,vwap,last,bid,ask,ix,shortable,close,ix_close "
                        "FROM vwapfwd ORDER BY day, time").fetchall()
    by: dict = {}
    for r in rows:
        by.setdefault(r[0], []).append(r)
    books = {k: [] for k in ("last", "bid", "s_bid", "s_bid_h")}
    per_day = []
    for d, st, note, basis, n, sw in days:
        rs = [r for r in by.get(d, []) if r[11]]
        sh = [r for r in rs if r[10] == 1]
        if rs:
            books["last"].append([v for v in (_ret(r[6], r[11]) for r in rs) if v is not None])
            books["bid"].append([v for v in (_ret(r[7], r[11]) for r in rs) if v is not None])
            books["s_bid"].append([v for v in (_ret(r[7], r[11]) for r in sh) if v is not None])
            books["s_bid_h"].append([v for v in (_ret(r[7], r[11], r[9], r[12]) for r in sh) if v is not None])
        x = books["s_bid"][-1] if rs else []
        per_day.append(dict(day=d, status=st, note=note, n=len(rs), ns=len(sh), yen=round(sum(x) * LOT) if x else None,
                            avg=round(sum(x) / len(x) * 100, 3) if x else None))
    res = {k: _book(v) for k, v in books.items()}
    for k, v in books.items():
        res[k]["yen"] = round(sum(sum(x) for x in v) * LOT)
    nd = res["s_bid"].get("days", 0)
    if nd < MIN_DAYS:
        verdict = f"まだ {nd}日。{MIN_DAYS}日（約1か月）たまるまで判断しない"
    else:
        a = res["s_bid_h"].get("avg") or 0
        verdict = (f"空売りできる株・最良買い気配で売って、相場を引いて 1回 {a:+.3f}%。" +
                   ("研究（+0.87%）に近い。本物の可能性が高い" if a >= 0.4 else
                    "プラスだが研究より小さい" if a > 0 else "マイナス。研究の結果は再現していない"))
    return dict(title="これからのデータで確かめる（小型株のVWAP売り）", fixed_since=FIXED_SINCE, research=RESEARCH, lot=LOT,
                verdict=verdict, books=res, days=list(reversed(per_day)),
                trades=[dict(day=r[0], symbol=r[1], name=r[2], rank=r[3], time=r[4], vwap=r[5], last=r[6], bid=r[7],
                             shortable=r[10], close=r[11], ret_bid=_ret(r[7], r[11]),
                             yen=round(_ret(r[7], r[11]) * LOT) if _ret(r[7], r[11]) is not None else None,
                             ret_h=_ret(r[7], r[11], r[9], r[12]))
                        for r in reversed(rows[-500:])])
