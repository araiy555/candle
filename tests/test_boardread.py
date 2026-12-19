from candle import boardread
from candle.boardsim import OPEN


def make_day(events):
    """9:00 から10時まで。ふだんは毎秒、買い気配1000・売り気配1001で、1秒に100株ずつ売り買いが交互に約定。
    events: {開始秒: 種類} を入れると、その30秒だけ形を作る。"""
    board, trades = [], []
    bid = 1000.0
    for s in range(OPEN - 5, OPEN + 3600):
        k = s - OPEN
        ev = next((v for a, v in events.items() if a <= k < a + 30), None)
        aq1, bq1, aq5, bq5 = 500, 500, 5000, 5000
        if ev == "absorb":                      # 大量の売りが 1000 で約定し続けるが、買い気配は割れない
            trades.append([s + 0.5, bid, 2000])
        elif ev == "sweep" and k % 5 == 0:      # 買いが売り板を食べて上がる
            bid += 1
            trades.append([s + 0.5, bid + 1, 6000])
        elif ev == "ssweep" and k % 5 == 0:     # 売りが買い板を食べて下がる（連の逆）
            bid -= 1
            trades.append([s + 0.5, bid, 6000])
        elif ev == "pull" and k >= [a for a, v in events.items() if v == "pull"][0] + 20:
            bq5 = 1000                           # 約定なしで買い板が消える
            trades.append([s + 0.5, bid + (1 if k % 2 else 0), 100])
        elif ev == "askpull" and k >= [a for a, v in events.items() if v == "askpull"][0] + 20:
            aq5 = 1000                           # 約定なしで売り板が消える
            trades.append([s + 0.5, bid + (1 if k % 2 else 0), 100])
        elif ev == "stack":
            bq5 = 5000 + 400 * (k - [a for a, v in events.items() if v == "stack"][0])   # 買い板が積み上がる
            trades.append([s + 0.5, bid + (1 if k % 2 else 0), 100])
        else:
            trades.append([s + 0.5, bid + (1 if k % 2 else 0), 100])
        if ev != "absorb" and k > 1500 and k < 1560:
            bid += 0 if k % 10 else 1            # 吸収のあと、少し上がる
        board.append([s, bid + 1, bid, aq1, bq1, aq5, bq5, aq5 * 2, bq5 * 2])
    return board, [t for t in trades if t[0] >= OPEN]


def test_finds_absorption_sweep_and_pulled_bids():
    board, trades = make_day({1400: "absorb", 2000: "sweep", 2600: "pull"})
    ev = boardread.detect(board, trades)
    kinds = {e["kind"]: e for e in ev}
    a = kinds["absorb"]
    assert 1400 <= a["t"] - OPEN <= 1431 and "見えない買い" in a["text"]
    assert a["after"][300] is not None and a["after"][300] > 0        # 吸収のあと上がった
    assert 2000 <= kinds["sweep"]["t"] - OPEN <= 2031 and "売り板を食べた" in kinds["sweep"]["text"]
    assert 2600 <= kinds["pull"]["t"] - OPEN <= 2631
    assert len([e for e in ev if e["kind"] == "absorb"]) == 1          # 60秒に1回まで
    assert all(e["t"] - OPEN >= 300 for e in ev)                       # 寄り付き5分は見ない


def test_summary_compares_with_baseline():
    board, trades = make_day({1400: "absorb"})
    ev = [dict(e, day="2026-06-16", symbol="9984") for e in boardread.detect(board, trades)]
    s = boardread.summarize(ev, boardread.baseline(board, trades), ["2026-06-16"])
    k = next(x for x in s["kinds"] if x["key"] == "absorb")
    assert k["n"] == 1 and k["a300"] > s["base"]["a300"] and len(k["path"]) == len(s["path_x"])
    assert boardread.verdict(k, s["base"]).startswith("件数が少なく")


def test_sweep_trade_simulation():
    board, trades = make_day({2000: "sweep"})
    ev = [dict(e, day="2026-06-16", symbol="9984") for e in boardread.detect(board, trades)]
    sw = [e for e in ev if e["kind"] == "sweep"]
    assert sw and len(sw[0]["exits"]) == len(boardread.EXITS) and sw[0]["entry"] > 0
    st = boardread.sweep_trades(ev, ["2026-06-16"], 1_000_000)
    x = st["exits"][1]                                   # 5分たったら売る
    lots = int(1_000_000 // (sw[0]["entry"] * 100))
    assert x["n"] == 1 and x["days"]["2026-06-16"] == x["total"]
    assert x["total"] == round(lots * sw[0]["entry"] * 100 * sw[0]["exits"][1][0] / 100)
    assert x["max_used"] <= 1_000_000 and sum(b["n"] for b in x["bands"]) == 1
    # 同じ銘柄は売るまで次を買わない
    dup = [dict(sw[0]), dict(sw[0], t=sw[0]["t"] + 10)]
    assert boardread.sweep_trades(dup, ["2026-06-16"])["exits"][1]["n"] == 1
    # 別の銘柄が同時に出ても、元手を使い切っていたら見送る
    two = [dict(sw[0]), dict(sw[0], symbol="6920", t=sw[0]["t"] + 10)]
    y = boardread.sweep_trades(two, ["2026-06-16"], 1_000_000)["exits"][1]
    assert y["n"] == 1 and y["skip_cash"] == 1
    # 1回の上限を半分にすると、2銘柄とも買える
    z = boardread.sweep_trades(two, ["2026-06-16"], 1_000_000, 500_000)["exits"][1]
    assert z["n"] == 2 and z["max_used"] <= 1_000_000
    # 100株でも元手より高い銘柄は買えない
    big = [dict(sw[0], entry=20_000, fills=None)]
    assert boardread.sweep_trades(big, ["2026-06-16"], 1_000_000)["exits"][1]["skip_price"] == 1


def test_sweep_trade_open_only():
    board, trades = make_day({2000: "sweep"})            # 9:33 ごろ（寄りのあと）
    ev = [dict(e, day="2026-06-16", symbol="9984") for e in boardread.detect(board, trades)]
    sw = [e for e in ev if e["kind"] == "sweep"][0]
    late = dict(sw, symbol="6920", t=11 * 3600)            # 11:00 は寄りのあとではない
    st = boardread.sweep_trades([sw, late], ["2026-06-16"], 10_000_000, 1_000_000, boardread.OPEN_ONLY)
    assert st["exits"][1]["n"] == 1
    assert boardread.sweep_trades([sw, late], ["2026-06-16"], 10_000_000, 1_000_000)["exits"][1]["n"] == 2


def test_sweep_trade_delay():
    board, trades = make_day({2000: "sweep"})
    ev = [dict(e, day="2026-06-16", symbol="9984") for e in boardread.detect(board, trades)]
    sw = [e for e in ev if e["kind"] == "sweep"][0]
    assert set(sw["fills"]) == set(boardread.DELAYS)
    assert sw["fills"][5]["entry"] >= sw["fills"][1]["entry"]        # 上がっている最中なので、遅れるほど高く買う
    a = boardread.sweep_trades([sw], ["2026-06-16"], delay=1)["exits"][1]["total"]
    b = boardread.sweep_trades([sw], ["2026-06-16"], delay=5)
    assert b["delay"] == 5 and b["exits"][1]["n"] == 1 and b["exits"][1]["total"] <= a


def test_day_rules_stop_after_loss():
    board, trades = make_day({2000: "sweep"})
    ev = [dict(e, day="2026-06-16", symbol="9984") for e in boardread.detect(board, trades)]
    sw = [e for e in ev if e["kind"] == "sweep"][0]
    assert sw["ratio"] >= boardread.BIG
    lose = dict(sw, fills={d: dict(entry=1000, exits=[[-1.0, sw["t"] + 300]] * 4) for d in boardread.DELAYS})
    later = dict(lose, symbol="6920", t=sw["t"] + 400,
                 fills={d: dict(entry=1000, exits=[[1.0, sw["t"] + 700]] * 4) for d in boardread.DELAYS})
    days = ["2026-06-16"]
    assert boardread.sweep_trades([lose, later], days, 1_000_000, delay=5)["exits"][1]["n"] == 2
    x = boardread.sweep_trades([lose, later], days, 1_000_000, delay=5, day_loss=5_000)["exits"][1]
    assert x["n"] == 1 and x["total"] == -10_000                        # 負けたあとは、その日は買わない
    assert boardread.sweep_trades([lose, later], days, 1_000_000, delay=5, min_ratio=999)["exits"][1]["n"] == 0
    rs = boardread.day_rules([lose, later], days, 1_000_000)
    assert rs[0]["n"] == 2 and rs[1]["n"] == 1 and rs[1]["minus_days"] == 1


def test_sweep_records_conditions_and_other_exits():
    board, trades = make_day({2000: "sweep"})
    fut = [[s, 38000 + (s - OPEN) // 100] for s in range(OPEN - 5, OPEN + 3600)]   # 少しずつ上がる先物
    sw = [e for e in boardread.detect(board, trades, fut) if e["kind"] == "sweep"][0]
    assert sw["feat"]["imb_e"] == 0.5 and sw["feat"]["share"] > 0.7 and sw["feat"]["fut1"] > 0
    assert set(sw["alt"]) == {k for _n, k in boardread.ALT_EXITS}
    assert all(v is not None for v in sw["alt"].values())
    assert boardread.detect(board, trades)[0].get("feat", {}).get("fut1") is None
    assert sw["feat"]["futday"] > 0                                     # 先物は始値より上
    assert isinstance(sw["feat"]["newhi"], bool)
    e = sw["t"] + boardread.POLISH_DELAY                                # VWAP = 買う時点までの売買代金÷出来高
    tp = [(t, px, q) for t, px, q, _s in boardread.tape(board, trades) if int(t) <= e]
    vwap = sum(px * q for _t, px, q in tp) / sum(q for _t, _px, q in tp)
    row = [r for rows in boardread.series(board, trades) for r in rows if r["t"] == e][0]
    assert abs(sw["feat"]["vw"] - ((row["ask"] + row["bid"]) / 2 / vwap - 1) * 100) < 1e-9


def _ev(day, t, sym, pct, imb, ratio=4.0, alt=None):
    exits = [[pct, t + 60]] * len(boardread.EXITS)
    return dict(kind="sweep", day=day, t=t, symbol=sym, ratio=ratio, feat=dict(imb=imb, imb_e=imb, share=0.8, fut1=None),
                alt={k: [alt if alt is not None else pct, t + 60] for _n, k in boardread.ALT_EXITS},
                fills={5: dict(entry=1000.0, exits=exits)})


def test_polish_compares_halves_and_picks_combo_from_first_half_only():
    days = ["2026-06-01", "2026-06-02", "2026-06-03", "2026-06-04"]
    ev = []
    for i, d in enumerate(days):
        for j in range(30):                     # 買い板が厚いときは勝ち、薄いときは負ける（前半も後半も）
            t = 9 * 3600 + 600 + j * 200
            ev.append(_ev(d, t, f"{1000 + j}", 0.5, 0.7))
            ev.append(_ev(d, t + 100, f"{2000 + j}", -0.5, 0.3))
    p = boardread.polish(ev, days, 1_000_000)
    rows = {r["name"]: r for r in p["rows"]}
    thick = rows["買うとき、1段目の買い板が厚い（6割以上）"]
    assert thick["n"] == 120 and thick["d_first"] > 0 and thick["d_second"] > 0
    assert thick["verdict"] == "前半も後半も良くなった"
    assert p["base"]["n_first"] == 120 and p["base"]["n_second"] == 120
    assert p["combo"] and "買い板が厚い" in p["combo"]["name"] and p["combo"]["d_second"] > 0
    assert p["combo"]["verdict"].startswith("後半でも良かった")


def test_polish_alt_exit_replaces_the_sell():
    days = ["2026-06-01", "2026-06-02"]
    ev = [_ev(d, 9 * 3600 + 600 + j * 200, f"{1000 + j}", -0.5, 0.5, alt=0.3) for d in days for j in range(25)]
    p = boardread.polish(ev, days, 1_000_000)
    assert p["base"]["total"] < 0
    alt = next(r for r in p["rows"] if r["group"] == "売り方")
    assert alt["total"] > 0 and alt["n"] == p["base"]["n"]


def test_polish_has_the_current_setting_row_with_days_and_bands():
    days = ["2026-06-01", "2026-06-02"]
    ev = []
    for d in days:
        for j in range(10):
            am = _ev(d, 9 * 3600 + 600 + j * 200, f"{1000 + j}", -0.5, 0.5, alt=0.3)      # 午前・狭い → 対象（10分で +0.3%）
            pm = _ev(d, 13 * 3600 + j * 200, f"{2000 + j}", -0.5, 0.5, alt=0.3)           # 午後 → 対象外
            wide = _ev(d, 10 * 3600 + 600 + j * 200, f"{3000 + j}", -0.5, 0.5, alt=0.3)   # スプレッド広い → 対象外
            am["feat"]["spr"], pm["feat"]["spr"], wide["feat"]["spr"] = 0.05, 0.05, 0.2
            ev += [am, pm, wide]
    p = boardread.polish(ev, days, 1_000_000)
    s = p["setting"]
    assert s["n"] == 20 and s["total"] > 0 and s["loss"] == 0      # 今の設定（10分＋-2%損切り）は +0.3%
    ex = {x["name"]: x for x in p["setting_exits"]}
    assert ex["5分たったら売る"]["n"] == 20 and ex["5分たったら売る"]["total"] < 0 and ex["5分たったら売る"]["gain"] == 0
    assert len(p["setting_exits"]) == 1 + len(boardread.ALT_EXITS)
    f = {x["name"]: x for x in p["setting_filters"]}
    assert "午後（12:35〜15:20）は買わない" not in f and len(f) == len(boardread.POLISH_FILTERS) - 3 + 1 + 4 + len(boardread.WAITS)
    thick = f["買うとき、1段目の買い板が厚い（6割以上）"]             # 買い板は0.5なので全部外れる
    assert thick["n"] == 0 and thick["d_gain"] == -s["gain"]
    assert set(s["days"]) == set(days)
    band = {b["name"]: b for b in s["bands"]}
    assert band["9:05〜10:00"]["n"] == 20 and sum(b["n"] for b in s["bands"]) == 20


def test_causes_splits_halves_and_factors():
    days = ["2026-06-01", "2026-06-02"]
    ev = [_ev(d, 9 * 3600 + 600 + j * 200, f"{1000 + j}", 0.4 if d == days[0] else -0.4, 0.5) for d in days for j in range(10)]
    for e in ev:
        e["feat"].update(mid5=0.1, fut5=-0.1, spr=0.05, pre5=1.0)
    c = boardread.causes(ev, days, {days[0]: 1.0, days[1]: -1.0})
    assert c["first"]["n"] == 10 and c["second"]["n"] == 10
    assert c["first"]["avg"] > 0 > c["second"]["avg"]
    assert abs(c["second"]["own5"] - 0.2) < 1e-9
    mkt = c["factors"][0]["rows"]
    assert mkt[2]["first"]["n"] == 10 and mkt[0]["second"]["n"] == 10
    assert [d["fut"] for d in c["days"]] == [1.0, -1.0]
    assert c["worst"][0]["second"]["avg"] < 0


def test_run_reads_by_group_and_counts_everything(monkeypatch, tmp_path):
    import candle.s3lab as s3lab
    from types import SimpleNamespace
    days = ["2026-06-15", "2026-06-16", "2026-06-17"]
    board, trades = make_day({1400: "absorb", 2000: "sweep", 2600: "pull"})
    codes = ["1001", "1002", "1003", "1004"]
    calls = []
    monkeypatch.setattr(boardread, "board_days", lambda d: days)
    monkeypatch.setattr(s3lab, "top_symbols", lambda d, day, need=0: codes + ["9999"])
    monkeypatch.setattr(boardread, "groups", lambda d, day: {"1001": "a", "1002": "b", "1003": "a", "1004": "b"})

    def lb(d, day, cs, progress=None):
        calls.append(sorted(cs))
        return {c: board for c in cs}
    monkeypatch.setattr(boardread, "load_board", lb)
    monkeypatch.setattr(boardread, "load_trades", lambda d, day, cs, progress=None, keep=True: {c: trades for c in cs} if keep else {})
    monkeypatch.setattr(boardread, "load_futures", lambda d, day, progress=None: [[OPEN, 100.0], [OPEN + 3000, 101.0]])
    r = boardread.run(SimpleNamespace(data_dir=tmp_path), dict(ndays=3, top=5))
    assert r["summary"]["symbols"] == 4 and r["summary"]["n"] == 3 * 4 * 3
    assert sorted(calls[:2]) == [["1001", "1003"], ["1002", "1004"]]       # グループごとに1回
    sw = next(k for k in r["kinds"] if k["key"] == "sweep")
    assert sw["n"] == 12 and sw["path"][0] is not None
    assert {e["day"] for e in r["events"] if e["kind"] != "sweep"} == set(days[-2:])   # 連以外は新しい2日分だけ持つ
    assert r["causes"]["days"][0]["fut"] == 1.0 and r["polish"]["base"]["n"] >= 0


def test_passive_buy_fills_only_after_queue_and_sells_at_ask():
    from candle import passive
    # 買い気配1000（1段目 500株）・売り気配1001。最初の60秒で 1000 に 2,000株の売りが約定 → 前の500株＋自分の株を超える
    board = [[s, 1001.0, 1000.0, 300.0, 500.0, 0, 0, 0, 0] for s in range(OPEN - 5, OPEN + 1200)]
    k0 = OPEN + 300
    trades = [[k0 + 10.5, 1000.0, 600.0], [k0 + 20.5, 1000.0, 1500.0]]       # 合計2,100株（500+1,000株=1,500 を超えた）
    trades += [[k0 + 40.5, 1001.0, 2000.0]]                                   # 1001 で 2,000株 → 売り（300+1,000株）も約定
    sim = passive.simulate(board, trades, [])
    r = sim["always"][0]
    assert r["filled"] and r["how"] == "take" and abs(r["pct"] - 0.1) < 1e-9 and r["yen"] == 1000
    assert all(not x["filled"] for x in sim["always"][1:])                   # その後は約定なし
    b = passive.Book(["2026-06-16"])
    b.add("2026-06-16", sim)
    row = b.out()[0]
    assert row["first"]["n"] == 1 and row["first"]["placed"] == len(sim["always"]) and row["first"]["yen"] == 1000


def test_passive_stop_and_no_fill_when_queue_not_reached():
    from candle import passive
    k0 = OPEN + 300
    board = [[s, 1001.0, 1000.0, 300.0, 500.0, 0, 0, 0, 0] for s in range(OPEN - 5, k0 + 30)]
    board += [[s, 996.0, 995.0, 300.0, 500.0, 0, 0, 0, 0] for s in range(k0 + 30, OPEN + 1200)]
    trades = [[k0 + 5.5, 1000.0, 400.0], [k0 + 25.5, 999.0, 100.0]]          # 999 で約定 → 1000 の買いは約定
    r = passive.simulate(board, trades, [])["always"][0]
    assert r["filled"] and r["how"] == "stop" and r["pct"] < -0.3
    r2 = passive.simulate(board, [[k0 + 5.5, 1000.0, 400.0]], [])["always"][0]
    assert not r2["filled"]                                                  # 前に500株並んでいるので約定しない


def _row(t, bid, ask):
    return dict(t=t, bid=bid, ask=ask, buy=0.0, sell=0.0, aq1=100, bq1=100)


def test_profit_keeping_exits():
    t0 = 10 * 3600
    path = [1000.0] * 5 + [1001.5] * 3 + [1002.5] * 3 + [1000.5] * 3 + [999.0] * 600   # 上がってから下がる
    rows = [_row(t0 + i, b, b + 0.5) for i, b in enumerate(path)]
    rows[5]["ask"] = 1000.0                                      # 1000円で買う
    a = boardread._alt_exits(rows, 0, 5)
    assert a["tp01"][0] == 0.15 and a["tp02"][0] == 0.25         # すぐ利確
    assert a["lock02"][0] == 0.05                                # +0.25% → +0.1%以下に減ったところ
    assert a["be01"][0] == -0.1                                  # 買値以下に戻ったところ
    assert a["hold10"][0] == -0.1                                # 10分持つと負け


def test_wide_stops_sell_only_on_big_drops():
    t0 = 10 * 3600
    path = [1000.0] * 6 + [996.0] * 5 + [989.0] * 5 + [985.0] * 700          # -0.4% → -1.1% → -1.5%
    rows = [_row(t0 + i, b, b + 0.5) for i, b in enumerate(path)]
    rows[5]["ask"] = 1000.0
    a = boardread._alt_exits(rows, 0, 5)
    assert a["stop05"][0] == -1.1 and a["stop10"][0] == -1.1      # -0.4%ではかからず、次の -1.1% で売る
    assert a["stop20"][0] == -1.5 and a["stop20"][1] == a["hold10"][1]   # -2%に届かないので10分で売る


def test_longer_holds_keep_the_two_percent_stop():
    t0 = 10 * 3600
    path = [1000.0] * 6 + [1001.0] * 700 + [1003.0] * 300 + [975.0] * 400
    rows = [_row(t0 + i, b, b + 0.5) for i, b in enumerate(path)]
    rows[5]["ask"] = 1000.0
    a = boardread._alt_exits(rows, 0, 5)
    assert a["stop20"][0] == 0.1 and a["stop20"][1] == t0 + 5 + 600      # 10分で売る
    assert a["h15s20"][0] == 0.3 and a["h15s20"][1] == t0 + 5 + 900      # 15分で売る
    assert a["h20s20"][0] == -2.5                                         # 20分の前に -2% を割って売る


def test_no_retry_skips_a_symbol_after_a_loss():
    days = ["2026-06-01"]
    lose = _ev(days[0], 9 * 3600 + 600, "7012", -0.5, 0.5)
    again = _ev(days[0], 9 * 3600 + 1200, "7012", 0.5, 0.5)            # 負けたあとの同じ銘柄
    other = _ev(days[0], 9 * 3600 + 1300, "6701", 0.5, 0.5)
    ev = [lose, again, other]
    assert boardread.sweep_trades(ev, days, 1_000_000, delay=5)["exits"][1]["n"] == 3
    x = boardread.sweep_trades(ev, days, 1_000_000, delay=5, no_retry=True)["exits"][1]
    assert x["n"] == 2 and x["wins"] == 1


def test_new_setting_rows_wait_drop_overheat_day_gain_and_wait_seconds():
    days = ["2026-06-01", "2026-06-02"]
    ev = []
    for d in days:
        for j in range(10):
            e = _ev(d, 9 * 3600 + 600 + j * 200, f"{1000 + j}", -0.5, 0.5, alt=0.3)
            e["feat"].update(spr=0.05, wait=-0.1 if j < 4 else 0.1, pre5=2.0 if j < 3 else 0.5)
            e["waits"] = {w: dict(entry=1000.0, spr=0.05 if w != 30 else 0.2, exit=[0.6, e["t"] + 60])
                          for w in boardread.WAITS}
            ev.append(e)
    p = boardread.polish(ev, days, 1_000_000)
    f = {x["name"]: x for x in p["setting_filters"]}
    assert f["5秒待つ間に値段が下がったら買わない"]["n"] == 12
    assert f["買う前の5分で1.5%以上上がった連は買わない"]["n"] == 14
    assert f["その日の利益が+1万円になったら、その日はもう買わない"]["n"] < p["setting"]["n"]
    fast = f["すぐ買う（1秒）"]
    assert fast["n"] == 20 and fast["total"] > p["setting"]["total"]          # 1秒で買うと +0.6%
    assert f["30秒待って買う（今は5秒）"]["n"] == 0                           # スプレッドが広いので買わない


def test_alt_exits_can_compute_only_some_keys():
    rows = [_row(10 * 3600 + i, 1000.0, 1000.5) for i in range(700)]
    a = boardread._alt_exits(rows, 0, 5, ("stop20",))
    assert set(a) == {"stop20"}


def test_finds_ask_pull_and_bid_stacking():
    board, trades = make_day({2000: "askpull", 2600: "stack"})
    ev = boardread.detect(board, trades)
    kinds = {e["kind"]: e for e in ev}
    assert 2000 <= kinds["askpull"]["t"] - OPEN <= 2031 and "売り板" in kinds["askpull"]["text"]
    assert 2600 <= kinds["stack"]["t"] - OPEN <= 2631 and "続けて増えた" in kinds["stack"]["text"]
    assert set(boardread.KINDS) >= {"stack", "askpull"}


def test_ask_pull_and_stack_record_the_test_trading_exit():
    board, trades = make_day({2000: "askpull", 2600: "stack"})
    ev = boardread.detect(board, trades)
    for e in ev:
        if e["kind"] in ("stack", "askpull"):
            assert set(e["alt"]) == {boardread.SETTING_EXIT}


def test_mix_compares_alone_and_together():
    days = ["2026-06-01", "2026-06-02"]

    def ev(day, t, sym, kind, pct):
        return dict(day=day, t=t, symbol=sym, kind=kind, after={60: pct, 300: pct}, trade300=pct - 0.05,
                    alt={boardread.SETTING_EXIT: [pct, t + 600]})
    evs = []
    for d in days:
        evs += [ev(d, 36000, "A", "stack", 0.1), ev(d, 36030, "A", "askpull", 0.3), ev(d, 36050, "A", "sweep", 0.5),
                ev(d, 40000, "B", "stack", -0.1), ev(d, 41000, "C", "askpull", -0.2), ev(d, 42000, "D", "sweep", 0.2),
                ev(d, 42100, "B", "sweep", 0.4)]          # B の連は積から2100秒あと → 一緒ではない
    rows = {r["name"]: r for r in boardread.mix(evs, days)["rows"]}
    assert rows["積（全部）"]["all"]["n"] == 4 and rows["積だけ（前60秒に引がない）"]["all"]["n"] == 4
    assert rows["引だけ（前60秒に積がない）"]["all"]["n"] == 2
    both = rows["積と引が60秒以内に両方出た（後に出たほうの時点で数える）"]
    assert both["all"]["n"] == 2 and both["first"]["a300"] == 0.3
    assert rows["連の前60秒に、積と引の両方が出ていた"]["all"]["n"] == 2
    assert rows["連だけ（前60秒に積も引もない）"]["all"]["n"] == 4
    assert rows["連（全部）"]["second"]["n"] == 3 and rows["連（全部）"]["all"]["s20_win"] == 1.0


def test_sweeps_record_other_wait_seconds():
    board, trades = make_day({2000: "sweep"})
    sw = [e for e in boardread.detect(board, trades) if e["kind"] == "sweep"]
    assert sw and set(sw[0]["waits"]) == set(boardread.WAITS)
    assert all(w["entry"] > 0 and w["exit"] for w in sw[0]["waits"].values())


def test_sweep_knows_if_an_ask_pull_came_just_before():
    board, trades = make_day({1900: "askpull", 1960: "sweep", 2600: "sweep"})
    sw = sorted((e for e in boardread.detect(board, trades) if e["kind"] == "sweep"), key=lambda e: e["t"])
    assert sw[0]["feat"]["askpull60"] is True and sw[-1]["feat"]["askpull60"] is False


def test_impact_measures_price_move_per_flow_by_symbol_band_and_after():
    days = ["2026-06-01", "2026-06-02"]
    imp = boardread.Impact()
    for d in days:
        a = imp.adder(d, "A")                      # A：ふだんの量で 0.2% 動く（板が薄い）
        b = imp.adder(d, "B")                      # B：ふだんの量で 0.05% 動く
        for i in range(40):
            t = 9 * 3600 + 600 + i * 10
            a(t, 1.0, 0.2, 3.5, 0.1, 0.2, 0.1)      # 動きやすいとき、そのあと続いた
            b(t, -1.0, -0.05, 0.2, -0.02, 0.05, None)   # 売りが多く、動きにくい。5分後は戻った
    o = imp.out(days)
    s = {r["symbol"]: r for r in o["symbols"]}
    assert s["A"]["first"] == 0.2 and s["B"]["second"] == 0.05 and o["symbols"][0]["symbol"] == "A"
    band = {r["band"]: r for r in o["bands"]}
    assert band["9:05〜10:00"]["n_first"] == 80
    aft = {(r["label"], r["side"]): r for r in o["after"]}
    hi = aft[("ふだんの3倍以上（とても動きやすい・板が薄い）", "買い")]
    assert hi["first"]["n"] == 40 and hi["first"]["a300"] == 0.2 and hi["first"]["up60"] == 1.0 and hi["first"]["t300"] == 0.1
    lo = aft[("ふだんの0.5倍未満（動きにくい）", "売り")]
    assert lo["second"]["a60"] == 0.02 and lo["second"]["a300"] == -0.05 and lo["second"]["t300"] is None


def test_detect_feeds_impact_and_marks_sweeps():
    board, trades = make_day({1200: "sweep", 2000: "sweep"})
    got = []
    ev = boardread.detect(board, trades, None, lambda *a: got.append(a))
    assert got and all(a[0] % 1 == 0 for a in got)
    sw = [e for e in ev if e["kind"] == "sweep"]
    assert sw and "imp" in sw[0]["feat"]
    assert any(a[3] is not None for a in got) or all(e["feat"]["imp"] is None for e in sw)


def test_filter_skips_only_high_impact_sweeps():
    fn = next(f for _g, n, f in boardread.POLISH_FILTERS if n.startswith("インパクトが大きい連（ふだんの2倍以上動いた）は買わない"))
    assert fn({"feat": {"imp": 1.5}}) and fn({"feat": {"imp": None}}) and not fn({"feat": {"imp": 2.0}})


def test_sweep_records_buying_during_the_5_second_wait_and_filters_use_it():
    board, trades = make_day({2000: "sweep"})
    ev = [e for e in boardread.detect(board, trades) if e["kind"] == "sweep"]
    f = ev[0]["feat"]
    assert f["buyw"] is not None and f["buyw"] >= 0 and f["sellw"] is not None
    fs = {n: fn for _g, n, fn in boardread.POLISH_FILTERS if _g == "待つ5秒"}
    keep = next(fn for n, fn in fs.items() if n.startswith("待っている5秒の間も買いが続いた"))
    assert keep({"feat": {"buyw": 1.2}}) and not keep({"feat": {"buyw": 0.5}}) and not keep({"feat": {}})
    more = next(fn for n, fn in fs.items() if "売りより多かった" in n)
    assert more({"feat": {"buyw": 2, "sellw": 1}}) and not more({"feat": {"buyw": 1, "sellw": 2}})


def test_sell_sweep_is_found_and_short_compare_counts_halves():
    board, trades = make_day({2000: "ssweep"})
    ev = boardread.detect(board, trades)
    ss = [e for e in ev if e["kind"] == "ssweep"]
    assert ss and "買い板を食べた" in ss[0]["text"]
    x = ss[0]["sim"]["h10s2"]
    assert x is not None and x["entry"] == board[[r[0] for r in board].index(x["t_in"])][2]   # 買い気配で空売り
    for e in ev:
        e.update(day="2026-06-02", symbol="1111")
    sw = dict(ss[0], kind="sweep", day="2026-06-01")
    r = boardread.short_compare(ev + [sw], ["2026-06-01", "2026-06-02"])
    row = next(r_ for r_ in r["rows"] if r_["label"] == "売りの連で空売り：全部" and r_["exit"].startswith("10分たったら決済＋"))
    assert row["second"]["n"] == 1 and row["first"]["n"] == 0
    long = next(r_ for r_ in r["rows"] if r_["label"] == "連で買う（比較用）：全部" and r_["exit"] == row["exit"])
    assert long["first"]["n"] == 1


def test_simple_trade_short_stops_when_price_rises_2pct():
    rows = [dict(t=36000 + i, ask=101.0, bid=100.0) for i in range(20)]
    for i in range(10, 20):
        rows[i] = dict(t=36000 + i, ask=103.0, bid=102.0)
    x = boardread._simple_trade(rows, 0, 5, -1, 600, -2.0)
    assert x["entry"] == 100.0 and x["exit"] == 103.0 and x["t_out"] == 36010 and x["pct"] < -2


def test_sweep_knows_how_many_times_it_came_that_day():
    board, trades = make_day({1960: "sweep", 2600: "sweep"})
    sw = sorted((e for e in boardread.detect(board, trades) if e["kind"] == "sweep"), key=lambda e: e["t"])
    assert [e["feat"]["nth"] for e in sw] == list(range(1, len(sw) + 1)) and len(sw) >= 2
    first = next(fn for _g, n, fn in boardread.POLISH_FILTERS if n == "その日、その銘柄で1回目の連だけ")
    later = next(fn for _g, n, fn in boardread.POLISH_FILTERS if n == "その日、その銘柄で2回目以降の連だけ")
    assert first(sw[0]) and not later(sw[0]) and later(sw[1]) and not first(sw[1])
