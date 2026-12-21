"""Tests for the CLI."""

from __future__ import annotations

import json
import logging
import os
import runpy
import subprocess
import sys
from importlib import metadata
from pathlib import Path

import pytest
from telegram.error import InvalidToken

from telegram_acp_bot import get_version, main
from telegram_acp_bot.mcp.state import CHANNEL_WORKSPACE_ROOTS_ENV, STATE_FILE_ENV, TOKEN_ENV
from telegram_acp_bot.scheduled_tasks import (
    ACP_MAX_SCHEDULED_TASKS_PER_CHAT_ENV,
    DEFAULT_MAX_SCHEDULED_TASKS_PER_CHAT,
    ScheduledTaskStore,
)
from telegram_acp_bot.telegram.constants import RESTART_EXIT_CODE

CUSTOM_STDIO_LIMIT = 12_345
CUSTOM_CONNECT_TIMEOUT = 42.5
CONFIG_FILE_STDIO_LIMIT = 1024
CONFIG_FILE_CONNECT_TIMEOUT = 5.0
CUSTOM_FLAG_STDIO_LIMIT = 77
DEFAULT_STDIO_LIMIT = 8_388_608
DEFAULT_CONNECT_TIMEOUT = 30.0
ARGPARSE_ERROR_EXIT_CODE = 2
CUSTOM_TASK_LIMIT = 7
CONFIG_FILE_TASK_LIMIT = 3
CUSTOM_FLAG_TASK_LIMIT = 11


@pytest.fixture(autouse=True)
def isolate_token_sources(monkeypatch: pytest.MonkeyPatch, mocker):
    """Prevent tests from loading real token values from environment or .env files."""
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("ACP_AGENT_COMMAND", raising=False)
    monkeypatch.delenv("TELEGRAM_ALLOWED_USERNAMES", raising=False)
    # Keep a default allowlist to satisfy secure-by-default startup validation.
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "1")
    return mocker.patch("telegram_acp_bot.load_dotenv")


def test_main_loads_dotenv(isolate_token_sources, mocker):
    """CLI loads ./.env from the current directory before parsing arguments."""
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    assert isolate_token_sources is not None
    assert main(["--telegram-token", "TOKEN", "--agent-command", "agent"]) == 0
    isolate_token_sources.assert_called_once_with(Path.cwd() / ".env", override=False)


def test_main_requires_token():
    """Running the bot without token should fail fast."""
    with pytest.raises(SystemExit):
        main([])


def test_main_requires_agent_command():
    """Running the bot without ACP agent command should fail fast."""
    with pytest.raises(SystemExit):
        main(["--telegram-token", "TOKEN"])


def test_main_requires_allowlist(mocker, monkeypatch):
    """Running the bot without explicit allowlist should fail fast."""
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    monkeypatch.delenv("TELEGRAM_ALLOWED_USER_IDS", raising=False)
    monkeypatch.delenv("TELEGRAM_ALLOWED_USERNAMES", raising=False)
    with pytest.raises(SystemExit):
        main(["--telegram-token", "TOKEN", "--agent-command", "agent"])


def test_main_accepts_allowed_usernames_from_env(mocker, monkeypatch):
    """Username allowlist from env should satisfy startup requirements."""
    mock_run_polling = mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    monkeypatch.delenv("TELEGRAM_ALLOWED_USER_IDS", raising=False)
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERNAMES", "Alice, @Bob")

    assert main(["--telegram-token", "TOKEN", "--agent-command", "agent"]) == 0
    mock_run_polling.assert_called_once()


def test_main_normalizes_allowed_username_cli(mocker, monkeypatch):
    """CLI usernames should be normalized (lowercase, no @)."""
    mocker.patch("telegram_acp_bot.AcpAgentService")
    mock_run_polling = mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    monkeypatch.delenv("TELEGRAM_ALLOWED_USER_IDS", raising=False)

    assert (
        main(
            [
                "--telegram-token",
                "TOKEN",
                "--agent-command",
                "agent",
                "--allowed-username",
                "@Alice",
            ]
        )
        == 0
    )
    assert mock_run_polling.call_args is not None
    config = mock_run_polling.call_args.args[0]
    assert config.allowed_usernames == {"alice"}


def test_main_rejects_invalid_allowed_user_ids_env(mocker, monkeypatch):
    """Invalid TELEGRAM_ALLOWED_USER_IDS should fail with parser error."""
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "1,abc")

    with pytest.raises(SystemExit):
        main(["--telegram-token", "TOKEN", "--agent-command", "agent"])


def test_main_cli_allowed_user_id_overrides_env(mocker, monkeypatch):
    """CLI allowlist replaces the environment one instead of merging with it."""
    mocker.patch("telegram_acp_bot.AcpAgentService")
    mock_run_polling = mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "1,2")

    assert main(["--telegram-token", "TOKEN", "--agent-command", "agent", "--allowed-user-id", "42"]) == 0
    assert mock_run_polling.call_args is not None
    config = mock_run_polling.call_args.args[0]
    assert config.allowed_user_ids == {42}


def test_main_rejects_invalid_choice_from_env(monkeypatch):
    """Invalid enum values from environment variables fail with a parser error."""
    monkeypatch.setenv("ACP_ACTIVITY_MODE", "loud")

    with pytest.raises(SystemExit):
        main(["--telegram-token", "TOKEN", "--agent-command", "agent"])


def test_main_runs_bot(mocker):
    """Run path delegates to run_polling."""
    mock_run_polling = mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    assert main(["--telegram-token", "TOKEN", "--agent-command", "agent --flag"]) == 0
    mock_run_polling.assert_called_once()


def test_main_reexecs_process_on_restart_request(mocker):
    """When polling returns restart code, main re-execs current process."""
    mocker.patch("telegram_acp_bot.run_polling", return_value=RESTART_EXIT_CODE)
    mock_execvp = mocker.patch("telegram_acp_bot.os.execvp")
    mock_execv = mocker.patch("telegram_acp_bot.os.execv", side_effect=OSError("exec failed"))
    mocker.patch(
        "telegram_acp_bot.sys.argv",
        ["telegram-acp-bot", "--telegram-token", "TOKEN", "--agent-command", "agent"],
    )
    mocker.patch("telegram_acp_bot.sys.executable", "/usr/bin/python3")

    assert main(["--telegram-token", "TOKEN", "--agent-command", "agent"]) == 1
    mock_execvp.assert_not_called()
    mock_execv.assert_called_once_with(
        "/usr/bin/python3",
        [
            "/usr/bin/python3",
            "telegram-acp-bot",
            "--telegram-token",
            "TOKEN",
            "--agent-command",
            "agent",
        ],
    )


def test_main_reexecs_using_restart_command(mocker):
    """When restart command is configured, main re-execs using that command."""
    mocker.patch("telegram_acp_bot.run_polling", return_value=RESTART_EXIT_CODE)
    mock_execvp = mocker.patch("telegram_acp_bot.os.execvp", side_effect=OSError("execvp failed"))
    mock_execv = mocker.patch("telegram_acp_bot.os.execv")

    assert (
        main(
            [
                "--telegram-token",
                "TOKEN",
                "--agent-command",
                "agent",
                "--restart-command",
                "uv run telegram-acp-bot --telegram-token TOKEN --agent-command agent",
            ]
        )
        == 1
    )
    mock_execvp.assert_called_once_with(
        "uv",
        ["uv", "run", "telegram-acp-bot", "--telegram-token", "TOKEN", "--agent-command", "agent"],
    )
    mock_execv.assert_not_called()


def test_main_uses_env_token(mocker, monkeypatch):
    """Run path uses TELEGRAM_BOT_TOKEN when loaded from environment."""
    mock_run_polling = mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "TOKEN")
    monkeypatch.setenv("ACP_AGENT_COMMAND", "agent")
    assert main([]) == 0
    mock_run_polling.assert_called_once()


def test_main_rejects_blank_agent_command(mocker):
    """Whitespace-only agent command should be rejected."""
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    with pytest.raises(SystemExit):
        main(["--telegram-token", "TOKEN", "--agent-command", "   "])


def test_main_rejects_non_positive_stdio_limit(mocker):
    """ACP stdio limit must be a positive integer."""
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    with pytest.raises(SystemExit):
        main(["--telegram-token", "TOKEN", "--agent-command", "agent", "--acp-stdio-limit", "0"])


def test_main_rejects_non_positive_connect_timeout(mocker):
    """ACP connect timeout must be a positive number."""
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    with pytest.raises(SystemExit):
        main(["--telegram-token", "TOKEN", "--agent-command", "agent", "--acp-connect-timeout", "0"])


def test_main_passes_stdio_limit_to_service(mocker):
    """CLI forwards acp stdio limit to service constructor."""
    mock_service = mocker.patch("telegram_acp_bot.AcpAgentService")
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)

    assert (
        main(
            [
                "--telegram-token",
                "TOKEN",
                "--agent-command",
                "agent",
                "--acp-stdio-limit",
                str(CUSTOM_STDIO_LIMIT),
            ]
        )
        == 0
    )
    assert mock_service.call_args is not None
    assert mock_service.call_args.kwargs["stdio_limit"] == CUSTOM_STDIO_LIMIT


def test_main_passes_connect_timeout_to_service(mocker):
    """CLI forwards ACP connect timeout to service constructor."""
    mock_service = mocker.patch("telegram_acp_bot.AcpAgentService")
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)

    assert (
        main(
            [
                "--telegram-token",
                "TOKEN",
                "--agent-command",
                "agent",
                "--acp-connect-timeout",
                str(CUSTOM_CONNECT_TIMEOUT),
            ]
        )
        == 0
    )
    assert mock_service.call_args is not None
    assert mock_service.call_args.kwargs["connect_timeout"] == CUSTOM_CONNECT_TIMEOUT


def test_main_passes_default_internal_mcp_server_to_service(mocker):
    """CLI always forwards the built-in MCP stdio server to service constructor."""
    mock_service = mocker.patch("telegram_acp_bot.AcpAgentService")
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)

    assert main(["--telegram-token", "TOKEN", "--agent-command", "agent"]) == 0
    assert mock_service.call_args is not None
    mcp_servers = mock_service.call_args.kwargs["mcp_servers"]
    assert len(mcp_servers) == 1
    server = mcp_servers[0]
    assert server.name == "telegram-channel"
    assert server.command == sys.executable
    assert server.args == ["-m", "telegram_acp_bot.mcp.server"]
    env = {item.name: item.value for item in server.env}
    assert env[TOKEN_ENV] == "TOKEN"
    assert STATE_FILE_ENV in env


def test_show_help(capsys: pytest.CaptureFixture):
    """Show help.

    Parameters:
        capsys: Pytest fixture to capture output.
    """
    with pytest.raises(SystemExit):
        main(["-h"])
    captured = capsys.readouterr()
    assert "telegram-acp-bot" in captured.out
    assert "register-commands" in captured.out


def test_show_version(mocker, capsys: pytest.CaptureFixture):
    """Show version.

    Parameters:
        mocker: pytest-mock fixture to patch get_version.
        capsys: Pytest fixture to capture output.
    """
    mocker.patch("telegram_acp_bot.get_version", return_value="0.1.0")
    with pytest.raises(SystemExit):
        main(["-V"])
    captured = capsys.readouterr()
    assert "0.1.0" in captured.out


def test_main_module(mocker):
    """Test running the CLI via __main__ (python -m ...)."""
    module_name = "telegram_acp_bot.__main__"
    # Simulate: python -m telegram-acp-bot --version
    mocker.patch.object(sys, "argv", ["telegram-acp-bot", "-V"])
    with pytest.raises(SystemExit):
        runpy.run_module(module_name, run_name="__main__", alter_sys=False)


def test_get_version_package_not_found(mocker):
    """Test get_version returns 'unknown' if package is not found."""
    mocker.patch(
        "importlib.metadata.version",
        side_effect=metadata.PackageNotFoundError("not found"),
    )
    assert get_version() == "unknown"


def test_main_activity_mode_defaults_to_normal(mocker):
    """Default activity mode is normal."""
    mock_run_polling = mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    assert main(["--telegram-token", "TOKEN", "--agent-command", "agent"]) == 0
    assert mock_run_polling.call_args is not None
    config = mock_run_polling.call_args.args[0]
    assert config.activity_mode == "normal"
    assert config.activity_mode == "normal"
    assert config.schedule_languages == ("en", "es")


def test_main_compact_activity_mode_sets_flag(mocker):
    """--activity-mode compact sets activity_mode=compact on the config."""
    mock_run_polling = mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    assert main(["--telegram-token", "TOKEN", "--agent-command", "agent", "--activity-mode", "compact"]) == 0
    assert mock_run_polling.call_args is not None
    config = mock_run_polling.call_args.args[0]
    assert config.activity_mode == "compact"


def test_main_activity_mode_env_var_compact(mocker, monkeypatch):
    """ACP_ACTIVITY_MODE=compact activates compact mode."""
    monkeypatch.setenv("ACP_ACTIVITY_MODE", "compact")
    mock_run_polling = mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    assert main(["--telegram-token", "TOKEN", "--agent-command", "agent"]) == 0
    assert mock_run_polling.call_args is not None
    config = mock_run_polling.call_args.args[0]
    assert config.activity_mode == "compact"


def test_main_verbose_activity_mode_sets_flag(mocker):
    """--activity-mode verbose keeps the verbose activity mode on the config."""
    mock_run_polling = mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    assert main(["--telegram-token", "TOKEN", "--agent-command", "agent", "--activity-mode", "verbose"]) == 0
    assert mock_run_polling.call_args is not None
    config = mock_run_polling.call_args.args[0]
    assert config.activity_mode == "verbose"


def test_main_activity_mode_short_alias_sets_flag(mocker):
    """-m verbose is accepted as shorthand for --activity-mode verbose."""
    mock_run_polling = mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    assert main(["--telegram-token", "TOKEN", "--agent-command", "agent", "-m", "verbose"]) == 0
    assert mock_run_polling.call_args is not None
    config = mock_run_polling.call_args.args[0]
    assert config.activity_mode == "verbose"


# Config file tests


def _write_config(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "config.json"
    path.write_text(json.dumps(data))
    return path


def test_main_config_file_provides_token_and_agent_command(mocker, monkeypatch, tmp_path):
    """Config file values are used when env vars and CLI flags are absent."""
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("ACP_AGENT_COMMAND", raising=False)
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    config_path = _write_config(
        tmp_path, {"telegram": {"bot_token": "CFG_TOKEN"}, "acp": {"agent_command": "cfg_agent"}}
    )
    assert main(["--config", str(config_path)]) == 0


def test_main_config_file_provides_allowlist(mocker, monkeypatch, tmp_path):
    """Allowed user IDs from config file satisfy startup validation."""
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("ACP_AGENT_COMMAND", raising=False)
    monkeypatch.delenv("TELEGRAM_ALLOWED_USER_IDS", raising=False)
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    config_path = _write_config(
        tmp_path,
        {"telegram": {"bot_token": "T", "allowed_user_ids": [42]}, "acp": {"agent_command": "a"}},
    )
    assert main(["--config", str(config_path)]) == 0


def test_main_env_token_overrides_config_file(mocker, monkeypatch, tmp_path):
    """TELEGRAM_BOT_TOKEN env var takes precedence over config file."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "ENV_TOKEN")
    monkeypatch.delenv("ACP_AGENT_COMMAND", raising=False)
    mock_run_polling = mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    config_path = _write_config(tmp_path, {"telegram": {"bot_token": "CFG_TOKEN"}, "acp": {"agent_command": "a"}})
    assert main(["--config", str(config_path)]) == 0
    config = mock_run_polling.call_args.args[0]
    assert config.token == "ENV_TOKEN"


def test_main_cli_token_overrides_config_file(mocker, monkeypatch, tmp_path):
    """--telegram-token CLI flag takes precedence over config file."""
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("ACP_AGENT_COMMAND", raising=False)
    mock_run_polling = mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    config_path = _write_config(tmp_path, {"telegram": {"bot_token": "CFG_TOKEN"}, "acp": {"agent_command": "a"}})
    assert main(["--config", str(config_path), "--telegram-token", "CLI_TOKEN"]) == 0
    config = mock_run_polling.call_args.args[0]
    assert config.token == "CLI_TOKEN"


def test_main_config_file_activity_mode(mocker, monkeypatch, tmp_path):
    """activity_mode from config file is applied."""
    monkeypatch.delenv("ACP_ACTIVITY_MODE", raising=False)
    mock_run_polling = mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    config_path = _write_config(
        tmp_path,
        {"telegram": {"bot_token": "T"}, "acp": {"agent_command": "a", "activity_mode": "compact"}},
    )
    assert main(["--config", str(config_path)]) == 0
    config = mock_run_polling.call_args.args[0]
    assert config.activity_mode == "compact"


def test_main_schedule_languages_from_env(mocker, monkeypatch):
    """ACP_SCHEDULE_LANGUAGES env var configures natural-language schedule parsing."""
    monkeypatch.setenv("ACP_SCHEDULE_LANGUAGES", "es,en")
    mock_run_polling = mocker.patch("telegram_acp_bot.run_polling", return_value=0)

    assert main(["--telegram-token", "TOKEN", "--agent-command", "agent"]) == 0

    config = mock_run_polling.call_args.args[0]
    assert config.schedule_languages == ("es", "en")


def test_main_schedule_languages_from_config_file(mocker, monkeypatch, tmp_path):
    """schedule_languages from config file are applied when env and CLI are absent."""
    monkeypatch.delenv("ACP_SCHEDULE_LANGUAGES", raising=False)
    mock_run_polling = mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    config_path = _write_config(
        tmp_path,
        {
            "telegram": {"bot_token": "T", "schedule_languages": ["es"]},
            "acp": {"agent_command": "a"},
        },
    )

    assert main(["--config", str(config_path)]) == 0

    config = mock_run_polling.call_args.args[0]
    assert config.schedule_languages == ("es",)


def test_main_schedule_languages_cli_override_env(mocker, monkeypatch):
    """CLI schedule languages override ACP_SCHEDULE_LANGUAGES."""
    monkeypatch.setenv("ACP_SCHEDULE_LANGUAGES", "es")
    mock_run_polling = mocker.patch("telegram_acp_bot.run_polling", return_value=0)

    assert (
        main(
            [
                "--telegram-token",
                "TOKEN",
                "--agent-command",
                "agent",
                "--schedule-language",
                "en",
                "--schedule-language",
                "pt",
            ]
        )
        == 0
    )

    config = mock_run_polling.call_args.args[0]
    assert config.schedule_languages == ("en", "pt")


def test_main_config_file_not_found_error(tmp_path):
    """--config pointing to a missing file causes a startup error."""
    with pytest.raises(SystemExit):
        main(["--config", str(tmp_path / "missing.json"), "--telegram-token", "T", "--agent-command", "a"])


def test_main_config_file_invalid_json_error(tmp_path):
    """--config pointing to a file with invalid JSON causes a startup error."""
    bad = tmp_path / "bad.json"
    bad.write_text("{not valid json")
    with pytest.raises(SystemExit):
        main(["--config", str(bad), "--telegram-token", "T", "--agent-command", "a"])


def test_main_config_file_invalid_value_error(tmp_path):
    """--config with an invalid value (e.g. bad permission_mode) causes a startup error."""
    config_path = _write_config(tmp_path, {"acp": {"permission_mode": "not_valid"}})
    with pytest.raises(SystemExit):
        main(["--config", str(config_path), "--telegram-token", "T", "--agent-command", "a"])


def test_main_config_file_workspace(mocker, monkeypatch, tmp_path):
    """workspace from config file is passed to make_config."""
    monkeypatch.delenv("ACP_AGENT_COMMAND", raising=False)
    mock_run_polling = mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    config_path = _write_config(
        tmp_path,
        {"telegram": {"bot_token": "T"}, "acp": {"agent_command": "a", "workspace": str(tmp_path)}},
    )
    assert main(["--config", str(config_path)]) == 0
    config = mock_run_polling.call_args.args[0]
    assert config.default_workspace == tmp_path


def test_main_config_file_external_stdio_mcp_server(mocker, monkeypatch, tmp_path):
    """Extra stdio MCP servers from config file are passed to the service."""
    monkeypatch.delenv("ACP_AGENT_COMMAND", raising=False)
    mock_service = mocker.patch("telegram_acp_bot.AcpAgentService")
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    config_path = _write_config(
        tmp_path,
        {
            "telegram": {"bot_token": "T"},
            "acp": {"agent_command": "a"},
            "mcp_servers": {"echo": {"command": "uv", "args": ["run", "echo.py"], "env": {"K": "v"}}},
        },
    )
    assert main(["--config", str(config_path)]) == 0
    mcp_servers = mock_service.call_args.kwargs["mcp_servers"]
    names = [s.name for s in mcp_servers]
    assert "telegram-channel" in names
    assert "echo" in names
    echo = next(s for s in mcp_servers if s.name == "echo")
    assert echo.command == "uv"
    assert echo.args == ["run", "echo.py"]
    assert any(e.name == "K" and e.value == "v" for e in echo.env)


def test_main_config_file_external_http_mcp_server(mocker, monkeypatch, tmp_path):
    """Extra remote HTTP MCP servers from config file are passed to the service."""
    monkeypatch.delenv("ACP_AGENT_COMMAND", raising=False)
    mock_service = mocker.patch("telegram_acp_bot.AcpAgentService")
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    config_path = _write_config(
        tmp_path,
        {
            "telegram": {"bot_token": "T"},
            "acp": {"agent_command": "a"},
            "mcp_servers": {"remote": {"url": "https://mcp.example.com/mcp", "headers": {"Auth": "Bearer tok"}}},
        },
    )
    assert main(["--config", str(config_path)]) == 0
    mcp_servers = mock_service.call_args.kwargs["mcp_servers"]
    remote = next(s for s in mcp_servers if s.name == "remote")
    assert remote.url == "https://mcp.example.com/mcp"
    assert any(h.name == "Auth" and h.value == "Bearer tok" for h in remote.headers)


def test_main_config_file_external_server_overrides_internal(mocker, monkeypatch, tmp_path):
    """A config server named 'telegram-channel' replaces the internal one."""
    monkeypatch.delenv("ACP_AGENT_COMMAND", raising=False)
    mock_service = mocker.patch("telegram_acp_bot.AcpAgentService")
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    config_path = _write_config(
        tmp_path,
        {
            "telegram": {"bot_token": "T"},
            "acp": {"agent_command": "a"},
            "mcp_servers": {"telegram-channel": {"command": "custom-server"}},
        },
    )
    assert main(["--config", str(config_path)]) == 0
    mcp_servers = mock_service.call_args.kwargs["mcp_servers"]
    channel = next(s for s in mcp_servers if s.name == "telegram-channel")
    assert channel.command == "custom-server"


def test_main_config_file_stdio_limit_and_timeout(mocker, monkeypatch, tmp_path):
    """stdio_limit and connect_timeout from config file are forwarded to the service."""
    monkeypatch.delenv("ACP_AGENT_COMMAND", raising=False)
    monkeypatch.delenv("ACP_STDIO_LIMIT", raising=False)
    monkeypatch.delenv("ACP_CONNECT_TIMEOUT", raising=False)
    mock_service = mocker.patch("telegram_acp_bot.AcpAgentService")
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    config_path = _write_config(
        tmp_path,
        {
            "telegram": {"bot_token": "T"},
            "acp": {
                "agent_command": "a",
                "stdio_limit": CONFIG_FILE_STDIO_LIMIT,
                "connect_timeout": CONFIG_FILE_CONNECT_TIMEOUT,
            },
        },
    )
    assert main(["--config", str(config_path)]) == 0
    assert mock_service.call_args.kwargs["stdio_limit"] == CONFIG_FILE_STDIO_LIMIT
    assert mock_service.call_args.kwargs["connect_timeout"] == CONFIG_FILE_CONNECT_TIMEOUT


def test_register_commands_subcommand_uses_config_file(mocker, monkeypatch, tmp_path):
    """Subcommands keep config-file defaults after the full parse."""
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    mock_register = mocker.patch("telegram_acp_bot.register_commands._execute_register_commands", return_value=0)
    config_path = _write_config(tmp_path, {"telegram": {"bot_token": "CFG_TOKEN"}})

    assert main(["--config", str(config_path), "register-commands"]) == 0
    assert mock_register.call_count == 1
    assert mock_register.call_args is not None
    assert mock_register.call_args.args[0].telegram_token == "CFG_TOKEN"


def test_main_auto_discovers_config_file(mocker, monkeypatch, tmp_path):
    """Config file is automatically discovered from standard locations."""
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("ACP_AGENT_COMMAND", raising=False)
    mock_run_polling = mocker.patch("telegram_acp_bot.run_polling", return_value=0)

    # Create config in one of the standard locations
    config_dir = tmp_path / ".telegram_acp_bot"
    config_dir.mkdir()
    config_path = config_dir / "config.json"
    config_path.write_text('{"telegram": {"bot_token": "AUTO_TOKEN"}, "acp": {"agent_command": "auto_agent"}}')

    monkeypatch.chdir(tmp_path)

    assert main([]) == 0
    config = mock_run_polling.call_args.args[0]
    assert config.token == "AUTO_TOKEN"


def test_main_explicit_config_overrides_auto_discovery(mocker, monkeypatch, tmp_path):
    """Explicit --config path takes precedence over auto-discovered files."""
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("ACP_AGENT_COMMAND", raising=False)
    mock_run_polling = mocker.patch("telegram_acp_bot.run_polling", return_value=0)

    # Create config in standard location
    config_dir = tmp_path / ".telegram_acp_bot"
    config_dir.mkdir()
    auto_config = config_dir / "config.json"
    auto_config.write_text('{"telegram": {"bot_token": "AUTO_TOKEN"}, "acp": {"agent_command": "auto_agent"}}')

    # Create explicit config with different values
    explicit_config = tmp_path / "explicit.json"
    explicit_config.write_text(
        '{"telegram": {"bot_token": "EXPLICIT_TOKEN"}, "acp": {"agent_command": "explicit_agent"}}'
    )

    monkeypatch.chdir(tmp_path)

    assert main(["--config", str(explicit_config)]) == 0
    config = mock_run_polling.call_args.args[0]
    assert config.token == "EXPLICIT_TOKEN"


def test_main_auto_discovers_config_from_xdg_config_home(mocker, monkeypatch, tmp_path):
    """Automatic discovery respects XDG_CONFIG_HOME before the legacy home path."""
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("ACP_AGENT_COMMAND", raising=False)
    mock_run_polling = mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    config_dir = tmp_path / "xdg" / "telegram_acp_bot"
    config_dir.mkdir(parents=True)
    config_path = config_dir / "config.json"
    config_path.write_text('{"telegram": {"bot_token": "XDG_TOKEN"}, "acp": {"agent_command": "xdg_agent"}}')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    assert main([]) == 0
    config = mock_run_polling.call_args.args[0]
    assert config.token == "XDG_TOKEN"


def test_main_rejects_blank_explicit_config_path():
    """Blank explicit --config values fail instead of falling back to discovery."""
    with pytest.raises(SystemExit, match="2"):
        main(["--config", "   "])


@pytest.fixture
def clean_numeric_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("ACP_STDIO_LIMIT", raising=False)
    monkeypatch.delenv("ACP_CONNECT_TIMEOUT", raising=False)
    monkeypatch.delenv("ACP_PROMPT_TIMEOUT", raising=False)
    monkeypatch.delenv(ACP_MAX_SCHEDULED_TASKS_PER_CHAT_ENV, raising=False)


@pytest.mark.parametrize(
    ("env_name", "value"),
    [
        (ACP_MAX_SCHEDULED_TASKS_PER_CHAT_ENV, "lots"),
        (ACP_MAX_SCHEDULED_TASKS_PER_CHAT_ENV, "1.5"),
        (ACP_MAX_SCHEDULED_TASKS_PER_CHAT_ENV, "0"),
        (ACP_MAX_SCHEDULED_TASKS_PER_CHAT_ENV, "-2"),
        ("ACP_STDIO_LIMIT", "8M"),
        ("ACP_STDIO_LIMIT", "1.5"),
        ("ACP_STDIO_LIMIT", "0"),
        ("ACP_STDIO_LIMIT", "-1"),
        ("ACP_STDIO_LIMIT", " "),
        ("ACP_CONNECT_TIMEOUT", "fast"),
        ("ACP_CONNECT_TIMEOUT", "0"),
        ("ACP_CONNECT_TIMEOUT", "-3"),
        ("ACP_CONNECT_TIMEOUT", "nan"),
        ("ACP_CONNECT_TIMEOUT", "inf"),
        ("ACP_CONNECT_TIMEOUT", "1e999"),
        ("ACP_PROMPT_TIMEOUT", "fast"),
        ("ACP_PROMPT_TIMEOUT", "0"),
        ("ACP_PROMPT_TIMEOUT", "-3"),
        ("ACP_PROMPT_TIMEOUT", "nan"),
        ("ACP_PROMPT_TIMEOUT", "inf"),
    ],
)
@pytest.mark.usefixtures("clean_numeric_env")
def test_main_rejects_invalid_numeric_env(mocker, monkeypatch, capsys, env_name: str, value: str):
    """Malformed numeric env vars give a clean parser error naming the variable."""
    mock_polling = mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    monkeypatch.setenv(env_name, value)

    with pytest.raises(SystemExit) as exc_info:
        main(["--telegram-token", "TOKEN", "--agent-command", "agent"])

    assert exc_info.value.code == ARGPARSE_ERROR_EXIT_CODE
    assert env_name in capsys.readouterr().err
    mock_polling.assert_not_called()


@pytest.mark.parametrize(
    "argv",
    [
        ["--help"],
        ["--version"],
        ["register-commands", "--help"],
        ["register-commands", "--dry-run", "--telegram-token", "T"],
    ],
)
def test_broken_numeric_env_does_not_break_help_version_or_subcommands(
    monkeypatch, clean_numeric_env, capsys, argv: list[str]
):
    monkeypatch.setenv("ACP_STDIO_LIMIT", "8M")
    monkeypatch.setenv("ACP_CONNECT_TIMEOUT", "fast")
    monkeypatch.setenv("ACP_PROMPT_TIMEOUT", "soon")

    try:
        code = main(argv)
    except SystemExit as exc:
        code = exc.code

    assert code == 0
    assert "Traceback" not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("--max-scheduled-tasks-per-chat", "lots"),
        ("--max-scheduled-tasks-per-chat", "0"),
        ("--acp-stdio-limit", "8M"),
        ("--acp-stdio-limit", "0"),
        ("--acp-connect-timeout", "nan"),
        ("--acp-connect-timeout", "inf"),
        ("--acp-connect-timeout", "-1"),
        ("--acp-prompt-timeout", "0"),
        ("--acp-prompt-timeout", "nan"),
        ("--acp-prompt-timeout", "inf"),
        ("--acp-prompt-timeout", "soon"),
    ],
)
def test_main_rejects_invalid_numeric_flag(mocker, capsys, clean_numeric_env, flag: str, value: str):
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)

    with pytest.raises(SystemExit) as exc_info:
        main(["--telegram-token", "TOKEN", "--agent-command", "agent", flag, value])

    assert exc_info.value.code == ARGPARSE_ERROR_EXIT_CODE
    assert flag in capsys.readouterr().err


def test_main_numeric_env_values_reach_service(mocker, monkeypatch, clean_numeric_env):
    mock_service = mocker.patch("telegram_acp_bot.AcpAgentService")
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    monkeypatch.setenv("ACP_STDIO_LIMIT", str(CUSTOM_STDIO_LIMIT))
    monkeypatch.setenv("ACP_CONNECT_TIMEOUT", str(CUSTOM_CONNECT_TIMEOUT))

    assert main(["--telegram-token", "TOKEN", "--agent-command", "agent"]) == 0
    assert mock_service.call_args.kwargs["stdio_limit"] == CUSTOM_STDIO_LIMIT
    assert mock_service.call_args.kwargs["connect_timeout"] == CUSTOM_CONNECT_TIMEOUT


def test_main_numeric_flag_overrides_env(mocker, monkeypatch, clean_numeric_env):
    mock_service = mocker.patch("telegram_acp_bot.AcpAgentService")
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    monkeypatch.setenv("ACP_STDIO_LIMIT", "8M")  # never parsed: the flag wins

    assert main(["--telegram-token", "TOKEN", "--agent-command", "agent", "--acp-stdio-limit", "77"]) == 0
    assert mock_service.call_args.kwargs["stdio_limit"] == CUSTOM_FLAG_STDIO_LIMIT


def test_main_ignores_empty_numeric_env(mocker, monkeypatch, clean_numeric_env):
    mock_service = mocker.patch("telegram_acp_bot.AcpAgentService")
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    monkeypatch.setenv("ACP_STDIO_LIMIT", "")
    monkeypatch.setenv("ACP_CONNECT_TIMEOUT", "")

    assert main(["--telegram-token", "TOKEN", "--agent-command", "agent"]) == 0
    assert mock_service.call_args.kwargs["stdio_limit"] == DEFAULT_STDIO_LIMIT
    assert mock_service.call_args.kwargs["connect_timeout"] == DEFAULT_CONNECT_TIMEOUT


def _task_limit_seen_by_store_and_mcp(mocker, argv: list[str]) -> tuple[int, str]:
    """Run `main` and return the cap given to the store and the one injected into the MCP server env."""
    mock_service = mocker.patch("telegram_acp_bot.AcpAgentService")
    mock_store = mocker.patch("telegram_acp_bot.ScheduledTaskStore", wraps=ScheduledTaskStore)
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)

    assert main(["--telegram-token", "TOKEN", "--agent-command", "agent", *argv]) == 0

    channel = next(s for s in mock_service.call_args.kwargs["mcp_servers"] if s.name == "telegram-channel")
    env = {item.name: item.value for item in channel.env}
    return mock_store.call_args.kwargs["max_tasks_per_chat"], env[ACP_MAX_SCHEDULED_TASKS_PER_CHAT_ENV]


@pytest.mark.usefixtures("clean_numeric_env")
def test_main_task_limit_defaults_and_reaches_mcp_server(mocker):
    store_limit, mcp_limit = _task_limit_seen_by_store_and_mcp(mocker, [])

    assert store_limit == DEFAULT_MAX_SCHEDULED_TASKS_PER_CHAT
    assert mcp_limit == str(DEFAULT_MAX_SCHEDULED_TASKS_PER_CHAT)


@pytest.mark.usefixtures("clean_numeric_env")
def test_main_task_limit_from_env_reaches_store_and_mcp_server(mocker, monkeypatch):
    monkeypatch.setenv(ACP_MAX_SCHEDULED_TASKS_PER_CHAT_ENV, str(CUSTOM_TASK_LIMIT))

    store_limit, mcp_limit = _task_limit_seen_by_store_and_mcp(mocker, [])

    assert (store_limit, mcp_limit) == (CUSTOM_TASK_LIMIT, str(CUSTOM_TASK_LIMIT))


@pytest.mark.usefixtures("clean_numeric_env")
def test_main_task_limit_flag_overrides_env(mocker, monkeypatch):
    monkeypatch.setenv(ACP_MAX_SCHEDULED_TASKS_PER_CHAT_ENV, "lots")  # never parsed: the flag wins

    store_limit, mcp_limit = _task_limit_seen_by_store_and_mcp(
        mocker, ["--max-scheduled-tasks-per-chat", str(CUSTOM_FLAG_TASK_LIMIT)]
    )

    assert (store_limit, mcp_limit) == (CUSTOM_FLAG_TASK_LIMIT, str(CUSTOM_FLAG_TASK_LIMIT))


@pytest.mark.usefixtures("clean_numeric_env")
def test_main_task_limit_from_config_file(mocker, tmp_path):
    mock_service = mocker.patch("telegram_acp_bot.AcpAgentService")
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    config_path = _write_config(
        tmp_path,
        {
            "telegram": {"bot_token": "T"},
            "acp": {"agent_command": "a", "max_scheduled_tasks_per_chat": CONFIG_FILE_TASK_LIMIT},
        },
    )

    assert main(["--config", str(config_path)]) == 0

    channel = next(s for s in mock_service.call_args.kwargs["mcp_servers"] if s.name == "telegram-channel")
    env = {item.name: item.value for item in channel.env}
    assert env[ACP_MAX_SCHEDULED_TASKS_PER_CHAT_ENV] == str(CONFIG_FILE_TASK_LIMIT)


@pytest.mark.usefixtures("clean_numeric_env")
def test_main_rejects_non_positive_config_file_task_limit(mocker, tmp_path, capsys):
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    config_path = _write_config(
        tmp_path,
        {"telegram": {"bot_token": "T"}, "acp": {"agent_command": "a", "max_scheduled_tasks_per_chat": 0}},
    )

    with pytest.raises(SystemExit) as exc_info:
        main(["--config", str(config_path)])

    assert exc_info.value.code == ARGPARSE_ERROR_EXIT_CODE
    assert "max_scheduled_tasks_per_chat" in capsys.readouterr().err


def test_main_rejects_non_finite_config_file_connect_timeout(mocker, monkeypatch, tmp_path, capsys, clean_numeric_env):
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    config_path = tmp_path / "config.json"
    config_path.write_text(
        '{"telegram": {"bot_token": "T"}, "acp": {"agent_command": "a", "connect_timeout": Infinity}}'
    )

    with pytest.raises(SystemExit) as exc_info:
        main(["--config", str(config_path)])

    assert exc_info.value.code == ARGPARSE_ERROR_EXIT_CODE
    assert "connect_timeout" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["--help"], ["--version"], ["register-commands", "--dry-run"]])
def test_cli_subprocess_survives_broken_numeric_env(tmp_path: Path, argv: list[str]):
    """End to end: the console entry point must not traceback on bad numeric env vars."""
    result = _run_cli_subprocess(
        tmp_path, argv, ACP_STDIO_LIMIT="8M", ACP_CONNECT_TIMEOUT="fast", TELEGRAM_BOT_TOKEN="T"
    )

    assert result.returncode == 0, result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize(
    ("env_name", "value"),
    [("ACP_STDIO_LIMIT", "8M"), ("ACP_CONNECT_TIMEOUT", "fast"), ("ACP_CONNECT_TIMEOUT", "nan")],
)
def test_cli_subprocess_invalid_numeric_env_is_clean_error(tmp_path: Path, env_name: str, value: str):
    result = _run_cli_subprocess(tmp_path, ["--telegram-token", "T", "--agent-command", "agent"], **{env_name: value})

    assert result.returncode == ARGPARSE_ERROR_EXIT_CODE
    assert env_name in result.stderr
    assert "Traceback" not in result.stderr


def _run_cli_subprocess(tmp_path: Path, argv: list[str], **env: str) -> subprocess.CompletedProcess[str]:
    base_env = {k: v for k, v in os.environ.items() if not k.startswith(("ACP_", "TELEGRAM_"))}
    base_env |= {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "xdg"), "TELEGRAM_ALLOWED_USER_IDS": "1"}
    return subprocess.run(
        [sys.executable, "-m", "telegram_acp_bot", *argv],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
        env=base_env | env,
        timeout=60,
    )


WORKSPACE_ROOTS_ENV = "ACP_WORKSPACE_ROOTS"


@pytest.fixture
def roots_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(WORKSPACE_ROOTS_ENV, raising=False)


def _run_with_service_mock(mocker, argv: list[str]):
    mock_service = mocker.patch("telegram_acp_bot.AcpAgentService")
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    assert main(["--telegram-token", "TOKEN", "--agent-command", "agent", *argv]) == 0
    return mock_service.call_args.kwargs


def _roots_passed(kwargs: dict) -> list[Path]:
    return list(kwargs["workspace_roots"])


def _channel_roots(kwargs: dict) -> str:
    channel = next(s for s in kwargs["mcp_servers"] if s.name == "telegram-channel")
    return {item.name: item.value for item in channel.env}[CHANNEL_WORKSPACE_ROOTS_ENV]


@pytest.mark.usefixtures("roots_env")
def test_workspace_roots_default_to_the_default_workspace(mocker, tmp_path):
    kwargs = _run_with_service_mock(mocker, ["--workspace", str(tmp_path)])
    assert _roots_passed(kwargs) == [tmp_path.resolve()]
    assert _channel_roots(kwargs) == str(tmp_path.resolve())


@pytest.mark.usefixtures("roots_env")
def test_workspace_roots_default_follows_symlinked_default_workspace(mocker, tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    kwargs = _run_with_service_mock(mocker, ["--workspace", str(link)])
    assert _roots_passed(kwargs) == [real.resolve()]


@pytest.mark.usefixtures("roots_env")
def test_workspace_roots_cli_flag_is_repeatable_and_accepts_pathsep(mocker, tmp_path):
    first, second, third = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    kwargs = _run_with_service_mock(
        mocker,
        [
            "--workspace",
            str(first),
            "--workspace-roots",
            str(first),
            "--workspace-roots",
            os.pathsep.join([str(second), str(third)]),
        ],
    )
    assert _roots_passed(kwargs) == [first, second, third]
    assert _channel_roots(kwargs) == os.pathsep.join([str(first), str(second), str(third)])


@pytest.mark.usefixtures("roots_env")
def test_workspace_roots_from_env(mocker, monkeypatch, tmp_path):
    other = tmp_path / "other"
    monkeypatch.setenv(WORKSPACE_ROOTS_ENV, f"{tmp_path}{os.pathsep}{other}/")
    kwargs = _run_with_service_mock(mocker, ["--workspace", str(tmp_path)])
    assert _roots_passed(kwargs) == [tmp_path.resolve(), other.resolve()]


@pytest.mark.usefixtures("roots_env")
def test_workspace_roots_expand_tilde_and_relative_entries(mocker, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    kwargs = _run_with_service_mock(mocker, ["--workspace", str(tmp_path / "w"), "--workspace-roots", "~/w:rel"])
    assert _roots_passed(kwargs) == [(tmp_path / "w").resolve(), (tmp_path / "rel").resolve()]


@pytest.mark.usefixtures("roots_env")
def test_workspace_roots_from_config_file(mocker, tmp_path):
    config_path = _write_config(
        tmp_path,
        {"acp": {"workspace": str(tmp_path / "w"), "workspace_roots": [str(tmp_path), str(tmp_path / "x")]}},
    )
    kwargs = _run_with_service_mock(mocker, ["--config", str(config_path)])
    assert _roots_passed(kwargs) == [tmp_path.resolve(), (tmp_path / "x").resolve()]


@pytest.mark.usefixtures("roots_env")
def test_workspace_roots_precedence_cli_over_env_over_config(mocker, monkeypatch, tmp_path):
    cli, env, cfg = tmp_path / "cli", tmp_path / "env", tmp_path / "cfg"
    config_path = _write_config(tmp_path, {"acp": {"workspace": str(cli), "workspace_roots": [str(cfg)]}})
    config_only = _run_with_service_mock(mocker, ["--config", str(config_path), "--workspace", str(cfg)])
    assert _roots_passed(config_only) == [cfg]

    monkeypatch.setenv(WORKSPACE_ROOTS_ENV, str(env))
    env_wins = _run_with_service_mock(mocker, ["--config", str(config_path), "--workspace", str(env)])
    assert _roots_passed(env_wins) == [env]

    cli_wins = _run_with_service_mock(
        mocker, ["--config", str(config_path), "--workspace", str(cli), "--workspace-roots", str(cli)]
    )
    assert _roots_passed(cli_wins) == [cli]


@pytest.mark.usefixtures("roots_env")
def test_workspace_roots_empty_env_counts_as_unset(mocker, monkeypatch, tmp_path):
    monkeypatch.setenv(WORKSPACE_ROOTS_ENV, "")
    kwargs = _run_with_service_mock(mocker, ["--workspace", str(tmp_path)])
    assert _roots_passed(kwargs) == [tmp_path.resolve()]


@pytest.mark.usefixtures("roots_env")
def test_workspace_roots_filesystem_root_opts_out_of_confinement(mocker, tmp_path):
    kwargs = _run_with_service_mock(mocker, ["--workspace", str(tmp_path), "--workspace-roots", "/"])
    assert _roots_passed(kwargs) == [Path("/")]
    assert _channel_roots(kwargs) == "/"


@pytest.mark.usefixtures("roots_env")
@pytest.mark.parametrize("separator_only", [os.pathsep, " ", f" {os.pathsep} "])
def test_workspace_roots_without_any_directory_is_rejected(mocker, capsys, tmp_path, separator_only: str):
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    with pytest.raises(SystemExit) as exc_info:
        main(
            [
                "--telegram-token",
                "TOKEN",
                "--agent-command",
                "agent",
                "--workspace",
                str(tmp_path),
                "--workspace-roots",
                separator_only,
            ]
        )
    assert exc_info.value.code == ARGPARSE_ERROR_EXIT_CODE
    assert "--workspace-roots" in capsys.readouterr().err


@pytest.mark.usefixtures("roots_env")
def test_workspace_roots_empty_config_list_is_rejected(mocker, capsys, tmp_path):
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    config_path = _write_config(tmp_path, {"acp": {"workspace_roots": []}})
    with pytest.raises(SystemExit) as exc_info:
        main(["--config", str(config_path), "--telegram-token", "T", "--agent-command", "a"])
    assert exc_info.value.code == ARGPARSE_ERROR_EXIT_CODE
    assert "acp.workspace_roots" in capsys.readouterr().err


@pytest.mark.usefixtures("roots_env")
def test_workspace_roots_env_with_only_separators_is_rejected(mocker, monkeypatch, capsys, tmp_path):
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    monkeypatch.setenv(WORKSPACE_ROOTS_ENV, os.pathsep)
    with pytest.raises(SystemExit) as exc_info:
        main(["--telegram-token", "T", "--agent-command", "a", "--workspace", str(tmp_path)])
    assert exc_info.value.code == ARGPARSE_ERROR_EXIT_CODE
    assert WORKSPACE_ROOTS_ENV in capsys.readouterr().err


@pytest.mark.usefixtures("roots_env")
def test_default_workspace_outside_roots_is_rejected_at_startup(mocker, capsys, tmp_path):
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    roots = tmp_path / "roots"
    with pytest.raises(SystemExit) as exc_info:
        main(
            [
                "--telegram-token",
                "TOKEN",
                "--agent-command",
                "agent",
                "--workspace",
                str(tmp_path / "elsewhere"),
                "--workspace-roots",
                str(roots),
            ]
        )
    assert exc_info.value.code == ARGPARSE_ERROR_EXIT_CODE
    err = capsys.readouterr().err
    assert "--workspace" in err
    assert str(roots) in err


@pytest.mark.usefixtures("roots_env")
def test_default_workspace_symlink_escaping_roots_is_rejected_at_startup(mocker, capsys, tmp_path):
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    roots = tmp_path / "roots"
    roots.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (roots / "link").symlink_to(outside)
    with pytest.raises(SystemExit):
        main(
            [
                "--telegram-token",
                "TOKEN",
                "--agent-command",
                "agent",
                "--workspace",
                str(roots / "link"),
                "--workspace-roots",
                str(roots),
            ]
        )
    assert "outside" in capsys.readouterr().err


def test_broken_workspace_roots_env_does_not_break_help(monkeypatch, capsys):
    monkeypatch.setenv(WORKSPACE_ROOTS_ENV, os.pathsep)
    with pytest.raises(SystemExit) as exc_info:
        main(["--help"])
    assert exc_info.value.code == 0
    assert "--workspace-roots" in capsys.readouterr().out


_LEAKY_TOKEN = "123456:SECRET-token_value"


def _run_restart(mocker, *, argv, restart_command=None, sys_argv=None):
    mocker.patch("telegram_acp_bot.configure_logging")
    mocker.patch("telegram_acp_bot.run_polling", return_value=RESTART_EXIT_CODE)
    mocker.patch("telegram_acp_bot.os.execvp", side_effect=OSError("execvp failed"))
    mocker.patch("telegram_acp_bot.os.execv", side_effect=OSError("exec failed"))
    mocker.patch("telegram_acp_bot.sys.executable", "/usr/bin/python3")
    if sys_argv is not None:
        mocker.patch("telegram_acp_bot.sys.argv", sys_argv)
    args = [*argv, "--agent-command", "agent"]
    if restart_command is not None:
        args += ["--restart-command", restart_command]
    return main(args)


@pytest.mark.parametrize(
    "token_args",
    [
        ["--telegram-token", _LEAKY_TOKEN],
        [f"--telegram-token={_LEAKY_TOKEN}"],
        ["--telegram-t", _LEAKY_TOKEN],
        [f"--telegram-t={_LEAKY_TOKEN}"],
    ],
)
def test_restart_does_not_log_token_from_sys_argv(mocker, caplog, token_args):
    caplog.set_level(logging.INFO)
    _run_restart(mocker, argv=token_args, sys_argv=["telegram-acp-bot", *token_args, "--agent-command", "agent"])
    assert "Re-execing" in caplog.text
    assert _LEAKY_TOKEN not in caplog.text
    assert "SECRET-token" not in caplog.text


@pytest.mark.parametrize(
    "restart_command",
    [
        f"uv run telegram-acp-bot --telegram-token {_LEAKY_TOKEN}",
        f"uv run telegram-acp-bot --telegram-token={_LEAKY_TOKEN}",
        f"env TELEGRAM_BOT_TOKEN={_LEAKY_TOKEN} uv run telegram-acp-bot",
        f"sh -c 'echo {_LEAKY_TOKEN}'",
    ],
)
def test_restart_does_not_log_token_from_restart_command(mocker, caplog, restart_command):
    caplog.set_level(logging.INFO)
    _run_restart(mocker, argv=["--telegram-token", _LEAKY_TOKEN], restart_command=restart_command)
    assert "Re-execing restart command" in caplog.text
    assert _LEAKY_TOKEN not in caplog.text
    assert "SECRET-token" not in caplog.text


def test_restart_still_execs_with_real_token(mocker):
    mocker.patch("telegram_acp_bot.run_polling", return_value=RESTART_EXIT_CODE)
    mock_execvp = mocker.patch("telegram_acp_bot.os.execvp", side_effect=OSError("execvp failed"))
    main(
        [
            "--telegram-token",
            _LEAKY_TOKEN,
            "--agent-command",
            "agent",
            "--restart-command",
            f"uv run x --telegram-token {_LEAKY_TOKEN}",
        ]
    )
    mock_execvp.assert_called_once_with("uv", ["uv", "run", "x", "--telegram-token", _LEAKY_TOKEN])


PROMPT_TIMEOUT_ENV_VALUE = 120.0
PROMPT_TIMEOUT_CLI_VALUE = 45.5
PROMPT_TIMEOUT_CONFIG_VALUE = 900


def test_prompt_timeout_is_off_by_default(mocker, clean_numeric_env):
    mock_service = mocker.patch("telegram_acp_bot.AcpAgentService")
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)

    assert main(["--telegram-token", "TOKEN", "--agent-command", "agent"]) == 0
    assert mock_service.call_args.kwargs["prompt_timeout"] is None


def test_prompt_timeout_precedence_is_cli_then_env_then_config_file(mocker, monkeypatch, tmp_path, clean_numeric_env):
    mock_service = mocker.patch("telegram_acp_bot.AcpAgentService")
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    config_path = _write_config(
        tmp_path,
        {"telegram": {"bot_token": "T"}, "acp": {"agent_command": "a", "prompt_timeout": PROMPT_TIMEOUT_CONFIG_VALUE}},
    )

    assert main(["--config", str(config_path)]) == 0
    assert mock_service.call_args.kwargs["prompt_timeout"] == PROMPT_TIMEOUT_CONFIG_VALUE

    monkeypatch.setenv("ACP_PROMPT_TIMEOUT", str(PROMPT_TIMEOUT_ENV_VALUE))
    assert main(["--config", str(config_path)]) == 0
    assert mock_service.call_args.kwargs["prompt_timeout"] == PROMPT_TIMEOUT_ENV_VALUE

    assert main(["--config", str(config_path), "--acp-prompt-timeout", str(PROMPT_TIMEOUT_CLI_VALUE)]) == 0
    assert mock_service.call_args.kwargs["prompt_timeout"] == PROMPT_TIMEOUT_CLI_VALUE


@pytest.mark.parametrize("value", [0, -5, 1e999])
def test_invalid_prompt_timeout_in_config_file_names_the_key(mocker, tmp_path, capsys, clean_numeric_env, value):
    mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    config_path = tmp_path / "bad.json"
    config_path.write_text(
        json.dumps({"telegram": {"bot_token": "T"}, "acp": {"agent_command": "a", "prompt_timeout": value}})
    )

    with pytest.raises(SystemExit) as exc_info:
        main(["--config", str(config_path)])

    assert exc_info.value.code == ARGPARSE_ERROR_EXIT_CODE
    assert "acp.prompt_timeout" in capsys.readouterr().err


def test_startup_failure_traceback_does_not_leak_token(mocker, capsys):
    mocker.patch(
        "telegram_acp_bot.run_polling",
        side_effect=InvalidToken(f"The token `{_LEAKY_TOKEN}` was rejected by the server."),
    )
    exit_code = main(["--telegram-token", _LEAKY_TOKEN, "--agent-command", "agent", "--allowed-user-id", "1"])
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert exit_code == 1
    assert "InvalidToken" in output
    assert _LEAKY_TOKEN not in output


def test_main_config_file_and_cli_workspaces(mocker, monkeypatch, tmp_path):
    """Workspaces from config file and CLI --workspace-alias are passed to make_config."""
    monkeypatch.delenv("ACP_AGENT_COMMAND", raising=False)
    mock_run_polling = mocker.patch("telegram_acp_bot.run_polling", return_value=0)
    config_path = _write_config(
        tmp_path,
        {
            "telegram": {"bot_token": "T"},
            "acp": {"agent_command": "a"},
            "workspaces": {"cfg_ws": str(tmp_path / "cfg")},
        },
    )
    assert (
        main(
            [
                "--config",
                str(config_path),
                "--workspace-alias",
                f"cli_ws={tmp_path / 'cli'}",
            ]
        )
        == 0
    )
    config = mock_run_polling.call_args.args[0]
    assert config.workspaces["cfg_ws"] == (tmp_path / "cfg")
    assert config.workspaces["cli_ws"] == (tmp_path / "cli")
