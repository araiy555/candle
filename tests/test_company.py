import json
from datetime import date, datetime

from candle import company
from candle.bars import JST

FILES = dict(
    stats=dict(company_name="トヨタ自動車", sector_33="輸送用機器", market_section="プライム", latest_date="2026-12-09",
               latest_close=3000, latest_market_cap=3000 * 1_000_000, week_52_high=3500, week_52_low=2500),
    earnings=[
        dict(disclosed_date="2026-05-08", type_of_current_period="FY", current_period_end_date="2026-03-31",
             current_fiscal_year_end_date="2026-03-31", profit=100.0, forecast_earnings_per_share=200.0,
             forecast_profit=110.0, equity=2_000_000_000, book_value_per_share=None),
        dict(disclosed_date="2026-11-05", type_of_current_period="2Q", current_period_end_date="2026-09-30",
             current_fiscal_year_end_date="2027-03-31", forecast_earnings_per_share=250.0, forecast_profit=120.0,
             equity=2_500_000_000, book_value_per_share=None),
        dict(disclosed_date="2027-02-05", type_of_current_period="3Q", forecast_earnings_per_share=999.0)],
    fiscal=[dict(disclosed_date="2026-11-05", forecast_dividend_per_share_annual=90.0)],
    disclosure=[dict(disclosure_date="2026-12-01", title="自己株式の取得状況", category="自己株", importance_score=2,
                     pdf_url="p1"),
                dict(disclosure_date="2026-12-20", title="未来の開示", category="その他")],
    margin=dict(latest={}, history=[dict(date="2026-12-04", long_margin_trade_volume=300, short_margin_trade_volume=100),
                                    dict(date="2026-12-18", long_margin_trade_volume=1, short_margin_trade_volume=1)]),
    tags=[dict(tag_name="自動車", matched_keyword="車")],
    calendar=dict(next=dict(date="2027-02-05"), rows=[dict(date="2027-02-05")]))


def test_company_at_uses_values_known_on_that_day():
    c = company.company_at(FILES, "2026-12-10T10:00:00+09:00", 3000.0, "7203",
                           today_items=[dict(time="09:30", title="業績予想の修正", url="u1"),
                                        dict(time="15:00", title="あとで出る開示", url="u2")],
                           ai=[dict(symbol="7203", day="2026-12-10", title="業績予想の修正", verdict="有望", score=4)])
    assert c["name"] == "トヨタ自動車" and c["eps_forecast"] == 250.0 and abs(c["per"] - 12.0) < 1e-9  # 後の決算は使わない
    assert abs(c["pbr"] - 1.2) < 1e-9 and c["pbr_note"] == "概算"          # 純資産25億÷100万株=2500円
    assert abs(c["div_yield"] - 3.0) < 1e-9 and c["cap"] == 3e9
    assert abs(c["profit_growth"] - 20.0) < 1e-9                            # 前期の純利益100 → 予想120
    assert c["margin_ratio"] == 3.0 and c["margin_date"] == "2026-12-04"
    assert c["next_earnings"] == "2027-02-05" and c["days_to_earnings"] == 57 and c["tags"] == ["自動車"]
    titles = [d["title"] for d in c["disclosures"]]
    assert titles == ["業績予想の修正", "自己株式の取得状況"]                 # まだ出ていない開示は入れない
    assert c["disclosures"][0]["verdict"] == "有望" and c["disclosures"][1]["url"] == "p1"


def test_companies_at_and_fetch(tmp_path):
    def fake(sym):
        d = company.company_dir(tmp_path, sym)
        d.mkdir(parents=True, exist_ok=True)
        for k, v in FILES.items():
            (d / f"{k}.json").write_text(json.dumps(v, ensure_ascii=False), encoding="utf-8")
    c = company.Companies(tmp_path, fetcher=fake)
    assert "missing" in c.at("7203", datetime(2026, 12, 10, 10, tzinfo=JST), 3000.0)   # 売買の処理からはS3に行かない
    x = c.fetch("7203", when="2026-12-10T10:00:00+09:00", price=3000.0)
    assert abs(x["per"] - 12.0) < 1e-9
    assert abs(c.at("7203", "2026-12-10T10:00:00+09:00", 3000.0)["per"] - 12.0) < 1e-9
    bad = company.Companies(tmp_path, fetcher=lambda s: 1 / 0)
    assert "error" in bad.fetch("6758")


def test_fetch_s3_marks_day(tmp_path):
    got = []
    company.fetch_s3(tmp_path, "7203", runner=got.append)
    assert got == ["7203"] and (company.company_dir(tmp_path, "7203") / ".day").exists()


def test_watcher_hands_all_items_to_archive(tmp_path):
    from candle.tdnet import Watcher
    seen = []
    w = Watcher(lambda *a: None, fetcher=lambda d: [dict(time="10:00", code="72030", symbol="7203", name="t", title="x")],
                on_items=lambda day, items: seen.append((day, len(items))))
    w.poll(datetime(2026, 12, 10, 10, 30, tzinfo=JST))
    assert seen == [(date(2026, 12, 10), 1)]
    company.save_day(tmp_path, date(2026, 12, 10), [dict(time="10:00", symbol="7203", title="x"),
                                                     dict(time="10:00", symbol="9984", title="y")])
    assert [i["title"] for i in company.tdnet_items(tmp_path, "7203", "2026-12-10")] == ["x"]


def test_entry_snapshot_includes_company(tmp_path):
    from candle.engine import PaperEngine
    from candle.risk import RiskLimits, RiskManager
    from candle.store import Store
    from candle.trade import Trade
    e = PaperEngine(Store(":memory:"), RiskManager(RiskLimits()))
    e.company_fn = lambda s, when, price: dict(symbol=s, per=price / 250, disclosures=[dict(day="2026-12-08", title="修正")])
    now = datetime(2026, 12, 10, 9, 40, tzinfo=JST)
    t = Trade("paper", "dip_buy", "7203", now, now, 3000.0, 100, 2970.0, 2970.0, high=3000.0)
    info = e.entry_snapshot(t, 3000.0, "", None, now)
    assert info["company"]["per"] == 12.0 and info["company"]["disclosures"][0]["title"] == "修正"
