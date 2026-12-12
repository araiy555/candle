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
        elif ev == "pull" and k >= [a for a, v in events.items() if v == "pull"][0] + 20:
            bq5 = 1000                           # 約定なしで買い板が消える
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
