from candle.disclosure_ai import Reader, parse_answer


def test_parse_answer_extracts_json():
    r = parse_answer('説明\n```json\n{"verdict": "有望", "score": 7, "summary": "s", "point": "p"}\n```')
    assert r["verdict"] == "有望" and r["score"] == 5 and r["summary"] == "s" and r["change"] == ""


def test_reader_records_and_notifies(tmp_path):
    sent = []
    rd = Reader(tmp_path, notify=lambda *a: sent.append(a), daily_limit=1, claude="claude",
                runner=lambda pdf, it, c: dict(verdict="有望", score=4, summary="伸びた", change="+30%",
                                               growth="続く", risk="なし", point="良い"),
                getter=lambda u: b"%PDF-1.4 x")
    it = dict(time="15:00", symbol="1234", name="テスト", title="業績予想の上方修正", label="上方修正",
              kind="good", url="https://example.com/a.pdf")
    r = rd.process(it, "2026-12-08")
    assert r["verdict"] == "有望" and sent and "1234" in sent[0][0]
    r2 = rd.process(dict(it, url="https://example.com/b.pdf"), "2026-12-08")
    assert "上限" in r2["error"]
    assert [x.get("verdict") for x in rd.records()] == ["有望", None]


def test_reader_without_claude(tmp_path):
    rd = Reader(tmp_path, claude=None)
    r = rd.process(dict(symbol="1", url="x.pdf"), "2026-12-08")
    assert "見つからない" in r["error"] and len(rd.records(1)) == 1
