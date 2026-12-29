"""前日ストップ高の翌日売り（⑩）のテスト売買。お金は動かさない。記録と通知だけ。

⑩（前日ストップ高の翌日売りを分足で確かめる・全部の日）で前半に選んだルールを FIXED_SINCE の日に固定した。あとから変えない。
  - 前の日にストップ高で引けた株（前の日の終値が、前の前の日の終値＋値幅制限 に届いた）
  - 銘柄：前の20日の平均売買代金が3億円以上（S3の日足・今日より前の日だけ）・前の日の終値が300円以上・
    空売りできる（S3の信用残で、今日より前に分かっていた最新の週に信用売り残がある。
    信用残のデータが無い株は、kabu の銘柄情報で制度信用か一般信用の売りができる株）
  - 寄りが前の日の終値から −10% 以下・寄りでストップ高かストップ安の株は外す。14:30 までに寄った株だけ
  - 寄った時刻の順（同じ1分なら前の日の上げの大きい順）に上から3銘柄
  - その3銘柄のうち、今の値段が寄り値の +3%以上になった株を売る（最良買い気配で成行で売ったとする）。
    売る値段が前の日の終値の −10% 以下、またはストップ高・ストップ安の近くなら売らない
  - 売った値段から 5%下がったら、その値段の指値で買い戻す。下がらなければ引け（15:30）で買い戻す。損切りなし
  - 15:25 からは引けの板寄せなので、そこからは売らない・利確もしない。直前60秒に約定が無い時も売らない・利確もしない
  - 費用 0.05% と貸株料（年1.15%）を引く。研究と同じ数え方（その時の値段・費用0.15%）・成行で買い戻した場合も出す
  - 相場（1306・2516）の同じ時間の上げ下げも記録し、引いた成績も出す

前の日の 15:35 すぎ（値上がり率ランキング）と、当日の 8:30 すぎ（S3の日足）に「今日見る銘柄」を作って通知する。
その銘柄が口座で空売りできるか（kabu の銘柄情報と規制情報）を朝に確かめて残す。管理画面で手でも印を付けられる。
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time as _time
from datetime import datetime, time

from .bars import JST
from .gap3fwd import _hm, live_price
from .gapfwd import LEND, _book, _f, shortable

log = logging.getLogger(__name__)

FIXED_SINCE = "2026-12-30"
N = 3
UP = 0.03
TP = 0.05
GAP_MIN = -0.10
STOP = 0.995                   # 前の日の上げが値幅制限のこの割合以上ならストップ高で引けた
MIN_PX = 300
MIN_TV = 3e8
COST = 0.05 / 100
COST_R = 0.15 / 100
LOT = 50_000
START = time(8, 30)
OPEN_FROM, OPEN_LAST = time(9, 0), time(14, 30)
ENTRY_LAST = time(15, 25)
CLOSE_AT, CLOSE_UNTIL = time(15, 31), time(15, 50)
EVENING = time(15, 35)         # 今日ストップ高で引けた株を、値上がり率ランキングから探す
INDEXES = ("1306", "2516")
GAP = 0.2
RANK_DIVS = ("TP", "TS", "TG")
RESEARCH = dict(avg=1.75, t=4.06, avg_h=1.79, t_h=4.21, avg1=1.81, t1=4.76)   # ⑩ 費用0.15%・後半（avg1/t1 は前半）
MIN_DAYS = 30

SCHEMA = """
CREATE TABLE IF NOT EXISTS stopfwd_days (
    day TEXT PRIMARY KEY, status TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', basis TEXT, n_cand INTEGER);
CREATE TABLE IF NOT EXISTS stopfwd_watch (
    made TEXT NOT NULL, symbol TEXT NOT NULL, name TEXT, prev2 REAL, close REAL, PRIMARY KEY (made, symbol));
CREATE TABLE IF NOT EXISTS stopfwd (
    day TEXT NOT NULL, symbol TEXT NOT NULL, name TEXT, prev2 REAL, prev REAL, up REAL, tv20 REAL,
    s3short INTEGER, kshort INTEGER, kreg INTEGER, regs TEXT, mcheck INTEGER, src TEXT,
    open REAL, open_time TEXT, gap REAL, skip TEXT,
    entry_time TEXT, entry_last REAL, entry_bid REAL, e1 REAL, e2 REAL,
    exit_time TEXT, exit_kind TEXT, exit_px REAL, exit_ask REAL, x1 REAL, x2 REAL, close REAL,
    PRIMARY KEY (day, symbol));
"""


def is_stop(close, prev) -> bool:
    from .mine import limit_of
    return bool(close and prev and prev > 0 and (close - prev) >= limit_of(prev) * STOP)


def universe(data_dir, today: str, progress=lambda m: None) -> tuple[dict, str, list]:
    """S3の日足から ({銘柄: (前の20日の平均売買代金, S3の信用残で空売りできたか, 最後の2日の終値)}, 最後の日, 暦)。"""
    from .fundamental import _avg_tv
    from .gapmin import short_table, shortable as s3s
    from .reversal import load_all
    cal, data, _b, _f2 = load_all(data_dir, progress)
    i = len([d for d in cal if d < today])
    if i < 22:
        return {}, "", cal
    tvs = {}
    for s, (_o, c, t) in data.items():
        tv = _avg_tv(t, i - 1)                       # ⑩と同じ数え方
        if tv and tv >= MIN_TV:
            tvs[s] = (tv, c[i - 2], c[i - 1])
    tab = short_table(data_dir, tvs)
    out = {}
    for s, (tv, c2, c1) in tvs.items():
        ok = s3s(tab, s, today) if tab.get(s) else None
        if ok is False:
            continue
        out[s] = (tv, ok, (c2, c1))
    return out, cal[i - 1], cal


def regs_of(items: list) -> tuple[int | None, str]:
    """規制情報から (新規の売りが止められているか 1/0, 中身の文字)。Level 2 はエラー（注文できない）。"""
    if items is None:
        return None, ""
    ng = 0
    txt = []
    for x in items:
        lv = str(x.get("Level", ""))
        sd = str(x.get("Side", ""))
        pr = str(x.get("Product", ""))
        txt.append(f"{x.get('Reason') or ''}（商品{pr}・売買{sd}・レベル{lv}・{x.get('LimitStartDay') or ''}〜{x.get('LimitEndDay') or ''}）")
        if lv == "2" and sd != "2" and pr in ("0", "2", "3", "4"):
            ng = 1
    return ng, "／".join(txt)[:500]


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
    return r.get("exit_px") if r.get("exit_kind") == "tp" else r.get("close")


def picked(rows: list[dict]) -> list[dict]:
    """寄った株（外したものを除く）を、寄った時刻の順（同じ1分なら前の日の上げの大きい順）に上から N 銘柄。"""
    ok = [r for r in rows if r.get("open") and not r.get("skip")]
    return sorted(ok, key=lambda r: (_hm(r["open_time"])[:5], -(r.get("up") or 0)))[:N]


class StopForward:
    """candle を動かしている間、朝からの1日の流れと、夕方の銘柄さがしを別スレッドで1日1回ずつ動かす。"""

    def __init__(self, db_path, client, data_dir, daily=None, sleep=_time.sleep, clock=None, uni=None, notify=None):
        from .yahoo import fetch_history
        self.db_path = str(db_path)
        self.client = client
        self.data_dir = data_dir
        self.daily = daily or (lambda s: fetch_history(s, 1440))
        self.sleep = sleep
        self.clock = clock or (lambda: datetime.now(JST))
        self.uni = uni or (lambda today: universe(self.data_dir, today))
        self._day = None
        self._eve = None
        self.prices: dict = {}
        self.notify = notify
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
        if now.weekday() >= 5:
            return False
        started = False
        t = now.time()
        if START <= t <= CLOSE_UNTIL and self._day != now.date():
            self._day = now.date()
            with self._conn() as c:
                row = c.execute("SELECT status FROM stopfwd_days WHERE day=?", (now.date().isoformat(),)).fetchone()
            if not (row and row[0] in ("done", "skip", "missed", "incomplete", "none")):
                threading.Thread(target=self._safe(self.run_day), daemon=True).start()
                started = True
        if t >= EVENING and self._eve != now.date():
            self._eve = now.date()
            with self._conn() as c:
                row = c.execute("SELECT 1 FROM stopfwd_days WHERE day=? AND status='evening'",
                                ("eve:" + now.date().isoformat(),)).fetchone()
            if not row:
                threading.Thread(target=self._safe(self.evening), daemon=True).start()
                started = True
        return started

    def _safe(self, fn):
        def go():
            try:
                fn()
            except Exception as e:
                log.exception("ストップ高の翌日売りのテスト売買でエラーが発生しました")
                if fn.__name__ == "run_day":
                    self._set_day(self.clock().date().isoformat(), "error", f"エラー：{e}")
        return go

    def _set_day(self, day, status, note="", basis=None, n_cand=None):
        with self._conn() as c:
            c.execute("INSERT INTO stopfwd_days (day,status,note,basis,n_cand) VALUES (?,?,?,?,?) "
                      "ON CONFLICT(day) DO UPDATE SET status=excluded.status, note=excluded.note, "
                      "basis=COALESCE(excluded.basis,basis), n_cand=COALESCE(excluded.n_cand,n_cand)",
                      (day, status, note, basis, n_cand))

    def _wait_until(self, t: time):
        while self.clock().time() < t:
            self.sleep(5)

    def _rows(self, day) -> list[dict]:
        with self._conn() as c:
            c.row_factory = sqlite3.Row
            return [dict(r) for r in c.execute("SELECT * FROM stopfwd WHERE day=?", (day,))]

    def _board(self, cl, s):
        try:
            b = cl.board(s)
        except Exception as e:
            log.info("板を取れませんでした %s: %s", s, e)
            b = None
        self.sleep(GAP)
        return b

    def _index(self, cl) -> list:
        return [_f((self._board(cl, c) or {}).get("CurrentPrice")) for c in INDEXES]

    # --- 夕方：今日ストップ高で引けた株 -----------------------------------------------
    def evening(self):
        """値上がり率ランキング（プライム・スタンダード・グロース）から、今日ストップ高で引けた株を探して残す。"""
        today = self.clock().date().isoformat()
        cl = self.client()
        if cl is None:
            self.sleep(60)
            self._eve = None                    # kabu につながったら、もう一度やる
            return
        seen = {}
        for dv in RANK_DIVS:
            try:
                for x in cl.ranking(1, dv) or []:
                    s = str(x.get("Symbol") or "")
                    ch = _f(x.get("ChangePercentage"))
                    if s and (ch is None or ch >= 8):
                        seen[s] = x.get("SymbolName") or ""
            except Exception as e:
                log.info("値上がり率ランキングを取れませんでした: %s", e)
            self.sleep(GAP)
        got, fresh = [], False
        for s, nm in seen.items():
            b = self._board(cl, s)
            if not b:
                continue
            pc, px = _f(b.get("PreviousClose")), _f(b.get("CurrentPrice"))
            t = str(b.get("CurrentPriceTime") or "")
            if t[:10] == today:
                fresh = True
            if t[:10] != today or not is_stop(px, pc):
                continue
            got.append((s, b.get("SymbolName") or nm, pc, px))
        with self._conn() as c:
            for s, nm, pc, px in got:
                c.execute("INSERT OR REPLACE INTO stopfwd_watch (made,symbol,name,prev2,close) VALUES (?,?,?,?,?)",
                          (today, s, nm, pc, px))
        self._set_day("eve:" + today, "evening", f"ストップ高で引けた {len(got)}銘柄", n_cand=len(got))
        if got:
            self._say("【テスト・空売り】明日見るストップ高銘柄",
                      "今日ストップ高で引けた株（売買代金・空売りできるかは明日の朝に確かめます）\n"
                      + "\n".join(f"{s} {nm} 終値 {px:g}円（+{(px / pc - 1) * 100:.1f}%）" for s, nm, pc, px in got)
                      + "\n明日、寄り値から+3%上がったら売り、5%下がったら買い戻し（記録だけ）")
        elif fresh:                             # 休みの日（今日の値段が無い）は通知しない
            self._say("【テスト・空売り】明日見るストップ高銘柄", "今日ストップ高で引けた株はありませんでした（値上がり率ランキングで探しました）")

    # --- 1日の流れ ---------------------------------------------------------------
    def _yesterday(self, today) -> str | None:
        try:
            ds = [b.start.astimezone(JST).date() for b in self.daily("1321")]
        except Exception:
            return None
        ds = [d for d in ds if d < today]
        return ds[-1].isoformat() if ds else None

    def candidates(self, day: str, uni: dict, basis: str, yday: str | None, cl) -> list[dict]:
        """今日見る株。夕方のランキングで見つけた株と、S3の日足（前の日まであれば）で見つけた株。
        どちらも無ければ、売買代金3億円以上の株の板の前の日の終値を S3 の終値とくらべる。"""
        found: dict = {}
        with self._conn() as c:
            made = c.execute("SELECT MAX(made) FROM stopfwd_watch WHERE made<?", (day,)).fetchone()[0]
            if made and (yday is None or made == yday):
                for s, nm, p2, p1 in c.execute("SELECT symbol,name,prev2,close FROM stopfwd_watch WHERE made=?", (made,)):
                    found[s] = dict(name=nm, prev2=p2, prev=p1, src="夕方のランキング")
        fresh = yday is not None and basis == yday
        if fresh:
            for s, (_tv, _ok, (c2, c1)) in uni.items():
                if s not in found and is_stop(c1, c2):
                    found[s] = dict(name="", prev2=c2, prev=c1, src="S3の日足")
        elif not found and cl is not None:
            for s, (_tv, _ok, (_c2, c1)) in uni.items():     # S3 は前の前の日まで：その終値と、板の前の日の終値
                if self.clock().time() >= OPEN_FROM:
                    break
                b = self._board(cl, s)
                pc = _f((b or {}).get("PreviousClose"))
                if pc and is_stop(pc, c1):
                    found[s] = dict(name=(b or {}).get("SymbolName") or "", prev2=c1, prev=pc, src="板（S3は前の前の日まで）")
        out = []
        for s, x in found.items():
            u = uni.get(s)
            if not u or not x["prev"] or x["prev"] < MIN_PX:
                continue
            tv, s3, _cc = u
            out.append(dict(x, symbol=s, tv20=tv, s3short=None if s3 is None else int(s3),
                            up=x["prev"] / x["prev2"] - 1 if x["prev2"] else None))
        return out

    def check_short(self, cl, r: dict) -> dict:
        """口座で空売りできるか：kabu の銘柄情報（制度信用・一般信用の売り）と規制情報。"""
        ks = kreg = None
        regs = ""
        if cl is not None:
            try:
                info = cl.symbol_info(r["symbol"]) or {}
                ks = shortable(info)
                r["name"] = r.get("name") or info.get("DisplayName") or info.get("SymbolName") or ""
            except Exception as e:
                log.info("銘柄情報を取れませんでした %s: %s", r["symbol"], e)
            self.sleep(GAP)
            try:
                kreg, regs = regs_of(cl.regulations(r["symbol"]))
            except Exception as e:
                regs = f"規制情報を取れませんでした（{e}）"[:200]
            self.sleep(GAP)
        r.update(kshort=ks, kreg=kreg, regs=regs)
        return r

    def run_day(self):
        now = self.clock()
        day = now.date().isoformat()
        have = self._rows(day)
        if not have and now.time() > OPEN_LAST:
            self._set_day(day, "missed", "14:30 までに candle が動いていなかったので記録できませんでした")
            return
        if not have:
            self._set_day(day, "picking", "今日見る株を選んでいます（S3の日足と信用残を読んでいます）")
            uni, basis, _cal = self.uni(day)
            if not uni:
                self._set_day(day, "error", "銘柄を選べませんでした（S3の日足が読めない）")
                return
            yday = self._yesterday(now.date())
            cl = self.client()
            cands = self.candidates(day, uni, basis, yday, cl)
            for r in cands:
                self.check_short(cl, r)
            cands = [r for r in cands if r["s3short"] == 1 or (r["s3short"] is None and r["kshort"] == 1)]
            with self._conn() as c:
                for r in cands:
                    c.execute("INSERT OR IGNORE INTO stopfwd (day,symbol,name,prev2,prev,up,tv20,s3short,kshort,kreg,regs,src) "
                              "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                              (day, r["symbol"], r["name"], r["prev2"], r["prev"], r["up"], r["tv20"], r["s3short"],
                               r["kshort"], r["kreg"], r["regs"], r["src"]))
            if not cands:
                self._set_day(day, "none", f"前の日にストップ高で引けた株（売買代金3億円以上・空売りできる）がありません"
                              f"（{basis}までの日足）", basis=basis, n_cand=0)
                self._say("【テスト・空売り】ストップ高の翌日売りは今日は対象なし",
                          "前の日にストップ高で引けた株（売買代金3億円以上・空売りできる）がありません")
                return
            self._set_day(day, "watching", f"対象 {len(cands)}銘柄（{basis}までの日足）", basis=basis, n_cand=len(cands))

            def mark(r):
                k = {1: "できる", 0: "できない"}.get(r["kshort"], "不明")
                g = "・規制あり" if r["kreg"] == 1 else ""
                return f"{r['symbol']} {r['name']} 前の日 {r['prev']:g}円（+{(r['up'] or 0) * 100:.1f}%）・口座で空売り{k}{g}"
            self._say("【テスト・空売り】今日見るストップ高銘柄",
                      "\n".join(mark(r) for r in cands)
                      + "\n寄り値から+3%上がったら売り、5%下がったら買い戻し、届かなければ引け（記録だけ・1日3銘柄まで）"
                      + "\n口座で売れるか、管理画面で印を付けられます")
        self.watch(day)
        self._wait_until(CLOSE_AT)
        self.record_close(day)

    def watch(self, day: str):
        from .flow import best_quotes
        from .mine import limit_of
        self._wait_until(OPEN_FROM)
        rows = {r["symbol"]: r for r in self._rows(day)}
        while self.clock().time() < ENTRY_LAST:
            cl = self.client()
            if cl is None:
                self.sleep(30)
                continue
            for r in rows.values():                    # まだ寄っていない株
                if r.get("open") or r.get("skip") or self.clock().time() > OPEN_LAST:
                    continue
                b = self._board(cl, r["symbol"])
                op = _f((b or {}).get("OpeningPrice"))
                if not op:
                    continue
                pc = _f(b.get("PreviousClose")) or r["prev"]
                ot = _hm(b.get("OpeningPriceTime") or "")
                gap = op / pc - 1
                lim = limit_of(pc)
                skip = ("14:30より後に寄った" if ot[:5] > OPEN_LAST.strftime("%H:%M") else
                        "寄りが −10%以下" if gap <= GAP_MIN else
                        "寄りでストップ高" if op >= pc + lim * 0.98 else
                        "寄りでストップ安" if op <= pc - lim * 0.98 else None)
                r.update(open=op, open_time=ot, gap=gap, prev=pc, skip=skip)
                with self._conn() as c:
                    c.execute("UPDATE stopfwd SET open=?,open_time=?,gap=?,prev=?,skip=? WHERE day=? AND symbol=?",
                              (op, ot, gap, pc, skip, day, r["symbol"]))
            top = picked(list(rows.values()))
            for r in top:
                if r.get("exit_time") or self.clock().time() >= ENTRY_LAST:
                    continue
                s = r["symbol"]
                b = self._board(cl, s)
                if b is None:
                    continue
                now = self.clock()
                px = live_price(b, now)
                if not px:
                    continue
                self.prices[s] = px
                ask, _q, bid = best_quotes(b)
                if not r.get("entry_time"):
                    pc = r["prev"]
                    lim = limit_of(pc)
                    if px < r["open"] * (1 + UP) or px >= pc + lim * 0.98 or px <= pc - lim * 0.98 or px <= pc * (1 + GAP_MIN):
                        continue
                    e1, e2 = self._index(cl)
                    r.update(entry_time=now.strftime("%H:%M:%S"), entry_last=px, entry_bid=bid, e1=e1, e2=e2)
                    with self._conn() as c:
                        c.execute("UPDATE stopfwd SET entry_time=?,entry_last=?,entry_bid=?,e1=?,e2=? WHERE day=? AND symbol=?",
                                  (r["entry_time"], px, bid, e1, e2, day, s))
                    e = bid or px
                    self._say(f"【テスト・空売り】ストップ高の翌日 {s} {r['name']} を売り（記録だけ）",
                              f"{now:%H:%M} {e:g}円で売り（寄り {r['open']:g}円から+{(px / r['open'] - 1) * 100:.1f}%）\n"
                              f"利確は {e * (1 - TP):.1f}円（5%下）。届かなければ引けで買い戻し。1銘柄5万円で数えます", s)
                    continue
                e = r["entry_bid"] or r["entry_last"]
                lv = e * (1 - TP)
                if px <= lv:
                    x1, x2 = self._index(cl)
                    r.update(exit_time=now.strftime("%H:%M:%S"), exit_kind="tp", exit_px=lv, exit_ask=ask, x1=x1, x2=x2)
                    with self._conn() as c:
                        c.execute("UPDATE stopfwd SET exit_time=?,exit_kind='tp',exit_px=?,exit_ask=?,x1=?,x2=? "
                                  "WHERE day=? AND symbol=?", (r["exit_time"], lv, ask, x1, x2, day, s))
                    y = _ret(e, lv)
                    self._say(f"【テスト・空売り】ストップ高の翌日 {s} {r['name']} 利確（記録だけ）",
                              f"{now:%H:%M} {lv:.1f}円で買い戻し {round(y * LOT):+,}円（5万円・費用と貸株料を引いて）", s)
            opened = sum(1 for r in rows.values() if r.get("open"))
            sold = sum(1 for r in rows.values() if r.get("entry_time"))
            held = sum(1 for r in rows.values() if r.get("entry_time") and not r.get("exit_time"))
            self._set_day(day, "watching", f"対象 {len(rows)}銘柄・寄った {opened}・売った {sold}・持っている {held}")
            self.sleep(5)
        self._set_day(day, "holding", f"売った {sum(1 for r in rows.values() if r.get('entry_time'))}銘柄。引け待ち")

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
                            c.execute("UPDATE stopfwd SET close=?, exit_kind='close', exit_time='15:30:00' "
                                      "WHERE day=? AND symbol=?", (px, day, s))
            syms = [s for s in syms if s not in got]
            if (not syms and len(ix) == len(INDEXES)) or self.clock().time() >= CLOSE_UNTIL:
                break
            self.sleep(60)
        with self._conn() as c:
            c.execute("UPDATE stopfwd SET x1=?, x2=? WHERE day=? AND exit_kind='close'",
                      (ix.get(INDEXES[0]), ix.get(INDEXES[1]), day))
        self._set_day(day, "done" if not syms else "incomplete",
                      "" if not syms else f"引けの値段が取れなかった銘柄 {len(syms)}件")
        rs = [r for r in picked(self._rows(day)) if r.get("entry_time") and exit_px(r)]
        if not rs:
            self._say("【テスト・空売り】ストップ高の翌日売りの結果", "今日は売る条件に届いた株がありませんでした")
            return
        ys = [(r["symbol"], r["name"], r["exit_kind"], round(_ret(r["entry_bid"] or r["entry_last"], exit_px(r)) * LOT))
              for r in rs]
        tot = sum(y for *_x, y in ys)
        self._say(f"【テスト・空売り】ストップ高の翌日売りの結果 {tot:+,}円",
                  "\n".join(f"{s} {nm or ''} {'利確' if k == 'tp' else '引け'} {y:+,}円" for s, nm, k, y in ys)
                  + "\n1銘柄5万円・費用と貸株料を引いて（記録だけ）")


def set_check(db_path, day: str, symbol: str, v) -> bool:
    """管理画面から：口座で空売りできたか（1 できる・0 できない・None 消す）を手で残す。"""
    c = sqlite3.connect(str(db_path), timeout=5)
    try:
        c.executescript(SCHEMA)
        cur = c.execute("UPDATE stopfwd SET mcheck=? WHERE day=? AND symbol=?", (v, day, symbol))
        c.commit()
        return cur.rowcount > 0
    finally:
        c.close()


def trade_rets(r: dict) -> dict:
    e = r.get("entry_bid") or r.get("entry_last")
    x = exit_px(r)
    xm = (r.get("exit_ask") or r.get("exit_px")) if r.get("exit_kind") == "tp" else r.get("close")
    return dict(main=_ret(e, x), mkt=_ret(e, xm), research=_ret(r.get("entry_last"), x, COST_R),
                h1=_ret(e, x, COST, r.get("e1"), r.get("x1")), h2=_ret(e, x, COST, r.get("e2"), r.get("x2")))


def summary(conn) -> dict:
    conn.executescript(SCHEMA)
    conn.row_factory = sqlite3.Row
    days = [dict(r) for r in conn.execute("SELECT * FROM stopfwd_days WHERE day NOT LIKE 'eve:%' ORDER BY day")]
    allr = [dict(r) for r in conn.execute("SELECT * FROM stopfwd ORDER BY day")]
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
                            tp=sum(1 for r in rs if r.get("exit_kind") == "tp"), yen=round(sum(m) * LOT) if m else None))
        for r, x in zip(rs, rets):
            trades.append(dict(day=r["day"], symbol=r["symbol"], name=r["name"], open=r["open"], time=r["entry_time"],
                               last=r["entry_last"], bid=r["entry_bid"], exit_kind=r["exit_kind"], exit_time=r["exit_time"],
                               exit=exit_px(r), ret=x["main"], yen=round(x["main"] * LOT) if x["main"] is not None else None,
                               ret_h=x["h1"]))
    res = {k: _book(v) for k, v in books.items()}
    for k, v in books.items():
        res[k]["yen"] = round(sum(sum(x) for x in v) * LOT)
    sh = dict(n=len(allr), kyes=sum(1 for r in allr if r["kshort"] == 1), kno=sum(1 for r in allr if r["kshort"] == 0),
              reg=sum(1 for r in allr if r["kreg"] == 1), myes=sum(1 for r in allr if r["mcheck"] == 1),
              mno=sum(1 for r in allr if r["mcheck"] == 0))
    nd = res["main"].get("days", 0)
    if nd < MIN_DAYS:
        verdict = f"まだ {nd}日。{MIN_DAYS}日たまるまで判断しない（対象が無い日もあるので、だいたい3〜4か月）"
    else:
        a = res["main"].get("avg") or 0
        verdict = (f"最良買い気配で売って 1回 {a:+.3f}%（費用と貸株料を引いて）。" +
                   ("研究（+1.75%）に近い。本物の可能性が高い" if a >= 1.2 else
                    "プラスだが研究より小さい" if a > 0 else "マイナス。研究の結果は再現していない"))
    return dict(title="前日ストップ高の翌日売りのテスト売買", fixed_since=FIXED_SINCE, research=RESEARCH, lot=LOT,
                verdict=verdict, books=res, short=sh, days=list(reversed(per_day)), trades=list(reversed(trades))[:500])

