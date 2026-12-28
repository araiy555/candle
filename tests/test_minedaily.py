import random
import types
from array import array

import candle.minedaily as md


def _fake(n=900, k=80, seed=1):
    rnd = random.Random(seed)
    cal = [f"{2018 + d // 336}-{1 + d // 28 % 12:02d}-{1 + d % 28:02d}" for d in range(n)]
    data = {}
    for s in range(k):
        o, c, t = array("d"), array("d"), array("d")
        p = 1000.0
        for d in range(n):
            prev = p
            r = rnd.gauss(0, 0.02)
            if d > 1 and c[d - 1] / c[d - 2] - 1 < -0.02:     # 前の日に大きく下げた株は次の日に戻る（埋めた偏り）
                r += 0.01
            o.append(prev)
            p = prev * (1 + r)
            c.append(p)
            t.append(1e9)
        data[str(7000 + s)] = (o, c, t)
    bench = [(cal[d], 100, 100, 100, 100 * (1 + 0.001 * ((d * 7) % 5 - 2))) for d in range(n)]
    return cal, data, {}, {}, [], {}, {}, bench


def test_minedaily_finds_planted_edge(monkeypatch):
    fake = _fake()
    monkeypatch.setattr(md, "daily_tables", lambda dd, pr: fake)
    monkeypatch.setattr(md, "night_moves", lambda dd, days, pr: ({}, ""))
    monkeypatch.setattr(md, "disclosure_events", lambda dd, cal, codes, pr: ({}, {}, ""))
    r = md.run(types.SimpleNamespace(data_dir="x"), {}, lambda m: None)
    assert "error" not in r, r
    keys = {x["key"] for x in r["rows"] if x["both"]}
    assert "d1|lo|1|all|1|r" in keys or "d1|lo|1|all|1|h" in keys
    assert r["book"]["by_hold"] and r["chance"] > 0
    assert "1日" in md.name_of("d1|lo|1|all|1|r") and "売り" in md.name_of("d1|hi|5|fomc|-1|h")


def test_disclosure_events_become_patterns(monkeypatch):
    cal, data, *rest = _fake(seed=2)
    rnd = random.Random(5)
    evs = {}
    for code, (o, c, _t) in data.items():         # 「上方修正」の次の日は上がる（埋めた偏り）。ほかの開示は関係なし
        for i in range(300, len(cal)):
            if rnd.random() < 0.03:
                evs.setdefault(code, {})[i] = {"上方修正", "良い開示"}
                o[i] = c[i - 1]
                c[i] = o[i] * 1.03
            elif rnd.random() < 0.03:
                evs.setdefault(code, {})[i] = {"分類:決算"}
    monkeypatch.setattr(md, "daily_tables", lambda dd, pr: (cal, data, *rest))
    monkeypatch.setattr(md, "night_moves", lambda dd, days, pr: ({}, ""))
    monkeypatch.setattr(md, "disclosure_events", lambda dd, cl, codes, pr: (evs, {}, "適時開示 テスト"))
    r = md.run(types.SimpleNamespace(data_dir="x"), {}, lambda m: None)
    keys = {x["key"] for x in r["rows"] if x["both"]}
    assert "ev:上方修正|on|1|all|1|r" in keys
    assert "「上方修正」の開示" in md.name_of("ev:上方修正|on|1|all|1|r")
    assert "分類が「決算」" in md.name_of("ev:分類:決算|on|5|all|-1|h")
    assert "適時開示 テスト" in r["note"]


def test_disclosures_only_in_later_years_get_their_own_split(monkeypatch):
    cal, data, *rest = _fake(seed=3)
    rnd = random.Random(7)
    evs = {}
    start = int(len(cal) * 0.7)                    # 開示は日足より短い期間だけ（後半の中だけ）
    for code, (o, c, _t) in data.items():
        for i in range(start, len(cal)):
            if rnd.random() < 0.05:
                evs.setdefault(code, {})[i] = {"上方修正"}
                o[i] = c[i - 1]
                c[i] = o[i] * 1.03
    monkeypatch.setattr(md, "daily_tables", lambda dd, pr: (cal, data, *rest))
    monkeypatch.setattr(md, "night_moves", lambda dd, days, pr: ({}, ""))
    monkeypatch.setattr(md, "disclosure_events", lambda dd, cl, codes, pr: (evs, {}, ""))
    r = md.run(types.SimpleNamespace(data_dir="x"), {}, lambda m: None)
    keys = {x["key"] for x in r["rows"] if x["both"]}
    assert "ev:上方修正|on|1|all|1|r" in keys
    assert "開示のある期間の中で分けます" in r["note"]


def test_cost_adds_lending_for_shorts():
    assert md._cost(20, 1, 0.05) == 0.05
    assert md._cost(20, -1, 0.05) > 0.05 + 0.08


def test_sim_exits_rules():
    from array import array
    o = array("d", [100, 100, 101, 104, 99, 98, 97, 96] + [96] * 30)
    c = array("d", [100, 101, 103, 105, 98, 97, 96, 95] + [95] * 30)
    r = md.sim_exits(o, c, 1, 1, len(o) - 1, inside=lambda j: j < 4)
    assert r["h1"] == (c[1] / 100 - 1, 1, "c")
    assert r["tp3"][1] == 3 and r["tp3"][2] == "o" and abs(r["tp3"][0] - 0.04) < 1e-9   # 2日目の引け +3% → 3日目の寄り
    assert r["why"][1] == 4 and r["why"][0] == o[4] / 100 - 1                            # 4日目の朝に外れた → その寄り
    assert r["tr5"][1] == 5                                                               # 最高 105 から 98 で −6.7% → 次の寄り
    assert r["sl5"][1] == 8 and r["sl5"][0] == o[8] / 100 - 1                             # 7日目の引け 95（−5%）→ 8日目の寄り
    assert r["h20"][1] == 20
    r2 = md.sim_exits(o, c, 1, -1, len(o) - 1)
    assert "why" not in r2 and r2["h1"][0] == -(c[1] / 100 - 1)


def test_exit_pass_picks_exit_in_first_half(monkeypatch):
    fake = _fake()
    monkeypatch.setattr(md, "daily_tables", lambda dd, pr: fake)
    monkeypatch.setattr(md, "night_moves", lambda dd, days, pr: ({}, ""))
    monkeypatch.setattr(md, "disclosure_events", lambda dd, cal, codes, pr: ({}, {}, ""))
    r = md.run(types.SimpleNamespace(data_dir="x"), {}, lambda m: None)
    ex = r["exits"]
    assert ex["rows"] and ex["n"] >= 1
    row = next(x for x in ex["rows"] if "前の日の値動き" in x["name"] and "下位2割" in x["name"] and x["side"] > 0)
    assert row["best"] in dict(md.XMODES) and set(row["modes"]) == set(dict(md.XMODES))
    assert row["first"]["n"] and row["second"]["n"]


def test_run_here_writes_a_result_the_lab_page_can_list(tmp_path, monkeypatch):
    from candle import lab
    monkeypatch.setattr(lab, "run_mined", lambda cfg, p, progress: (progress("計算中"), dict(title="t", rows=[]))[1])
    assert lab.run_here(types.SimpleNamespace(data_dir=tmp_path), "mined", dict(cost=0.05)) == 0
    got = lab.results(tmp_path, "mined")
    assert got and got[0]["title"] == "t"


def test_past_results_list_new_kinds(tmp_path):
    import json
    import urllib.request
    from candle import lab
    from candle.web import start_web
    d = lab.lab_dir(tmp_path)
    for k in ("mine", "mined", "hmmall"):
        (d / f"20261224_191100_{k}.result.json").write_text(json.dumps(dict(id=f"20261224_191100_{k}", title=k)), encoding="utf-8")
    srv = start_web(types.SimpleNamespace(), 0, tmp_path)
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        for k in ("mine", "mined", "hmmall"):
            got = json.load(urllib.request.urlopen(base + "/api/lab/results?kind=" + k))
            assert [x["title"] for x in got] == [k]
    finally:
        srv.shutdown()


def test_disclosure_sells_also_shown_for_shortable_only_and_book_uses_them(monkeypatch):
    cal, data, earn, _marg, *rest = _fake(seed=4)
    rnd = random.Random(9)
    evs, marg = {}, {}
    codes = list(data)
    ok = set(codes[: len(codes) // 2])                # 半分の株だけ信用売り残がある
    for code in codes:
        marg[code] = [(1, 1.0, 2.0 if code in ok else None)]
    for code, (o, c, _t) in data.items():
        for i in range(300, len(cal)):
            if rnd.random() < 0.05:
                evs.setdefault(code, {})[i] = {"業務提携"}
                o[i] = c[i - 1]
                c[i] = o[i] * 0.97
    monkeypatch.setattr(md, "daily_tables", lambda dd, pr: (cal, data, earn, marg, *rest))
    monkeypatch.setattr(md, "night_moves", lambda dd, days, pr: ({}, ""))
    monkeypatch.setattr(md, "disclosure_events", lambda dd, cl, codes, pr: (evs, {}, ""))
    r = md.run(types.SimpleNamespace(data_dir="x"), {}, lambda m: None)
    by = {x["key"]: x for x in r["rows"]}
    on, so = by["ev:業務提携|on|1|all|-1|r"], by["ev:業務提携|so|1|all|-1|r"]
    assert so["second"]["n"] < on["second"]["n"]
    assert "空売りできた株だけ" in so["name"]
    assert "ev:業務提携|so|1|all|1|r" not in by          # 空売りできた株だけの買いは作らない


def test_exit_pass_hedged_rows_subtract_the_index(monkeypatch):
    # 相場（1306。無ければ1321）を日足の全銘柄とは別に読む。ETF は data に入っていないので、前は相場の動きが0になっていた
    fake = _fake()
    cal, data, *_x, bench = fake
    bench[:] = [(d, 100 * 1.002 ** i, 0, 0, 100 * 1.002 ** i * 1.001) for i, (d, *_y) in enumerate(bench)]   # 毎日上げる相場
    monkeypatch.setattr(md, "daily_tables", lambda dd, pr: fake)
    monkeypatch.setattr(md, "night_moves", lambda dd, days, pr: ({}, ""))
    monkeypatch.setattr(md, "disclosure_events", lambda dd, cal, codes, pr: ({}, {}, ""))
    r = md.run(types.SimpleNamespace(data_dir="x"), {}, lambda m: None)
    ex = r["exits"]
    assert ex["index"] == "1321"
    raw = {x["name"]: x for x in ex["rows"] if not x["name"].endswith("・相場の上げ下げを引く")}
    pairs = [(raw[x["name"].replace("・相場の上げ下げを引く", "")], x) for x in ex["rows"]
             if x["name"].endswith("・相場の上げ下げを引く") and x["name"].replace("・相場の上げ下げを引く", "") in raw]
    assert pairs
    for a, h in pairs:
        mo = a["best"]
        # 買いは相場の上げを引くので、相場を引いた方が小さい
        if a["side"] > 0 and a["modes"][mo][0] is not None and h["modes"][mo][0] is not None:
            assert h["modes"][mo][0] < a["modes"][mo][0]


def test_index_series_reads_1306_apart_from_stocks(tmp_path):
    d = tmp_path / "s3" / "daily"
    d.mkdir(parents=True)
    cal = [f"2024-01-{k:02d}" for k in range(1, 29)] + [f"2024-02-{k:02d}" for k in range(1, 29)] + [f"2024-03-{k:02d}" for k in range(1, 29)]
    d.joinpath("1306.csv").write_text("Date,Open,High,Low,Close,Volume\n" + "".join(
        f"{x},{2000 + i},{2010 + i},{1990 + i},{2005 + i},1000\n" for i, x in enumerate(cal)), encoding="utf-8")
    (o, c), name = md.index_series(tmp_path, cal, [])
    assert name == "1306" and o[0] == 2000 and c[-1] == 2005 + len(cal) - 1


def test_exit_pass_cost_and_slot_risk(monkeypatch):
    fake = _fake()
    monkeypatch.setattr(md, "daily_tables", lambda dd, pr: fake)
    monkeypatch.setattr(md, "night_moves", lambda dd, days, pr: ({}, ""))
    monkeypatch.setattr(md, "disclosure_events", lambda dd, cal, codes, pr: ({}, {}, ""))
    r = md.run(types.SimpleNamespace(data_dir="x"), {"cost": 0.05}, lambda m: None)
    ex = r["exits"]
    assert ex["x_cost"] == 0.15 and ex["slot"] == 50_000 and ex["rows"]
    for x in ex["rows"]:
        a15, b15 = x["cost_x"]
        # 費用を 0.05% → 0.15% にすると、1回の平均がちょうど 0.1% 減る（同じ売買）
        if a15["n"] and x["first"]["n"] == a15["n"]:
            assert abs((x["first"]["net"] - a15["net"]) - 0.10) < 2e-3
        k = x["risk"]
        if k.get("days"):
            assert k["max_dd"] >= 0 and k["max_open"] >= 1 and k["need_yen"] == k["max_open"] * 50_000
            assert k["worst_day"] <= k["best_day"]


def test_index_split_is_adjusted():
    from array import array
    from candle import minedaily as md
    o = array("d", [100, 101, 102, 10.3, 10.4, 10.5])     # 4日目から 1/10（分割）
    c = array("d", [101, 102, 103, 10.35, 10.45, 10.6])
    md.fix_jumps(o, c)
    assert abs(o[0] - 10.0) < 1e-9 and abs(c[2] - 10.3) < 1e-9 and o[3] == 10.3
    o = array("d", [100, 101, 1010, 102, 103])             # 1日だけおかしい値段
    c = array("d", [101, 102, 1020, 103, 104])
    md.fix_jumps(o, c)
    assert o[2] != o[2] and o[0] == 100 and c[4] == 104


def test_bad_disclosure_deep_short(monkeypatch):
    # 悪い開示の次の日から20日かけて下がる（埋めた偏り）。空売りできない株・寄りで−10%以上下げた株は数えない
    cal, data, earn, _marg, *rest = _fake(seed=11)
    rnd = random.Random(3)
    evs, marg = {}, {}
    codes = list(data)
    ok = set(codes[: len(codes) * 3 // 4])
    for code in codes:
        marg[code] = [(1, 1.0, 2.0 if code in ok else None)]
    for code, (o, c, _t) in data.items():
        for i in range(300, len(cal) - 25, 37):
            if rnd.random() < 0.5:
                lab = rnd.choice(["下方修正", "第三者割当"])
                evs.setdefault(code, {})[i] = {lab, "悪い開示"}
                for k in range(i, i + 20):
                    o[k] *= 0.997 ** (k - i)
                    c[k] *= 0.997 ** (k - i + 1)
    monkeypatch.setattr(md, "daily_tables", lambda dd, pr: (cal, data, earn, marg, *rest))
    monkeypatch.setattr(md, "night_moves", lambda dd, days, pr: ({}, ""))
    monkeypatch.setattr(md, "disclosure_events", lambda dd, cl, codes, pr: (evs, {}, ""))
    r = md.run(types.SimpleNamespace(data_dir="x"), {}, lambda m: None)
    d = r["deep"]
    rows = {(x["group"], x["days"], x["slot"]): x for x in d["rows"]}
    a = rows[("all", "every", "all")]
    assert a["stats"]["0.15"]["raw"][1]["net"] > a["stats"]["0.5"]["raw"][1]["net"]
    assert a["stats"]["0.15"]["raw"][1]["n"] > rows[("all", "fri", "all")]["stats"]["0.15"]["raw"][1]["n"]
    assert rows[("all", "every", "d1")]["risk"]["max_open"] <= a["risk"]["max_open"]
    assert rows[("all", "every", "o30")]["risk"]["max_open"] <= md.DEEP_OPEN
    assert a["risk"]["yearly"] and {x["name"] for x in d["by_lab"]} == {"下方修正", "第三者割当"}
    assert all(t[3] in ok for t in d["trades"]["every"])
    assert ("fin" in {x["group"] for x in d["rows"]})
