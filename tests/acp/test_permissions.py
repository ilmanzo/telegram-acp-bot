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
    for cmd in ("ls -la", "diff a b", "echo hi", "pwd"):
        assert is_single_command_read_only(cmd)
    for cmd in ("find . -delete", "find . -exec rm {} +", "pytest tests/", "cargo test", "cargo check"):
        assert not is_single_command_read_only(cmd)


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
    assert is_single_command_read_only("git branch")
    assert is_single_command_read_only("git branch -a")
    assert is_single_command_read_only("git remote -v")
    assert not is_single_command_read_only("git branch -D main")
    assert not is_single_command_read_only("git tag v1")
    assert not is_single_command_read_only("git remote add origin url")
    assert not is_single_command_read_only("git -c core.fsmonitor=touch/x status")
    assert not is_single_command_read_only("git --exec-path=/tmp status")


def test_is_single_command_read_only_sed():
    assert is_single_command_read_only("sed -n '1,10p' file.txt")
    assert is_single_command_read_only("sed 's/a/b/' file.txt")
    assert not is_single_command_read_only("sed -i 's/a/b/' file.txt")
    assert not is_single_command_read_only("sed -i.bak 's/a/b/' file.txt")
    assert not is_single_command_read_only("sed --in-place 's/a/b/' file.txt")
    assert is_single_command_read_only("sed -e 's/a/b/' file.txt")
    assert is_single_command_read_only("sed 's/a/be/' file.txt")
    assert not is_single_command_read_only("sed -n 'e touch /tmp/p' file.txt")
    assert not is_single_command_read_only("sed 's/a/b/w /tmp/out' file.txt")
    assert not is_single_command_read_only("sed -n '1,10W /tmp/out' file.txt")
    assert is_single_command_read_only("sed --expression='s/a/b/' file.txt")
    assert is_single_command_read_only("sed -es/a/b/ file.txt")
    assert not is_single_command_read_only("sed -f script.sed file.txt")
    assert not is_single_command_read_only("sed --file=script.sed file.txt")
    assert not is_single_command_read_only("sed -fscript.sed file.txt")
    assert not is_single_command_read_only("sed -e")
    assert not is_single_command_read_only("sed")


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
    assert not is_read_only_shell_command("echo $(rm -rf /tmp/x)")
    assert not is_read_only_shell_command("echo `touch /tmp/pwn`")
    assert not is_read_only_shell_command("ls\nrm -rf /tmp/x")
    assert not is_read_only_shell_command("ls & rm -rf /tmp/x")
    assert not is_read_only_shell_command("cat <(rm -rf /tmp/x)")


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
    assert _extract_command_from_tool_call(tc_title) is None

    tc_none = ToolCall(title="", tool_call_id="tc")
    assert _extract_command_from_tool_call(tc_none) is None


def test_is_read_only_tool_call_kinds():
    assert is_read_only_tool_call(ToolCall(title="read_file", tool_call_id="tc", kind="read"))
    assert is_read_only_tool_call(ToolCall(title="search", tool_call_id="tc", kind="search"))
    assert not is_read_only_tool_call(ToolCall(title="fetch", tool_call_id="tc", kind="fetch"))
    assert is_read_only_tool_call(ToolCall(title="think", tool_call_id="tc", kind="think"))

    assert not is_read_only_tool_call(ToolCall(title="edit", tool_call_id="tc", kind="edit"))
    assert not is_read_only_tool_call(ToolCall(title="del", tool_call_id="tc", kind="delete"))
    assert not is_read_only_tool_call(ToolCall(title="mv", tool_call_id="tc", kind="move"))


def test_is_read_only_tool_call_execute():
    tc_ro = ToolCall(title="run", tool_call_id="tc", kind="execute", raw_input={"command": "wc -l file.txt"})
    assert is_read_only_tool_call(tc_ro)

    tc_rw = ToolCall(title="run", tool_call_id="tc", kind="execute", raw_input={"command": "rm -rf file.txt"})
    assert not is_read_only_tool_call(tc_rw)

    tc_title_only = ToolCall(title="cat file.txt", tool_call_id="tc", kind="execute")
    assert not is_read_only_tool_call(tc_title_only)

    tc_empty = ToolCall(title="", tool_call_id="tc", kind="execute")
    assert not is_read_only_tool_call(tc_empty)
