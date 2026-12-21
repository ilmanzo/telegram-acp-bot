"""Utilities for classifying tool calls as safe/read-only operations."""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from acp.schema import ToolCall

READ_ONLY_KINDS: frozenset[str] = frozenset({"read", "search", "think"})

READ_ONLY_SHELL_COMMANDS: frozenset[str] = frozenset(
    {
        "cat",
        "head",
        "tail",
        "wc",
        "grep",
        "egrep",
        "fgrep",
        "rg",
        "ag",
        "ack",
        "ls",
        "which",
        "whereis",
        "type",
        "file",
        "stat",
        "diff",
        "cmp",
        "md5sum",
        "sha1sum",
        "sha256sum",
        "sha512sum",
        "echo",
        "printf",
        "test",
        "true",
        "false",
        "pwd",
        "id",
        "whoami",
        "uname",
        "uptime",
        "date",
        "hostname",
        "readlink",
        "realpath",
        "basename",
        "dirname",
        "jq",
        "lscpu",
        "free",
        "df",
        "du",
        "ps",
        "printenv",
        "tree",
    }
)

SAFE_GIT_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "status",
        "diff",
        "log",
        "show",
        "branch",
        "tag",
        "remote",
        "rev-parse",
        "describe",
        "version",
        "help",
        "check-ignore",
    }
)

_REDIRECTION_PATTERN = re.compile(r"(?:^|[^\w&|])(?:\d*>>|\d*>|&>)", re.MULTILINE)
_CHAIN_PATTERN = re.compile(r"(\&\&|\|\||;|\|)")
_MIN_SHORT_FLAG_LEN = 2
# Command substitution, process substitution, newlines and background `&` can hide arbitrary commands.
_UNSAFE_SHELL_SYNTAX = ("$(", "`", "<(", ">(", "\n", "\r")
# A sed script that runs a shell command (`e`) or writes a file (`w`, `W`).
_SED_WRITE_OR_EXEC_PATTERN = re.compile(r"(?i)(?<![a-z_])[ew](?=$|[\s;/])")
# Safe git subcommands whose arguments can mutate the repository when present.
_GIT_LISTING_SUBCOMMANDS = frozenset({"branch", "tag", "remote"})
_GIT_UNSAFE_OPTION_PREFIXES = ("-c", "--exec-path", "--config-env")


def _is_safe_git_command(args: list[str]) -> bool:
    sub_idx = 0
    while sub_idx < len(args):
        arg = args[sub_idx]
        if arg in ("-C", "--git-dir", "--work-tree"):
            sub_idx += 2
            continue
        if arg.startswith(_GIT_UNSAFE_OPTION_PREFIXES):
            return False
        if arg.startswith("-"):
            sub_idx += 1
            continue
        if arg not in SAFE_GIT_SUBCOMMANDS:
            return False
        if arg in _GIT_LISTING_SUBCOMMANDS:
            return all(a.startswith("-") for a in args[sub_idx + 1 :])
        return True
    return False


def _sed_scripts(args: list[str]) -> list[str] | None:
    scripts: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in ("-f", "--file") or arg.startswith("--file="):
            return None
        if arg in ("-e", "--expression"):
            if index + 1 >= len(args):
                return None
            scripts.append(args[index + 1])
            index += 2
            continue
        if arg.startswith("--expression="):
            scripts.append(arg.split("=", 1)[1])
        elif arg.startswith("-"):
            if arg.startswith("-f") and len(arg) > _MIN_SHORT_FLAG_LEN:
                return None
            if arg.startswith("-e") and len(arg) > _MIN_SHORT_FLAG_LEN:
                scripts.append(arg[2:])
        elif not scripts:
            scripts.append(arg)
        index += 1
    return scripts


def _is_safe_sed_command(args: list[str]) -> bool:
    if any(a in ("-i", "--in-place") or (a.startswith("-i") and len(a) > _MIN_SHORT_FLAG_LEN) for a in args):
        return False
    scripts = _sed_scripts(args)
    if not scripts:
        return False
    return all(not _SED_WRITE_OR_EXEC_PATTERN.search(script) for script in scripts)


def _is_safe_by_base(base: str, args: list[str]) -> bool:
    if base == "git":
        return _is_safe_git_command(args)
    if base == "sed":
        return _is_safe_sed_command(args)
    return base in READ_ONLY_SHELL_COMMANDS


def is_single_command_read_only(cmd_str: str) -> bool:
    """Classify a single shell command segment (without pipes or chaining) as read-only."""
    try:
        tokens = shlex.split(cmd_str)
    except ValueError:
        return False
    if not tokens:
        return False

    idx = 0
    if tokens[idx] == "env":
        idx += 1
    while idx < len(tokens) and "=" in tokens[idx] and not tokens[idx].startswith("-"):
        idx += 1
    if idx >= len(tokens):
        return False

    return _is_safe_by_base(Path(tokens[idx]).name, tokens[idx + 1 :])


def is_read_only_shell_command(cmd: str) -> bool:
    """Check if an entire shell command (including pipes and chains) is read-only."""
    if not cmd or not cmd.strip():
        return False
    if any(token in cmd for token in _UNSAFE_SHELL_SYNTAX):
        return False
    if "&" in cmd.replace("&&", ""):
        return False
    if _REDIRECTION_PATTERN.search(cmd):
        return False

    parts = _CHAIN_PATTERN.split(cmd)
    subcmds = [p.strip() for p in parts if p.strip() and p.strip() not in ("&&", "||", ";", "|")]
    if not subcmds:
        return False
    return all(is_single_command_read_only(c) for c in subcmds)


def _extract_command_from_tool_call(tool_call: ToolCall) -> str | None:
    if isinstance(tool_call.raw_input, dict):
        for key in ("command", "cmd", "script"):
            val = tool_call.raw_input.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    if isinstance(tool_call.raw_input, str) and tool_call.raw_input.strip():
        return tool_call.raw_input.strip()
    return None


def is_read_only_tool_call(tool_call: ToolCall) -> bool:
    """Return True if the given ACP ToolCall is a non-mutating, read-only operation."""
    if tool_call.kind and tool_call.kind.lower() in READ_ONLY_KINDS:
        return True
    if tool_call.kind and tool_call.kind.lower() in ("edit", "delete", "move"):
        return False

    cmd = _extract_command_from_tool_call(tool_call)
    if cmd is None:
        return False
    return is_read_only_shell_command(cmd)
