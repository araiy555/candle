from datetime import datetime, timedelta

from candle.bars import Bar
from candle.store import Store
from candle.web import JST, futures_line


def _bar(sym, t, c, m=1):
    return Bar(sym, t, m, c, c, c, c, 1, 1, True, None)


def test_futures_line_lines_up_with_chart_bars(tmp_path):
    db = tmp_path / "c.db"
    st = Store(db)
    d = datetime(2026, 12, 9, 9, 0, tzinfo=JST)
    st.save_bars([_bar("161060019", d + timedelta(minutes=k), 50000 + k) for k in range(30)])
    st.save_bars([_bar("161090019", d, 1.0)])                       # 足の少ない別の限月は使わない
    st.save_bars([_bar("9984", d + timedelta(minutes=k), 7000, 5) for k in range(0, 30, 5)])
    bars = [dict(t=(d + timedelta(minutes=k)).isoformat()) for k in range(0, 35, 5)]
    out = futures_line(db, bars, 5)["close"]
    assert out[:3] == [50004, 50009, 50014]       # 5分足の終わり（9:05）までに確定した1分足 9:04 の値
    assert out[-1] == 50029                       # 先物の足が途切れても30分以内なら直前の値
    # 前の日の夜の値はつなげない
    assert futures_line(db, [dict(t=datetime(2026, 12, 10, 9, 0, tzinfo=JST).isoformat())], 5) is None
    assert futures_line(None, bars, 5) is None
