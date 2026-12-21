"""
Telegram ACP bot

A Telegram bot that implements Agent Client Protocol to interact with AI agents.
"""

from __future__ import annotations

import argparse
import logging
import math
import os
import shlex
import sys
from collections.abc import Callable, Sequence
from importlib import metadata
from pathlib import Path
from typing import Any, cast

from acp.schema import EnvVariable, HttpHeader, HttpMcpServer, McpServerStdio
from dotenv import load_dotenv

from telegram_acp_bot.acp.models import ActivityMode, PermissionEventOutput, PermissionMode
from telegram_acp_bot.acp.service import AcpAgentService
from telegram_acp_bot.config_file import ConfigFileError, load_config_file
from telegram_acp_bot.core.session_registry import SessionRegistry
from telegram_acp_bot.core.workspace_roots import is_within_roots, join_roots, resolve_roots, split_roots
from telegram_acp_bot.logging_context import configure_logging
from telegram_acp_bot.mcp.state import CHANNEL_WORKSPACE_ROOTS_ENV, STATE_FILE_ENV, TOKEN_ENV, default_state_file
from telegram_acp_bot.redaction import redact_argv, register_secret
from telegram_acp_bot.register_commands import add_register_commands_subparser
from telegram_acp_bot.scheduled_tasks import (
    ACP_MAX_SCHEDULED_TASKS_PER_CHAT_ENV,
    ACP_SCHEDULED_TASKS_DB_ENV,
    DEFAULT_MAX_SCHEDULED_TASKS_PER_CHAT,
    ScheduledTaskRunner,
    ScheduledTaskScheduler,
    ScheduledTaskStore,
    default_scheduled_tasks_db_path,
)
from telegram_acp_bot.telegram.app import run_polling
from telegram_acp_bot.telegram.bridge import TelegramBridge
from telegram_acp_bot.telegram.config import BotConfig, make_config
from telegram_acp_bot.telegram.constants import RESTART_EXIT_CODE

ALLOWED_USER_IDS_ENV = "TELEGRAM_ALLOWED_USER_IDS"
ALLOWED_USERNAMES_ENV = "TELEGRAM_ALLOWED_USERNAMES"
SCHEDULE_LANGUAGES_ENV = "ACP_SCHEDULE_LANGUAGES"
STDIO_LIMIT_ENV = "ACP_STDIO_LIMIT"
CONNECT_TIMEOUT_ENV = "ACP_CONNECT_TIMEOUT"
PROMPT_TIMEOUT_ENV = "ACP_PROMPT_TIMEOUT"
WORKSPACE_ROOTS_ENV = "ACP_WORKSPACE_ROOTS"
DEFAULT_STDIO_LIMIT = 8_388_608
DEFAULT_CONNECT_TIMEOUT = 30.0


def get_version() -> str:
    try:
        return metadata.version("telegram-acp-bot")
    except metadata.PackageNotFoundError:
        return "unknown"


def _positive_int(value: str) -> int:
    """Parse *value* as an integer greater than zero."""
    try:
        number = int(value)
    except ValueError:
        msg = f"invalid integer value: {value!r}"
        raise argparse.ArgumentTypeError(msg) from None
    if number <= 0:
        msg = f"must be a positive integer, got {value!r}"
        raise argparse.ArgumentTypeError(msg)
    return number


def _positive_finite_float(value: str) -> float:
    """Parse *value* as a finite number greater than zero (rejects ``nan`` and ``inf``)."""
    try:
        number = float(value)
    except ValueError:
        msg = f"invalid number value: {value!r}"
        raise argparse.ArgumentTypeError(msg) from None
    if not math.isfinite(number) or number <= 0:
        msg = f"must be a positive, finite number, got {value!r}"
        raise argparse.ArgumentTypeError(msg)
    return number


def get_parser() -> argparse.ArgumentParser:
    """Return the CLI argument parser."""
    parser = argparse.ArgumentParser(prog="telegram-acp-bot")
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {get_version()}")

    subparsers = parser.add_subparsers(dest="subcommand", metavar="command")
    add_register_commands_subparser(subparsers)

    parser.add_argument(
        "--config",
        default=None,
        metavar="PATH",
        help=(
            "Path to a JSON config file. If not provided, the bot will automatically "
            "look for config files in standard locations. Values are overridden by "
            "environment variables and CLI flags. See docs for the full schema."
        ),
    )
    parser.add_argument("--telegram-token", default=os.getenv("TELEGRAM_BOT_TOKEN", ""), help="Telegram bot token")
    parser.add_argument(
        "--agent-command",
        default=os.getenv("ACP_AGENT_COMMAND", ""),
        help="ACP agent command line, e.g. 'codex-acp' or 'uv run examples/echo_agent.py'.",
    )
    parser.add_argument(
        "--allowed-user-id",
        action="append",
        default=[],
        type=int,
        help="Allowed Telegram user ID. Can be repeated.",
    )
    parser.add_argument(
        "--allowed-username",
        action="append",
        default=[],
        help="Allowed Telegram username (with or without @). Can be repeated.",
    )
    parser.add_argument(
        "--workspace",
        default=os.getcwd(),
        help="Default workspace path for /new when path is not provided.",
    )
    parser.add_argument(
        "--workspace-roots",
        action="append",
        default=None,
        metavar="PATH",
        help=(
            "Directory under which every workspace must live (symlinks and '..' are resolved first). "
            f"Can be repeated or hold several paths separated by {os.pathsep!r}. "
            f"Default: {WORKSPACE_ROOTS_ENV} or the default workspace. Use '/' to disable confinement."
        ),
    )
    parser.add_argument(
        "--schedule-language",
        action="append",
        default=[],
        help=(
            "Language code accepted by natural-language /schedule parsing. Can be repeated; defaults to 'en' and 'es'."
        ),
    )
    parser.add_argument(
        "--workspace-alias",
        action="append",
        default=[],
        metavar="ALIAS=PATH",
        help="Workspace alias for /ws command (e.g. --workspace-alias job-radar=/path/to/job-radar).",
    )
    parser.add_argument(
        "--permission-mode",
        default=os.getenv("ACP_PERMISSION_MODE", "approve"),
        choices=["ask", "approve", "deny"],
        help="Default ACP permission mode.",
    )
    parser.add_argument(
        "--permission-event-output",
        default=os.getenv("ACP_PERMISSION_EVENT_OUTPUT", "stdout"),
        choices=["stdout", "off"],
        help="Where ACP permission/tool event logs are emitted.",
    )
    parser.add_argument(
        "--acp-stdio-limit",
        default=None,
        type=_positive_int,
        help=(
            "Asyncio StreamReader limit in bytes for ACP stdio transport. "
            f"Default: {STDIO_LIMIT_ENV} or {DEFAULT_STDIO_LIMIT}."
        ),
    )
    parser.add_argument(
        "--acp-connect-timeout",
        default=None,
        type=_positive_finite_float,
        help=(
            "Timeout in seconds for ACP initialize/new_session handshake. "
            f"Default: {CONNECT_TIMEOUT_ENV} or {DEFAULT_CONNECT_TIMEOUT:g}."
        ),
    )
    parser.add_argument(
        "--acp-prompt-timeout",
        default=None,
        type=_positive_finite_float,
        help=(
            "Cancel a prompt once the agent showed no activity for this many seconds; an agent that ignores "
            "the cancellation is stopped. Time spent waiting for a permission answer does not count. "
            f"Default: {PROMPT_TIMEOUT_ENV}, or off when unset."
        ),
    )
    parser.add_argument(
        "--max-scheduled-tasks-per-chat",
        default=None,
        type=_positive_int,
        help=(
            "Maximum number of pending or running scheduled tasks per chat. "
            f"Default: {ACP_MAX_SCHEDULED_TASKS_PER_CHAT_ENV} or {DEFAULT_MAX_SCHEDULED_TASKS_PER_CHAT}."
        ),
    )
    parser.add_argument(
        "--restart-command",
        default=os.getenv("ACP_RESTART_COMMAND", ""),
        help="Optional command used by /restart to relaunch the bot (e.g. 'uv run telegram-acp-bot').",
    )
    parser.add_argument(
        "--log-format",
        default=os.getenv("ACP_LOG_FORMAT", "text"),
        choices=["text", "json"],
        help="Application log format.",
    )
    parser.add_argument(
        "-m",
        "--activity-mode",
        default=os.getenv("ACP_ACTIVITY_MODE", "normal"),
        choices=["compact", "normal", "verbose"],
        help=(
            "Activity display mode. "
            "'normal' (default) emits each activity event as its own message. "
            "'compact' collapses all intermediate events into a single in-place status message "
            "that is replaced by the final answer when the agent responds. "
            "'verbose' streams append-only updates for active reply and tool activity."
        ),
    )
    parser.add_argument(
        "--scheduled-tasks-db",
        default=os.getenv(ACP_SCHEDULED_TASKS_DB_ENV, str(default_scheduled_tasks_db_path())),
        help="SQLite database path used for deferred scheduled follow-ups.",
    )
    return parser


def _default_mcp_servers(  # noqa: PLR0913
    *,
    telegram_token: str,
    state_file: Path,
    scheduled_tasks_db: Path,
    max_scheduled_tasks_per_chat: int = DEFAULT_MAX_SCHEDULED_TASKS_PER_CHAT,
    workspace_roots: Sequence[Path] = (),
    extra_servers: dict[str, Any] | None = None,
) -> tuple[McpServerStdio | HttpMcpServer, ...]:
    """Return MCP servers to expose to the ACP agent.

    Always includes the internal ``telegram-channel`` server.
    External servers from the config file are added after it, except when an
    external ``telegram-channel`` definition overrides the internal one. In
    that case, the external server replaces the internal entry and keeps its
    position in the resulting tuple.
    """
    internal = McpServerStdio(
        name="telegram-channel",
        command=sys.executable,
        args=["-m", "telegram_acp_bot.mcp.server"],
        env=[
            EnvVariable(name=TOKEN_ENV, value=telegram_token),
            EnvVariable(name=STATE_FILE_ENV, value=str(state_file)),
            EnvVariable(name=ACP_SCHEDULED_TASKS_DB_ENV, value=str(scheduled_tasks_db)),
            EnvVariable(name=ACP_MAX_SCHEDULED_TASKS_PER_CHAT_ENV, value=str(max_scheduled_tasks_per_chat)),
            EnvVariable(name=CHANNEL_WORKSPACE_ROOTS_ENV, value=join_roots(workspace_roots)),
        ],
    )
    servers: dict[str, McpServerStdio | HttpMcpServer] = {"telegram-channel": internal}
    for name, defn in (extra_servers or {}).items():
        if "command" in defn:
            servers[name] = McpServerStdio(
                name=name,
                command=defn["command"],
                args=defn.get("args", []),
                env=[EnvVariable(name=k, value=v) for k, v in defn.get("env", {}).items()],
            )
        else:
            servers[name] = HttpMcpServer(
                name=name,
                url=defn["url"],
                headers=[HttpHeader(name=k, value=v) for k, v in defn.get("headers", {}).items()],
                type="http",
            )
    return tuple(servers.values())


def _apply_config_file_defaults(
    parser: argparse.ArgumentParser,
    config: dict[str, Any],
) -> None:
    """Apply config file values as parser-level defaults.

    Only takes effect when the corresponding environment variable is not set.
    CLI flags always take precedence over these defaults.
    """
    tg = config.get("telegram", {})
    acp_cfg = config.get("acp", {})
    updates: dict[str, object] = {}

    # String settings: env var > config file > hardcoded default in add_argument
    _str_map: list[tuple[str, str, Any]] = [
        ("telegram_token", "TELEGRAM_BOT_TOKEN", tg.get("bot_token")),
        ("agent_command", "ACP_AGENT_COMMAND", acp_cfg.get("agent_command")),
        ("restart_command", "ACP_RESTART_COMMAND", acp_cfg.get("restart_command")),
        ("permission_mode", "ACP_PERMISSION_MODE", acp_cfg.get("permission_mode")),
        ("permission_event_output", "ACP_PERMISSION_EVENT_OUTPUT", acp_cfg.get("permission_event_output")),
        ("log_format", "ACP_LOG_FORMAT", acp_cfg.get("log_format")),
        ("activity_mode", "ACP_ACTIVITY_MODE", acp_cfg.get("activity_mode")),
        ("scheduled_tasks_db", ACP_SCHEDULED_TASKS_DB_ENV, acp_cfg.get("scheduled_tasks_db")),
    ]
    updates |= {
        dest: cfg_val for dest, env_name, cfg_val in _str_map if not os.getenv(env_name) and cfg_val is not None
    }

    # workspace has no env var
    if "workspace" in acp_cfg:
        updates["workspace"] = acp_cfg["workspace"]

    # Numeric settings
    if not os.getenv(STDIO_LIMIT_ENV) and "stdio_limit" in acp_cfg:
        updates["acp_stdio_limit"] = int(acp_cfg["stdio_limit"])
    if not os.getenv(CONNECT_TIMEOUT_ENV) and "connect_timeout" in acp_cfg:
        updates["acp_connect_timeout"] = float(acp_cfg["connect_timeout"])
    if not os.getenv(PROMPT_TIMEOUT_ENV) and "prompt_timeout" in acp_cfg:
        updates["acp_prompt_timeout"] = float(acp_cfg["prompt_timeout"])
    if not os.getenv(ACP_MAX_SCHEDULED_TASKS_PER_CHAT_ENV) and "max_scheduled_tasks_per_chat" in acp_cfg:
        updates["max_scheduled_tasks_per_chat"] = int(acp_cfg["max_scheduled_tasks_per_chat"])

    if updates:
        _set_parser_defaults(parser, updates)


def _set_parser_defaults(parser: argparse.ArgumentParser, updates: dict[str, object]) -> None:
    """Apply defaults to *parser* and any subparsers that expose the same dests."""
    parser_dests = {action.dest for action in parser._actions}
    parser_updates = {dest: value for dest, value in updates.items() if dest in parser_dests}
    if parser_updates:
        parser.set_defaults(**parser_updates)

    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for subparser in action.choices.values():
                _set_parser_defaults(subparser, updates)


def _resolve_numeric_settings(parser: argparse.ArgumentParser, opts: argparse.Namespace) -> None:
    """Fill in the numeric settings (stdio limit, timeouts, task cap) after parsing.

    Precedence is CLI flag > environment variable > config file > built-in default.
    The environment is read here, not while building the parser, so a malformed value
    becomes a regular parser error and never breaks ``--help``, ``--version`` or sub-commands.
    CLI values are already validated by their argparse ``type``; config-file values are re-checked here.
    """
    settings: tuple[tuple[str, str, str, Callable[[str], float], float | None], ...] = (
        ("acp_stdio_limit", STDIO_LIMIT_ENV, "acp.stdio_limit", _positive_int, DEFAULT_STDIO_LIMIT),
        (
            "acp_connect_timeout",
            CONNECT_TIMEOUT_ENV,
            "acp.connect_timeout",
            _positive_finite_float,
            DEFAULT_CONNECT_TIMEOUT,
        ),
        ("acp_prompt_timeout", PROMPT_TIMEOUT_ENV, "acp.prompt_timeout", _positive_finite_float, None),
        (
            "max_scheduled_tasks_per_chat",
            ACP_MAX_SCHEDULED_TASKS_PER_CHAT_ENV,
            "acp.max_scheduled_tasks_per_chat",
            _positive_int,
            DEFAULT_MAX_SCHEDULED_TASKS_PER_CHAT,
        ),
    )
    for dest, env_name, config_key, parse, default in settings:
        value = getattr(opts, dest)
        if value is None:
            raw, source = os.getenv(env_name), env_name
            if not raw:
                setattr(opts, dest, default)
                continue
        else:
            raw, source = str(value), f"{config_key} (config file)"
        try:
            setattr(opts, dest, parse(raw))
        except argparse.ArgumentTypeError as exc:
            parser.error(f"{source}: {exc}")


def _validate_choice_settings(parser: argparse.ArgumentParser, opts: argparse.Namespace) -> None:
    """Validate choice options whose value may come from an environment variable default."""
    for action in parser._actions:
        if action.choices is None or isinstance(action, argparse._SubParsersAction):
            continue
        value = getattr(opts, action.dest, None)
        if value not in action.choices:
            flag = action.option_strings[0] if action.option_strings else action.dest
            allowed = ", ".join(repr(choice) for choice in action.choices)
            parser.error(f"argument {flag}: invalid choice: {value!r} (choose from {allowed})")


def _resolve_workspace_roots(
    parser: argparse.ArgumentParser,
    opts: argparse.Namespace,
    config_data: dict[str, Any],
) -> tuple[Path, ...]:
    """Return the resolved workspace roots; the default workspace must be inside them.

    Precedence is CLI flag > environment variable > config file > the default workspace alone.
    """
    if opts.workspace_roots is not None:
        source = "--workspace-roots"
        entries = [item for value in opts.workspace_roots for item in split_roots(value)]
    elif raw := os.getenv(WORKSPACE_ROOTS_ENV):
        source = WORKSPACE_ROOTS_ENV
        entries = split_roots(raw)
    elif (configured := config_data.get("acp", {}).get("workspace_roots")) is not None:
        source = "acp.workspace_roots (config file)"
        entries = [item.strip() for item in configured if item.strip()]
    else:
        return resolve_roots([opts.workspace])
    if not entries:
        parser.error(f"{source}: must list at least one directory")
    roots = resolve_roots(entries)
    if not is_within_roots(Path(opts.workspace), roots):
        allowed = ", ".join(str(root) for root in roots)
        parser.error(f"--workspace {opts.workspace!r} is outside the workspace roots from {source}: {allowed}")
    return roots


def _parse_csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _normalize_username(username: str) -> str:
    return username.lstrip("@").strip().lower()


def _resolve_allowed_users(
    *,
    parser: argparse.ArgumentParser,
    opts: argparse.Namespace,
    config_data: dict[str, Any] | None = None,
) -> tuple[list[int], list[str]]:
    try:
        env_allowed_ids = [int(item) for item in _parse_csv(os.getenv(ALLOWED_USER_IDS_ENV, ""))]
    except ValueError:
        parser.error(f"{ALLOWED_USER_IDS_ENV} must be a comma-separated list of integers")
    env_allowed_usernames = [_normalize_username(item) for item in _parse_csv(os.getenv(ALLOWED_USERNAMES_ENV, ""))]
    cli_allowed_usernames = [_normalize_username(item) for item in opts.allowed_username]
    tg = (config_data or {}).get("telegram", {})
    config_allowed_ids = [int(item) for item in tg.get("allowed_user_ids", [])]
    config_allowed_usernames = [_normalize_username(u) for u in tg.get("allowed_usernames", [])]

    # Precedence per allowlist kind: CLI flags > environment variables > config file.
    allowed_user_ids = opts.allowed_user_id or env_allowed_ids or config_allowed_ids
    allowed_usernames = cli_allowed_usernames or env_allowed_usernames or config_allowed_usernames

    if not allowed_user_ids and not allowed_usernames:
        parser.error(
            "--allowed-user-id/--allowed-username (or TELEGRAM_ALLOWED_USER_IDS/TELEGRAM_ALLOWED_USERNAMES) "
            "must include at least one allowed user",
        )
    return allowed_user_ids, allowed_usernames


def _resolve_schedule_languages(
    *,
    opts: argparse.Namespace,
    config_data: dict[str, Any] | None = None,
) -> list[str]:
    cli_languages = [language.strip() for language in opts.schedule_language if language.strip()]
    if cli_languages:
        return [language.lower() for language in cli_languages]

    env_languages = _parse_csv(os.getenv(SCHEDULE_LANGUAGES_ENV, ""))
    if env_languages:
        return [language.lower() for language in env_languages]

    if config_data:
        telegram_cfg = config_data.get("telegram", {})
        configured = telegram_cfg.get("schedule_languages", [])
        if configured:
            return [str(language).strip().lower() for language in configured if str(language).strip()]

    return ["en", "es"]


def _run_bot_loop(
    config: BotConfig,
    bridge: TelegramBridge,
    scheduler: ScheduledTaskScheduler | None,
    restart_command_parts: list[str] | None,
) -> int:
    """Poll until normal exit; re-exec the process on restart requests."""
    while True:
        try:
            exit_code = run_polling(config, bridge, scheduler=scheduler)
        except Exception:
            # Logged through the redacting handler: the default excepthook would print the raw token
            # (for example in telegram.error.InvalidToken).
            logging.critical("Bot stopped by an unhandled error", exc_info=True)
            return 1
        if exit_code != RESTART_EXIT_CODE:
            return exit_code
        try:
            if restart_command_parts is not None:
                logging.info(
                    "Restart requested via Telegram command. Re-execing restart command: %s",
                    redact_argv(restart_command_parts),
                )
                os.execvp(restart_command_parts[0], restart_command_parts)
            # TODO: Drop manual re-exec when uv can natively watch local package code and
            # restart commands for this workflow. Tracking: astral-sh/uv#9652.
            argv = [sys.executable, *sys.argv]
            logging.info("Restart requested via Telegram command. Re-execing: %s", redact_argv(argv))
            os.execv(sys.executable, argv)
        except OSError:
            logging.exception("Failed to re-exec process after /restart")
            return 1


def _find_config_file() -> Path | None:
    """Find a config file from standard locations.

    Returns the first readable config file from:
    1. ./.telegram_acp_bot/config.json
    2. $XDG_CONFIG_HOME/telegram_acp_bot/config.json
       (or ~/.config/telegram_acp_bot/config.json when XDG_CONFIG_HOME is unset)
    3. ~/.telegram_acp_bot/config.json

    Returns None if no config file is found.
    """
    xdg_config_home = Path(os.environ.get("XDG_CONFIG_HOME") or "~/.config").expanduser()
    candidates = [
        Path(".telegram_acp_bot/config.json"),
        xdg_config_home / "telegram_acp_bot" / "config.json",
        Path("~/.telegram_acp_bot/config.json").expanduser(),
    ]

    for path in candidates:
        if path.is_file():
            return path
    return None


def _load_preparsed_config(
    parser: argparse.ArgumentParser,
    config_arg: str | None,
) -> dict[str, Any]:
    """Load config-file defaults selected during pre-parsing."""
    if config_arg is not None:
        if not config_arg.strip():
            parser.error("--config must not be empty or whitespace")
        config_path = Path(config_arg).expanduser()
    else:
        config_path = _find_config_file()

    if config_path is None:
        return {}

    try:
        config_data = load_config_file(config_path)
    except ConfigFileError as exc:
        parser.error(str(exc))
    _apply_config_file_defaults(parser, config_data)
    return config_data


def main(args: list[str] | None = None) -> int:
    """Run the main program.

    Dispatches to the appropriate sub-command when one is given (e.g.
    `register-commands`), otherwise runs the Telegram bot polling loop.
    Sub-commands are registered via argparse subparsers and advertised in
    `--help`.
    """
    load_dotenv(Path.cwd() / ".env", override=False)
    parser = get_parser()
    argv = list(args) if args is not None else sys.argv[1:]

    # Pre-parse to extract --config before full argument resolution
    pre_opts, _ = parser.parse_known_args(args=argv)

    config_data = _load_preparsed_config(parser, pre_opts.config)

    # Full parse: catches unknown/invalid flags for both the main command and subcommands.
    opts = parser.parse_args(args=argv)

    # Sub-command dispatch: each sub-command sets opts.func via set_defaults.
    if hasattr(opts, "func"):
        return opts.func(opts)

    _validate_choice_settings(parser, opts)

    log_level = os.getenv("ACP_LOG_LEVEL") or config_data.get("acp", {}).get("log_level", "INFO")
    register_secret(opts.telegram_token)
    configure_logging(
        level=getattr(logging, str(log_level).upper(), logging.INFO),
        log_format=opts.log_format,
        close_replaced_handlers=True,
    )

    if not opts.telegram_token:
        parser.error("--telegram-token (or TELEGRAM_BOT_TOKEN) is required")
    if not opts.agent_command:
        parser.error("--agent-command (or ACP_AGENT_COMMAND) is required")
    _resolve_numeric_settings(parser, opts)
    allowed_user_ids, allowed_usernames = _resolve_allowed_users(parser=parser, opts=opts, config_data=config_data)
    schedule_languages = _resolve_schedule_languages(opts=opts, config_data=config_data)
    workspace_roots = _resolve_workspace_roots(parser, opts, config_data)

    command_parts = shlex.split(opts.agent_command)
    if not command_parts:
        parser.error("--agent-command is empty after parsing")
    restart_command_parts = shlex.split(opts.restart_command) if opts.restart_command.strip() else None
    channel_state_file = default_state_file(pid=os.getpid())
    scheduled_tasks_db = Path(opts.scheduled_tasks_db).expanduser()
    mcp_servers = _default_mcp_servers(
        telegram_token=opts.telegram_token,
        state_file=channel_state_file,
        scheduled_tasks_db=scheduled_tasks_db,
        max_scheduled_tasks_per_chat=opts.max_scheduled_tasks_per_chat,
        workspace_roots=workspace_roots,
        extra_servers=config_data.get("mcp_servers"),
    )

    configured_workspaces = dict(config_data.get("workspaces") or config_data.get("acp", {}).get("workspaces") or {})
    for item in opts.workspace_alias:
        if "=" in item:
            alias, target = item.split("=", 1)
            configured_workspaces[alias.strip()] = target.strip()

    config = make_config(
        token=opts.telegram_token,
        allowed_user_ids=allowed_user_ids,
        allowed_usernames=allowed_usernames,
        workspace=opts.workspace,
        activity_mode=cast(ActivityMode, opts.activity_mode),
        schedule_languages=schedule_languages,
        workspaces=configured_workspaces,
    )
    service = AcpAgentService(
        SessionRegistry(),
        program=command_parts[0],
        args=command_parts[1:],
        default_permission_mode=cast(PermissionMode, opts.permission_mode),
        permission_event_output=cast(PermissionEventOutput, opts.permission_event_output),
        mcp_servers=mcp_servers,
        channel_state_file=channel_state_file,
        stdio_limit=opts.acp_stdio_limit,
        connect_timeout=opts.acp_connect_timeout,
        prompt_timeout=opts.acp_prompt_timeout,
        workspace_roots=workspace_roots,
    )
    scheduled_task_store = ScheduledTaskStore(scheduled_tasks_db, max_tasks_per_chat=opts.max_scheduled_tasks_per_chat)
    bridge = TelegramBridge(config=config, agent_service=service, scheduled_task_store=scheduled_task_store)
    scheduler = ScheduledTaskScheduler(
        store=scheduled_task_store,
        runner=ScheduledTaskRunner(bridge.execute_scheduled_task),
    )
    return _run_bot_loop(config, bridge, scheduler, restart_command_parts)


__all__: list[str] = ["get_parser", "main"]
