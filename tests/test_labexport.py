import json

from candle import labexport


def test_export(tmp_path):
    d = tmp_path / "lab"
    d.mkdir()
    big = dict(id="20261201_100000_gapmin", title="窓売り", finished="2026-12-01 10:00",
               best=dict(t=3.2), log=[[i, "x" * 10] for i in range(5000)], note="あ" * 2000)
    (d / "20261201_100000_gapmin.result.json").write_text(json.dumps(big, ensure_ascii=False), encoding="utf-8")
    old = dict(big, id="20261101_100000_gapmin", title="古い")
    (d / "20261101_100000_gapmin.result.json").write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
    (d / "20261201_100000_mine.result.json").write_text("壊れた", encoding="utf-8")
    (d / "20261201_100000_mine.job.json").write_text("{}", encoding="utf-8")
    out = labexport.export(tmp_path)
    r = json.loads(out.read_text(encoding="utf-8"))
    assert list(r) == ["gapmin"]
    g = r["gapmin"]
    assert [x["title"] for x in g["runs"]] == ["古い", "窓売り"]
    assert g["latest"]["title"] == "窓売り" and g["latest"]["best"]["t"] == 3.2
    assert len(g["latest"]["log"]) <= 26 and len(g["latest"]["note"]) < 700
    assert out.stat().st_size < 200_000


def test_cli(tmp_path, monkeypatch, capsys):
    from candle import __main__ as M
    (tmp_path / "lab").mkdir()
    monkeypatch.setattr(M, "load_config", lambda *a, **k: type("C", (), dict(data_dir=str(tmp_path), db_path=str(tmp_path / "c.sqlite")))())
    assert M.main(["lab-export"]) == 0
    assert "0種類" in capsys.readouterr().out
