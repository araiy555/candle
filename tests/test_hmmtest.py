import math
import random
from datetime import date, timedelta

from candle.autolab import candidates
from candle.hmmtest import study


def _bars():
    random.seed(3)
    out, p, st, d = [], 100.0, 0, date(1965, 1, 4)
    for _ in range(4000):
        if random.random() < 0.02:
            st = 1 - st
        p *= math.exp(random.gauss(0.002 if st == 0 else -0.004, 0.008 if st == 0 else 0.02))
        out.append((d.isoformat(), p))
        d += timedelta(days=1)
    return out


def test_study_finds_states_and_reports_both_halves():
    r = study(_bars(), 2, iters=20)
    assert len(r["rows"]) == 2
    assert r["rows"][0]["daily_sd"] < r["rows"][1]["daily_sd"]
    for key in ("hold", "ls", "bench"):
        assert set(r["strat"][key]) == {"first", "second", "days"}
    assert r["half"][0] < r["half"][1] < r["half"][2]
    # 落ち着いた状態は上げ・荒れた状態は下げで作ったので、落ち着いた相場だけ持つはず
    assert r["hold_states"] == ["落ち着いた相場"]
    assert isinstance(candidates("hmmtest", dict(results=[r])), list)


def test_yearly_refit_uses_only_past_years():
    bars = _bars()
    r = study(bars, 2, iters=10, mode="yearly")
    assert r["mode"] == "yearly"
    assert r["half"][0][:4] > bars[0][0][:4]          # 最初の約10年は当てはめに使うだけ
    assert r["strat"]["hold"]["second"]["total"] is not None


def test_multi_uses_other_markets_known_before_the_day():
    bars = _bars()
    random.seed(9)
    macro = {c: [(b[0], 100 + random.random()) for b in bars] for c in ("^GSPC", "JPY=X", "^VIX", "CL=F", "GC=F", "HG=F", "^TNX")}
    r = study(bars, 2, iters=5, mode="multi", macro=macro)
    assert r["mode"] == "multi" and len(r["rows"]) == 2
    assert r["half"][0] > bars[0][0]                   # 最初の日は前の日の値が無いので使わない
    r2 = study(bars, 2, iters=5, mode="multi_all", macro=macro)
    assert r2["mode"] == "multi_all"
