import random

from candle import gapmin


def _run(monkeypatch, tmp_path, scale, late=False):
    rnd = random.Random(3)
    n, m = 120, 60
    cal = [f"2025-{1 + i // 21:02d}-{1 + i % 21:02d}" for i in range(n)]
    nk = [1000 * (1 + (0.01 if i % 2 else -0.01)) for i in range(n)]
    bench = [(cal[i], 0, 0, 0, nk[i]) for i in range(n)]
    data, mins = {}, {}
    for k in range(m):
        o, c = [], []
        px = 1000.0
        for i in range(n):
            g = rnd.uniform(-0.02, 0.08)
            op = px * (1 + g)
            cl = op * (1 - g / 2)              # 窓の半分が引けまでに戻る
            o.append(op)
            c.append(cl)
            mins.setdefault(cal[i], {})[str(2000 + k)] = {540 + t: (lambda q: (q, q * 1.001, q * 0.999, q, 1, q))(op * (1 - g / 2 * t / 330)) for t in range(20 if late and k % 3 == 0 else 0, 331)}
            px = cl
            mins[cal[i]]["1306"] = {540 + t: (2000 - t, 2000 - t, 2000 - t, 2000 - t, 1, 1) for t in range(331)}   # 相場は1日下げる
        data[str(2000 + k)] = ([x * scale for x in o], [x * scale for x in c], [1e9] * n)   # 日足は分割を直した値段
    import candle.mine as mine
    import candle.fundamental as fu
    import candle.scan as scan
    monkeypatch.setattr(mine, "daily_tables", lambda d, progress: (cal, data, {}, {}, [], {}, {}, bench))
    monkeypatch.setattr(gapmin, "available_days", lambda k: cal)
    monkeypatch.setattr(gapmin, "s3_dir", lambda d: tmp_path)
    monkeypatch.setattr(fu, "_avg_tv", lambda t, i: 1e9)
    monkeypatch.setattr(scan, "read_day", lambda d, day, uni, slim=True: ({}, {}, {c: mins[day][c] for c in uni if c in mins[day]}))
    r = gapmin.run(type("C", (), {"data_dir": "x"})(), {"cost": 0.05, "workers": 1})
    assert "error" not in r, r
    return r


def _combo(r, ent, rule):
    return next(x for x in r["combos"] if x["entry"] == ent and x["rule"] == rule)


def test_runs_and_picks_best_rule_from_first_half(monkeypatch, tmp_path):
    monkeypatch.setattr(gapmin, "short_table", lambda dd, codes: {c: [("2000-01-01", 100.0)] for c in codes})
    r = _run(monkeypatch, tmp_path, 1.0)
    b = r["best"]
    assert b["rule"] != "close" and b["raw"]["first"]["trades"] >= gapmin.MIN_FIRST
    assert b["raw"]["second"]["trades"] > 0
    assert all(x["rule"] != "close" for x in r["combos"] + r["grid"])       # 引けまで持つは選べない
    assert all(not x["rule"].startswith("t") or x["rule"].startswith("tp") or x["rule"].startswith("tr") for x in r["combos"])
    assert r["mismatch"] == 0


def test_split_adjusted_daily_matches_raw_minutes(monkeypatch, tmp_path):
    monkeypatch.setattr(gapmin, "short_table", lambda dd, codes: {c: [("2000-01-01", 100.0)] for c in codes})
    a = _run(monkeypatch, tmp_path / "a", 1.0)
    b = _run(monkeypatch, tmp_path / "b", 0.5)          # 日足が分割で 1/2 に直されていても、結果は同じ
    x, y = _combo(a, "open", "tp1")["raw"]["all"], _combo(b, "open", "tp1")["raw"]["all"]
    assert abs(x["avg"] - y["avg"]) < 1e-6 and x["trades"] == y["trades"] > 0
    assert b["mismatch"] > 0 and b["bad"] == 0


def test_shortable_only_reselects_from_short_sellable(monkeypatch, tmp_path):
    monkeypatch.setattr(gapmin, "short_table",
                        lambda dd, codes: {c: [("2000-01-01", 100.0 if int(c) % 2 else 0.0)] for c in codes})
    r = _run(monkeypatch, tmp_path, 1.0)
    assert r["short"]["yes"] > 0 and r["short"]["no"] > 0
    assert _combo(r, "open", "tp1")["raw"]["second"]["trades"] > 0


def test_shortable_uses_only_weeks_known_before_the_day():
    tab = {"1": [("2025-01-08", 0.0), ("2025-01-15", 50.0)]}
    assert gapmin.shortable(tab, "1", "2025-01-10") is False
    assert gapmin.shortable(tab, "1", "2025-01-16") is True
    assert gapmin.shortable(tab, "1", "2025-01-01") is None and gapmin.shortable(tab, "2", "2025-01-16") is None


def test_risk_section(monkeypatch, tmp_path):
    monkeypatch.setattr(gapmin, "short_table", lambda dd, codes: {c: [("2000-01-01", 100.0)] for c in codes})
    r = _run(monkeypatch, tmp_path, 1.0)
    k = r["risk"]
    assert k["days"] > 0 and k["trades"] > 0 and k["worst_days"] and k["worst_trades"]
    assert k["worst_days"][0]["yen"] <= k["worst_days"][-1]["yen"]
    assert k["worst_trades"][0]["pct"] <= k["worst_trades"][-1]["pct"]


def test_exits_trailing_and_stops():
    # 1000 で売り、950 まで下がって 990 に戻り、引け 1000
    b = [[540, 1000, 1000, 1000, 1000], [541, 1000, 1000, 950, 950], [542, 950, 990, 950, 990], [543, 990, 1000, 990, 1000]]
    x = gapmin.exits(b, 0, 1000.0, 1000.0)
    assert x["close"] == (1000.0, None)
    assert x["tp3"] == (970.0, 541)                       # 3% 下がったら利益確定
    assert x["tr2"] == (950 * 1.02, 542)                  # 一番下 950 から 2% 戻ったら
    assert x["sl3"] == (1000.0, None)                     # 3% 上がらないので引け
    # 同じ1分で両方に届いたら損切りが先
    b2 = [[540, 1000, 1000, 1000, 1000], [541, 1000, 1060, 940, 1000]]
    assert gapmin.exits(b2, 0, 1000.0, 1000.0)["tp5sl10"] == (950.0, 541)
    assert gapmin.exits(b2, 0, 1000.0, 1000.0)["tp2sl5"] == (1050.0, 541)


def test_exit_table_and_hedge(monkeypatch, tmp_path):
    monkeypatch.setattr(gapmin, "short_table", lambda dd, codes: {c: [("2000-01-01", 100.0)] for c in codes})
    r = _run(monkeypatch, tmp_path, 1.0)
    rules = {x["rule"] for x in r["combos"]}
    assert {"tp3", "sl5", "tr2", "tp3sl5"} <= rules and not any(k.startswith("t") and k[1].isdigit() for k in rules)
    x = _combo(r, "open", "sl5")
    assert x["raw"]["second"]["trades"] > 0
    assert [x["n"] for x in r["ns"]] == list(gapmin.NS)
    assert r["grid"] and r["top"] and r["trig"]
    h = x["h1306"]["all"]
    assert h["trades"] > 0 and h["avg"] < x["raw"]["all"]["avg"]     # 相場が下げた分を引くと減る


def test_entries_by_price_conditions():
    # 寄り 1000 → 1025 まで上げ（+2.5%）→ 990 まで下げ → 1000 に戻す
    b = [[540, 1000, 1005, 998, 1004], [541, 1004, 1012, 1003, 1011], [542, 1011, 1026, 1010, 1025],
         [543, 1025, 1025, 1000, 1002], [544, 1002, 1003, 990, 991], [545, 991, 1001, 990, 1000], [546, 1000, 1001, 999, 1000]]
    e = gapmin.entries(b, 1000.0)
    assert e["open"] == (0, 1000)
    assert e["up1"] == (2, 1011) and e["up2"] == (3, 1025) and "up3" not in e   # 終値で見て、次の1分の始値で売る
    assert e["fail"] == (4, 1002)                         # +1% 以上のあと、前の1分の安値（1010）を終値で割った
    assert e["rb1"] == (6, 1000) and "rb2" not in e      # 安値 990 から +1% 戻した（寄りより下げてから）


def test_adopted_rule_costs_and_risk(monkeypatch, tmp_path):
    monkeypatch.setattr(gapmin, "short_table", lambda dd, codes: {c: [("2000-01-01", 100.0)] for c in codes})
    monkeypatch.setattr(gapmin, "ADOPT", ("open", 20, "tp1"))      # 作ったデータでは寄りから3%上がらないので、寄りで売るルールで確かめる
    r = _run(monkeypatch, tmp_path, 1.0)
    a = r["adopt"]
    assert a["n"] == 20 and "窓" in a["how"] and len(a["costs"]) == 1 + len(gapmin.ADOPT_COSTS)
    base = next(x for x in r["grid"] if x["sel"] == "s" and x["entry"] == "open" and x["n"] == 20 and x["rule"] == "tp1")
    c0, c15, c25 = a["costs"]
    assert c0["raw"]["first"]["avg"] == base["first"]["avg"] and c0["raw"]["second"]["trades"] == base["second"]["trades"]
    # 費用を 0.15%・0.25%（貸株料もこの中）にすると、1回の平均がその差だけ減る
    assert abs((c0["raw"]["all"]["avg"] - c15["raw"]["all"]["avg"]) - (0.15 - c0["cost"])) < 2e-3
    assert abs((c15["raw"]["all"]["avg"] - c25["raw"]["all"]["avg"]) - 0.10) < 2e-3
    assert c15["h1306"]["all"]["trades"] > 0 and c25["h2516"]["second"]["trades"] >= 0
    s, e = a["risk_slot"], a["risk_split"]
    assert s["days"] == e["days"] > 0 and s["trades"] == e["trades"]
    # 1銘柄 5万円（100万円÷20）：1日の損益は、その日の売買の合計 × 5万円
    assert s["worst_day"] <= 0 or s["lose2"] == 0
    assert s["max_dd"] >= 0 and e["max_dd"] >= 0 and s["per_day"] > 0


def test_adopted_rule_only_stocks_opened_at_nine(monkeypatch, tmp_path):
    # 本番では 9:00 より前に注文を置くので、寄りが遅れた株は外した版も出す
    monkeypatch.setattr(gapmin, "short_table", lambda dd, codes: {c: [("2000-01-01", 100.0)] for c in codes})
    monkeypatch.setattr(gapmin, "ADOPT", ("open", 20, "tp1"))
    r = _run(monkeypatch, tmp_path, 1.0, late=True)
    a, a9 = r["adopt"], r["adopt"]["alt9"]
    assert "9:00" in a9["how"] and len(a9["costs"]) == len(a["costs"])
    # 3銘柄に1つ（コードが3で割り切れる株）は 9:20 に寄る。9:00 だけの版には出てこない
    assert a9["risk_slot"]["trades"] > 0 and a9["pool"]["days"] >= a9["risk_slot"]["days"]
    assert all((int(x["code"]) - 2000) % 3 for x in a9["risk_slot"]["worst_trades"])
    c0, c15, _c25 = a9["costs"]
    assert abs((c0["raw"]["all"]["avg"] - c15["raw"]["all"]["avg"]) - (0.15 - c0["cost"])) < 2e-3


def test_first_come_order_uses_only_what_is_known(monkeypatch, tmp_path):
    # 寄った順の版：寄った時刻の順に上から20銘柄。9:00 に寄った株が20銘柄以上あれば、9:20 に寄った株は入らない
    monkeypatch.setattr(gapmin, "short_table", lambda dd, codes: {c: [("2000-01-01", 100.0)] for c in codes})
    monkeypatch.setattr(gapmin, "ADOPT", ("open", 20, "tp1"))
    r = _run(monkeypatch, tmp_path, 1.0, late=True)
    alts = r["adopt"]["alt_a"]
    assert [a["gap"] for a in alts] == [2.0, 3.0]
    for a in alts:
        assert a["risk_slot"]["trades"] > 0 and a["pool"]["missing"] == 0 and len(a["costs"]) == 3
        c0, c15, _c = a["costs"]
        assert abs((c0["raw"]["all"]["avg"] - c15["raw"]["all"]["avg"]) - (0.15 - c0["cost"])) < 2e-3
    # 窓の大きい順で40銘柄より後ろの株も読んでいる（.x のファイル）
    assert any(p.name.endswith(".x.json.gz") for p in (tmp_path / "gapmin").iterdir())
    for a in alts:
        log = a["log"]
        assert log and all(t0 <= gapmin.A_LAST for _d, _c, t0, *_x in log)
        by_day = {}
        for d, c, t0, *_x in log:
            by_day.setdefault(d, []).append((int(c), t0))
        # 9:00 に寄った株だけで20銘柄そろう日は、9:20 に寄った株（コードが3で割り切れる）は入らない
        full = [d for d, xs in by_day.items() if sum(1 for _c, t in xs if t == 540) >= 20]
        assert all(t == 540 for d in full for _c, t in by_day[d])
        assert all(len(xs) <= 20 for xs in by_day.values())


def test_market_take_profit_uses_next_open():
    # 1000 で売り。541 の安値で 950 に届いたが終値は 960（成行版はまだ）。542 の終値 945 で届き、543 の始値 948 で買い戻す
    b = [[540, 1000, 1000, 1000, 1000], [541, 1000, 1000, 950, 960], [542, 960, 960, 940, 945], [543, 948, 950, 940, 945]]
    x = gapmin.exits(b, 0, 1000.0, 990.0)
    assert x["tp5"] == (950.0, 541)
    assert x["tpm5"] == (948, 543)
    # 最後の1分で届いたら次の1分が無いので引け
    b2 = [[540, 1000, 1000, 1000, 1000], [541, 1000, 1000, 940, 945]]
    assert gapmin.exits(b2, 0, 1000.0, 990.0)["tpm5"] == (990.0, None)


def test_first_come_has_market_take_profit(monkeypatch, tmp_path):
    monkeypatch.setattr(gapmin, "short_table", lambda dd, codes: {c: [("2000-01-01", 100.0)] for c in codes})
    monkeypatch.setattr(gapmin, "ADOPT", ("open", 20, "tp5"))
    r = _run(monkeypatch, tmp_path, 1.0, late=True)
    alts = r["adopt"]["alt_a"]
    assert [(a["gap"], a["rule"]) for a in alts] == [(2.0, "tp5"), (2.0, "tpm5"), (3.0, "tp5"), (3.0, "tpm5")]
    assert [a["mkt"] for a in alts] == [False, True, False, True]
    for a in alts:
        assert a["risk_slot"]["trades"] > 0 and len(a["costs"]) == 3
