"""これからのデータで確かめる（前向きの検証）。売買はしない。記録だけ。

6月の板データで見つけた仮説を、条件を変えずに、毎日の配信で確かめる。
いまは「鈍（買いの勢いが止まった）」だけ。条件は algoread.py の c_buy_stop と同じ（変えないこと）。
  - 2分間（150秒前〜30秒前）の約定が、その日の1分あたりの出来高の3倍以上で、65%以上が買い
  - その間に仲値が3ティック以上上がった
  - 直近30秒の約定が、その前の30秒あたりの半分以下で、買いが半分未満
  予想：5分後に下がっている。「ふだん」＝10秒おきのどの時点でも、5分後に下がっていた割合。
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, time

from .bars import JST, in_continuous
from .flow import best_quotes, session_seconds
from .trade import tick_size

KIND = "c_buy_stop"
NAME = "鈍 買いの勢いが止まった"
FIXED_SINCE = "2026-12-12"     # この日に条件を固定した（6月のデータで決めた条件。あとから変えない）
END = time(15, 20)
AUCTION = time(15, 25)
SESSION_STARTS = (time(9, 0), time(12, 30))
SESSION_ENDS = (time(11, 30), time(15, 30))
H = 300

SCHEMA = """
CREATE TABLE IF NOT EXISTS forward_events (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, symbol TEXT NOT NULL, time TEXT NOT NULL, price REAL,
    text TEXT, m60 REAL, m300 REAL, hit INTEGER, status TEXT NOT NULL DEFAULT 'tracking');
CREATE TABLE IF NOT EXISTS forward_base (
    day TEXT NOT NULL, kind TEXT NOT NULL, n INTEGER NOT NULL DEFAULT 0, hits INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, kind));
"""


def _sec(now: datetime) -> int:
    t = now.astimezone(JST)
    return t.hour * 3600 + t.minute * 60 + t.second


def _session(now: datetime) -> int | None:
    t = now.astimezone(JST).time()
    for i, (a, b) in enumerate(zip(SESSION_STARTS, SESSION_ENDS)):
        if a <= t < b:
            return i
    return None


class _Sym:
    def __init__(self, day):
        self.day = day
        self.cum = None
        self.ask = self.bid = self.last_price = None
        self.last_side = 0
        self.vol: dict[int, list[float]] = defaultdict(lambda: [0.0, 0.0])   # 秒 → [買い, 売り]
        self.mid: dict[int, float] = {}                                       # 秒 → その秒の最後の仲値
        self.last_signal = -10 ** 9
        self.last_base = -1
        self.pending: list[dict] = []      # 結果待ちの検知
        self.base: list[tuple[int, float, int]] = []   # 結果待ちの「ふだん」(秒, 仲値, 前場/後場)


class ForwardLog:
    def __init__(self, store):
        self.conn = store.conn
        self.conn.executescript(SCHEMA)
        self.conn.execute("UPDATE forward_events SET status='incomplete' WHERE status='tracking'")
        self.conn.commit()
        self._s: dict[str, _Sym] = {}

    # --- 入力 ---------------------------------------------------------------
    def update(self, symbol: str, msg: dict, now: datetime) -> dict | None:
        now = now.astimezone(JST)
        st = self._s.get(symbol)
        if st is None or st.day != now.date():
            st = self._s[symbol] = _Sym(now.date())
        sec = _sec(now)
        price, cum = msg.get("CurrentPrice"), msg.get("TradingVolume")
        ask, _q, bid = best_quotes(msg)
        if price is not None and cum is not None:
            price, cum = float(price), float(cum)
            vol = cum - st.cum if st.cum is not None else 0.0
            if vol > 0:
                if st.ask is not None and price >= st.ask:
                    side = 1
                elif st.bid is not None and price <= st.bid:
                    side = -1
                elif st.last_price is not None and price != st.last_price:
                    side = 1 if price > st.last_price else -1
                else:
                    side = st.last_side
                st.vol[sec][0 if side > 0 else 1] += vol
                st.last_side = side
            if vol >= 0:
                st.cum = cum
            st.last_price = price
        st.ask, st.bid = ask, bid
        mid = (ask + bid) / 2 if ask and bid and ask >= bid else None
        if mid:
            st.mid[sec] = mid
        for k in [k for k in st.vol if k < sec - 200]:
            del st.vol[k]
        for k in [k for k in st.mid if k < sec - 200]:
            del st.mid[k]
        self._resolve(symbol, st, now, sec, mid)
        if mid is None or not in_continuous(now):
            return None
        return self._detect(symbol, st, now, sec, mid)

    def _mid_at(self, st: _Sym, s: int) -> float | None:
        keys = [k for k in st.mid if k <= s]
        return st.mid[max(keys)] if keys else None

    def _detect(self, symbol, st: _Sym, now, sec, mid) -> dict | None:
        ses = _session(now)
        if ses is None or now.time() > END:
            return None
        k = sec - _sec(now.replace(hour=SESSION_STARTS[ses].hour, minute=SESSION_STARTS[ses].minute, second=0))
        elapsed = session_seconds(now)
        if k < 300 or elapsed < 300 or st.cum is None:
            return None
        if sec // 10 != st.last_base // 10:            # ふだん（10秒おき）
            st.last_base = sec
            st.base.append((sec, mid, ses))
        if k < 330 or sec - st.last_signal < 60:
            return None
        avg60 = st.cum / elapsed * 60
        b2 = sum(v[0] for s, v in st.vol.items() if sec - 150 <= s < sec - 30)
        s2 = sum(v[1] for s, v in st.vol.items() if sec - 150 <= s < sec - 30)
        rb = sum(v[0] for s, v in st.vol.items() if sec - 29 <= s <= sec)
        rs = sum(v[1] for s, v in st.vol.items() if sec - 29 <= s <= sec)
        if not (avg60 > 0 and b2 + s2 > 0 and b2 + s2 >= 3 * avg60 and rb + rs <= 0.5 * (b2 + s2) / 4):
            return None
        m_a, m_b = self._mid_at(st, sec - 150), self._mid_at(st, sec - 31)
        tick = tick_size(mid)
        if not (m_a and m_b and b2 >= 0.65 * (b2 + s2) and m_b - m_a >= 3 * tick
                and (rb + rs == 0 or rb < 0.5 * (rb + rs))):
            return None
        st.last_signal = sec
        text = (f"2分間 買い {b2:,.0f}株（{b2 / (b2 + s2):.0%}）で {(m_b - m_a) / tick:.0f}ティック上がったが、"
                f"直近30秒は約定 {rb + rs:,.0f}株・買い {rb:,.0f}株に細った")
        cur = self.conn.execute("INSERT INTO forward_events (kind,symbol,time,price,text) VALUES (?,?,?,?,?)",
                                (KIND, symbol, now.isoformat(), mid, text))
        self.conn.commit()
        ev = dict(id=cur.lastrowid, sec=sec, mid=mid, ses=ses, text=text)
        st.pending.append(ev)
        return ev

    def _resolve(self, symbol, st: _Sym, now, sec, mid) -> None:
        ses_now = _session(now)
        late = now.time() >= AUCTION
        for ev in list(st.pending):
            gone = ses_now != ev["ses"] or late          # 昼休み・板寄せをまたいだら、結果なし（6月の検証と同じ）
            if "m60" not in ev and (sec >= ev["sec"] + 60 or gone):
                ev["m60"] = (mid / ev["mid"] - 1) * 100 if mid and not gone else None
            if sec >= ev["sec"] + H or gone:
                st.pending.remove(ev)
                if gone or not mid:
                    self.conn.execute("UPDATE forward_events SET m60=?, status='no_result' WHERE id=?",
                                      (ev.get("m60"), ev["id"]))
                else:
                    m300 = (mid / ev["mid"] - 1) * 100
                    self.conn.execute("UPDATE forward_events SET m60=?, m300=?, hit=?, status='done' WHERE id=?",
                                      (ev.get("m60"), m300, int(mid < ev["mid"]), ev["id"]))
                self.conn.commit()
        keep, n, hits = [], 0, 0
        for s0, m0, ses in st.base:
            if ses_now != ses or late:
                continue
            if sec >= s0 + H:
                if mid:
                    n += 1
                    hits += int(mid < m0)
            else:
                keep.append((s0, m0, ses))
        st.base = keep
        if n:
            day = now.date().isoformat()
            self.conn.execute("INSERT INTO forward_base (day,kind,n,hits) VALUES (?,?,?,?) "
                              "ON CONFLICT(day,kind) DO UPDATE SET n=n+excluded.n, hits=hits+excluded.hits",
                              (day, KIND, n, hits))
            self.conn.commit()


def summary(conn) -> dict:
    """これまでに記録した分のまとめ（検証ページ用）。"""
    conn.executescript(SCHEMA)
    rows = conn.execute("SELECT symbol,time,price,text,m60,m300,hit,status FROM forward_events WHERE kind=? "
                        "ORDER BY time DESC", (KIND,)).fetchall()
    done = [r for r in rows if r[7] == "done"]
    base = conn.execute("SELECT day,n,hits FROM forward_base WHERE kind=? ORDER BY day", (KIND,)).fetchall()
    bn, bh = sum(r[1] for r in base), sum(r[2] for r in base)
    days = sorted({r[1][:10] for r in rows} | {r[0] for r in base})
    per_day = []
    for d in days:
        dd = [r for r in done if r[1][:10] == d]
        b = next((r for r in base if r[0] == d), None)
        per_day.append(dict(day=d, n=len(dd), hits=sum(r[6] for r in dd),
                            base=(b[2] / b[1]) if b and b[1] else None))
    avg = lambda v: sum(v) / len(v) if v else None
    hit = avg([r[6] for r in done])
    b = bh / bn if bn else None
    n = len(done)
    if n < 100:
        verdict = f"まだ{n}件。100件たまるまで判断しない（6月は491件）"
    elif hit - b >= 0.05:
        verdict = f"6月と同じく、ふだんより下がりやすい（{(hit - b) * 100:+.0f}ポイント）"
    elif hit - b > -0.05:
        verdict = f"ふだんと変わらない（{(hit - b) * 100:+.0f}ポイント）。6月の結果は再現していない"
    else:
        verdict = f"逆になった（{(hit - b) * 100:+.0f}ポイント）。6月の結果は再現していない"
    return dict(
        title="これからのデータで確かめる（鈍 買いの勢いが止まった）", fixed_since=FIXED_SINCE,
        june=dict(n=491, hit=0.56, base=0.49, diff=6),   # 6月の結果（アルゴの予想の表のまま）
        n=n, all=len(rows), no_result=sum(1 for r in rows if r[7] in ("no_result", "incomplete")),
        hit=hit, base=b, m60=avg([-r[4] for r in done if r[4] is not None]),
        m300=avg([-r[5] for r in done if r[5] is not None]), verdict=verdict, days=per_day,
        events=[dict(symbol=r[0], time=r[1], price=r[2], text=r[3], m60=r[4], m300=r[5], hit=r[6], status=r[7])
                for r in rows[:300]])


def dumps(conn) -> str:
    return json.dumps(summary(conn), ensure_ascii=False)
