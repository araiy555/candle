from candle import algoread
from candle.boardsim import OPEN


def day(pattern):
    """9:00〜10:00。ふだんは買い気配1000・売り気配1001、1秒おきに100株が交互に約定。pattern で形を作る。"""
    board, trades = [], []
    for s in range(OPEN - 5, OPEN + 3600):
        k = s - OPEN
        bid, aq1, bq1, aq5, bq5 = 1000.0, 500, 500, 5000, 5000
        if pattern == "refill" and 900 <= k < 1000:          # 売り気配1001に買いが当たり続けても、売り板が出し直される
            trades.append([s + 0.5, bid + 1, 300])
        elif pattern == "split" and 900 <= k < 1000:         # 小さい買いが連続
            trades.append([s + 0.5, bid + 1, 100])
            trades.append([s + 0.7, bid + 1, 100])
        elif pattern == "period" and 900 <= k < 1300 and k % 10 == 0:
            trades.append([s + 0.5, bid + 1, 700])            # 10秒おきに700株の買い
        elif pattern == "pull" and k >= 1200:
            aq5 = bq5 = 1000 if k >= 1203 else 5000
            if k >= 1203:
                bid += (k - 1203) // 5                        # その後、値が飛ぶ
            trades.append([s + 0.5, bid + (k % 2), 100])
        elif pattern == "support_end" and 900 <= k < 1200:   # 売りを受けても買い気配1000を守る
            trades.append([s + 0.5, bid, 300])
        elif pattern == "support_end" and k >= 1200:         # 買い板が減って割れ、下がっていく
            bq5 = 1000
            bid -= 1 + (k - 1200) // 10
            trades.append([s + 0.5, bid, 100])
        elif pattern == "buy_stop" and 1000 <= k < 1120:     # 買いが続いて上がる
            bid += (k - 1000) // 10
            trades.append([s + 0.5, bid + 1, 600])
        elif pattern == "buy_stop" and k >= 1120:            # 約定が細り、ゆっくり下がる
            bid += 12 - (k - 1120) // 20
            if k >= 1160:
                trades.append([s + 0.5, bid, 100])
        else:
            if pattern == "mm":
                bid += (k // 20) % 3                          # 1000〜1002 を行ったり来たり
            trades.append([s + 0.5, bid + (k % 2), 100])
        board.append([s, bid + 1, bid, aq1, bq1, aq5, bq5, aq5 * 2, bq5 * 2])
    return board, [t for t in trades if t[0] >= OPEN]


def kinds(pattern):
    base = {}
    ev = algoread.detect(*day(pattern), base)
    return {e["kind"]: e for e in reversed(ev)}, base          # それぞれ最初に見つかったもの


def test_refill_split_period_pull_and_mm():
    k, base = kinds("refill")
    assert k["refill"]["hit"] is True and "出し直された" in k["refill"]["text"]
    k, _ = kinds("split")
    assert k["split"]["sign"] == 1 and "買いの約定" in k["split"]["text"]
    k, base = kinds("period")
    assert "700株の買い" in k["period"]["text"] and k["period"]["hit"] is True
    assert k["period"]["at"] - 0.5 * 10 > k["period"]["t"]            # 予想は、見つけた時刻より後
    assert base["period"][0] >= 1 and 0 <= base["period"][1] <= base["period"][0]
    k, _ = kinds("pull")
    assert k["pull"]["hit"] is True
    k, base = kinds("mm")
    assert "mm" in k and k["mm"]["hit"] is True                 # 1000〜1001 を往復し続ける
    assert base["mm"][0] > 0 and base["split"][0] > 0


def test_summary_compares_hits_with_usual():
    ev = [dict(e, day="2026-06-16", symbol="9984") for e in algoread.detect(*day("refill"), {})]
    rows = algoread.summarize(ev, {"refill": [100, 40]})
    r = next(x for x in rows if x["key"] == "refill")
    assert r["n"] >= 1 and r["base"] == 0.4 and r["verdict"].startswith("件数が少なく")


def test_change_of_behavior():
    k, base = kinds("support_end")
    e = k["c_support_end"]
    assert 1200 <= e["t"] - OPEN <= 1210 and "割れた" in e["text"] and e["hit"] is True and e["sign"] == -1
    assert base["c_support_end"][0] > 0
    k, _ = kinds("buy_stop")
    e = k["c_buy_stop"]
    assert 1120 <= e["t"] - OPEN <= 1160 and "細った" in e["text"] and e["hit"] is True
    k, _ = kinds("mm")
    assert not any(x.startswith("c_") for x in k)                       # 狭い往復では出ない


def test_no_trades_does_not_crash():
    board, _ = day("mm")
    for r in board[1000:1200]:
        up = (r[0] % 300) // 10                        # 約定が1つもないまま気配だけ上がる
        r[1] += up
        r[2] += up
    assert isinstance(algoread.detect(board, [], {}), list)
