from dataclasses import dataclass

import pytest

from candle import discount

from helpers import make_bars

REAL_PARAMS = discount.DipParams


@dataclass(frozen=True)
class OldParams(REAL_PARAMS):
    """このファイルの足は、検証前のルール（損切りは押しの安値の0.05%下、1時間足・昼休みの条件なし）で作ってある。"""
    stop_buffer: float = 0.0005
    htf_up: bool = False
    use_vwap: bool = True
    lunch_exit: str = ""
    last_entry: str = "14:30"
    be_at: float = 1.0
    no_retry: bool = False
    max_entry_pos: float = 0.5


@pytest.fixture(autouse=True)
def _old_rules(monkeypatch):
    monkeypatch.setattr(discount, "DipParams", OldParams)


def bars(rows, start=(9, 30)):
    out = make_bars([r[:4] for r in rows], "5803", start=start, minutes=1)
    for b, r in zip(out, rows):
        b.volume = r[4] if len(r) > 4 else 3000
    return out


# 1,000 から 1,050 まで上昇（途中 1,016 に押し安値＝内部流動性）。真ん中は 1,025。その後 1,010 まで押す（割安ゾーン）
UP = ([(1000, 1001, 999, 1000)] * 3 + [(1000, 1006, 1000, 1005), (1005, 1012, 1006, 1011), (1011, 1020, 1010, 1019),
      (1019, 1020, 1016, 1017), (1017, 1018, 1016, 1017), (1017, 1026, 1017, 1025), (1025, 1033, 1024, 1032),
      (1032, 1040, 1031, 1039), (1039, 1050, 1038, 1049)])
DOWN = [(1049, 1049, 1030, 1031), (1031, 1032, 1018, 1019), (1019, 1021, 1017, 1020),   # 1,021 が押しの途中の戻り高値
        (1020, 1020, 1012, 1013), (1013, 1014, 1010, 1011)]
BOUNCE = [(1011, 1016, 1011, 1015)]                     # 戻し始めたが、まだ戻り高値 1,021 は抜けていない
CONFIRM = [(1015, 1023, 1014, 1022)]                    # 戻り高値 1,021 を終値で上に抜けた（まだ割安ゾーンの中）
AFTER = [(1022, 1035, 1021, 1034), (1034, 1051, 1033, 1050)]   # その後、上昇の高値 1,050 に届く


def test_buy_after_drop_into_discount_and_confirmation_of_the_rise():
    assert discount.detect(bars(UP + DOWN + BOUNCE)) is None                # まだ確認できていない
    sig = discount.detect(bars(UP + DOWN + BOUNCE + CONFIRM))
    m = sig.metrics
    assert (m["leg_low"], m["leg_high"], m["mid"]) == (1000, 1050, 1025)
    assert (sig.price, m["dip"], m["confirm"], sig.target, m["pool"]) == (1022, 1010, 1021, 1050, 1016)
    assert sig.low == round(1010 * 0.9995, 4)                                # 損切りは押しの安値の少し下
    assert m["rr"] == round(28 / (1022 - 1010 * 0.9995), 2) and m["rr"] >= 2
    assert "割安ゾーン（1,025.0以下）" in sig.note and "戻り高値 1,021.0 を抜けた" in sig.note


def test_no_buy_when_the_price_is_back_in_the_premium_zone_or_rr_is_short():
    high = [(1015, 1030, 1014, 1029)]                                        # 確認した時には、真ん中 1,025 より上
    assert discount.detect(bars(UP + DOWN + BOUNCE + high)) is None
    shallow_leg = UP[:-1]                                                    # 上昇が 1,040 まで（真ん中 1,020）
    low_rr = [(1039, 1039, 1030, 1031), (1031, 1032, 1018, 1019), (1019, 1021, 1017, 1020),
              (1020, 1020, 1012, 1013), (1013, 1014, 1006, 1007), (1007, 1013, 1007, 1012), (1012, 1019, 1011, 1018)]
    assert discount.detect(bars(shallow_leg + low_rr)) is None              # 利確 1,040 まで 22円、損切りまで 12.5円 → 1:1.8


def test_no_signal_cases():
    shallow = [(1049, 1049, 1030, 1031), (1031, 1032, 1027, 1028), (1028, 1036, 1028, 1035)]
    assert discount.detect(bars(UP + shallow)) is None                       # 割高ゾーンで止まった（真ん中まで来ていない）
    broke = DOWN + [(1011, 1012, 997, 998), (998, 1004, 998, 1003), (1003, 1023, 1003, 1022)]
    assert discount.detect(bars(UP + broke)) is None                         # 上昇の起点を割った
    later = UP + DOWN + BOUNCE + CONFIRM + [(1022, 1024, 1021, 1023)]
    assert discount.detect(bars(later)) is None                              # 2本目では出さない（確認済み）
    assert discount.detect(bars(UP + DOWN + BOUNCE + CONFIRM, start=(14, 15))) is None   # 14:30 より後は買わない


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
    seq = bars(UP + DOWN + BOUNCE + CONFIRM + [(1022, 1024, 1021, 1023)])
    for b in seq:
        e.on_bar(b)
    assert [a[0] for a in sent] == ["割安ゾーンの押し目  5803"] and "利確 1,050.0" in sent[0][1]
    e.prices["5803"] = 1051
    e.on_clock(seq[-1].end + timedelta(minutes=1))
    (ev,) = squeeze_web.list_events(tmp_path / "c.sqlite", kind="dip")["events"]
    assert ev["metrics"]["outcome"] == "target" and e.open == []


def test_test_mode_buys_and_takes_profit_at_the_leg_high():
    from datetime import timedelta
    from candle.engine import PaperEngine
    from candle.risk import RiskLimits, RiskManager
    from candle.store import Store
    rm = RiskManager(RiskLimits())
    rm.feed_ok = True
    e = PaperEngine(Store(":memory:"), rm, enabled={"tweezer_bottom"}, slippage=0.0, notify=lambda *a: None)
    e.update_settings({"min_range_pct": 0, "vwap_rule": "off"})
    seq = bars(UP + DOWN + BOUNCE + CONFIRM)
    for b in seq:
        e.on_bar(b)
    e.on_price("5803", 1022, seq[-1].end + timedelta(seconds=1))             # 次に届いた株価で買う
    (t,) = e.open
    assert (t.strategy_id, t.entry_price, t.initial_stop, t.take_profit, t.trail_mode) == \
        ("dip_buy", 1022, round(1010 * 0.9995, 4), 1050, "r_step")
    e.on_price("5803", 1040, seq[-1].end + timedelta(minutes=1))
    assert e.open and e.open[0].stop == e.open[0].entry_price      # +1R（約12.5円）上がったので、損切りを建値へ引き上げ
    e.on_price("5803", 1050, seq[-1].end + timedelta(minutes=2))
    (done,) = e.store.load_trades("paper")
    assert (done.exit_reason, done.exit_price, done.pnl()) == ("利確", 1050, 28 * done.qty)
    e2 = PaperEngine(Store(":memory:"), rm, enabled={"tweezer_bottom"}, slippage=0.0, notify=lambda *a: None)
    e2.update_settings({"min_range_pct": 0, "vwap_rule": "off", "dip_trade": "off"})
    for b in seq:
        e2.on_bar(b)
    e2.on_price("5803", 1022, seq[-1].end + timedelta(seconds=1))
    assert e2.open == []                                                     # 「しない」にすれば買わない


def test_result_is_filled_from_saved_bars_after_restart(tmp_path):
    from datetime import date
    from candle import squeeze_web
    from candle.engine import PaperEngine
    from candle.risk import RiskLimits, RiskManager
    from candle.store import Store
    store = Store(tmp_path / "c.sqlite")
    e = PaperEngine(store, RiskManager(RiskLimits()), enabled={"tweezer_bottom"}, trade_enabled=False,
                    notify=lambda *a: None, notify_ids={"dip_buy"})
    e.update_settings({"min_range_pct": 0})
    seq = bars(UP + DOWN + BOUNCE + CONFIRM + AFTER)
    store.save_bars(seq)
    for b in seq[:19]:
        e.on_bar(b)                                                     # 合図が出たところで止まった（起動し直し）
    db = tmp_path / "c.sqlite"
    assert squeeze_web.list_events(db, kind="dip")["events"][0]["metrics"]["outcome"] is None
    e2 = PaperEngine(store, RiskManager(RiskLimits()), enabled={"tweezer_bottom"}, trade_enabled=False,
                     notify=lambda *a: None, notify_ids={"dip_buy"})
    e2.load_history(["5803"], 1, today=date(2026, 11, 25))
    m = squeeze_web.list_events(db, kind="dip")["events"][0]["metrics"]
    assert (m["outcome"], m["result_price"], m["from_saved_bars"]) == ("target", 1050, True)


def test_dipcheck_simulates_the_rule_on_saved_bars(tmp_path, capsys):
    from candle import dipcheck
    from candle.config import Config
    from candle.store import Store
    cfg = Config(data_dir=tmp_path, bar_minutes=1)
    store = Store(cfg.db_path)
    store.save_bars(bars(UP + DOWN + BOUNCE + CONFIRM + AFTER))
    store.conn.commit()
    t = dipcheck.simulate(store.load_bars("5803", 1))
    assert len(t) == 1 and (t[0]["entry"], t[0]["result"], t[0]["exit"], t[0]["qty"]) == (1022, "利確", 1050, 400)
    assert t[0]["pnl"] == 11200
    assert dipcheck.run(cfg, "5803", "20261124") == 0
    out = capsys.readouterr().out
    assert "買い 1,022.0 ×400株" in out and "合計 +11,200円" in out


def test_dipbt_fetches_past_bars_and_compares_variants(tmp_path, monkeypatch, capsys):
    import json as _json
    from candle import dipcheck
    from candle.config import Config
    from candle.store import Store
    cfg = Config(data_dir=tmp_path, bar_minutes=1)
    Store(cfg.db_path).save_watchlist("2026-11-24", [dict(rank=1, symbol="5803", name="フジクラ")])
    day = bars(UP + DOWN + BOUNCE + CONFIRM + AFTER)

    class R:
        status_code = 200

        def __init__(self, interval):
            self.interval = interval

        def json(self):
            if self.interval != "1m":
                return {"chart": {"result": []}}
            q = {k: [getattr(b, k) for b in day] for k in ("open", "high", "low", "close", "volume")}
            return {"chart": {"result": [{"timestamp": [int(b.start.timestamp()) for b in day],
                                          "indicators": {"quote": [q]}}]}}

    import requests
    monkeypatch.setattr(requests, "get", lambda url, params=None, **kw: R(params["interval"]))
    monkeypatch.setattr("time.sleep", lambda s: None)
    assert dipcheck.fetch_and_compare(cfg) == 0
    out = capsys.readouterr().out
    assert "1分足（約1か月）：1日・1銘柄" in out and "今のルール" in out and "利確をすぐ上の流動性に" in out
    assert "1回  勝率 100%  合計    +11,200円" in out


def test_dipbt_replays_past_bars_through_the_real_engine(tmp_path, monkeypatch, capsys):
    from candle import dipcheck
    from candle.config import Config
    from candle.store import Store
    cfg = Config(data_dir=tmp_path, bar_minutes=1)
    Store(cfg.db_path).save_watchlist("2026-11-24", [dict(rank=1, symbol="5803", name="フジクラ")])
    day = bars(UP + DOWN + BOUNCE + CONFIRM + AFTER)
    index_px = {"down": False}

    class R:
        status_code = 200

        def __init__(self, url, interval):
            self.url, self.interval = url, interval

        def json(self):
            if self.interval != "1m":
                return {"chart": {"result": []}}
            idx = "%5EN225" in self.url
            px = [(38000 * (0.99 if index_px["down"] and i > 0 else 1)) for i in range(len(day))]
            q = ({k: px for k in ("open", "high", "low", "close")} | {"volume": [0] * len(day)} if idx else
                 {k: [getattr(b, k) for b in day] for k in ("open", "high", "low", "close", "volume")})
            return {"chart": {"result": [{"timestamp": [int(b.start.timestamp()) for b in day],
                                          "indicators": {"quote": [q]}}]}}

    import requests
    monkeypatch.setattr(requests, "get", lambda url, params=None, **kw: R(url, params["interval"]))
    monkeypatch.setattr("time.sleep", lambda s: None)
    assert dipcheck.dip_backtest(cfg) == 0
    out = capsys.readouterr().out
    assert "今のルール" in out and "1日・1銘柄" in out and "地合いの判定なし" in out and "前のルール" in out
    assert "5803 買 1,022.5" in out and "利確 1,050.5" in out           # 買いは0.05%のすべり込み
    # 日経平均が始値から1%下げている日は、地合いの判定で買わない
    (tmp_path / "yahoo_fetched.json").unlink()
    index_px["down"] = True
    import sqlite3
    c = sqlite3.connect(cfg.db_path); c.execute("DELETE FROM bars WHERE symbol='N225'"); c.commit(); c.close()
    assert dipcheck.dip_backtest(cfg) == 0
    out = capsys.readouterr().out
    line = next(x for x in out.splitlines() if x.strip().startswith("今のルール "))
    assert "取引 0回" in line
    assert "+11,185円" in next(x for x in out.splitlines() if "地合いの判定なし" in x)


def test_volume_and_5min_confirmation_options():
    from dataclasses import replace
    p = discount.DipParams()
    seq = UP + DOWN + BOUNCE
    assert discount.detect(bars(seq + CONFIRM), replace(p, vol_mult=1.5)) is None          # 出来高がふだんと同じ
    loud = [CONFIRM[0] + (6000,)]
    assert discount.detect(bars(seq + loud), replace(p, vol_mult=1.5)) is not None          # 出来高が2倍
    assert discount.detect(bars(seq + CONFIRM), replace(p, confirm_tf=5)) is None           # 5分足がまだ確定していない
    # 5分足：9:45〜の戻り（高値1,019）を、9:55〜の5分足の終値 1,021 で上に抜けた
    after = [(1049, 1049, 1030, 1031), (1031, 1032, 1018, 1019), (1019, 1020, 1015, 1016),
             (1016, 1017, 1015, 1016), (1016, 1019, 1016, 1018), (1018, 1019, 1017, 1018), (1018, 1019, 1016, 1017),
             (1017, 1018, 1016, 1017.5),
             (1017, 1017, 1012, 1013), (1013, 1013, 1010, 1011), (1011, 1014, 1011, 1013), (1013, 1016, 1012, 1015),
             (1015, 1016, 1014, 1015),
             (1015, 1018, 1015, 1017), (1017, 1020, 1017, 1019), (1019, 1021, 1018, 1020), (1020, 1022, 1019, 1021)]
    five = replace(p, confirm_tf=5)
    assert discount.detect(bars(UP + after), five) is None                                   # 9:58 で、まだ途中
    sig = discount.detect(bars(UP + after + [(1021, 1022, 1020, 1021)]), five)
    assert sig is not None and sig.metrics["confirm"] == 1019 and sig.price == 1021


def test_new_rules_need_a_rising_hourly_trend_ignore_vwap_and_exit_before_lunch():
    from dataclasses import replace
    from datetime import timedelta
    from candle.engine import PaperEngine
    from candle.risk import RiskLimits, RiskManager
    from candle.store import Store
    real = REAL_PARAMS()
    assert real.stop_buffer == 0.003 and real.htf_up and not real.use_vwap
    assert (real.last_entry, real.be_at, real.no_retry) == ("11:30", 2.0, True)
    import math
    px = [900 + 5 * i + 20 * math.sin(i * math.pi / 3) for i in range(20)]   # 波を打ちながら上がる1時間足
    rising = make_bars([(round(a), round(max(a, b)) + 3, round(min(a, b)) - 3, round(b)) for a, b in zip(px, px[1:])],
                       "5803", start=(9, 0), day=20, minutes=60)

    def engine(start, hourly):
        rm = RiskManager(RiskLimits())
        rm.feed_ok = True
        e = PaperEngine(Store(":memory:"), rm, enabled=set(), slippage=0.0, notify=lambda *a: None)
        e.update_settings({"min_range_pct": 0, "vwap_rule": "above"})
        e.dip_params = replace(OldParams(), htf_up=True, use_vwap=False, lunch_exit="11:25")
        if hourly:
            e.hourly_past["5803"] = rising
        seq = bars(UP + DOWN + BOUNCE + CONFIRM, start=start)
        for b in seq:
            e.on_bar(b)
        e.quotes["5803"] = {"VWAP": 1030}                                    # VWAPより下でも買う
        e.on_price("5803", 1022, seq[-1].end + timedelta(seconds=1))
        return e, seq

    e, _ = engine((9, 30), hourly=False)
    assert e.open == []                                                      # 1時間足が上向きと分からないので買わない
    assert any("1時間足が上向きでない" in str(s.values()) for s in e.store.recent_signals("paper"))
    e, seq = engine((11, 0), hourly=True)
    (t,) = e.open
    e.on_clock(seq[-1].end.replace(minute=25))                               # 11:25、利益が出ていない
    (done,) = e.store.load_trades("paper")
    assert done.exit_reason == "昼休み前の決済"
    e, seq = engine((11, 0), hourly=True)
    e.on_price("5803", 1030, seq[-1].end + timedelta(minutes=2))
    e.on_clock(seq[-1].end.replace(minute=25))
    assert len(e.open) == 1                                                  # 利益が出ている分は持ったまま


def test_breakeven_can_wait_for_more_profit():
    from datetime import datetime
    from candle.trade import Trade
    t0 = datetime(2026, 11, 24, 10, 0)
    t = Trade("paper", "dip_buy", "5803", t0, t0, 1000, 100, 990, 990, high=1000, trail_mode="r_step", trail_value=1.5)
    assert t.next_raise() == (1015, 1000)
    t.trail(1012)
    assert t.stop == 990                                   # +1.2R ではまだ上げない
    t.trail(1015)
    assert t.stop == 1000 and t.next_raise() == (1025, 1010)   # +1.5Rで買値、+2.5Rで+1R
    t.trail(1025)
    assert t.stop == 1010
    old = Trade("paper", "x", "5803", t0, t0, 1000, 100, 990, 990, high=1000, trail_mode="r_step", trail_value=0.5)
    old.trail(1010)
    assert old.stop == 1000 and old.next_raise() == (1020, 1010)   # 1未満は今までどおり +1Rで買値


def test_no_retry_after_a_loss_on_the_same_day():
    from dataclasses import replace
    from datetime import timedelta
    from candle.engine import PaperEngine
    from candle.risk import RiskLimits, RiskManager
    from candle.store import Store
    rm = RiskManager(RiskLimits())
    rm.feed_ok = True
    e = PaperEngine(Store(":memory:"), rm, enabled=set(), slippage=0.0, notify=lambda *a: None)
    e.update_settings({"min_range_pct": 0, "vwap_rule": "off"})
    e.dip_params = replace(OldParams(), no_retry=True)
    seq = bars(UP + DOWN + BOUNCE + CONFIRM)
    e._dip_lost.add(("5803", seq[0].start.date()))
    for b in seq:
        e.on_bar(b)
    e.on_price("5803", 1022, seq[-1].end + timedelta(seconds=1))
    assert e.open == []
    assert any("今日この銘柄で損切りになった" in str(s.values()) for s in e.store.recent_signals("paper"))


def test_runner_keeps_the_trade_past_the_target_and_trails_by_percent():
    from dataclasses import replace
    from datetime import timedelta
    from candle.engine import PaperEngine
    from candle.risk import RiskLimits, RiskManager
    from candle.store import Store
    rm = RiskManager(RiskLimits())
    rm.feed_ok = True
    e = PaperEngine(Store(":memory:"), rm, enabled=set(), slippage=0.0, notify=lambda *a: None)
    e.update_settings({"min_range_pct": 0, "vwap_rule": "off"})
    e.dip_params = replace(OldParams(), runner_pct=0.5)
    seq = bars(UP + DOWN + BOUNCE + CONFIRM)
    for b in seq:
        e.on_bar(b)
    t0 = seq[-1].end
    e.on_price("5803", 1022, t0 + timedelta(seconds=1))
    e.on_price("5803", 1050, t0 + timedelta(minutes=1))                     # 利確の値段（上昇の高値）
    (t,) = e.open                                                            # 売らずに持ったまま
    assert (t.take_profit, t.trail_mode, t.stop) == (None, "percent", 1050 * 0.995)
    e.on_price("5803", 1080, t0 + timedelta(minutes=2))
    assert e.open[0].stop == 1080 * 0.995
    e.on_price("5803", 1074, t0 + timedelta(minutes=3))                     # 高値から0.5%超下げた
    (done,) = e.store.load_trades("paper")
    assert (done.exit_reason, done.exit_price) == ("トレーリング", 1074)


def test_sim_zones_match_what_the_rule_sees():
    """シミュレーションの割高・割安ゾーンは、手法が買うと判定した時点の上昇（安値・高値）と同じ。"""
    from candle.lab import dip_zones
    day = bars(UP + DOWN + BOUNCE + CONFIRM + AFTER)
    zones = dip_zones(day, discount.DipParams())
    hits = [(k, discount.detect(day[:k + 1], discount.DipParams())) for k in range(len(day))]
    k, sig = next((k, s) for k, s in hits if s)
    t = day[k].start.strftime("%H:%M")
    z = [q for q in zones if q[0] <= t][-1]
    assert (z[2], z[3]) == (sig.metrics["leg_low"], sig.metrics["leg_high"])
    assert zones[0][1] is None                     # 足が少ないうちは上昇なし


def test_sim_returns_signals_with_skip_reason(tmp_path):
    from datetime import timedelta
    from candle import lab
    from candle.config import Config
    from candle.store import Store
    cfg = Config(data_dir=tmp_path, bar_minutes=1)
    st = Store(cfg.db_path)
    base = bars(UP + DOWN + BOUNCE + CONFIRM + AFTER)
    for n in range(2):
        st.save_bars([type(b)(b.symbol, b.start + timedelta(days=n), 1, b.open, b.high, b.low, b.close, b.volume,
                              b.ticks, b.complete, b.vwap) for b in base])
    day2 = (base[0].start + timedelta(days=1)).strftime("%Y-%m-%d")
    # 画面の入力（htf_up=False など）は使わず、テスト売買と同じ条件（1時間足が上向きのときだけ買う）で流す
    r = lab.run_sim(cfg, dict(source="local", day=day2, ndays=2, htf_up=False, last_entry="14:30"))
    assert [len(x["trades"]) for x in r["sessions"]] == [0, 0]
    sess = r["sessions"][-1]
    assert sess["signals"][0][3] == "1時間足が上向きでない"                     # 見送りは理由つきで返す
    ck = sess["checks"]["5803"]
    assert any(k == len(r["stages"]) and "合図" in why for _, k, why in ck)    # 条件がそろった足
    assert any(0 <= k < len(r["stages"]) and why for _, k, why in ck)         # そろわない足は、足りない条件
    assert sess["zones"]["5803"]
    r = lab.run_sim(cfg, dict(source="local", day=day2, ndays=2, compare=True))   # 期間のまとめと、追加の条件との比較
    assert [c["name"] for c in r["compare"]][0] == "今のルール" and len(r["compare"]) == 5
    assert r["summary"]["days"] == 2 and "max_dd" in r["summary"] and r["report"][0].startswith("期間")


def test_dip_funnel_counts_how_far_each_symbol_got(tmp_path, monkeypatch):
    from datetime import timedelta
    from candle import lab
    from candle.config import Config
    base = bars(UP + DOWN + BOUNCE + CONFIRM + AFTER)
    days = {("5803", (base[0].start + timedelta(days=n)).strftime("%Y-%m-%d")):
            [type(b)(b.symbol, b.start + timedelta(days=n), 1, b.open, b.high, b.low, b.close, b.volume, b.ticks,
                     b.complete, b.vwap) for b in base] for n in range(2)}
    monkeypatch.setattr(lab, "_load_s3_minutes", lambda *a: (days, dict(fut={}, topix={}), {"5803": "フジクラ"}))
    lines = []
    r = lab.dip_funnel(Config(data_dir=tmp_path), ndays=1, out=lines.append)
    (d,) = r["days"].values()
    assert d["symbols"] == 1 and d["reach"][:3] == [1, 1, 1]
    assert any("合図" in x for x in lines) and any("1. 上昇あり" in x for x in lines)


def test_extra_conditions_for_comparison():
    from dataclasses import replace
    day = bars(UP + DOWN + BOUNCE + CONFIRM)
    p = discount.DipParams()
    assert discount.detect(day, p) is not None
    tr = {}
    assert discount.detect(day, replace(p, max_entry_pos=0.4), tr) is None and "押しが浅い" in tr["why"]   # 1,022 は下から44%
    assert discount.detect(day, replace(p, skip_open_leg_min=15)) is not None                         # 9:30 からの上昇は使う
    early = bars(UP + DOWN + BOUNCE + CONFIRM, start=(9, 0))
    tr = {}
    assert discount.detect(early, replace(p, skip_open_leg_min=15), tr) is None and "寄り付き" in tr["why"]


def test_run_day_compares_variants_and_writes_summary(tmp_path):
    from datetime import timedelta
    from candle import lab
    from candle.config import Config
    from candle.store import Store
    cfg = Config(data_dir=tmp_path, bar_minutes=1)
    st = Store(cfg.db_path)
    base = bars(UP + DOWN + BOUNCE + CONFIRM + AFTER)
    for n in range(3):
        st.save_bars([type(b)(b.symbol, b.start + timedelta(days=n), 1, b.open, b.high, b.low, b.close, b.volume,
                              b.ticks, b.complete, b.vwap) for b in base])
    st.save_watchlist("2026-11-24", [dict(rank=1, symbol="5803", name="フジクラ")])
    r = lab.run_day(cfg, dict(source="local", all_symbols=True, htf_up=False, last_entry="14:30", compare=True))
    names = [c["name"] for c in r["compare"]]
    assert names[0] == "今のルール" and len(names) == 5
    assert r["compare"][0]["n"] == r["summary"]["n"] == 3
    assert r["compare"][1]["n"] == 3                       # 前のルール（真ん中まで）：この足では買う
    assert any(x.startswith("まとめ") for x in r["report"]) and any(x.startswith("注意") for x in r["report"])


def test_trade_keeps_data_at_entry(tmp_path):
    import json
    from candle import lab, web
    from candle.config import Config
    from candle.store import Store
    days = {("5803", "2026-11-24"): bars(UP + DOWN + BOUNCE + CONFIRM + AFTER)}
    cfg = Config(data_dir=tmp_path, bar_minutes=1)
    (t,), _ = lab._replay(cfg, days, dict(fut={}, topix={}), dict(htf_up=False, last_entry="14:30"), "dip", 1)
    info = json.loads(t.entry_info)
    assert info["entry"] == t.entry_price and info["stop"] == t.initial_stop and info["target"] == 1050
    assert [c["key"] for c in info["conditions"]][:2] == ["leg", "drop"]
    assert info["zone"]["mid"] == 1025 and 0 < info["zone"]["pos_pct"] < 50       # 割安ゾーンで買った
    assert info["vwap"] and info["bars"] and info["market"]["level"]
    st = Store(cfg.db_path)
    t.id = None
    st.save_trade(t)
    assert web.trade_info(cfg.db_path, t.id)["zone"]["mid"] == 1025
    assert web.trade_info(cfg.db_path, 999) is None


def test_live_rule_buys_only_deep_dips():
    """テスト売買の押し目買いは「深い押しだけ」（上昇の下から4割より下）。"""
    assert REAL_PARAMS().max_entry_pos == 0.4
