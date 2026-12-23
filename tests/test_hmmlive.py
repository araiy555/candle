import json
import random
import sys
from datetime import datetime, timedelta

from candle.bars import JST, Bar
from candle.hmmminute import build, save_live_model, study
from candle.hmmlive import LiveHMM

sys.path.insert(0, "tests")
from test_hmmminute import _data  # noqa: E402


def test_live_state_from_5min_bars(tmp_path):
    data = _data()
    obs, info = build(data)
    res = [study(obs, info, k, 0.1, iters=5) for k in (2,)]
    save_live_model(tmp_path, data, obs, res)
    h = LiveHMM(tmp_path)
    assert h.status()["ok"] and "state" not in h.status()["models"][0]
    random.seed(1)
    t, pa, pb = datetime(2026, 12, 24, 9, 0, tzinfo=JST), 40000.0, 3000.0
    for _ in range(10):
        h.on_bar(Bar("1321", t, 5, pa, pa, pa, pa, 3000, 0, True))
        h.on_bar(Bar("1306", t, 5, pb, pb, pb, pb, 3000, 0, True))
        h.on_bar(Bar("7203", t, 5, 1, 1, 1, 1, 1, 0, True))        # ほかの銘柄は無視する
        t += timedelta(minutes=5)
        pa *= 1 + random.gauss(0, 0.003)
        pb *= 1 + random.gauss(0, 0.003)
    st = h.status()
    m = st["models"][0]
    assert m["state"] in m["names"] and 0 <= m["prob"] <= 100 and st["updated"].endswith("09:50")
    lines = (tmp_path / "lab" / "hmm_live" / "2026-12-24.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 9 and "2" in json.loads(lines[0])["states"]       # 最初の5分足は使わない


def test_no_model_says_how_to_make_it(tmp_path):
    assert "隠れマルコフ（分足）" in LiveHMM(tmp_path).status()["note"]
