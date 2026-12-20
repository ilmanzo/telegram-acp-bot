"""Prompt inactivity timeout, hung-agent teardown and the read-only session status."""

from __future__ import annotations

# ruff: noqa: F403, F405, I001

import os

from telegram_acp_bot.acp.models import AgentPromptTimeoutError, SessionStatus
from telegram_acp_bot.acp.process_info import read_rss_bytes
from telegram_acp_bot.core.conversation import ConversationKey
from tests.acp.support import *

KEY = ConversationKey(1)
TIMEOUT = 0.2
GRACE = 0.2


class ScriptedConnection(FakeConnection):
    """`prompt` blocks until `finish` is set; `cancel` ends it only when `honour_cancel` is true."""

    def __init__(self, *, honour_cancel: bool = True, **kwargs) -> None:
        super().__init__(**kwargs)
        self.honour_cancel = honour_cancel
        self.finish = asyncio.Event()
        self.prompts_started = 0

    @property
    def live_client(self) -> _AcpClient:
        assert self.client is not None
        return self.client

    async def prompt(self, *, session_id: str, prompt: list):
        del session_id, prompt
        self.prompts_started += 1
        if self.prompts_started > 1:
            return SimpleNamespace(stop_reason="end_turn")
        await self.finish.wait()
        return SimpleNamespace(stop_reason="cancelled")

    async def cancel(self, *, session_id: str) -> None:
        await super().cancel(session_id=session_id)
        if self.honour_cancel:
            self.finish.set()


@pytest.fixture(autouse=True)
def short_grace(monkeypatch):
    monkeypatch.setattr("telegram_acp_bot.acp.service.PROMPT_CANCEL_GRACE_SECONDS", GRACE)


def status_of(service: AcpAgentService) -> SessionStatus:
    status = service.get_session_status(key=KEY)
    assert status is not None
    return status


async def make_started(
    tmp_path: Path,
    connection: FakeConnection,
    *,
    timeout: float | None = TIMEOUT,  # noqa: ASYNC109
    process: FakeProcess | None = None,
) -> tuple[AcpAgentService, FakeProcess]:
    process = process or FakeProcess()

    async def fake_spawn(program: str, *args: str, **kwargs):
        del program, args, kwargs
        return process

    def fake_connect(client, input_stream, output_stream):
        del input_stream, output_stream
        connection.client = client
        return connection

    service = AcpAgentService(
        SessionRegistry(),
        program="/usr/bin/agent",
        args=["--token=secret"],
        spawner=fake_spawn,
        connector=fake_connect,
        prompt_timeout=timeout,
    )
    await service.new_session(key=KEY, workspace=tmp_path)
    return service, process


@pytest.mark.parametrize("value", [0, -1])
async def test_prompt_timeout_must_be_positive(value):
    with pytest.raises(ValueError, match=str(value)):
        AcpAgentService(SessionRegistry(), program="agent", args=[], prompt_timeout=value)


async def test_timeout_cancels_prompt_and_keeps_session_when_agent_honours_cancel(tmp_path: Path):
    connection = ScriptedConnection()
    service, process = await make_started(tmp_path, connection)
    live = service._live_by_key[KEY]

    with pytest.raises(AgentPromptTimeoutError) as excinfo:
        await service.prompt(key=KEY, text="hi")

    assert excinfo.value.session_stopped is False
    assert excinfo.value.timeout_seconds == TIMEOUT
    assert "session is still active" in str(excinfo.value)
    assert f"cancel:{live.acp_session_id}" in connection.prompt_calls
    assert not live.prompt_lock.locked()
    assert service._live_by_key[KEY] is live
    assert not process.terminated
    reply = await service.prompt(key=KEY, text="again")
    assert reply is not None


async def test_timeout_stops_agent_that_ignores_cancel_and_frees_the_lock(tmp_path: Path):
    connection = ScriptedConnection(honour_cancel=False)
    service, process = await make_started(tmp_path, connection)
    live = service._live_by_key[KEY]
    permission = asyncio.get_running_loop().create_future()
    service._pending_permissions["p"] = _PendingPermission(
        request_id="p", key=KEY, acp_session_id=live.acp_session_id, tool_title="t", tool_call_id="c", options=(),
        future=permission,
    )  # fmt: skip

    with pytest.raises(AgentPromptTimeoutError) as excinfo:
        await service.prompt(key=KEY, text="hi")

    assert excinfo.value.session_stopped is True
    assert "/new or /resume" in str(excinfo.value)
    assert connection.closed
    assert process.terminated
    assert KEY not in service._live_by_key
    assert service.get_workspace(key=KEY) is None
    assert service.get_session_status(key=KEY) is None
    assert not live.prompt_lock.locked()
    assert permission.done()
    assert await service.prompt(key=KEY, text="again") is None


async def test_activity_restarts_the_clock(tmp_path: Path):
    class ChattyConnection(ScriptedConnection):
        async def prompt(self, *, session_id: str, prompt: list):
            for _ in range(6):
                await asyncio.sleep(TIMEOUT / 2)
                update = AgentMessageChunk(content=text_block("tick"), session_update="agent_message_chunk")
                await self.live_client.session_update(session_id=session_id, update=update)
            return SimpleNamespace(stop_reason="end_turn")

    service, _ = await make_started(tmp_path, ChattyConnection())

    reply = await service.prompt(key=KEY, text="hi")

    assert reply is not None
    assert reply.text.count("tick") == 6  # noqa: PLR2004


async def test_pending_permission_request_does_not_count_as_idle(tmp_path: Path):
    waiting = asyncio.Event()

    class PermissionConnection(ScriptedConnection):
        async def prompt(self, *, session_id: str, prompt: list):
            option = PermissionOption(kind="allow_once", name="Allow once", option_id="opt")
            waiting.set()
            await self.live_client.request_permission(
                options=[option], session_id=session_id, tool_call=ToolCall(title="run", tool_call_id="tc")
            )
            return SimpleNamespace(stop_reason="end_turn")

    service, _ = await make_started(tmp_path, PermissionConnection())
    service._live_by_key[KEY].permission_mode = "ask"
    requests = []

    async def handler(request):
        requests.append(request)

    service.set_permission_request_handler(handler)
    task = asyncio.create_task(service.prompt(key=KEY, text="hi"))
    await waiting.wait()
    await asyncio.sleep(TIMEOUT * 3)

    assert not task.done()
    assert status_of(service).pending_permission_requests == 1
    await service.respond_permission_request(key=KEY, request_id=requests[0].request_id, action="once")
    reply = await asyncio.wait_for(task, timeout=2)

    assert reply is not None


async def test_clock_restarts_after_the_permission_answer(tmp_path: Path):
    waiting = asyncio.Event()

    class PermissionThenSilenceConnection(ScriptedConnection):
        async def prompt(self, *, session_id: str, prompt: list):
            option = PermissionOption(kind="allow_once", name="Allow once", option_id="opt")
            waiting.set()
            await self.live_client.request_permission(
                options=[option], session_id=session_id, tool_call=ToolCall(title="run", tool_call_id="tc")
            )
            return await super().prompt(session_id=session_id, prompt=prompt)

    service, _ = await make_started(tmp_path, PermissionThenSilenceConnection())

    async def handler(request):
        await service.respond_permission_request(key=KEY, request_id=request.request_id, action="once")

    service.set_permission_request_handler(handler)

    with pytest.raises(AgentPromptTimeoutError):
        await service.prompt(key=KEY, text="hi")


async def test_user_cancel_before_the_timeout_returns_normally(tmp_path: Path):
    connection = ScriptedConnection()
    service, _ = await make_started(tmp_path, connection, timeout=5)
    task = asyncio.create_task(service.prompt(key=KEY, text="hi"))
    await asyncio.sleep(0.05)

    assert await service.cancel(key=KEY)
    reply = await asyncio.wait_for(task, timeout=2)

    assert reply is not None


async def test_stop_during_the_grace_period_is_not_stopped_twice(tmp_path: Path):
    connection = ScriptedConnection(honour_cancel=False)
    service, _ = await make_started(tmp_path, connection)
    task = asyncio.create_task(service.prompt(key=KEY, text="hi"))
    await asyncio.sleep(TIMEOUT + GRACE / 2)

    assert await service.stop(key=KEY)
    with pytest.raises(AgentPromptTimeoutError) as excinfo:
        await task

    assert excinfo.value.session_stopped is True
    assert KEY not in service._live_by_key


async def test_replacement_session_survives_the_old_one_timing_out(tmp_path: Path):
    old_connection = ScriptedConnection(honour_cancel=False)
    service, old_process = await make_started(tmp_path, old_connection)
    old_live = service._live_by_key[KEY]
    task = asyncio.create_task(service.prompt(key=KEY, text="hi"))
    await asyncio.sleep(TIMEOUT / 2)
    new_connection = FakeConnection(session_id="replacement")
    new_process = FakeProcess()

    async def spawn(program: str, *args: str, **kwargs):
        del program, args, kwargs
        return new_process

    def connect(client, input_stream, output_stream):
        del input_stream, output_stream
        new_connection.client = client
        return new_connection

    service._spawner = spawn
    service._connector = connect
    await service.new_session(key=KEY, workspace=tmp_path)
    with pytest.raises(AgentPromptTimeoutError):
        await task

    assert service._live_by_key[KEY] is not old_live
    assert service._live_by_key[KEY].acp_session_id == "replacement"
    assert not new_process.terminated
    assert old_process.terminated


async def test_without_a_timeout_the_prompt_is_not_bounded(tmp_path: Path):
    connection = ScriptedConnection()
    service, _ = await make_started(tmp_path, connection, timeout=None)
    task = asyncio.create_task(service.prompt(key=KEY, text="hi"))
    await asyncio.sleep(TIMEOUT * 3)

    assert not task.done()
    connection.finish.set()
    assert await task is not None


async def test_outer_cancellation_cancels_the_prompt_task(tmp_path: Path):
    connection = ScriptedConnection()
    service, _ = await make_started(tmp_path, connection, timeout=5)
    task = asyncio.create_task(service.prompt(key=KEY, text="hi"))
    await asyncio.sleep(0.05)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not service._live_by_key[KEY].prompt_lock.locked()


async def test_a_failing_prompt_after_the_timeout_still_reports_the_timeout(tmp_path: Path):
    class FailOnCancelConnection(ScriptedConnection):
        async def prompt(self, *, session_id: str, prompt: list):
            await self.finish.wait()
            raise RequestError(-32603, "cancelled badly")

    service, _ = await make_started(tmp_path, FailOnCancelConnection())

    with pytest.raises(AgentPromptTimeoutError) as excinfo:
        await service.prompt(key=KEY, text="hi")

    assert excinfo.value.session_stopped is False


async def test_cancel_that_cannot_be_sent_falls_back_to_teardown(tmp_path: Path):
    class BrokenCancelConnection(ScriptedConnection):
        async def cancel(self, *, session_id: str) -> None:
            raise ConnectionError(session_id)

    service, process = await make_started(tmp_path, BrokenCancelConnection())

    with pytest.raises(AgentPromptTimeoutError) as excinfo:
        await service.prompt(key=KEY, text="hi")

    assert excinfo.value.session_stopped is True
    assert process.terminated


# -- /status snapshot ---------------------------------------------------------------


async def test_session_status_describes_the_live_session_without_leaking_arguments(tmp_path: Path):
    connection = ScriptedConnection()
    service, _ = await make_started(tmp_path, connection, process=FakeProcess(pid=os.getpid()))
    live = service._live_by_key[KEY]
    live.started_at -= 100

    status = service.get_session_status(key=KEY)

    assert isinstance(status, SessionStatus)
    assert status.session_id == live.acp_session_id
    assert status.workspace == live.workspace
    assert status.agent_program == "agent"
    assert status.agent_pid == os.getpid()
    assert status.uptime_seconds is not None
    assert status.uptime_seconds >= 100  # noqa: PLR2004
    assert status.prompt_running is False
    assert status.pending_permission_requests == 0
    assert status.prompt_timeout_seconds == TIMEOUT
    assert status.permission_mode == "approve"
    assert "secret" not in repr(status)
    assert service.get_session_status(key=ConversationKey(2)) is None

    task = asyncio.create_task(service.prompt(key=KEY, text="hi"))
    await asyncio.sleep(0.05)
    assert status_of(service).prompt_running is True
    connection.finish.set()
    await task


async def test_session_status_without_a_pid(tmp_path: Path):
    service, _ = await make_started(tmp_path, FakeConnection(), timeout=None)

    status = service.get_session_status(key=KEY)

    assert status is not None
    assert status.agent_pid is None
    assert status.rss_bytes is None
    assert status.prompt_timeout_seconds is None


@pytest.mark.skipif(not Path("/proc/self/status").exists(), reason="needs procfs")
async def test_read_rss_bytes_of_own_process_on_linux():
    rss = read_rss_bytes(os.getpid())

    assert rss is not None
    assert rss > 0


async def test_read_rss_bytes_degrades_without_procfs(monkeypatch, tmp_path: Path):
    monkeypatch.setattr("telegram_acp_bot.acp.process_info._PROC_ROOT", tmp_path / "no-proc")

    assert read_rss_bytes(os.getpid()) is None
    assert read_rss_bytes(None) is None


async def test_read_rss_bytes_parses_vmrss_and_tolerates_odd_files(monkeypatch, tmp_path: Path):
    monkeypatch.setattr("telegram_acp_bot.acp.process_info._PROC_ROOT", tmp_path)
    (tmp_path / "10").mkdir()
    (tmp_path / "10" / "status").write_text("Name:\tx\nVmRSS:\t   2048 kB\n")
    (tmp_path / "11").mkdir()
    (tmp_path / "11" / "status").write_text("Name:\tkthread\n")
    (tmp_path / "12").mkdir()
    (tmp_path / "12" / "status").write_text("VmRSS:\tlots kB\n")

    assert read_rss_bytes(10) == 2048 * 1024
    assert read_rss_bytes(11) is None
    assert read_rss_bytes(12) is None
