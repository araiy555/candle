from datetime import datetime
from types import SimpleNamespace

from candle import lab, s3lab
from candle.bars import JST
from test_turtle import days


class T:
    def __init__(self, sym, day, pnl):
        self.symbol, self._pnl = sym, pnl
        self.entry_time = self.exit_time = datetime.fromisoformat(day + "T10:00:00").replace(tzinfo=JST)

    def pnl(self):
        return self._pnl


def test_diplong_uses_previous_day_ranking_and_counts_core_days_only(monkeypatch, tmp_path):
    ds = days(45)
    monkeypatch.setattr(s3lab, "available_days", lambda kind="minute": ds)
    monkeypatch.setattr(s3lab, "minute_day", lambda dd, day, top=50: {"1111": [1], "2222": [2], s3lab.INDEX_PROXY: [0]})
    # 前の日の上位：偶数日は 1111 が1位、奇数日は 2222 が1位
    monkeypatch.setattr(s3lab, "top_symbols", lambda dd, day, need=0: ["1111", "2222"] if ds.index(day) % 2 == 0 else ["2222", "1111"])
    seen = []

    def fake_replay(cfg, use, index, p, strategy, minutes):
        seen.append(sorted(use))
        return [T(sym, d, 100) for sym, d in use], "押し目"
    monkeypatch.setattr(lab, "_replay", fake_replay)
    monkeypatch.setattr(lab, "DIP_RELAX", (("今のルール", {}, 1), ("銘柄を2", {}, 2)))
    r = lab.run_diplong(SimpleNamespace(data_dir=tmp_path), {"from": ds[5]})
    base, wide = r["rows"]
    assert base["all"]["n"] == 40 and wide["all"]["n"] == 80          # 区切りの前の日（流すだけの日）は数えない
    assert base["first"]["n"] + base["second"]["n"] == 40 and r["half"][0] == ds[5]
    first = seen[0]
    d6 = ds[6]                                                         # ds[6] の銘柄は、前の日 ds[5]（奇数）の1位 = 2222
    assert ("2222", d6) in first and ("1111", d6) not in first
