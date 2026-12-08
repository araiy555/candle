from datetime import date, datetime

from candle.bars import JST
from candle.tdnet import Watcher, classify, parse_list

PAGE = """<table id="main-list-table">
<tr><td class="oddnew-L0 kjTime" noWrap>15:30</td><td class="oddnew-M0 kjCode" noWrap>36560</td>
<td class="oddnew-M0 kjName" noWrap>ＫＬａｂ</td><td class="oddnew-M0 kjTitle" align="left">
<a href="140120261208512345.pdf" target="_blank">業績予想の上方修正に関するお知らせ</a></td>
<td class="oddnew-M0 kjXbrl"></td><td class="oddnew-M0 kjPlace" noWrap>東</td></tr>
<tr><td class="evennew-L0 kjTime">15:00</td><td class="evennew-M0 kjCode">72030</td>
<td class="evennew-M0 kjName">トヨタ自動車</td><td class="evennew-M0 kjTitle"><a href="1.pdf">剰余金の配当（増配）に関するお知らせ</a></td>
<td class="evennew-M0 kjPlace">東名</td></tr>
<tr><td class="oddnew-L0 kjTime">14:00</td><td class="oddnew-M0 kjCode">130A0</td>
<td class="oddnew-M0 kjName">Ｖｅｒｉｔａｓ</td><td class="oddnew-M0 kjTitle"><a href="2.pdf">通期業績予想の下方修正に関するお知らせ</a></td>
<td class="oddnew-M0 kjPlace">東</td></tr>
</table>"""


def test_parse_list_reads_code_name_title_and_pdf():
    rows = parse_list(PAGE)
    assert [r["symbol"] for r in rows] == ["3656", "7203", "130A"]
    assert rows[0]["title"] == "業績予想の上方修正に関するお知らせ" and rows[0]["url"].endswith("140120261208512345.pdf")
    assert rows[0]["time"] == "15:30" and rows[1]["name"] == "トヨタ自動車"


def test_classify_prefers_bad_words():
    assert classify("業績予想の上方修正に関するお知らせ") == ("good", "上方修正")
    assert classify("通期業績予想の下方修正及び特別損失の計上") == ("bad", "下方修正")
    assert classify("業績予想の修正に関するお知らせ")[0] == "watch"
    assert classify("役員の異動に関するお知らせ") is None


def test_watcher_notifies_small_caps_once_and_bad_news_only_for_holdings():
    sent = []
    caps = {"3656": 300e8, "7203": 40e12, "130A": 200e8}
    w = Watcher(lambda t, b, s: sent.append((t, b, s)), cap_fn=caps.get, holdings=["130A"],
                fetcher=lambda d: parse_list(PAGE))
    picked = w.poll(datetime(2026, 12, 8, 16, 0, tzinfo=JST))
    assert sorted(p["symbol"] for p in picked) == ["130A", "3656"]       # トヨタは大型株なので除く
    titles = [t for t, _, _ in sent]
    assert "持ち株に悪い開示  130A Ｖｅｒｉｔａｓ" in titles
    assert any(t.startswith("適時開示 良い変化 1件") for t in titles)
    sent.clear()
    assert w.poll(datetime(2026, 12, 8, 16, 15, tzinfo=JST)) == [] and sent == []   # 同じ開示は1回だけ
