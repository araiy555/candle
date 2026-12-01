from candle import discount

from helpers import make_bars


def bars(rows):
    out = make_bars([r[:4] for r in rows], "5803", start=(9, 30), minutes=1)
    for b, r in zip(out, rows):
        b.volume = r[4] if len(r) > 4 else 3000
    return out


# 1,000 から 1,040 まで上昇（途中 1,016 に押し安値＝内部流動性）。その後 1,040 → 1,014 まで押す
UP = ([(1000, 1001, 999, 1000)] * 3 + [(1000, 1006, 1000, 1005), (1005, 1012, 1004, 1011), (1011, 1020, 1010, 1019),
      (1019, 1020, 1016, 1017), (1017, 1018, 1016, 1017), (1017, 1026, 1017, 1025), (1025, 1033, 1024, 1032),
      (1032, 1040, 1031, 1039)])
DOWN = [(1039, 1039, 1030, 1031), (1031, 1032, 1022, 1023), (1023, 1024, 1017, 1018), (1018, 1019, 1014, 1015)]
TURN = [(1015, 1021, 1015, 1020)]                       # 直前の足の高値 1,019 より上で終わった


def test_signal_after_drop_into_discount_and_touch_of_internal_liquidity():
    sig = discount.detect(bars(UP + DOWN + TURN))
    m = sig.metrics
    assert (m["leg_low"], m["leg_high"], m["mid"]) == (1000, 1040, 1020)
    assert (sig.price, m["dip"], sig.target, m["pool"]) == (1020, 1014, 1040, 1016)
    assert sig.low == round(1014 * 0.9995, 4)                                # 損切りは押しの安値の少し下
    assert m["rr"] == round(20 / (1020 - 1014 * 0.9995), 2) and "割安ゾーン（1,020.0以下）" in sig.note and "内部流動性 1,016.0" in sig.note


def test_no_signal_cases():
    shallow = DOWN[:2] + [(1023, 1025, 1021, 1022), (1022, 1028, 1022, 1027)]
    assert discount.detect(bars(UP + shallow)) is None                       # 割高ゾーンで止まった（真ん中まで来ていない）
    assert discount.detect(bars(UP + DOWN + [(1015, 1018, 1014, 1016)])) is None   # まだ戻し始めていない
    broke = DOWN + [(1015, 1016, 997, 998), (998, 1004, 998, 1003)]
    assert discount.detect(bars(UP + broke)) is None                         # 上昇の起点を割った
    assert discount.detect(bars(UP + DOWN + TURN + [(1020, 1026, 1020, 1025)])) is None   # 2本目の戻りでは出さない


def test_engine_notifies_once_and_tracks_result(tmp_path):
    from datetime import timedelta
    from candle import squeeze_web
    from candle.engine import PaperEngine
    from candle.risk import RiskLimits, RiskManager
    from candle.store import Store
    store, sent = Store(tmp_path / "c.sqlite"), []
    e = PaperEngine(store, RiskManager(RiskLimits()), enabled={"tweezer_bottom"}, trade_enabled=False,
                    notify=lambda *a: sent.append(a), notify_ids={"dip_buy"})
    e.update_settings({"min_range_pct": 0})
    seq = bars(UP + DOWN + TURN + [(1020, 1026, 1020, 1025)])
    for b in seq:
        e.on_bar(b)
    assert [a[0] for a in sent] == ["割安ゾーンの押し目  5803"] and "リスクリワード 1:3.1" in sent[0][1]
    e.prices["5803"] = 1041
    e.on_clock(seq[-1].end + timedelta(minutes=1))
    (ev,) = squeeze_web.list_events(tmp_path / "c.sqlite", kind="dip")["events"]
    assert ev["metrics"]["outcome"] == "target" and e.open == []


def test_dipcheck_simulates_the_rule_on_saved_bars(tmp_path, capsys):
    from candle import dipcheck
    from candle.config import Config
    from candle.store import Store
    cfg = Config(data_dir=tmp_path, bar_minutes=1)
    store = Store(cfg.db_path)
    store.save_bars(bars(UP + DOWN + TURN + [(1020, 1030, 1019, 1029), (1029, 1041, 1028, 1040)]))
    store.conn.commit()
    t = dipcheck.simulate(store.load_bars("5803", 1))
    assert len(t) == 1 and (t[0]["entry"], t[0]["result"], t[0]["exit"], t[0]["qty"]) == (1020, "利確", 1040, 400)
    assert t[0]["pnl"] == 8000 and round(t[0]["r"], 2) == 3.07
    assert dipcheck.run(cfg, "5803", "20261124") == 0
    out = capsys.readouterr().out
    assert "09:46 買い 1,020.0 ×400株" in out and "利確 1,040.0" in out and "合計 +8,000円" in out
    assert dipcheck.run(cfg, "5803", "20261125") == 1


def test_test_mode_buys_the_dip_and_takes_profit_at_the_leg_high():
    from datetime import timedelta
    from candle.engine import PaperEngine
    from candle.risk import RiskLimits, RiskManager
    from candle.store import Store
    rm = RiskManager(RiskLimits())
    rm.feed_ok = True
    e = PaperEngine(Store(":memory:"), rm, enabled={"tweezer_bottom"}, slippage=0.0, notify=lambda *a: None)
    e.update_settings({"min_range_pct": 0, "vwap_rule": "off"})
    seq = bars(UP + DOWN + TURN)
    for b in seq:
        e.on_bar(b)
    e.on_price("5803", 1020, seq[-1].end + timedelta(seconds=1))             # 次に届いた株価で買う
    (t,) = e.open
    assert (t.strategy_id, t.entry_price, t.initial_stop, t.take_profit, t.trail_mode) == ("dip_buy", 1020, round(1014 * 0.9995, 4), 1040, "none")
    e.on_price("5803", 1030, seq[-1].end + timedelta(minutes=1))
    assert e.open                                                            # まだ途中
    e.on_price("5803", 1040, seq[-1].end + timedelta(minutes=2))
    assert e.open == []
    (done,) = e.store.load_trades("paper")
    assert (done.exit_reason, done.exit_price, done.pnl()) == ("利確", 1040, 20 * done.qty)
    e2 = PaperEngine(Store(":memory:"), rm, enabled={"tweezer_bottom"}, slippage=0.0, notify=lambda *a: None)
    e2.update_settings({"min_range_pct": 0, "vwap_rule": "off", "dip_trade": "off"})
    for b in seq:
        e2.on_bar(b)
    e2.on_price("5803", 1020, seq[-1].end + timedelta(seconds=1))
    assert e2.open == []                                                     # 「しない」にすれば買わない


def test_result_is_filled_from_saved_bars_after_restart(tmp_path):
    from datetime import date, timedelta
    from candle import squeeze_web
    from candle.engine import PaperEngine
    from candle.risk import RiskLimits, RiskManager
    from candle.store import Store
    store = Store(tmp_path / "c.sqlite")
    e = PaperEngine(store, RiskManager(RiskLimits()), enabled={"tweezer_bottom"}, trade_enabled=False,
                    notify=lambda *a: None, notify_ids={"dip_buy"})
    e.update_settings({"min_range_pct": 0})
    seq = bars(UP + DOWN + TURN + [(1020, 1030, 1019, 1029), (1029, 1041, 1028, 1040)])
    store.save_bars(seq)
    for b in seq[:16]:
        e.on_bar(b)                                                     # 合図が出たところで止まった（起動し直し）
    db = tmp_path / "c.sqlite"
    assert squeeze_web.list_events(db, kind="dip")["events"][0]["metrics"]["outcome"] is None
    e2 = PaperEngine(store, RiskManager(RiskLimits()), enabled={"tweezer_bottom"}, trade_enabled=False,
                     notify=lambda *a: None, notify_ids={"dip_buy"})
    e2.load_history(["5803"], 1, today=date(2026, 11, 25))             # 次の日に起動
    m = squeeze_web.list_events(db, kind="dip")["events"][0]["metrics"]
    assert (m["outcome"], m["result_price"], m["from_saved_bars"]) == ("target", 1040, True)


def test_no_buy_when_lower_liquidity_remains_or_too_late():
    # 上昇の途中に押し安値 1,010（割安ゾーンの中）がある。押しが 1,014 で止まると、1,010 が下に残っている
    up = ([(1000, 1001, 999, 1000)] * 3 + [(1000, 1008, 1000, 1007), (1007, 1014, 1012, 1013), (1013, 1014, 1010, 1011),
          (1011, 1015, 1011, 1014), (1014, 1020, 1013, 1019), (1019, 1030, 1018, 1029), (1029, 1040, 1028, 1039)])
    assert discount.detect(bars(up + DOWN + TURN)) is None                 # 下に流動性が残っている → 見送り
    deep = DOWN[:-1] + [(1018, 1019, 1008, 1009), (1009, 1016, 1009, 1015), (1015, 1021, 1014, 1020)]
    sig = discount.detect(bars(up + deep))
    assert sig is not None and sig.metrics["dip"] == 1008                  # 1,010 を食ってから戻した → 買い
    late = make_bars([r[:4] for r in UP + DOWN + TURN], "5803", start=(14, 20), minutes=1)
    assert discount.detect(late) is None                                   # 14:30 より後は買わない
