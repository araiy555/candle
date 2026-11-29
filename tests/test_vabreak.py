from datetime import timedelta

from candle import mtf, vabreak
from candle.vabreak import VaParams, detect, structure, valid, value_area

from helpers import make_bars


def rows15(spec):
    """15分足の (始値, 高値, 安値, 終値, 出来高) の並びを、1分足15本ずつに直す（始値→安値→高値→終値と動く）。"""
    out, vols = [], []
    for o, h, l, c, v in spec:
        pts = ([o + (l - o) * i / 4 for i in range(5)] + [l + (h - l) * i / 6 for i in range(1, 7)]
               + [h + (c - h) * i / 5 for i in range(1, 6)])
        out += [(a, max(a, z), min(a, z), z) for a, z in zip(pts, pts[1:])]
        vols += [v / 15] * 15
    return out, vols


def day(spec, d, symbol="5803"):
    ohlc, vols = rows15(spec)
    bars = make_bars(ohlc, symbol, start=(9, 0), day=d, minutes=1)
    for b, v in zip(bars, vols):
        b.volume = v
    return bars


# 前日：4,839 まで押してから上昇。その後は 4,845〜4,905 でもみ合い（ここに出来高が集中）、最後に 4,930
PREV = ([(4856, 4857, 4839, 4841, 20000), (4841, 4866, 4840, 4864, 30000), (4864, 4890, 4862, 4888, 30000),
         (4888, 4912, 4886, 4910, 30000)] + [(4870, 4905, 4845, 4875, 60000)] * 17 + [(4875, 4930, 4872, 4925, 30000)])
# 当日：4,848 まで下げて前日のバリューエリアに戻り、じり上げ。11:00 の足が 4,936 で終わる（出来高は減少）
TODAY = [(4900, 4905, 4848, 4860, 50000), (4860, 4880, 4855, 4878, 40000), (4878, 4895, 4870, 4890, 40000),
         (4890, 4899, 4880, 4893, 40000), (4893, 4902, 4884, 4897, 40000), (4897, 4908, 4888, 4901, 40000),
         (4901, 4912, 4895, 4906, 40000), (4906, 4918, 4900, 4915, 70000)]     # 10:45 の足は出来高が多いので合図にならない
SIGNAL = (4915, 4938, 4910, 4936, 25000)


def sig_for(today_spec, prev_spec=PREV, p=None):
    prev, today = day(prev_spec, 23), day(today_spec, 24)
    return detect(mtf.aggregate(prev, 15), mtf.aggregate(today, 15), today, prev, p)


def test_value_area_and_valid_candle():
    va = value_area(day(PREV, 23))
    assert 4840 <= va["val"] <= 4850 and 4885 <= va["vah"] <= 4895 and va["val"] < va["poc"] < va["vah"]
    b = make_bars([(1000, 1015, 1000, 1010), (1000, 1011, 1000, 1003)], "T")
    assert valid(b[0]) and not valid(b[1])                              # 実体10円＞ヒゲ5円 ／ 実体3円＜ヒゲ8円
    st = structure(mtf.aggregate(day(PREV, 23) + day(TODAY, 24), 15))
    assert (st["low"], st["high"]) == (4839, 4930)                      # 上昇の前の押し（有効な陰線）の最安値


def test_signal_when_three_conditions_meet():
    sig = sig_for(TODAY + [SIGNAL])
    assert (sig.price, sig.low, sig.target) == (4936, 4910, 4988)       # 損切りは合図の足の安値、利確は損切り幅の2倍
    m = sig.metrics
    assert m["rr"] == 2.0 and m["structure_low"] == 4839 and m["quiet_prev"] and m["quiet_avg"] and not m["capped"]
    assert all(c["ok"] for c in sig.conditions) and len(sig.conditions) == 6
    assert "買い 4,936.0円／損切り 4,910.0円／利確 4,988.0円" in sig.note and "出来高は直前より減少" in sig.note


def test_no_signal_cases():
    assert sig_for(TODAY + [(4915, 4938, 4910, 4936, 90000)]) is None          # 出来高が直前より多く、平均よりも多い
    assert sig_for(TODAY + [(4915, 4919, 4910, 4917, 25000)]) is None          # 直前の足の高値 4,918 を超えて終わっていない
    low_close = TODAY[:2] + [(4878, 4888, 4870, 4884, 40000), (4884, 4896, 4882, 4893, 25000)]
    assert sig_for(low_close) is None                                           # VAH（約4,891）を0.1%以上は超えていない
    broke = [(4900, 4905, 4835, 4860, 50000)] + TODAY[1:] + [SIGNAL]
    assert sig_for(broke) is None                                               # 構造の安値 4,839 を割った日は見送る
    far = [(4950, 4960, 4945, 4955, 40000)] * 8 + [(4955, 4975, 4950, 4972, 25000)]
    assert sig_for(far) is None                                                 # 前日のバリューエリアまで戻っていない
    down_prev = [(o + 120, h + 120, l + 120, c + 120, v) for o, h, l, c, v in PREV]
    assert sig_for(TODAY + [SIGNAL], down_prev) is None                         # 当日のバリューエリアが前日より下
    capped = sig_for(TODAY + [SIGNAL], PREV[:-1] + [(4875, 4970, 4872, 4925, 30000)])
    assert capped.target == 4970 and capped.metrics["capped"] and capped.metrics["rr"] < 2   # 構造の高値までしか狙わない


def test_engine_notifies_records_and_tracks_result(tmp_path):
    from candle import squeeze_web
    from candle.engine import PaperEngine
    from candle.risk import RiskLimits, RiskManager
    from candle.store import Store
    store, sent = Store(tmp_path / "c.sqlite"), []
    store.save_bars(day(PREV, 23))
    e = PaperEngine(store, RiskManager(RiskLimits()), enabled={"tweezer_bottom"}, trade_enabled=False,
                    notify=lambda *a: sent.append(a), notify_ids={"va_break"})
    e.names = {"5803": "フジクラ"}
    today = day(TODAY + [SIGNAL, (4936, 4945, 4930, 4940, 30000)], 24)
    e.load_history(["5803"], 1, today=today[0].start.date())
    e.update_settings({"min_range_pct": 0})
    for b in today[:135]:
        e.on_bar(b)
    assert sent == []                                                   # 11:00 の足が確定するまでは出さない
    e.on_bar(today[135])                                                # 11:15 の最初の足で、直前の15分足を判定
    assert [a[0] for a in sent] == ["バリューエリア上抜け  5803 フジクラ"] and "利確 4,988.0円" in sent[0][1]
    (row,) = [r for r in store.recent_signals("paper") if r["strategy_id"] == "va_break"]
    assert row["pattern_low"] == 4910 and row["action"] == "通知のみ" and e.open == []
    for b in today[136:]:
        e.on_bar(b)
    assert len(sent) == 1                                               # 1日1回
    db = tmp_path / "c.sqlite"
    assert squeeze_web.list_events(db, kind="va")["events"][0]["metrics"]["outcome"] is None
    e.prices["5803"] = 4990
    e.on_clock(today[-1].end + timedelta(minutes=30))
    m = squeeze_web.list_events(db, kind="va")["events"][0]["metrics"]
    assert (m["outcome"], m["outcome_label"]) == ("target", "利確に到達") and e.va_active == []
    from candle import analysis
    k = {x["label"]: x for x in analysis.analyze_signals(db)["kinds"]}
    assert k["バリューエリア上抜け（15分足）"]["open"] == {"target": 1, "stop": 0, "timeout": 0}
    assert k["バリューエリア上抜け（15分足）"]["avg_r"] == 2.0
