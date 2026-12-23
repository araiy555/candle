from candle import __main__ as m


def test_opens_chrome_when_installed(tmp_path, monkeypatch):
    exe = tmp_path / "Google" / "Chrome" / "Application" / "chrome.exe"
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    monkeypatch.setenv("PROGRAMFILES", str(tmp_path))
    calls = []
    monkeypatch.setattr("subprocess.Popen", lambda args: calls.append(args))
    monkeypatch.setattr("webbrowser.open", lambda u: calls.append(("default", u)))
    m.open_page("http://localhost:8765")
    assert calls == [[str(exe), "http://localhost:8765"]]


def test_falls_back_without_chrome(tmp_path, monkeypatch):
    for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        monkeypatch.setenv(k, str(tmp_path))
    calls = []
    monkeypatch.setattr("webbrowser.open", lambda u: calls.append(u))
    m.open_page("http://localhost:8765")
    assert calls == ["http://localhost:8765"]
