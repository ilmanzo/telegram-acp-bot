from __future__ import annotations

# ruff: noqa: F403, F405, I001

import errno
import os
import signal

from acp.core import ClientSideConnection

from telegram_acp_bot.core.conversation import ConversationKey
from tests.acp.support import *


def make_service(process: FakeProcess, connection: FakeConnection, **kwargs) -> AcpAgentService:
    async def fake_spawn(program: str, *args: str, **spawn_kwargs):
        del program, args, spawn_kwargs
        return process

    def fake_connect(client, input_stream, output_stream):
        del input_stream, output_stream
        connection.client = client
        return connection

    return AcpAgentService(
        SessionRegistry(),
        program="agent",
        args=[],
        spawner=fake_spawn,
        connector=fake_connect,
        **kwargs,
    )


async def test_new_session_shuts_down_process_when_initialize_fails(tmp_path: Path):
    process = FakeProcess()
    connection = FailingInitializeConnection()
    service = make_service(process, connection)

    with pytest.raises(ConnectionError):
        await service.new_session(key=ConversationKey(1), workspace=tmp_path)

    assert process.terminated
    assert connection.closed


async def test_new_session_shuts_down_process_when_session_new_fails(tmp_path: Path):
    process = FakeProcess()
    connection = FailingNewSessionConnection()
    service = make_service(process, connection)

    with pytest.raises(RequestError):
        await service.new_session(key=ConversationKey(1), workspace=tmp_path)

    assert process.terminated
    assert connection.closed
    assert service.supports_session_loading(key=ConversationKey(1)) is None


async def test_load_session_shuts_down_process_when_session_load_fails(tmp_path: Path):
    process = FakeProcess()
    connection = FailingLoadSessionConnection()
    service = make_service(process, connection)

    with pytest.raises(RequestError):
        await service.load_session(key=ConversationKey(1), session_id="unknown", workspace=tmp_path)

    assert process.terminated
    assert connection.closed


async def test_load_session_unsupported_shuts_down_process_and_closes_connection(tmp_path: Path):
    process = FakeProcess()
    connection = FakeConnection(supports_load_session=False)
    service = make_service(process, connection)

    with pytest.raises(RuntimeError, match="does not support"):
        await service.load_session(key=ConversationKey(1), session_id="x", workspace=tmp_path)

    assert process.terminated
    assert connection.closed


async def test_new_session_shuts_down_process_when_state_file_cannot_be_written(tmp_path: Path):
    process = FakeProcess()
    connection = FakeConnection()
    service = make_service(process, connection, channel_state_file=tmp_path / "state.json")

    async def failing_save(**kwargs):
        del kwargs
        raise OSError(errno.ENOSPC, "disk full")

    service._save_channel_session_mapping = failing_save
    with pytest.raises(OSError, match="disk full"):
        await service.new_session(key=ConversationKey(1), workspace=tmp_path)

    assert process.terminated
    assert connection.closed
    assert service.supports_session_loading(key=ConversationKey(1)) is None


async def test_new_session_shuts_down_process_when_cancelled_during_handshake(tmp_path: Path):
    process = FakeProcess()
    connection = HangingInitializeConnection()
    service = make_service(process, connection)

    task = asyncio.create_task(service.new_session(key=ConversationKey(1), workspace=tmp_path))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert process.terminated


async def test_missing_pipes_shuts_down_process(tmp_path: Path):
    process = FakeProcess(with_pipes=False)
    service = make_service(process, FakeConnection())

    with pytest.raises(RuntimeError):
        await service.new_session(key=ConversationKey(1), workspace=tmp_path)

    assert process.terminated


async def test_connector_failure_shuts_down_process(tmp_path: Path):
    process = FakeProcess()

    async def fake_spawn(program: str, *args: str, **kwargs):
        del program, args, kwargs
        return process

    def failing_connect(client, input_stream, output_stream):
        del client, input_stream, output_stream
        raise TypeError

    service = AcpAgentService(
        SessionRegistry(), program="agent", args=[], spawner=fake_spawn, connector=failing_connect
    )
    with pytest.raises(TypeError):
        await service.new_session(key=ConversationKey(1), workspace=tmp_path)

    assert process.terminated


async def test_stop_closes_connection_before_killing_process(tmp_path: Path):
    process = FakeProcess()
    connection = FakeConnection()
    service = make_service(process, connection)
    await service.new_session(key=ConversationKey(1), workspace=tmp_path)
    assert not connection.closed

    assert await service.stop(key=ConversationKey(1))

    assert connection.closed
    assert process.terminated


async def test_replacing_session_closes_previous_connection(tmp_path: Path):
    connections = [FakeConnection(session_id="s1"), FakeConnection(session_id="s2")]
    processes = [FakeProcess(), FakeProcess()]
    spawned: list[FakeProcess] = []

    async def fake_spawn(program: str, *args: str, **kwargs):
        del program, args, kwargs
        process = processes[len(spawned)]
        spawned.append(process)
        return process

    def fake_connect(client, input_stream, output_stream):
        del input_stream, output_stream
        connection = connections[len(spawned) - 1]
        connection.client = client
        return connection

    service = AcpAgentService(SessionRegistry(), program="agent", args=[], spawner=fake_spawn, connector=fake_connect)
    await service.new_session(key=ConversationKey(1), workspace=tmp_path)
    await service.new_session(key=ConversationKey(1), workspace=tmp_path)

    assert connections[0].closed
    assert processes[0].terminated
    assert not connections[1].closed


async def test_list_resumable_sessions_closes_temporary_connection(tmp_path: Path):
    process = FakeProcess()
    connection = FakeConnection(supports_session_list=True)
    service = make_service(process, connection)

    await service.list_resumable_sessions(key=ConversationKey(1), workspace=tmp_path)

    assert connection.closed
    assert process.terminated


async def test_shutdown_ignores_connection_close_errors():
    service = AcpAgentService(SessionRegistry(), program="agent", args=[])
    process = FakeProcess()
    connection = FailingCloseConnection()

    await service._shutdown(process, cast(ClientSideConnection, connection))

    assert process.terminated


async def test_shutdown_bounds_a_hanging_connection_close(monkeypatch):
    monkeypatch.setattr("telegram_acp_bot.acp.service.PROCESS_SHUTDOWN_TIMEOUT_SECONDS", 0.01)
    service = AcpAgentService(SessionRegistry(), program="agent", args=[])
    process = FakeProcess()

    await service._shutdown(process, cast(ClientSideConnection, HangingCloseConnection()))

    assert process.terminated


async def test_shutdown_signals_group_even_when_leader_already_exited(monkeypatch):
    service = AcpAgentService(SessionRegistry(), program="agent", args=[])
    process = FakeProcess(pid=4321)
    process.returncode = 0
    signalled: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: signalled.append((pgid, sig)))

    await service._shutdown(process)

    assert signalled == [(4321, signal.SIGKILL)]
    assert not process.terminated
    assert not process.killed


async def test_shutdown_ignores_missing_group_when_leader_already_exited(monkeypatch):
    service = AcpAgentService(SessionRegistry(), program="agent", args=[])
    process = FakeProcess(pid=4321)
    process.returncode = 0

    def missing_group(pgid: int, sig: int) -> None:
        del pgid, sig
        raise ProcessLookupError

    monkeypatch.setattr(os, "killpg", missing_group)

    await service._shutdown(process)

    assert not process.killed


async def test_shutdown_logs_unexpected_group_error_when_leader_already_exited(monkeypatch, caplog):
    service = AcpAgentService(SessionRegistry(), program="agent", args=[])
    process = FakeProcess(pid=4321)
    process.returncode = 0

    def denied(pgid: int, sig: int) -> None:
        del pgid, sig
        raise PermissionError(errno.EPERM, "operation not permitted")

    monkeypatch.setattr(os, "killpg", denied)

    with caplog.at_level(logging.WARNING):
        await service._shutdown(process)

    assert "Could not signal ACP process group" in caplog.text
    assert not process.killed


async def test_shutdown_uses_pid_as_pgid_without_getpgid(monkeypatch):
    service = AcpAgentService(SessionRegistry(), program="agent", args=[])
    process = FakeProcess(pid=777)
    signalled: list[tuple[int, int]] = []

    def forbidden_getpgid(pid: int) -> int:
        raise AssertionError(pid)

    monkeypatch.setattr(os, "getpgid", forbidden_getpgid)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: signalled.append((pgid, sig)))

    await service._shutdown(process)

    assert [pgid for pgid, _ in signalled] == [777, 777]


async def test_send_signal_to_process_cases():
    from telegram_acp_bot.acp.service import _send_signal_to_process

    # 1. Process with send_signal that succeeds
    signals_sent = []
    class SendingProcess:
        def send_signal(self, sig):
            signals_sent.append(sig)
    _send_signal_to_process(SendingProcess(), signal.SIGINT)
    assert signals_sent == [signal.SIGINT]

    # 2. Process with send_signal that raises missing process error (ignored)
    class VanishedProcess:
        def send_signal(self, sig):
            raise ProcessLookupError(errno.ESRCH, "No such process")
    _send_signal_to_process(VanishedProcess(), signal.SIGINT)

    # 3. Process with send_signal that raises unexpected error (propagated)
    class ErrorProcess:
        def send_signal(self, sig):
            raise PermissionError(errno.EPERM, "denied")
    with pytest.raises(PermissionError):
        _send_signal_to_process(ErrorProcess(), signal.SIGINT)

    # 4. Process without send_signal, SIGKILL
    proc_kill = FakeProcess()
    _send_signal_to_process(proc_kill, signal.SIGKILL)
    assert proc_kill.killed

    # 5. Process without send_signal, other signal
    proc_term = FakeProcess()
    _send_signal_to_process(proc_term, signal.SIGINT)
    assert proc_term.terminated


async def test_signal_group_without_killpg(monkeypatch):
    monkeypatch.delattr(os, "killpg", raising=False)
    signals = []
    class SignalProcess:
        pid = 123
        returncode = None
        def send_signal(self, sig):
            signals.append(sig)

    AcpAgentService._signal_group(SignalProcess(), sig=signal.SIGINT)
    assert signals == [signal.SIGINT]


async def test_service_abort_signals_and_cancels(tmp_path: Path):
    process = FakeProcess(pid=999)
    connection = FakeConnection(session_id="s-abort")
    service = make_service(process, connection)

    assert await service.abort(key=ConversationKey(1)) is False

    await service.new_session(key=ConversationKey(1), workspace=tmp_path)
    assert await service.abort(key=ConversationKey(1)) is True
    assert connection.prompt_calls[-1] == "cancel:s-abort"
    # Verify registry is preserved
    assert service.get_workspace(key=ConversationKey(1)) == tmp_path
