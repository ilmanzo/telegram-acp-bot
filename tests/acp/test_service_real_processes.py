"""Lifecycle tests against real subprocesses (no mocks): process groups and a real ACP stdio transport."""

from __future__ import annotations

import asyncio
import asyncio.subprocess as aio_subprocess
import os
import signal
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest

from telegram_acp_bot.acp.models import AgentOutputLimitExceededError, AgentPromptTimeoutError
from telegram_acp_bot.acp.protocols import AcpHandshakeTimeoutError
from telegram_acp_bot.acp.service import AcpAgentService
from telegram_acp_bot.core.conversation import ConversationKey
from telegram_acp_bot.core.session_registry import SessionRegistry

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not hasattr(os, "killpg"), reason="process groups require POSIX"),
]

FAKE_AGENT = Path(__file__).with_name("fake_agent.py")
CHILD_IGNORING_SIGTERM = (
    "import os, signal, sys, time\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
    "time.sleep(120)\n"
)
LEADER = (
    "import signal, subprocess, sys, time\n"
    "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]])\n"
    "if sys.argv[3] == 'ignore-sigterm':\n"
    "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "if sys.argv[3] != 'exit-now':\n"
    "    time.sleep(120)\n"
)
WAIT_SECONDS = 10
CRASH_EXIT_CODE = 3


def pid_of(process: object) -> int:
    return cast(aio_subprocess.Process, process).pid


def pid_is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return True
    return state != "Z"


async def wait_until(predicate, *, what: str) -> None:
    async with asyncio.timeout(WAIT_SECONDS):
        while not predicate():  # noqa: ASYNC110
            await asyncio.sleep(0.02)


async def read_pid(path: Path) -> int:
    await wait_until(lambda: path.exists() and path.read_text() != "", what=f"{path} written")
    return int(path.read_text())


@pytest.fixture
def process_groups() -> Iterator[list[int]]:
    """Collect process group ids to SIGKILL at teardown, so a failing test cannot leave processes behind."""
    pgids: list[int] = []
    yield pgids
    for pgid in pgids:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            continue


async def spawn_leader(mode: str, pidfile: Path, process_groups: list[int]) -> aio_subprocess.Process:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        LEADER,
        CHILD_IGNORING_SIGTERM,
        str(pidfile),
        mode,
        stdin=aio_subprocess.DEVNULL,
        stdout=aio_subprocess.DEVNULL,
        stderr=aio_subprocess.DEVNULL,
        start_new_session=True,
    )
    process_groups.append(process.pid)
    return process


def make_service(*args: str, **kwargs) -> AcpAgentService:
    return AcpAgentService(SessionRegistry(), program=sys.executable, args=[str(FAKE_AGENT), *args], **kwargs)


async def test_shutdown_kills_sigterm_ignoring_child_after_leader_exits_on_sigterm(tmp_path: Path, process_groups):
    pidfile = tmp_path / "child.pid"
    process = await spawn_leader("exit-on-sigterm", pidfile, process_groups)
    child_pid = await read_pid(pidfile)
    service = make_service()

    await service._shutdown(process)

    assert process.returncode == -signal.SIGTERM
    await wait_until(lambda: not pid_is_alive(child_pid), what="child killed")


async def test_shutdown_kills_orphan_child_when_leader_already_exited(tmp_path: Path, process_groups):
    pidfile = tmp_path / "child.pid"
    process = await spawn_leader("exit-now", pidfile, process_groups)
    child_pid = await read_pid(pidfile)
    await process.wait()
    assert process.returncode == 0
    assert pid_is_alive(child_pid)
    service = make_service()

    await service._shutdown(process)

    await wait_until(lambda: not pid_is_alive(child_pid), what="orphan killed")


async def test_shutdown_kills_leader_and_child_that_both_ignore_sigterm(tmp_path: Path, process_groups, monkeypatch):
    monkeypatch.setattr("telegram_acp_bot.acp.service.PROCESS_SHUTDOWN_TIMEOUT_SECONDS", 0.3)
    pidfile = tmp_path / "child.pid"
    process = await spawn_leader("ignore-sigterm", pidfile, process_groups)
    child_pid = await read_pid(pidfile)
    await asyncio.sleep(0.2)  # let the leader install its SIGTERM handler
    service = make_service()

    await service._shutdown(process)

    assert process.returncode == -signal.SIGKILL
    await wait_until(lambda: not pid_is_alive(child_pid), what="child killed")


async def test_shutdown_is_harmless_when_whole_group_is_gone(tmp_path: Path, process_groups):
    pidfile = tmp_path / "child.pid"
    process = await spawn_leader("exit-now", pidfile, process_groups)
    child_pid = await read_pid(pidfile)
    await process.wait()
    os.killpg(process.pid, signal.SIGKILL)
    await wait_until(lambda: not pid_is_alive(child_pid), what="child killed")
    service = make_service()

    await service._shutdown(process)


async def test_stop_kills_agent_and_its_sigterm_ignoring_child(tmp_path: Path, process_groups):
    pidfile = tmp_path / "child.pid"
    service = make_service("with-child", str(pidfile), connect_timeout=WAIT_SECONDS)
    await service.new_session(key=ConversationKey(1), workspace=tmp_path)
    live = service._live_by_key[ConversationKey(1)]
    process_groups.append(pid_of(live.process))
    child_pid = await read_pid(pidfile)

    assert await service.stop(key=ConversationKey(1))

    assert live.process.returncode is not None
    await wait_until(lambda: not pid_is_alive(child_pid), what="child killed")


async def test_handshake_failure_does_not_leak_crashed_agent(tmp_path: Path, process_groups):
    service = make_service("crash", connect_timeout=2)
    spawned: list[aio_subprocess.Process] = []
    real_spawner = service._spawner

    async def tracking_spawner(*args, **kwargs):
        process = await real_spawner(*args, **kwargs)
        spawned.append(process)
        process_groups.append(process.pid)
        return process

    service._spawner = tracking_spawner
    # acp 0.9.x never rejects the pending request on EOF, so it surfaces as a handshake timeout.
    with pytest.raises((ConnectionError, AcpHandshakeTimeoutError)):
        await service.new_session(key=ConversationKey(1), workspace=tmp_path)

    assert spawned[0].returncode == CRASH_EXIT_CODE
    assert service.supports_session_loading(key=ConversationKey(1)) is None


async def test_load_session_error_does_not_leak_agent(tmp_path: Path, process_groups):
    pidfile = tmp_path / "child.pid"
    service = make_service("load-error", str(pidfile), connect_timeout=WAIT_SECONDS)
    spawned: list[aio_subprocess.Process] = []
    real_spawner = service._spawner

    async def tracking_spawner(*args, **kwargs):
        process = await real_spawner(*args, **kwargs)
        spawned.append(process)
        process_groups.append(process.pid)
        return process

    service._spawner = tracking_spawner
    with pytest.raises(Exception, match="unknown session"):
        await service.load_session(key=ConversationKey(1), session_id="nope", workspace=tmp_path)

    assert spawned[0].returncode is not None
    assert not pid_is_alive(spawned[0].pid)


async def test_oversize_agent_line_raises_output_limit_error_with_real_transport(tmp_path: Path, process_groups):
    service = make_service("oversize", stdio_limit=64 * 1024, connect_timeout=WAIT_SECONDS)
    await service.new_session(key=ConversationKey(1), workspace=tmp_path)
    live = service._live_by_key[ConversationKey(1)]
    process_groups.append(pid_of(live.process))
    try:
        async with asyncio.timeout(WAIT_SECONDS):
            with pytest.raises(AgentOutputLimitExceededError):
                await service.prompt(key=ConversationKey(1), text="go")
    finally:
        await service.stop(key=ConversationKey(1))

    assert live.process.returncode is not None


async def test_line_under_limit_is_not_rejected_with_real_transport(tmp_path: Path, process_groups):
    service = make_service("oversize", stdio_limit=1024 * 1024, connect_timeout=WAIT_SECONDS)
    await service.new_session(key=ConversationKey(1), workspace=tmp_path)
    live = service._live_by_key[ConversationKey(1)]
    process_groups.append(pid_of(live.process))
    try:
        async with asyncio.timeout(WAIT_SECONDS):
            reply = await service.prompt(key=ConversationKey(1), text="go")
    finally:
        await service.stop(key=ConversationKey(1))

    assert reply is not None
    assert live.output_reader is not None
    assert not live.output_reader.overflowed


async def test_prompt_timeout_stops_a_hung_agent_and_its_children(tmp_path: Path, process_groups, monkeypatch):
    monkeypatch.setattr("telegram_acp_bot.acp.service.PROMPT_CANCEL_GRACE_SECONDS", 0.5)
    pidfile = tmp_path / "child.pid"
    service = make_service("hang", str(pidfile), connect_timeout=WAIT_SECONDS, prompt_timeout=0.3)
    await service.new_session(key=ConversationKey(1), workspace=tmp_path)
    live = service._live_by_key[ConversationKey(1)]
    process_groups.append(pid_of(live.process))
    child_pid = await read_pid(pidfile)

    with pytest.raises(AgentPromptTimeoutError) as excinfo:
        await service.prompt(key=ConversationKey(1), text="hi")

    assert excinfo.value.session_stopped is True
    assert live.process.returncode is not None
    assert not live.prompt_lock.locked()
    assert ConversationKey(1) not in service._live_by_key
    await wait_until(lambda: not pid_is_alive(child_pid), what="child killed")


async def test_prompt_timeout_keeps_an_agent_that_honours_cancel(tmp_path: Path, process_groups):
    service = make_service("cancel-aware", connect_timeout=WAIT_SECONDS, prompt_timeout=0.3)
    await service.new_session(key=ConversationKey(1), workspace=tmp_path)
    live = service._live_by_key[ConversationKey(1)]
    process_groups.append(pid_of(live.process))

    with pytest.raises(AgentPromptTimeoutError) as excinfo:
        await service.prompt(key=ConversationKey(1), text="hi")

    assert excinfo.value.session_stopped is False
    assert live.process.returncode is None
    assert service._live_by_key[ConversationKey(1)] is live
    assert await service.stop(key=ConversationKey(1))
