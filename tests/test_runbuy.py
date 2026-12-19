from datetime import datetime, timedelta

from candle.bars import JST
from candle.engine import PaperEngine
from candle.live import LiveEngine
from candle.risk import RiskLimits, RiskManager
from candle.runbuy import RunTracker, in_open_hours
from candle.settings import TradeSettings
from candle.store import Store

T0 = datetime(2026, 11, 25, 10, 0, 0, tzinfo=JST)   # 寄り付きから1時間（ふだんは100株/秒 → 30秒で3,000株）


def m(price, cum, ask, bid):
    return {"CurrentPrice": price, "TradingVolume": cum, "Sell1": {"Price": ask, "Qty": 500}, "Buy1": {"Price": bid, "Qty": 500}}


def feed(push, start=T0, run=True):
    """40秒ふだんどおり（売り買い交互・100株/秒）のあと、run なら30秒で買いが売り板を食べて5円上がる。"""
    cum, out = 360_000, []
    for s in range(40):
        cum += 100
        px = 1001 if s % 2 else 1000
        out.append(push(m(px, cum, 1001, 1000), start + timedelta(seconds=s)))
    ask = 1001
    for s in range(40, 70):
        if run:
            cum += 1000
            if s % 6 == 0:
                ask += 1
            out.append(push(m(ask, cum, ask, ask - 1), start + timedelta(seconds=s)))
        else:
            cum += 100
            out.append(push(m(1000, cum, 1001, 1000), start + timedelta(seconds=s)))
    return [x for x in out if x], ask


def test_tracker_finds_buy_run():
    tr = RunTracker()
    sigs, ask = feed(lambda msg, t: tr.update("7203", msg, t))
    assert len(sigs) == 1                                          # 60秒に1回まで
    s = sigs[0]
    assert s.metrics["ticks"] >= 2 and s.metrics["buy"] >= 3 * s.metrics["avg30"] and "売り板を食べた" in s.note
    tr2 = RunTracker()
    assert feed(lambda msg, t: tr2.update("7203", msg, t), run=False)[0] == []
    early = RunTracker()                                           # 寄り付き5分は見ない
    assert feed(lambda msg, t: early.update("7203", msg, t), start=T0.replace(hour=9, minute=0))[0] == []
    assert in_open_hours(T0.replace(hour=9, minute=30)) and in_open_hours(T0.replace(hour=12, minute=32))
    assert not in_open_hours(T0) and not in_open_hours(T0.replace(hour=13))


def engine(cls=PaperEngine, **st):
    st.setdefault("paper_strategy", "board_run")
    rm = RiskManager(RiskLimits())
    rm.feed_ok = True
    kw = dict(broker=object()) if cls is LiveEngine else {}
    return cls(Store(":memory:"), rm, enabled=set(), trade_enabled=True,
               settings=TradeSettings(per_trade_cap=500_000, total_cap=1_000_000, **st), **kw)


def push_to(e):
    def push(msg, t):
        e.on_board("7203", msg, t)
        e.on_price("7203", msg["CurrentPrice"], t)
    return push


def test_paper_buys_after_wait_and_sells_after_hold():
    e = engine()
    waits = []
    orig = e._due_runs
    e._due_runs = lambda sym, ts: (waits.append((ts, list(e.run_wait.get(sym, [])))), orig(sym, ts))
    feed(push_to(e))
    (t,) = e.open
    assert t.strategy_id == "board_run" and t.qty == 900 and t.take_profit is None   # 元手100万円で買えるだけ（検証と同じ）
    assert (t.entry_time - t.signal_time).total_seconds() >= 5           # 5秒待ってから買った
    assert any(w for _ts, w in waits)                                    # その間は待っていた
    assert abs(t.stop - t.entry_price * 0.98) < 1e-6 and t.trail_mode == "none"
    e.on_clock(t.entry_time + timedelta(minutes=4, seconds=59))
    assert e.open
    e.on_clock(t.entry_time + timedelta(minutes=5))
    assert e.open == [] and t.exit_reason == "5分たった"


def test_run_off_hours_and_live_do_not_buy():
    e = engine(paper_strategy="dip_buy")                          # テスト売買の手法が押し目なら、連では買わない
    feed(push_to(e))
    assert not e.run_wait.get("7203") and e.open == []
    e = engine(run_hours="open")                                    # 10:00台は寄りのあとではない
    feed(push_to(e))
    assert not e.run_wait.get("7203") and e.open == []
    assert any(r["action"] == "寄りのあとの時間帯ではない" for r in e.store.recent_signals("paper"))
    e = engine(run_hours="open")
    feed(push_to(e), start=T0.replace(hour=9, minute=30))
    assert [t.strategy_id for t in e.open] == ["board_run"]
    live = engine(LiveEngine, paper_strategy="dip_buy")              # 本番も、選んだ手法が押し目なら連では買わない
    feed(push_to(live))
    assert not live.run_wait.get("7203") and not live.pending.get("7203") and live.open == []


def test_settings_validate_run():
    import pytest
    with pytest.raises(ValueError):
        TradeSettings(run_hours="x").validate()
    with pytest.raises(ValueError):
        TradeSettings(run_wait_sec=-1).validate()
    TradeSettings(paper_strategy="board_run", run_hours="open", run_wait_sec=0, run_hold_min=10).validate()


def test_paper_trades_only_the_chosen_strategy():
    e = engine(paper_strategy="dip_buy")
    k = ("board_run", "7203", T0.isoformat())
    e.notes[k] = "メモ"
    e._enter("board_run", "7203", T0, 990, 1000, T0)
    assert e.open == [] and k not in e.notes
    (row,) = e.store.recent_signals("paper")
    assert row["action"] == "テスト売買の手法ではない" and row["note"] == "メモ"
    e = engine(paper_strategy="board_run")
    e._enter("dip_buy", "7203", T0, 990, 1000, T0)
    assert e.open == []
    e._enter("board_run", "7203", T0, 990, 1000, T0)
    assert [t.strategy_id for t in e.open] == ["board_run"]
    assert TradeSettings().paper_strategy == "*"                   # （テストの中だけ。ふだんの初期値は押し目）


def test_run_am_hours_and_spread_limit():
    e = engine(run_hours="am")                                      # 10:00台は「午後は買わない」なら買う
    feed(push_to(e))
    assert [t.strategy_id for t in e.open] == ["board_run"]
    e = engine(run_hours="am")
    feed(push_to(e), start=T0.replace(hour=13, minute=0))
    assert e.open == [] and any(r["action"] == "午後は買わない" for r in e.store.recent_signals("paper"))
    e = engine(run_max_spread=0.05)                                  # 買うときのスプレッドは約0.1%
    feed(push_to(e))
    assert e.open == [] and any(r["action"] == "スプレッドが広い" for r in e.store.recent_signals("paper"))
    e = engine(run_max_spread=0.2)
    feed(push_to(e))
    assert [t.strategy_id for t in e.open] == ["board_run"]
    TradeSettings(paper_strategy="board_run", run_hours="am", run_max_spread=0.1, run_hold_min=10).validate()


def test_settings_from_form_accepts_decimal_spread():
    s = TradeSettings.from_dict({"run_max_spread": "0.1", "run_hours": "am", "run_hold_min": "10"})
    assert s.run_max_spread == 0.1 and s.run_hold_min == 10


def test_run_paper_follows_the_lab_rules_not_market_halt_or_caps():
    e = engine(daily_max_loss=1)
    e.market_state = lambda ts: dict(halt=True, level="halt", label="新規買い停止")   # 地合いの停止は連には効かない
    e.risk.realized_today = -10_000                                                   # 1日の最大損失も使わない
    feed(push_to(e))
    (t,) = e.open
    assert t.qty == 900
    assert e._run_qty("6758", 1000.0) == (0, "お金が空いていない")    # 元手100万円を連だけで使い回す（残り約9万円）
    assert e._run_qty("7203", 50.0) == (0, "同じ銘柄を保有中")
    assert e._run_qty("6861", 20_000.0) == (0, "100株でも高い")
    assert e._run_qty("9432", 150.0)[0] == 600       # 残り約9.6万円で買えるだけ


def test_run_paper_stops_at_two_percent():
    e = engine()
    feed(push_to(e))
    (t,) = e.open
    e.on_price("7203", t.entry_price * 0.985, t.entry_time + timedelta(minutes=1))   # -1.5%では売らない
    assert e.open
    e.on_price("7203", t.entry_price * 0.979, t.entry_time + timedelta(minutes=2))   # -2%を割ったら売る
    assert not e.open


def test_live_run_buys_after_wait_stops_two_percent_and_sells_after_hold():
    from test_live import FakeBroker
    br = FakeBroker()
    rm = RiskManager(RiskLimits())
    rm.feed_ok = True
    e = LiveEngine(Store(":memory:"), rm, enabled=set(), trade_enabled=True, broker=br, stop_method="server",
                   settings=TradeSettings(paper_strategy="board_run", run_hold_min=10, per_trade_cap=500_000, total_cap=1_000_000))
    e.buying_power = 5_000_000
    feed(push_to(e))
    (t,) = e.open
    assert br.sent[0][:3] == ("buy", "7203", 900)                       # 元手100万円で買えるだけ（テストと同じ）
    assert (t.entry_time - t.signal_time).total_seconds() >= 5           # 5秒待ってから注文
    br.fill(br.last("buy"), 1010)
    e.on_clock(t.entry_time + timedelta(seconds=1))
    assert t.state == "open" and abs(t.stop - 1010 * 0.98) < 1e-6         # 損切りは約定した値段の2%下
    assert br.sent[-1][0] == "stop" and br.sent[-1][3] <= 1010 * 0.98
    e.on_clock(t.entry_time + timedelta(minutes=9, seconds=59))
    assert not any(k == "close" for k, *_ in br.sent)
    e.on_clock(t.entry_time + timedelta(minutes=10, seconds=1))
    e.on_clock(t.entry_time + timedelta(minutes=10, seconds=4))
    assert any(k == "close" for k, *_ in br.sent)                        # 10分たったら売る


def test_live_buys_only_the_chosen_strategy():
    e = engine(LiveEngine)
    e._enter("dip_buy", "7203", T0, 990, 1000, T0)
    assert e.open == [] and e.store.recent_signals("live")[0]["action"] == "選んだ手法ではない"


def test_live_run_uses_buying_power_when_smaller():
    e = engine(LiveEngine)
    assert e._run_qty("7203", 1000)[1] == "信用の買付余力が分からない"
    e.buying_power = 240_000
    assert e._run_qty("7203", 1000) == (200, "entry")                   # 24万円なら1,000円の株は200株まで
    assert e._run_qty("7203", 3000)[1] == "100株でも余力が足りない"
    e.buying_power = 5_000_000
    assert e._run_qty("7203", 1000) == (1000, "entry")                  # 余力が多くても100万円まで
