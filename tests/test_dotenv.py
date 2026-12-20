"""Tests for `.env` loading from the current working directory."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from telegram_acp_bot import main
from telegram_acp_bot.register_commands import register_commands_main

ENV_KEYS = ("TELEGRAM_BOT_TOKEN", "ACP_AGENT_COMMAND", "TELEGRAM_ALLOWED_USER_IDS", "TELEGRAM_ALLOWED_USERNAMES")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch):
    """Start from an empty environment; monkeypatch restores whatever `load_dotenv` sets."""
    for key in ENV_KEYS:
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Empty directory used as CWD, away from the source tree."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


def write_dotenv(directory: Path, *, token: str = "FILE_TOKEN") -> None:
    (directory / ".env").write_text(
        f"TELEGRAM_BOT_TOKEN={token}\nACP_AGENT_COMMAND=agent\nTELEGRAM_ALLOWED_USER_IDS=1\n",
        encoding="utf-8",
    )


def test_main_loads_dotenv_from_cwd(workdir, mocker):
    """`./.env` is used even when the package lives elsewhere (pip/uvx installs)."""
    mock_run_polling = mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    write_dotenv(workdir)

    assert main([]) == 0
    assert os.environ["TELEGRAM_BOT_TOKEN"] == "FILE_TOKEN"
    mock_run_polling.assert_called_once()


def test_main_real_env_wins_over_dotenv(workdir, mocker, monkeypatch):
    """Variables already set in the process environment are not overridden by `.env`."""
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    write_dotenv(workdir)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "REAL_TOKEN")

    assert main([]) == 0
    assert os.environ["TELEGRAM_BOT_TOKEN"] == "REAL_TOKEN"


def test_main_ignores_dotenv_in_parent_directory(workdir, monkeypatch):
    """Only `./.env` is read; a `.env` in a parent directory is not picked up."""
    write_dotenv(workdir)
    child = workdir / "child"
    child.mkdir()
    monkeypatch.chdir(child)

    with pytest.raises(SystemExit):
        main([])
    assert "TELEGRAM_BOT_TOKEN" not in os.environ


def test_main_without_dotenv_still_works(workdir, mocker):
    """A missing `.env` is not an error."""
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)

    assert main(["--telegram-token", "T", "--agent-command", "agent", "--allowed-user-id", "1"]) == 0


def test_version_and_help_unaffected_by_dotenv(workdir, capsys):
    """`--version` / `--help` still exit cleanly with a `.env` present."""
    write_dotenv(workdir)
    for flag in ("--version", "--help"):
        with pytest.raises(SystemExit) as excinfo:
            main([flag])
        assert excinfo.value.code == 0
    assert "telegram-acp-bot" in capsys.readouterr().out


def test_register_commands_main_loads_dotenv_from_cwd(workdir, capsys):
    """The standalone `register-commands` entrypoint also reads `./.env`."""
    write_dotenv(workdir)

    assert register_commands_main(["--dry-run"]) == 0
    assert os.environ["TELEGRAM_BOT_TOKEN"] == "FILE_TOKEN"
    assert "[dry-run]" in capsys.readouterr().out
