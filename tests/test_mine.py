from candle.mine import _add, _stat, day_patterns, daily_features, name_of


def _bars(drop: bool):
    out, px = {}, 1000.0
    for m in range(300):
        t = 540 + m if m < 150 else 750 + m - 150
        px *= (0.9995 if drop and t < 600 else 1.0) * (1.0005 if drop and t >= 600 else 1.0)
        out[t] = (px, px, 100.0)
    return out


def test_day_patterns_finds_rebound_and_names():
    data = {str(7000 + i): _bars(i % 2 == 0) for i in range(30)}
    data["1321"] = _bars(False)
    pats = day_patterns(data, {}, list(data)[:30])
    k = "ropen|lo|600|fc|all|r"                         # 10:00 に寄りから下げている株を買って引けまで
    assert k in pats and pats[k][1] > 0 and pats[k][2] == pats[k][0]
    full = "ropen|lo|600|fc|all|1|r"
    assert "10:00" in name_of(full) and "買い" in name_of(full)
    buy, sell = [0, 0.0, 0, 0, 0.0, 0.0], [0, 0.0, 0, 0, 0.0, 0.0]
    _add(buy, pats[k], 1, 0.1)
    _add(sell, pats[k], -1, 0.1)
    assert _stat(buy, 0.1)["win"] == 100.0 and _stat(sell, 0.1)["win"] == 0.0 and _stat(sell, 0.1)["avg"] < 0


def test_hedged_patterns_remove_the_market():
    data = {str(7000 + i): _bars(i % 2 == 0) for i in range(30)}
    data["1321"] = _bars(False)
    pats = day_patterns(data, {}, list(data)[:30])
    assert any(k.endswith("|h") for k in pats)
    assert "市場の上げ下げを引いて" in name_of("ropen|lo|600|fc|all|1|h")


def test_hmm_state_is_a_condition():
    data = {str(7000 + i): _bars(i % 2 == 0) for i in range(30)}
    data["1321"] = _bars(False)
    pats = day_patterns(data, {}, list(data)[:30], {600: "rough"}, None, "ndn")
    assert "ropen|lo|600|fc|rough|r" in pats and "ropen|lo|630|fc|rough|r" not in pats
    assert "ropen|lo|600|fc|ndn|r" in pats
    assert "荒れた相場" in name_of("ropen|lo|600|fc|rough|1|r")


def test_daily_features_use_only_the_days_before():
    from array import array
    n = 300
    c = array("d", [100.0 + k for k in range(n)])
    data = {"7203": (c, c, array("d", [1e9] * n))}
    cal_idx = {f"d{k:03d}": k for k in range(n)}
    earn = {"7203": [(250, 0.3)]}
    marg = {"7203": [(200, 2.5, 4.0), (260, 3.0, 5.0)]}
    f = daily_features(cal_idx, data, earn, marg, "d252", ["7203"])["7203"]
    assert abs(f["d5"] - (351 / 346 - 1)) < 1e-12          # 前の日（251）までだけ
    assert f["esurp"] == 0.3 and f["mlong"] == 2.5          # 260 の信用残はまだ使えない
    assert daily_features(cal_idx, data, earn, marg, "d260", ["7203"])["7203"]["esurp"] is None


def test_sector_relative_and_size_short():
    from array import array
    n = 300
    c = array("d", [100.0] * n)
    data = {"7203": (c, c, array("d", [1e9] * n))}
    cal_idx = {f"d{k:03d}": k for k in range(n)}
    f = daily_features(cal_idx, data, {}, {}, "d250", ["7203"], {"7203": dict(sector="輸送用機器", shares=1000.0)},
                       {"7203": [(240, 0.4), (251, 0.5)]})["7203"]
    assert f["size"] == 100000.0 and f["_sec"] == "輸送用機器" and f["short"] == 0.4
    bars = {str(7000 + i): _bars(i % 2 == 0) for i in range(30)}
    bars["1321"] = _bars(False)
    dfeat = {k: {"_sec": "A" if int(k) < 7015 else "B"} for k in bars}
    pats = day_patterns(bars, {}, [k for k in bars if k != "1321"], None, dfeat)
    assert any(k.startswith("sropen|") for k in pats)


def test_calendar_tags():
    from candle.mine import calendar_tags
    days = ["2025-03-07", "2025-03-10", "2025-03-14", "2025-03-19", "2025-03-21", "2025-03-31", "2025-04-01"]
    t = calendar_tags(days)
    assert "nfp" in t["2025-03-10"] and "mon" in t["2025-03-10"]        # 3/7（第1金曜）の次の取引日
    assert "fomc" in t["2025-03-21"]                                    # 3/19 の FOMC の次の取引日（この一覧では3/21）
    assert "sqweek" in t["2025-03-10"] and "mend" in t["2025-03-31"] and "mstart" in t["2025-04-01"]


def test_bad_prints_are_dropped_and_ties_are_not_split():
    from candle.mine import bad_bars, features
    data = {str(7000 + i): _bars(i % 2 == 0) for i in range(30)}
    data["1321"] = _bars(False)
    broken = dict(data["7000"])
    broken[900] = (1000.0, 10.0, 100.0)                  # 14:00 に 1000円の株が 10円（データのまちがい）
    data["7000"] = broken
    assert bad_bars(broken) and not bad_bars(data["7002"])
    diag = {}
    day_patterns(data, {}, list(data)[:30], diag=diag)
    assert diag["bad"] == ["7000"]
    # 全部同じ動きの株は、上位・下位に分けられないので、パターンを作らない
    same = {str(7000 + i): _bars(False) for i in range(30)}
    same["1321"] = _bars(False)
    assert not day_patterns(same, {}, list(same)[:30])


def test_lookback_skips_the_lunch_break():
    from candle.mine import features
    bars = {}
    for m in range(300):
        t = 540 + m if m < 150 else 750 + m - 150
        bars[t] = (1000.0 + m, 1000.0 + m, 100.0)        # 1分ごとに1円ずつ上がる
    f = features(bars, 765, None, None)                   # 12:45：場の時間で30分前は 11:15
    assert f["r30"] > 0.02 and f["r5"] > 0 and f["act"] > 0


def test_impossible_slide_is_bad_with_prev_close():
    from candle.mine import bad_bars
    b = {540 + m: (10000.0 - 20 * m, 10000.0 - 20 * m, 1.0) for m in range(260)}   # 1日で半分（値幅制限では無理）
    assert bad_bars(b, 10000.0) and bad_bars(b, None)
    ok = {540 + m: (1000.0 + m * 0.5, 1000.0 + m * 0.5, 1.0) for m in range(260)}
    assert not bad_bars(ok, 1000.0)


def test_entry_is_the_next_price_not_the_last_print():
    # 9:59 の終値だけ 1円安い（最後の値段のゆれ）。10:00 の始値で買うので、戻りはもうけにならない
    data = {}
    for i in range(30):
        b = {540 + m: (1000.0, 1000.0, 100.0) for m in range(150)}
        b.update({750 + m: (1000.0, 1000.0, 100.0) for m in range(150)})
        if i % 2 == 0:
            b[599] = (1000.0, 999.0, 100.0)
        data[str(7000 + i)] = b
    data["1321"] = dict(data["7001"])
    pats = day_patterns(data, {}, [str(7000 + i) for i in range(30)])
    g = pats.get("r5|lo|600|f30|all|r")
    assert g and abs(g[1]) < 1e-9
