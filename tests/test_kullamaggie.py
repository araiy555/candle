from datetime import datetime, timedelta

from candle.bars import JST, Bar
from candle.kullamaggie import (BreakoutParams, Scanner, breakout_setup, breakout_triggered, ep_check,
                                session_fraction)

D0 = datetime(2026, 9, 1, 9, 0, tzinfo=JST)


def day(i, o, h, l, c, v=1_000_000, sym="5803"):
    return Bar(sym, D0 + timedelta(days=i), 1440, o, h, l, c, v)


def vcp_daily(sym="5803"):
    """100日：60日かけて 1000→1600 に上げ、その後40日、だんだん値幅を狭めながら 1500〜1600 で横ばい。"""
    bars = [day(i, 1000, 1010, 990, 1000, sym=sym) for i in range(30)]
    for i in range(60):
        p = 1000 + 10 * i
        bars.append(day(30 + i, p, p + 15, p - 5, p + 10, sym=sym))
    widths = [60] * 10 + [40] * 10 + [25] * 10 + [8] * 10
    for i, w in enumerate(widths):
        c = 1590 - w / 4 + (i % 2) * 2
        bars.append(day(90 + i, c, 1600 - (60 - w) / 10, 1600 - w, c, 700_000, sym=sym))
    return bars


def test_breakout_setup_finds_a_tight_base_after_a_big_run():
    s = breakout_setup(vcp_daily())
    assert s is not None
    assert s["gain"] >= 0.3 and s["contraction"] < 0.75 and s["pivot"] >= s["close"]


def test_breakout_setup_rejects_weak_or_loose_stocks():
    flat = [day(i, 1000, 1010, 990, 1000) for i in range(130)]
    assert breakout_setup(flat) is None                       # 上げていない
    loose = vcp_daily()
    loose[-5:] = [day(125 + i, 1550, 1620, 1480, 1560 + i) for i in range(5)]
    assert breakout_setup(loose) is None                      # 値幅が縮んでいない
    assert breakout_setup(vcp_daily(), BreakoutParams(min_turnover=1e13)) is None   # 売買代金が少ない


def test_breakout_trigger_needs_price_over_pivot_and_heavy_volume():
    s = dict(pivot=1600.0, avg_volume=1_000_000)
    t = datetime(2026, 12, 7, 10, 6, tzinfo=JST)              # 66分＝取引時間の2割
    assert session_fraction(t) == 66 / 330
    assert not breakout_triggered(s, 1599, 900_000, t)
    assert not breakout_triggered(s, 1610, 250_000, t)        # 普段のペース（20万株）の1.25倍しかない
    assert breakout_triggered(s, 1610, 350_000, t)


def five(i, o, h, l, c, v, sym="7011"):
    return Bar(sym, datetime(2026, 12, 7, 9, 0, tzinfo=JST) + timedelta(minutes=5 * i), 5, o, h, l, c, v)


def test_ep_needs_a_10pct_gap_and_a_full_days_volume():
    daily = [Bar("7011", datetime(2026, 11, 1, 9, 0, tzinfo=JST) + timedelta(days=i), 1440, 1000, 1010, 990, 1000, 500_000)
             for i in range(30)]
    today = [five(0, 1120, 1150, 1110, 1140, 300_000), five(1, 1140, 1160, 1130, 1155, 250_000)]
    e = ep_check(daily, today)
    assert e["ok"] and round(e["gap"], 2) == 0.12 and e["first_high"] == 1150
    assert ep_check(daily, today[:1])["ok"] is False          # 出来高がまだ普段の1日分に届いていない
    small = [five(0, 1050, 1150, 1040, 1140, 900_000)]
    assert ep_check(daily, small) is None                     # 窓が +5% しかない


def test_scanner_notifies_breakout_list_and_trigger_once():
    sent = []
    sc = Scanner(lambda t, b, s: sent.append((t, b, s)), daily_fetcher=vcp_daily, pause=0)
    found = sc.scan_breakouts(["5803", "8035"], now=datetime(2027, 1, 12, 8, 50, tzinfo=JST))
    assert len(found) == 2 and sent[0][0] == "クラマギ式 ブレイクアウト候補 2件"
    t = datetime(2027, 1, 12, 10, 6, tzinfo=JST)
    pivot = found[0]["pivot"]
    sc.check_breakouts({"5803": pivot + 5}, {"5803": 10_000_000}, t)
    sc.check_breakouts({"5803": pivot + 9}, {"5803": 10_000_000}, t)
    assert [x[0] for x in sent[1:]] == ["クラマギ式 ブレイクアウト  5803"]


def test_scanner_ep_from_ranking():
    sent = []
    daily = [Bar("7011", datetime(2026, 11, 1, 9, 0, tzinfo=JST) + timedelta(days=i), 1440, 1000, 1010, 990, 1000, 500_000)
             for i in range(30)]
    today = [five(0, 1120, 1150, 1110, 1140, 600_000)]
    sc = Scanner(lambda t, b, s: sent.append((t, b, s)), ranking=lambda: [
        {"Symbol": "7011", "SymbolName": "三菱重工", "ChangePercentage": 15.0, "CurrentPrice": 1160},
        {"Symbol": "9984", "ChangePercentage": 3.0}],
        daily_fetcher=lambda s: daily, intraday_fetcher=lambda s: today, pause=0)
    out = sc.scan_ep(datetime(2026, 12, 7, 9, 20, tzinfo=JST))
    assert len(out) == 1 and "上抜け済み" in sent[0][1] and sent[0][0].endswith("7011 三菱重工")
    assert sc.scan_ep(datetime(2026, 12, 7, 9, 21, tzinfo=JST)) == []    # 同じ銘柄は1回だけ


def test_scanner_says_when_there_are_no_breakout_candidates():
    sent = []
    sc = Scanner(lambda t, b, s: sent.append((t, b, s)), daily_fetcher=lambda s: [], pause=0)
    assert sc.scan_breakouts(["5803"], now=datetime(2026, 12, 8, 8, 50, tzinfo=JST)) == []
    assert sent[0][0] == "クラマギ式 ブレイクアウト候補なし" and "1銘柄" in sent[0][1]
