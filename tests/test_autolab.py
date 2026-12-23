import json
from datetime import datetime

from candle import autolab, lab
from candle.bars import JST


def test_runs_all_jobs_once_a_day_after_close(tmp_path, monkeypatch):
    started, sent = [], []
    running = {"on": False}

    def fake_start(data_dir, kind, params, config=None):
        jid = f"x_{kind}"
        started.append(kind)
        rows = {"scan": [dict(strong=True, name="直前5分の値動き", hname="引け", best=5, over_cost=False,
                              spread=dict(avg=0.05, t=4.1))],
                "reversal": [dict(look_name="前の日", k=5, hold=1, avg_first=0.1, avg_second=0.2)],
                "seasonal": [], "fundamental": [], "blend": [], "hmmtest": [], "hmmmin": [], "hmmall": [], "mine": [], "mined": []}[kind]
        lab.lab_dir(data_dir).joinpath(f"{jid}.result.json").write_text(json.dumps(dict(title=kind, rows=rows)), encoding="utf-8")
        return dict(ok=True, id=jid)
    monkeypatch.setattr(lab, "start", fake_start)
    monkeypatch.setattr(lab, "status", lambda d: dict(running=running["on"]))
    a = autolab.AutoLab(tmp_path, lambda t, b, s=None: sent.append((t, b)))
    t = datetime(2026, 12, 22, 15, 0, tzinfo=JST).timestamp()

    def tick(h, m, s=0):
        a._next_check = 0
        a.on_clock(datetime(2026, 12, 22, h, m, s, tzinfo=JST))
    tick(15, 0)
    assert started == []                       # 15:45 より前はしない
    for k in range(20):
        tick(15, 46, k)
    assert started == ["mine", "mined", "hmmtest", "hmmmin", "hmmall", "scan", "fundamental", "blend", "reversal", "seasonal"]
    assert sent and "規則性さがし：確かめる候補 1件" in sent[0][1] and "反転：確かめる候補 1件" in sent[0][1]
    assert a.state["last"] == "2026-12-22" and a.state["new"]
    tick(16, 0)
    assert started == ["mine", "mined", "hmmtest", "hmmmin", "hmmall", "scan", "fundamental", "blend", "reversal", "seasonal"]   # 同じ日は1回だけ
    st = json.loads((tmp_path / "lab" / "auto.json").read_text(encoding="utf-8"))
    assert st["results"]["scan"]["candidates"]


def test_waits_while_another_lab_job_runs(tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(lab, "start", lambda d, k, p, config=None: started.append(k) or dict(ok=True, id="y_" + k))
    monkeypatch.setattr(lab, "status", lambda d: dict(running=True))
    a = autolab.AutoLab(tmp_path)
    a.on_clock(datetime(2026, 12, 22, 16, 0, tzinfo=JST))
    assert started == []


def test_run_now_button_starts_all_jobs_any_time(tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(lab, "start", lambda d, k, p, config=None: started.append(k) or dict(ok=True, id="z_" + k))
    monkeypatch.setattr(lab, "status", lambda d: dict(running=False))
    a = autolab.AutoLab(tmp_path)
    now = datetime(2026, 12, 22, 10, 0, tzinfo=JST)
    assert a.run_now(now)["ok"]
    a.on_clock(now)
    assert started == ["mine"]
    assert not a.run_now(now)["ok"]                 # 回っている間は二重に始めない
