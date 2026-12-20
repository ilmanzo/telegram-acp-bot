"""Utilities for classifying tool calls as safe/read-only operations."""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from acp.schema import ToolCall

READ_ONLY_KINDS: frozenset[str] = frozenset({"read", "search", "fetch", "think"})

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
        "find",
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
        "pytest",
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


def _is_safe_git_command(args: list[str]) -> bool:
    sub_idx = 0
    while sub_idx < len(args):
        arg = args[sub_idx]
        if arg in ("-C", "-c", "--git-dir", "--work-tree"):
            sub_idx += 2
            continue
        if arg.startswith("-"):
            sub_idx += 1
            continue
        return arg in SAFE_GIT_SUBCOMMANDS
    return False


def _is_safe_sed_command(args: list[str]) -> bool:
    return all(not (a in ("-i", "--in-place") or (a.startswith("-i") and len(a) > _MIN_SHORT_FLAG_LEN)) for a in args)


def _is_safe_cargo_command(args: list[str]) -> bool:
    for a in args:
        if not a.startswith("-"):
            return a in ("test", "check")
    return False


def _is_safe_by_base(base: str, args: list[str]) -> bool:
    if base == "git":
        return _is_safe_git_command(args)
    if base == "sed":
        return _is_safe_sed_command(args)
    if base == "cargo":
        return _is_safe_cargo_command(args)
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
    if tool_call.title and tool_call.title.strip():
        return tool_call.title.strip()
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
