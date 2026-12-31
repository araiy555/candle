"""窓売り（窓+3%版）のテスト売買。お金は動かさない。記録と通知だけ。

⑤（窓売りを分足で確かめる）の「本番でそのまま動かせる版・窓 +3%以上・5%下がったら買い戻す」を
FIXED_SINCE の日に固定した。あとから変えない。
  - 前の日に日経（1321）が下げた日だけ
  - 銘柄：前の20日の平均売買代金が3億円以上（S3の日足・今日より前の日だけ）・前の日の終値が300円以上・
    寄りでストップ高でない・空売りできる（S3の信用残で、今日より前に分かっていた最新の週に信用売り残がある。
    信用残のデータが無い株は、kabu の銘柄情報で制度信用か一般信用の売りができる株）
  - 前場（11:30 まで）に窓 +3%以上（寄り値 ÷ 前の日の終値 − 1）で寄った株を、寄った時刻の順
    （同じ1分なら窓の大きい順）に上から最大20銘柄
  - その20銘柄のうち、今の値段が寄り値の +3%以上になった株を売る（最良買い気配で成行で売ったとする）
  - 売った値段から 5%下がったら、その値段の指値で買い戻す。下がらなければ引け（15:30）で買い戻す。損切りなし
  - 15:25 からは引けの板寄せなので、そこからは売らない・利確もしない
  - 直前60秒に約定が無い時（特別気配など）は、売らない・利確もしない
  - 費用 0.05%（手数料。スプレッドは最良気配で売るので、もう払っている）と貸株料（年1.15%）を引く。
    研究と同じ数え方（その時の値段・費用0.15%）も出す。成行で買い戻した場合（その時の最良売り気配）も出す
  - 相場（1306・2516）の同じ時間の上げ下げも記録し、引いた成績も出す
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time as _time
from datetime import datetime, time

from .bars import JST
from .gapfwd import LEND, _book, _f, nikkei_down, shortable

log = logging.getLogger(__name__)

FIXED_SINCE = "2026-12-29"
N = 20
GAP_MIN = 0.03
UP = 0.03
TP = 0.05
MIN_PX = 300
MIN_TV = 3e8
COST = 0.05 / 100
COST_R = 0.15 / 100            # 研究と同じ数え方（その時の値段で売った・費用0.15%）
LOT = 50_000                   # 1銘柄 5万円
START = time(8, 30)            # 銘柄の下ごしらえ（S3の日足と信用残を読む）
OPEN_FROM, OPEN_LAST = time(9, 0), time(11, 30)
ENTRY_LAST = time(15, 25)      # 15:25 からは引けの板寄せ
CLOSE_AT, CLOSE_UNTIL = time(15, 31), time(15, 50)
INDEXES = ("1306", "2516")
GAP = 0.2                      # 板を1つ読むごとに待つ秒（kabu の情報系は1秒10回まで。ほかの記録の分を残す）
SWEEP = 40                     # 1周で、まだ寄っていない株をいくつ見るか
RANK_EVERY = 20                # 値上がり率ランキングを何秒ごとに読むか（寄った株を早く見つけるため）
RANK_DIVS = ("TP", "TS", "TG")
RESEARCH = dict(avg=0.319, t=2.22, avg_h=0.283, t_h=1.99, avg1=0.426, t1=2.71)   # ⑤ 費用0.15%・後半（avg1/t1 は前半）
MIN_DAYS = 30

SCHEMA = """
CREATE TABLE IF NOT EXISTS gap3fwd_days (
    day TEXT PRIMARY KEY, status TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', nk1 REAL, nk2 REAL,
    basis TEXT, n_uni INTEGER);
CREATE TABLE IF NOT EXISTS gap3fwd (
    day TEXT NOT NULL, symbol TEXT NOT NULL, name TEXT, prev REAL, open REAL, open_time TEXT, gap REAL, tv20 REAL,
    s3short INTEGER, kshort INTEGER, found TEXT,
    entry_time TEXT, entry_last REAL, entry_bid REAL, e1 REAL, e2 REAL,
    exit_time TEXT, exit_kind TEXT, exit_px REAL, exit_ask REAL, x1 REAL, x2 REAL, close REAL,
    PRIMARY KEY (day, symbol));
"""


def _hm(s: str) -> str:
    """'2026-12-29T09:00:00+09:00' のような時刻から 'HH:MM:SS'。"""
    s = str(s or "")
    return s[11:19] if len(s) >= 19 and s[10] in "T " else s[:8]


def order_key(r) -> tuple:
    """寄った時刻の順（同じ1分なら窓の大きい順）。r は (open_time, gap)。"""
    return (_hm(r[0])[:5], -(r[1] or 0))


def live_price(b: dict, now: datetime) -> float | None:
    from .vwapfwd import live_price as lp
    return lp(b, now)


def universe(data_dir, today: str, progress=lambda m: None) -> tuple[dict, str]:
    """{銘柄: (前の20日の平均売買代金, S3の信用残で空売りできたか True/False/None)} と、数えた最後の日。"""
    from .fundamental import _avg_tv
    from .gapmin import short_table, shortable as s3s
    from .reversal import load_all
    cal, data, _b, _f2 = load_all(data_dir, progress)
    i = len([d for d in cal if d < today])
    if i < 22:
        return {}, ""
    tvs = {}
    for s, (_o, _c, t) in data.items():
        tv = _avg_tv(t, i - 1)                       # ⑤と同じ数え方
        if tv and tv >= MIN_TV:
            tvs[s] = tv
    tab = short_table(data_dir, tvs)
    out = {}
    for s, tv in tvs.items():
        ok = s3s(tab, s, today) if tab.get(s) else None
        if ok is False:
            continue
        out[s] = (tv, ok)
    return out, cal[i - 1]


def _ret(entry, px, cost=COST, i0=None, i1=None):
    if not entry or not px:
        return None
    r = -(px / entry - 1) - cost - LEND
    if i0 is not None or i1 is not None:
        if not i0 or not i1:
            return None
        r += i1 / i0 - 1
    return r


def exit_px(r: dict):
    """買い戻した値段：利確（指値）か引け。"""
    return r.get("exit_px") if r.get("exit_kind") == "tp" else r.get("close")


class Gap3Forward:
    """candle を動かしている間、1日1回だけ別スレッドで動く。client() は kabu の窓口（無ければ None）。"""

    def __init__(self, db_path, client, data_dir, daily=None, sleep=_time.sleep, clock=None, uni=None, notify=None,
                 live=None):
        from .yahoo import fetch_history
        self.db_path = str(db_path)
        self.client = client
        self.data_dir = data_dir
        self.daily = daily or (lambda s: fetch_history(s, 1440))
        self.sleep = sleep
        self.clock = clock or (lambda: datetime.now(JST))
        self.uni = uni or (lambda today: universe(self.data_dir, today))
        self._day = None
        self.prices: dict = {}                     # 持っている株の今の値段（管理画面の含み損益用）
        self.notify = notify
        self.live = live               # 本番の空売り（liveshort.LiveShort）。同じ判断で本物の注文を出す
        with self._conn() as c:
            c.executescript(SCHEMA)

    def _conn(self):
        return sqlite3.connect(self.db_path, timeout=10)

    def _say(self, title, body, symbol=None):
        if self.notify:
            try:
                self.notify(title, body, symbol)
            except Exception:
                log.exception("通知を送れませんでした")

    def on_clock(self, now: datetime) -> bool:
        now = now.astimezone(JST)
        if now.weekday() >= 5 or now.time() < START or now.time() > CLOSE_UNTIL or self._day == now.date():
            return False
        self._day = now.date()
        with self._conn() as c:
            row = c.execute("SELECT status FROM gap3fwd_days WHERE day=?", (now.date().isoformat(),)).fetchone()
        if row and row[0] in ("done", "skip", "missed", "incomplete"):
            return False
        threading.Thread(target=self._safe_run, daemon=True).start()
        return True

    def _safe_run(self):
        try:
            self.run_day()
        except Exception as e:
            log.exception("窓売り（窓+3%版）のテスト売買でエラーが発生しました")
            self._set_day(self.clock().date().isoformat(), "error", f"エラー：{e}")

    def _set_day(self, day, status, note="", nk1=None, nk2=None, basis=None, n_uni=None):
        with self._conn() as c:
            c.execute("INSERT INTO gap3fwd_days (day,status,note,nk1,nk2,basis,n_uni) VALUES (?,?,?,?,?,?,?) "
                      "ON CONFLICT(day) DO UPDATE SET status=excluded.status, note=excluded.note, "
                      "nk1=COALESCE(excluded.nk1,nk1), nk2=COALESCE(excluded.nk2,nk2), "
                      "basis=COALESCE(excluded.basis,basis), n_uni=COALESCE(excluded.n_uni,n_uni)",
                      (day, status, note, nk1, nk2, basis, n_uni))

    def _wait_until(self, t: time):
        while self.clock().time() < t:
            self.sleep(5)

    def _rows(self, day) -> list[dict]:
        with self._conn() as c:
            c.row_factory = sqlite3.Row
            return [dict(r) for r in c.execute("SELECT * FROM gap3fwd WHERE day=?", (day,))]

    # --- 1日の流れ ---------------------------------------------------------------
    def run_day(self):
        now = self.clock()
        day = now.date().isoformat()
        down, c1, c2 = nikkei_down(self.daily("1321"), now.date())
        if down is None:
            self._set_day(day, "error", "日経（1321）の日足が取れませんでした")
            return
        if not down:
            self._set_day(day, "skip", "前の日に日経が上げたので休み", c1, c2)
            self._say("【テスト・空売り】窓+3%は今日は休み", "前の日に日経が上げたので、今日は売りません（記録だけ）")
            return
        have = self._rows(day)
        if not have and now.time() > OPEN_LAST:
            self._set_day(day, "missed", "前場に candle が動いていなかったので記録できませんでした", c1, c2)
            return
        self._set_day(day, "picking", "銘柄を選んでいます（S3の日足と信用残を読んでいます）", c1, c2)
        uni, basis = self.uni(day)
        if not uni:
            self._set_day(day, "error", "銘柄を選べませんでした（S3の日足が読めない）")
            return
        self._set_day(day, "watching", f"売買代金3億円以上・空売りできる {len(uni)}銘柄（{basis}までの日足）",
                      basis=basis, n_uni=len(uni))
        if now.time() < OPEN_FROM:
            self._say("【テスト・空売り】窓+3%は今日やります",
                      f"前の日に日経が下げました。9:00〜11:30 に窓+3%以上で寄った株を見て、寄り値から+3%上がったら売ります"
                      f"（記録だけ・お金は動きません）。対象 {len(uni)}銘柄")
        self.watch(day, uni)
        self._wait_until(CLOSE_AT)
        self.record_close(day)

    def watch(self, day: str, uni: dict):
        self._wait_until(OPEN_FROM)
        rows = {r["symbol"]: r for r in self._rows(day)}
        opened = set(rows)                      # 寄り値まで分かった株（候補にならなかった株も）
        queue = [s for s in uni if s not in opened]
        pos = 0
        last_rank = None
        while self.clock().time() < ENTRY_LAST:
            cl = self.client()
            if cl is None:
                self.sleep(30)
                continue
            now = self.clock()
            discovering = now.time() <= OPEN_LAST and queue
            if discovering:
                if last_rank is None or (now - last_rank).total_seconds() >= RANK_EVERY:
                    last_rank = now
                    first = []
                    for dv in RANK_DIVS:
                        try:
                            for x in cl.ranking(1, dv) or []:
                                s = str(x.get("Symbol") or "")
                                if s in uni and s not in opened:
                                    first.append(s)
                        except Exception as e:
                            log.info("値上がり率ランキングを取れませんでした: %s", e)
                    if first:                     # ランキングに出た株を先に見る
                        fs = set(first)
                        queue = first + [s for s in queue if s not in fs]
                        pos = 0
                look, k = [], 0
                while queue and k < SWEEP:
                    if pos >= len(queue):
                        pos = 0
                    look.append(queue[pos])
                    pos += 1
                    k += 1
                for s in dict.fromkeys(look):
                    if self.clock().time() > OPEN_LAST:
                        break
                    b = self._board(cl, s)
                    if b is None:
                        continue
                    op, pc = _f(b.get("OpeningPrice")), _f(b.get("PreviousClose"))
                    if not op:
                        continue
                    opened.add(s)
                    r = self._candidate(cl, day, s, b, uni[s])
                    if r:
                        rows[s] = r
                queue = [s for s in queue if s not in opened]
                pos = min(pos, len(queue))
            self._service(cl, day, rows)
            held = sum(1 for r in rows.values() if r.get("entry_time") and not r.get("exit_time"))
            sold = sum(1 for r in rows.values() if r.get("entry_time"))
            self._set_day(day, "watching", f"対象 {len(uni)}銘柄・寄った {len(opened)}・窓+3%以上 {len(rows)}・"
                          f"売った {sold}・持っている {held}")
            if not discovering:
                self.sleep(5)
        self._set_day(day, "holding", f"売った {sum(1 for r in rows.values() if r.get('entry_time'))}銘柄。引け待ち")

    def _board(self, cl, s):
        try:
            b = cl.board(s)
        except Exception as e:
            log.info("板を取れませんでした %s: %s", s, e)
            b = None
        self.sleep(GAP)
        return b

    def _index(self, cl) -> list:
        out = []
        for c in INDEXES:
            b = self._board(cl, c)
            out.append(_f((b or {}).get("CurrentPrice")))
        return out

    def _candidate(self, cl, day, s, b, u) -> dict | None:
        """寄った株が条件に合えば候補として記録する。"""
        from .mine import limit_of
        op, pc = _f(b.get("OpeningPrice")), _f(b.get("PreviousClose"))
        ot = str(b.get("OpeningPriceTime") or "")
        if not op or not pc or pc < MIN_PX:
            return None
        if _hm(ot)[:5] > OPEN_LAST.strftime("%H:%M"):
            return None
        gap = op / pc - 1
        if gap < GAP_MIN or op >= pc + limit_of(pc) * 0.98:        # 窓が足りない・寄りでストップ高
            return None
        tv, s3 = u
        try:
            info = cl.symbol_info(s)
        except Exception:
            info = {}
        self.sleep(GAP)
        ks = shortable(info or {})
        if s3 is None and ks != 1:                # 信用残のデータが無い株は、kabu で空売りできる株だけ
            return None
        r = dict(day=day, symbol=s, name=b.get("SymbolName") or "", prev=pc, open=op, open_time=_hm(ot), gap=gap,
                 tv20=tv, s3short=None if s3 is None else int(s3), kshort=ks, found=self.clock().strftime("%H:%M:%S"))
        with self._conn() as c:
            c.execute("INSERT OR IGNORE INTO gap3fwd (day,symbol,name,prev,open,open_time,gap,tv20,s3short,kshort,found) "
                      "VALUES (:day,:symbol,:name,:prev,:open,:open_time,:gap,:tv20,:s3short,:kshort,:found)", r)
        return r

    def _service(self, cl, day, rows: dict):
        """上から20銘柄の売る条件と、売った株の利確を見る。"""
        from .flow import best_quotes
        from .mine import limit_of
        order = sorted(rows.values(), key=lambda r: order_key((r["open_time"], r["gap"])))
        top = order[:N]
        for r in top:
            if r.get("exit_time"):
                continue
            if self.clock().time() >= ENTRY_LAST:
                return
            s = r["symbol"]
            b = self._board(cl, s)
            if b is None:
                continue
            now = self.clock()
            px = live_price(b, now)
            if px:
                self.prices[s] = px
            if not px:
                continue
            ask, _q, bid = best_quotes(b)
            if not r.get("entry_time"):
                if px < r["open"] * (1 + UP):
                    continue
                pc = r["prev"]
                if px >= pc + limit_of(pc) * 0.98:             # ストップ高の近くは売れない
                    continue
                e1, e2 = self._index(cl)
                r.update(entry_time=now.strftime("%H:%M:%S"), entry_last=px, entry_bid=bid, e1=e1, e2=e2)
                with self._conn() as c:
                    c.execute("UPDATE gap3fwd SET entry_time=?,entry_last=?,entry_bid=?,e1=?,e2=? WHERE day=? AND symbol=?",
                              (r["entry_time"], px, bid, e1, e2, day, s))
                if self.live is not None:          # 本番：同じ判断で本物の空売り（上限は liveshort が確かめる）
                    try:
                        self.live.enter("gap3", s, r.get("name") or "", bid or px, TP)
                    except Exception:
                        log.exception("本番の空売りを始められませんでした %s", s)
                e = bid or px
                self._say(f"【テスト・空売り】窓+3% {s} {r['name']} を売り（記録だけ）",
                          f"{now:%H:%M} {e:g}円で売り（寄り {r['open']:g}円・窓+{r['gap'] * 100:.1f}%・寄りから"
                          f"+{(px / r['open'] - 1) * 100:.1f}%）\n利確は {e * (1 - TP):.1f}円（5%下）。届かなければ引けで買い戻し。"
                          f"1銘柄5万円で数えます", s)
                continue
            e = r["entry_bid"] or r["entry_last"]
            lv = e * (1 - TP)
            if px <= lv:
                x1, x2 = self._index(cl)
                r.update(exit_time=now.strftime("%H:%M:%S"), exit_kind="tp", exit_px=lv, exit_ask=ask, x1=x1, x2=x2)
                with self._conn() as c:
                    c.execute("UPDATE gap3fwd SET exit_time=?,exit_kind='tp',exit_px=?,exit_ask=?,x1=?,x2=? "
                              "WHERE day=? AND symbol=?", (r["exit_time"], lv, ask, x1, x2, day, s))
                y = _ret(e, lv)
                self._say(f"【テスト・空売り】窓+3% {s} {r['name']} 利確（記録だけ）",
                          f"{now:%H:%M} {lv:.1f}円で買い戻し {round(y * LOT):+,}円（5万円・費用と貸株料を引いて）", s)

    def record_close(self, day: str):
        rows = [r for r in self._rows(day) if r.get("entry_time") and not r.get("exit_time")]
        syms = [r["symbol"] for r in rows]
        cl = self.client()
        ix: dict = {}
        while cl is not None:
            got = []
            for s in syms + [c for c in INDEXES if c not in ix]:
                b = self._board(cl, s)
                if not b:
                    continue
                t = str(b.get("CurrentPriceTime") or "")
                px = _f(b.get("CurrentPrice"))
                if px and (t[11:16] >= "15:25" or self.clock().time() >= time(15, 45)):
                    if s in INDEXES:
                        ix[s] = px
                    else:
                        got.append(s)
                        with self._conn() as c:
                            c.execute("UPDATE gap3fwd SET close=?, exit_kind='close', exit_time='15:30:00' "
                                      "WHERE day=? AND symbol=?", (px, day, s))
            syms = [s for s in syms if s not in got]
            if (not syms and len(ix) == len(INDEXES)) or self.clock().time() >= CLOSE_UNTIL:
                break
            self.sleep(60)
        with self._conn() as c:
            c.execute("UPDATE gap3fwd SET x1=?, x2=? WHERE day=? AND exit_kind='close'",
                      (ix.get(INDEXES[0]), ix.get(INDEXES[1]), day))
        self._set_day(day, "done" if not syms else "incomplete",
                      "" if not syms else f"引けの値段が取れなかった銘柄 {len(syms)}件")
        self._say_result(day)

    def _say_result(self, day):
        rs = [r for r in picked(self._rows(day)) if r.get("entry_time") and exit_px(r)]
        if not rs:
            self._say("【テスト・空売り】窓+3%の結果", "今日は売る条件に届いた株がありませんでした")
            return
        ys = [(r["symbol"], r["name"], r["exit_kind"], round(_ret(r["entry_bid"] or r["entry_last"], exit_px(r)) * LOT))
              for r in rs]
        tot = sum(y for *_x, y in ys)
        self._say(f"【テスト・空売り】窓+3%の結果 {tot:+,}円（{sum(1 for *_x, y in ys if y > 0)}勝"
                  f"{sum(1 for *_x, y in ys if y <= 0)}敗）",
                  "\n".join(f"{s} {nm or ''} {'利確' if k == 'tp' else '引け'} {y:+,}円" for s, nm, k, y in ys)
                  + "\n1銘柄5万円・費用と貸株料を引いて（記録だけ）")


def picked(rows: list[dict]) -> list[dict]:
    """その日の候補から、寄った時刻の順に上から20銘柄。"""
    return sorted(rows, key=lambda r: order_key((r["open_time"], r["gap"])))[:N]


def trade_rets(r: dict) -> dict:
    """1回の売買の成績（1回あたりの比）。"""
    e = r.get("entry_bid") or r.get("entry_last")
    x = exit_px(r)
    xm = (r.get("exit_ask") or r.get("exit_px")) if r.get("exit_kind") == "tp" else r.get("close")
    return dict(main=_ret(e, x), mkt=_ret(e, xm), research=_ret(r.get("entry_last"), x, COST_R),
                h1=_ret(e, x, COST, r.get("e1"), r.get("x1")), h2=_ret(e, x, COST, r.get("e2"), r.get("x2")))


def summary(conn) -> dict:
    conn.executescript(SCHEMA)
    conn.row_factory = sqlite3.Row
    days = [dict(r) for r in conn.execute("SELECT * FROM gap3fwd_days ORDER BY day")]
    allr = [dict(r) for r in conn.execute("SELECT * FROM gap3fwd ORDER BY day")]
    conn.row_factory = None
    by: dict = {}
    for r in allr:
        by.setdefault(r["day"], []).append(r)
    keys = ("main", "mkt", "research", "h1", "h2")
    books = {k: [] for k in keys}
    per_day, trades = [], []
    for d in days:
        rs = [r for r in picked(by.get(d["day"], [])) if r.get("entry_time") and exit_px(r)]
        rets = [trade_rets(r) for r in rs]
        if d["status"] in ("done", "incomplete") or rs:
            for k in keys:
                books[k].append([x[k] for x in rets if x[k] is not None])
        m = [x["main"] for x in rets if x["main"] is not None]
        per_day.append(dict(day=d["day"], status=d["status"], note=d["note"], n=len(by.get(d["day"], [])), sold=len(rs),
                            tp=sum(1 for r in rs if r.get("exit_kind") == "tp"),
                            yen=round(sum(m) * LOT) if m else None))
        for r, x in zip(rs, rets):
            trades.append(dict(day=r["day"], symbol=r["symbol"], name=r["name"], open=r["open"], open_time=r["open_time"],
                               gap=r["gap"], kshort=r["kshort"], time=r["entry_time"], last=r["entry_last"],
                               bid=r["entry_bid"], exit_kind=r["exit_kind"], exit_time=r["exit_time"], exit=exit_px(r),
                               ret=x["main"], yen=round(x["main"] * LOT) if x["main"] is not None else None,
                               ret_h=x["h1"]))
    res = {k: _book(v) for k, v in books.items()}
    for k, v in books.items():
        res[k]["yen"] = round(sum(sum(x) for x in v) * LOT)
    nd = res["main"].get("days", 0)
    if nd < MIN_DAYS:
        verdict = f"まだ {nd}日。{MIN_DAYS}日たまるまで判断しない（日経が下げた日だけなので、だいたい3か月）"
    else:
        a = res["main"].get("avg") or 0
        verdict = (f"最良買い気配で売って 1回 {a:+.3f}%（費用と貸株料を引いて）。" +
                   ("研究（+0.32%）に近い。本物の可能性が高い" if a >= 0.25 else
                    "プラスだが研究より小さい" if a > 0 else "マイナス。研究の結果は再現していない"))
    return dict(title="窓売り（窓+3%版）のテスト売買", fixed_since=FIXED_SINCE, research=RESEARCH, lot=LOT, verdict=verdict,
                books=res, days=list(reversed(per_day)), trades=list(reversed(trades))[:500])
