"""The PC agent's file rules (run anywhere: no Windows APIs involved)."""

import os
from pathlib import Path

import pytest

from jarvis.pc import agent


@pytest.fixture
def documents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("kalshi-bot", "PC-Diagnostic", "Madden NFL 27"):
        (tmp_path / name).mkdir()
    for repo in ("kalshi-bot", "PC-Diagnostic"):
        (tmp_path / repo / ".git").mkdir()
    (tmp_path / "kalshi-bot" / "bot.py").write_bytes(b"print('hi')\n")
    (tmp_path / "kalshi-bot" / ".env").write_text("KALSHI_KEY=secret\n")
    (tmp_path / "kalshi-bot" / "secrets").mkdir()
    (tmp_path / "kalshi-bot" / "secrets" / "notes.txt").write_text("secret\n")
    monkeypatch.setattr(agent, "DOCUMENTS", tmp_path)
    return tmp_path


SCOPE = {"exclude": ["PC-Diagnostic"], "include": []}


def test_projects_are_git_repos_minus_the_excluded(documents: Path) -> None:
    assert list(agent.find_projects(**SCOPE)) == ["kalshi-bot"]
    assert set(agent.find_projects([], ["Madden NFL 27"])) == {
        "kalshi-bot", "PC-Diagnostic", "Madden NFL 27"
    }  # fmt: skip


def test_reads_code_but_never_secrets_or_outside(documents: Path) -> None:
    ok = agent.handle("read_file", {"name": "kalshi-bot", "path": "bot.py", **SCOPE})
    assert ok == {
        "ok": True,
        "result": {"path": "bot.py", "truncated": False, "text": "print('hi')\n"},
    }
    for path in (".env", "secrets/notes.txt", "../PC-Diagnostic/x", "../../etc"):
        out = agent.handle("read_file", {"name": "kalshi-bot", "path": path, **SCOPE})
        assert out["ok"] is False, path


def test_unknown_ops_and_projects_are_refused(documents: Path) -> None:
    assert agent.handle("format_c", {})["ok"] is False
    out = agent.handle("read_file", {"name": "PC-Diagnostic", "path": "x", **SCOPE})
    assert out == {
        "ok": False, "error": "No project called 'PC-Diagnostic'. Known projects: kalshi-bot."
    }  # fmt: skip


def test_listing_hides_the_noise(documents: Path) -> None:
    out = agent.handle("list_dir", {"name": "kalshi-bot", "path": ".", **SCOPE})
    assert out["result"] == ["secrets/", ".env", "bot.py"]


@pytest.mark.skipif(os.name != "nt", reason="Windows UI Automation")
def test_ui_refuses_terminals_and_editors(monkeypatch: pytest.MonkeyPatch) -> None:
    from jarvis.pc import ui

    class Win:
        Name = "Windows PowerShell"
        ClassName = "ConsoleWindowClass"
        ProcessId = 0

    monkeypatch.setattr(ui, "_exe", lambda _win: "powershell.exe")
    with pytest.raises(ui.UIError, match="off limits"):
        ui._check_allowed(Win())
    assert {"code.exe", "windowsterminal.exe", "cmd.exe", "1password.exe"} <= ui.BLOCKED_APPS
    assert ui._escape("{x}") == "{{}x{}}"
