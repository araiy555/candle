"""連（買い連続型）の検出（リアルタイム）。テスト売買（仮想）だけで使う。

板読み（boardread.py）の「買い連続型」と同じ条件を、配信1件ごとに判定する。
  - 直近30秒の買いの約定が、その日のそれまでの30秒あたりの出来高の3倍以上
  - その30秒の約定の7割以上が買い
  - 売り気配が30秒前より2ティック以上高い（売り板を食べて上がった）
寄り付き5分と15:20より後は見ない。同じ銘柄は60秒に1回まで。
検証（2026年6月・20日）では、5秒待ってから買い、5分たったら売るのが一番よかった。
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, time

from .bars import JST, in_continuous
from .flow import best_quotes, session_seconds
from .trade import tick_size

W = 30                  # 約定を見る長さ（秒）
BIG = 3.0               # ふだんの30秒の出来高の何倍
SHARE = 0.7             # 買いの割合
TICKS = 2               # 売り気配が何ティック上がったか
COOL = 60               # 同じ銘柄で次に出すまでの秒数
START = time(9, 5)      # 寄り付き5分は見ない
END = time(15, 20)
OPEN_HOURS = ((time(9, 5), time(10, 0)), (time(12, 30), time(12, 35)))   # 「寄りのあとだけ」の時間帯


@dataclass
class RunSignal:
    symbol: str
    time: datetime
    price: float
    low: float
    note: str
    conditions: list = field(default_factory=list)
    metrics: dict = field(default_factory=dict)


@dataclass
class _State:
    day: object = None
    cum: float | None = None
    ask: float | None = None
    bid: float | None = None
    last_price: float | None = None
    last_side: int = 0
    last_t: datetime | None = None
    last_signal: datetime | None = None
    trades: deque = field(default_factory=deque)     # (時刻, 出来高, 向き)
    asks: deque = field(default_factory=deque)       # (時刻, 売り気配)


CAPITAL = 1_000_000     # 連のテスト売買の元手（検証と同じ。連の売買だけで使い回す）
AM_HOURS = ((time(9, 5), time(11, 30)), (time(12, 30), time(12, 35)))     # 「午後は買わない」の時間帯


def in_open_hours(now: datetime) -> bool:
    t = now.astimezone(JST).time()
    return any(a <= t < b for a, b in OPEN_HOURS)


def in_hours(now: datetime, mode: str) -> bool:
    """連を買ってよい時間か（all=いつでも / open=寄りのあとだけ / am=午後は買わない）。"""
    if mode == "all":
        return True
    t = now.astimezone(JST).time()
    return any(a <= t < b for a, b in (OPEN_HOURS if mode == "open" else AM_HOURS))


class RunTracker:
    def __init__(self):
        self._st: dict[str, _State] = {}

    def update(self, symbol: str, msg: dict, now: datetime) -> RunSignal | None:
        now = now.astimezone(JST)
        st = self._st.setdefault(symbol, _State())
        if st.day != now.date():
            self._st[symbol] = st = _State(day=now.date())
        price, cum = msg.get("CurrentPrice"), msg.get("TradingVolume")
        ask, _q, bid = best_quotes(msg)
        if st.last_t is not None and (now - st.last_t).total_seconds() > 60:
            st.trades.clear()                 # 昼休みや受信の途切れをまたいで数えない
            st.asks.clear()
        st.last_t = now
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
                st.trades.append((now, vol, side))
                st.last_side = side
            if vol >= 0:
                st.cum = cum
            st.last_price = price
        st.ask, st.bid = ask, bid
        if ask:
            st.asks.append((now, ask))
        while st.trades and (now - st.trades[0][0]).total_seconds() > W:
            st.trades.popleft()
        while len(st.asks) > 1 and (now - st.asks[1][0]).total_seconds() >= W:
            st.asks.popleft()                 # 先頭に「30秒前の時点の売り気配」を1つ残す
        if not in_continuous(now) or not (START <= now.time() <= END) or not ask or not bid or st.cum is None:
            return None
        if st.last_signal is not None and (now - st.last_signal).total_seconds() < COOL:
            return None
        if not st.asks or (now - st.asks[0][0]).total_seconds() < W:
            return None                       # 30秒前の売り気配がまだ分からない
        elapsed = session_seconds(now)
        if elapsed < 300:
            return None
        avg = st.cum / elapsed * W            # ふだんの30秒の出来高（その日のここまでの平均）
        buy = sum(v for _t, v, s in st.trades if s > 0)
        tot = sum(v for _t, v, _s in st.trades)
        ask0 = st.asks[0][1]
        tick = tick_size((ask + bid) / 2)
        if avg <= 0 or buy < BIG * avg or buy < SHARE * tot or ask < ask0 + TICKS * tick:
            return None
        st.last_signal = now
        up = round((ask - ask0) / tick)
        note = (f"{W}秒で買い {buy:,.0f}株（ふだんの{buy / avg:.1f}倍）。"
                f"売り気配 {ask0:,.1f} → {ask:,.1f}（{up}ティック）と売り板を食べた")
        return RunSignal(symbol, now, ask, bid, note,
                         conditions=[f"30秒の買いがふだんの{BIG:g}倍以上", f"買いが{SHARE:.0%}以上",
                                     f"売り気配が{TICKS}ティック以上上がった"],
                         metrics=dict(buy=buy, total=tot, avg30=round(avg), ask0=ask0, ask=ask, ticks=up))
