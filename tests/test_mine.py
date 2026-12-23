from candle.mine import day_patterns, name_of, _stat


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
    k = "ropen|lo|600|fc|all|1|r"                       # 10:00 に寄りから下げている株を買って引けまで
    assert k in pats and pats[k][1] > 0 and pats[k][2] == pats[k][0]
    assert "10:00" in name_of(k) and "買い" in name_of(k)
    s = _stat([pats[k]], 0.1)
    assert s["n"] == pats[k][0] and s["win"] == 100.0


def test_hedged_patterns_remove_the_market():
    data = {str(7000 + i): _bars(False) for i in range(30)}
    data["1321"] = _bars(False)
    pats = day_patterns(data, {}, list(data)[:30])
    assert any(k.endswith("|h") for k in pats)
    assert "市場の上げ下げを引いて" in name_of("ropen|lo|600|fc|all|1|h")


def test_hmm_state_is_a_condition():
    data = {str(7000 + i): _bars(i % 2 == 0) for i in range(30)}
    data["1321"] = _bars(False)
    pats = day_patterns(data, {}, list(data)[:30], {600: "rough"})
    assert "ropen|lo|600|fc|rough|1|r" in pats and "ropen|lo|630|fc|rough|1|r" not in pats
    assert "荒れた相場" in name_of("ropen|lo|600|fc|rough|1|r")
