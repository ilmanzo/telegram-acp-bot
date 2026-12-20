from __future__ import annotations

from acp.schema import ToolCall

from telegram_acp_bot.acp.permissions import (
    _extract_command_from_tool_call,
    is_read_only_shell_command,
    is_read_only_tool_call,
    is_single_command_read_only,
)


def test_is_single_command_read_only_empty_and_invalid():
    assert not is_single_command_read_only("")
    assert not is_single_command_read_only("   ")
    assert not is_single_command_read_only("cat 'unclosed quote")
    assert not is_single_command_read_only("env")
    assert not is_single_command_read_only("FOO=BAR")


def test_is_single_command_read_only_env_prefix():
    assert is_single_command_read_only("env FOO=BAR cat file.txt")
    assert is_single_command_read_only("FOO=BAR grep pattern file.txt")
    assert not is_single_command_read_only("env rm -rf /")


def test_is_single_command_read_only_standard_commands():
    for cmd in ("cat file.txt", "head -n 10 file.txt", "tail -f file.txt", "wc -l file.py", "grep -n foo ."):
        assert is_single_command_read_only(cmd)
    for cmd in ("ls -la", "find . -type f", "diff a b", "echo hi", "pwd", "pytest tests/"):
        assert is_single_command_read_only(cmd)


def test_is_single_command_read_only_git():
    assert is_single_command_read_only("git status")
    assert is_single_command_read_only("git diff --staged")
    assert is_single_command_read_only("git log -n 5")
    assert is_single_command_read_only("git show HEAD")
    assert is_single_command_read_only("git -C /tmp/repo status")
    assert is_single_command_read_only("git --no-pager log")
    assert is_single_command_read_only("git --git-dir=/tmp/.git branch")
    assert not is_single_command_read_only("git commit -m 'test'")
    assert not is_single_command_read_only("git push origin main")
    assert not is_single_command_read_only("git reset --hard")
    assert not is_single_command_read_only("git -C /tmp/repo")


def test_is_single_command_read_only_sed():
    assert is_single_command_read_only("sed -n '1,10p' file.txt")
    assert is_single_command_read_only("sed 's/a/b/' file.txt")
    assert not is_single_command_read_only("sed -i 's/a/b/' file.txt")
    assert not is_single_command_read_only("sed -i.bak 's/a/b/' file.txt")
    assert not is_single_command_read_only("sed --in-place 's/a/b/' file.txt")


def test_is_single_command_read_only_cargo():
    assert is_single_command_read_only("cargo test")
    assert is_single_command_read_only("cargo test --all")
    assert is_single_command_read_only("cargo check")
    assert not is_single_command_read_only("cargo build")
    assert not is_single_command_read_only("cargo run")
    assert not is_single_command_read_only("cargo")


def test_is_single_command_read_only_mutating():
    for cmd in ("rm -rf file", "mv a b", "cp a b", "touch file", "mkdir dir", "python3 script.py"):
        assert not is_single_command_read_only(cmd)


def test_is_read_only_shell_command_empty_and_redirections():
    assert not is_read_only_shell_command("")
    assert not is_read_only_shell_command("   ")
    assert not is_read_only_shell_command("cat file.txt > out.txt")
    assert not is_read_only_shell_command("echo test >> out.txt")
    assert not is_read_only_shell_command("ls 2> err.log")
    assert not is_read_only_shell_command("ls &> all.log")


def test_is_read_only_shell_command_pipelines_and_chains():
    assert is_read_only_shell_command("cat file.txt | grep foo | wc -l")
    assert is_read_only_shell_command("git status && git diff")
    assert is_read_only_shell_command("pwd ; ls -la")
    assert not is_read_only_shell_command("cat file.txt | rm -rf file.txt")
    assert not is_read_only_shell_command("git status && git commit -m 'fix'")
    assert not is_read_only_shell_command("&& || ; |")


def test_extract_command_from_tool_call():
    tc_dict = ToolCall(title="run", tool_call_id="tc", raw_input={"command": "cat foo"})
    assert _extract_command_from_tool_call(tc_dict) == "cat foo"

    tc_dict_cmd = ToolCall(title="run", tool_call_id="tc", raw_input={"cmd": "ls -la"})
    assert _extract_command_from_tool_call(tc_dict_cmd) == "ls -la"

    tc_dict_script = ToolCall(title="run", tool_call_id="tc", raw_input={"script": "pwd"})
    assert _extract_command_from_tool_call(tc_dict_script) == "pwd"

    tc_str = ToolCall(title="run", tool_call_id="tc", raw_input="git status")
    assert _extract_command_from_tool_call(tc_str) == "git status"

    tc_title = ToolCall(title="head -n 5 file.txt", tool_call_id="tc")
    assert _extract_command_from_tool_call(tc_title) == "head -n 5 file.txt"

    tc_none = ToolCall(title="", tool_call_id="tc")
    assert _extract_command_from_tool_call(tc_none) is None


def test_is_read_only_tool_call_kinds():
    assert is_read_only_tool_call(ToolCall(title="read_file", tool_call_id="tc", kind="read"))
    assert is_read_only_tool_call(ToolCall(title="search", tool_call_id="tc", kind="search"))
    assert is_read_only_tool_call(ToolCall(title="fetch", tool_call_id="tc", kind="fetch"))
    assert is_read_only_tool_call(ToolCall(title="think", tool_call_id="tc", kind="think"))

    assert not is_read_only_tool_call(ToolCall(title="edit", tool_call_id="tc", kind="edit"))
    assert not is_read_only_tool_call(ToolCall(title="del", tool_call_id="tc", kind="delete"))
    assert not is_read_only_tool_call(ToolCall(title="mv", tool_call_id="tc", kind="move"))


def test_is_read_only_tool_call_execute():
    tc_ro = ToolCall(title="wc -l file.txt", tool_call_id="tc", kind="execute")
    assert is_read_only_tool_call(tc_ro)

    tc_rw = ToolCall(title="rm -rf file.txt", tool_call_id="tc", kind="execute")
    assert not is_read_only_tool_call(tc_rw)

    tc_empty = ToolCall(title="", tool_call_id="tc", kind="execute")
    assert not is_read_only_tool_call(tc_empty)
