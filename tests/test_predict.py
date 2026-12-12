import json
import random
from datetime import datetime, timedelta

from candle import combo, predict
from candle.bars import JST
from candle.boardsim import LUNCH, OPEN
from candle.store import Store

CLOSE = 15 * 3600 + 30 * 60


def day(seed):
    """前場・後場。1秒に1回の約定。板の厚さも動く。board: [秒, 売り気配, 買い気配, 売1, 買1, 売5段, 買5段, 売10, 買10]。"""
    rnd = random.Random(seed)
    board, trades = [], []
    bid = 1000.0
    for a, b in ((OPEN, LUNCH[0]), (LUNCH[1], CLOSE)):
        for s in range(a - 2, b):
            if rnd.random() < 0.05:
                bid += rnd.choice((1, -1))
            aq1, bq1 = rnd.randint(1, 9) * 100, rnd.randint(1, 9) * 100
            row = [s, bid + 1, bid, aq1, bq1, aq1 + rnd.randint(10, 50) * 100, bq1 + rnd.randint(10, 50) * 100, 0, 0]
            if s >= a:
                trades.append([s + 0.5, bid + 1 if rnd.random() < 0.5 else bid, rnd.randint(1, 5) * 100])
            board.append(row)
    return board, trades


def feed(pred, data, fut, base):
    """1秒ごとに配信を流す（その秒の約定のあと、その秒の板）。秒が終わるたびに tick。"""
    brow = {c: {int(r[0]): r for r in b} for c, (b, _t) in data.items()}
    trow = {c: {int(t[0]): t for t in tr} for c, (_b, tr) in data.items()}
    cum = {c: 0.0 for c in data}
    for s in range(OPEN, CLOSE):
        now = base + timedelta(seconds=s + 0.6)
        for c in data:
            r = brow[c].get(s)
            tr = trow[c].get(s)
            msg = {}
            if tr:
                cum[c] += tr[2]
                msg.update(CurrentPrice=tr[1], TradingVolume=cum[c])
            if r:
                msg.update(Sell1=dict(Price=r[1], Qty=r[3]), Buy1=dict(Price=r[2], Qty=r[4]),
                           Sell2=dict(Price=r[1] + 1, Qty=r[5] - r[3]), Buy2=dict(Price=r[2] - 1, Qty=r[6] - r[4]))
            if msg:
                pred.update(c, msg, now)
        if s in fut:
            pred.on_future(fut[s], now)
        pred.tick(base + timedelta(seconds=s + 1))


def test_live_features_and_answers_match_the_june_check(tmp_path):
    data = {"1111": day(1), "2222": day(2), "3333": day(3)}
    rnd = random.Random(9)
    fut = {s: 38000 + rnd.randint(-20, 20) * 5 for s in range(OPEN, CLOSE)}
    sym = {c: combo.compact(b, t) for c, (b, t) in data.items()}
    want = {(c, t): (x, ans) for c, t, x, ans, _ in combo.samples(sym, [[s, p] for s, p in sorted(fut.items())])}
    assert len(want) > 500

    mo = combo.Moments()
    for x, ans in want.values():
        mo.add(x, ans)
    predict.save_base(tmp_path, mo, ["2026-06-30"])
    store = Store(str(tmp_path / "c.sqlite"))
    pred = predict.LivePredictor(store, tmp_path)
    assert pred.version == 1
    base = datetime(2026, 12, 14, tzinfo=JST)
    feed(pred, data, fut, base)

    rows = store.conn.execute("SELECT symbol,time,x,r10,r60,r300,p_board_10,p_all_60 FROM predict_rows").fetchall()
    got = {}
    for c, tm, xs, r10, r60, r300, pb, pa in rows:
        h, m, s = map(int, tm.split(":"))
        got[(c, h * 3600 + m * 60 + s)] = (json.loads(xs), {10: r10, 60: r60, 300: r300}, pb, pa)
    both = set(want) & set(got)
    assert len(both) >= 0.95 * len(want)
    for key in both:
        x0, a0 = want[key]
        x1, a1, pb, pa = got[key]
        assert all(abs(u - v) < 1e-5 for u, v in zip(x0, x1)), key
        for h in combo.HORIZONS:
            assert abs(a0[h] - a1[h]) < 1e-9
        assert pb is not None and pa is not None
    # 予測値は、保存したモデルで計算したものと同じ
    model = combo.fit(mo, combo.LIVE_MODELS[0][2])
    k = next(iter(both))
    assert abs(got[k][2] - combo.predict(model, 10, want[k][0])) < 1e-6


def test_summary_retrain_and_adopt(tmp_path):
    data = {"1111": day(1), "2222": day(2)}
    sym = {c: combo.compact(b, t) for c, (b, t) in data.items()}
    mo = combo.Moments()
    for _c, _t, x, ans, _ in combo.samples(sym, []):
        mo.add(x, ans)
    predict.save_base(tmp_path, mo, ["2026-06-30"])
    store = Store(str(tmp_path / "c.sqlite"))
    pred = predict.LivePredictor(store, tmp_path)
    for i, d in enumerate((14, 15, 16)):
        feed(pred, {"1111": day(10 + i), "2222": day(20 + i)}, {}, datetime(2026, 12, d, tzinfo=JST))
    s = predict.summary(store.conn, tmp_path)
    assert [x["day"] for x in s["days"]] == ["2026-12-16", "2026-12-15", "2026-12-14"]
    assert s["total"]["board"]["10"]["n"] > 0 and s["model"]["version"] == 1

    class Cfg:
        data_dir = tmp_path
        db_path = tmp_path / "c.sqlite"

    r = predict.retrain(Cfg(), {})
    c = r["candidate"]
    assert c["train_days"] == ["2026-12-14", "2026-12-15"] and c["holdout_days"] == ["2026-12-16"]
    assert c["compare"]["current"]["board"]["10"]["n"] == c["compare"]["candidate"]["board"]["10"]["n"] > 0
    assert predict.adopt(tmp_path)["ok"]
    m = json.loads((tmp_path / "predict" / "models.json").read_text(encoding="utf-8"))
    assert m["version"] == 2 and m["kind"] == "live" and m["live_days"] == ["2026-12-14", "2026-12-15"]
    assert not predict.adopt(tmp_path)["ok"]                       # 同じ候補で2回は切り替えない
    predict.save_base(tmp_path, mo, ["2026-06-30"])                 # 組み合わせ予想をやり直しても、配信で学習したモデルは残す
    assert json.loads((tmp_path / "predict" / "models.json").read_text(encoding="utf-8"))["version"] == 2


def test_retrain_needs_two_days(tmp_path):
    predict.save_base(tmp_path, combo.Moments(), ["2026-06-30"])

    class Cfg:
        data_dir = tmp_path
        db_path = tmp_path / "c.sqlite"

    Store(str(Cfg.db_path))
    assert "2日以上" in predict.retrain(Cfg(), {})["error"]


def test_no_model_still_records_features(tmp_path):
    store = Store(str(tmp_path / "c.sqlite"))
    pred = predict.LivePredictor(store, tmp_path)
    assert pred.models is None
    feed(pred, {"1111": day(1), "2222": day(2)}, {}, datetime(2026, 12, 14, tzinfo=JST))
    n, np_ = store.conn.execute("SELECT COUNT(*), COUNT(p_board_10) FROM predict_rows").fetchone()
    assert n > 0 and np_ == 0
