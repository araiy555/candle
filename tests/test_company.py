import json
from datetime import date

from candle import company

PAGE = """<html><script>var x={"per":1}</script><body><dl><dt>時価総額</dt><dd>48,123,456 百万円</dd></dl>
<ul><li><span>PER</span><span>（会社予想）</span><span>(連)</span><span>11.72</span><span>倍</span></li>
<li>PBR（実績）(連) <b>1.05</b>倍</li><li>配当利回り（会社予想） 2.85 %</li>
<li>EPS（会社予想） (連) 268.32</li><li>BPS（実績）(連) 2,990.12</li></ul>業種 輸送用機器 </body></html>"""


def test_parse_yahoo_reads_numbers_after_labels():
    y = company.parse_yahoo(PAGE)
    assert (y["per"], y["pbr"], y["div_yield"], y["eps"], y["bps"]) == (11.72, 1.05, 2.85, 268.32, 2990.12)
    assert y["cap"] == 48_123_456e6 and y["industry"] == "輸送用機器"
    assert company.parse_yahoo("<p>PER（会社予想） --- 倍</p>")["per"] is None


def test_disclosures_for_symbol_with_ai_result(tmp_path):
    company.save_day(tmp_path, date(2026, 12, 8), [
        dict(time="15:00", code="72030", symbol="7203", name="トヨタ", title="業績予想の修正", url="u1"),
        dict(time="15:30", code="99840", symbol="9984", name="SBG", title="決算短信", url="u2")])
    company.save_day(tmp_path, date(2026, 12, 9), [
        dict(time="13:00", code="72030", symbol="7203", name="トヨタ", title="自己株式の取得", url="u3")])
    (tmp_path / "disclosures.jsonl").write_text(json.dumps(dict(url="u1", verdict="有望", score=4, point="上方修正",
                                                                per_now=12.0, per_new=9.5), ensure_ascii=False) + "\n",
                                               encoding="utf-8")
    ds = company.disclosures_for(tmp_path, "7203")
    assert [d["title"] for d in ds] == ["自己株式の取得", "業績予想の修正"]
    assert ds[1]["verdict"] == "有望" and ds[1]["per_new"] == 9.5
    assert [d["title"] for d in company.disclosures_for(tmp_path, "7203", before="2026-12-09T10:00")] == ["業績予想の修正"]


def test_ensure_archive_fills_missing_weekdays(tmp_path):
    got = []
    n = company.ensure_archive(tmp_path, days=7, today=date(2026, 12, 10),
                               fetcher=lambda d: got.append(d) or [dict(time="15:00", symbol="7203", title=str(d))])
    assert n == 5 and all(d.weekday() < 5 for d in got)            # 土日は取らない
    assert company.ensure_archive(tmp_path, days=7, today=date(2026, 12, 10), fetcher=lambda d: 1 / 0) == 0


def test_companies_cache_and_entry_snapshot(tmp_path):
    calls = []
    c = company.Companies(tmp_path, cap_fn=lambda s: 5e11, yahoo=lambda s: calls.append(s) or dict(per=15.0))
    assert c.cached("7203")["fetched"] is False                       # 売買の処理からはネットに行かない
    assert c.fetch("7203")["per"] == 15.0 and c.fetch("7203")["cap"] == 5e11 and calls == ["7203"]
    c2 = company.Companies(tmp_path, yahoo=lambda s: 1 / 0)
    assert c2.cached("7203")["per"] == 15.0                           # その日の分は手元に残っている
    assert "error" in c2.fetch("6758")


def test_watcher_hands_all_items_to_archive(tmp_path):
    from datetime import datetime
    from candle.bars import JST
    from candle.tdnet import Watcher
    seen = []
    w = Watcher(lambda *a: None, fetcher=lambda d: [dict(time="10:00", code="72030", symbol="7203", name="t", title="x")],
                on_items=lambda day, items: seen.append((day, len(items))))
    w.poll(datetime(2026, 12, 10, 10, 30, tzinfo=JST))
    assert seen == [(date(2026, 12, 10), 1)]


def test_entry_snapshot_includes_company(tmp_path):
    from datetime import datetime
    from candle.bars import JST
    from candle.engine import PaperEngine
    from candle.risk import RiskLimits, RiskManager
    from candle.store import Store
    from candle.trade import Trade
    e = PaperEngine(Store(":memory:"), RiskManager(RiskLimits()))
    e.company_fn = lambda s: dict(symbol=s, per=11.7, disclosures=[dict(day="2026-12-08", title="業績予想の修正")])
    now = datetime(2026, 12, 10, 9, 40, tzinfo=JST)
    t = Trade("paper", "dip_buy", "7203", now, now, 3000.0, 100, 2970.0, 2970.0, high=3000.0)
    info = e.entry_snapshot(t, 3000.0, "", None, now)
    assert info["company"]["per"] == 11.7 and info["company"]["disclosures"][0]["title"] == "業績予想の修正"
