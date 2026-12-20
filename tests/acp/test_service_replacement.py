"""Session replacement: concurrent /new and /resume, failed starts, permission cleanup, stop ordering."""

from __future__ import annotations

# ruff: noqa: F403, F405, I001

from telegram_acp_bot.core.conversation import ConversationKey
from tests.acp.support import *

WAIT_SECONDS = 5


class Agent:
    """One fake agent: a process, a connection and an optional gate that delays its spawn."""

    def __init__(
        self,
        session_id: str,
        connection: FakeConnection | None = None,
        *,
        gated: bool = False,
        process: FakeProcess | None = None,
    ) -> None:
        self.process = process or FakeProcess()
        self.connection = connection or FakeConnection(session_id=session_id)
        self.session_id = session_id
        self.gate = asyncio.Event()
        if not gated:
            self.gate.set()
        self.spawned = asyncio.Event()

    @property
    def shut_down(self) -> bool:
        return self.process.terminated and self.connection.closed


class Fleet:
    """Hands out the given agents in spawn order and records who is still expected to be alive."""

    def __init__(self, *agents: Agent) -> None:
        self.agents = list(agents)
        self._queue = list(agents)
        self._by_stdin: dict[object, Agent] = {agent.process.stdin: agent for agent in agents}

    async def spawn(self, program: str, *args: str, **kwargs) -> FakeProcess:
        del program, args, kwargs
        agent = self._queue.pop(0)
        agent.spawned.set()
        await agent.gate.wait()
        return agent.process

    def connect(self, client, input_stream, output_stream) -> FakeConnection:
        del output_stream
        agent = self._by_stdin[input_stream]
        agent.connection.client = client
        return agent.connection

    def service(self, **kwargs) -> AcpAgentService:
        async def spawn(program: str, *args: str, **spawn_kwargs):
            return await self.spawn(program, *args, **spawn_kwargs)

        def connect(client, input_stream, output_stream):
            return self.connect(client, input_stream, output_stream)

        return AcpAgentService(SessionRegistry(), program="agent", args=[], spawner=spawn, connector=connect, **kwargs)

    def assert_no_leaks(self, service: AcpAgentService) -> None:
        """Every spawned agent is either a live session of the service or fully shut down."""
        live_processes = [live.process for live in service._live_by_key.values()]
        for agent in self.agents:
            if agent.spawned.is_set() and agent.process not in live_processes:
                assert agent.shut_down, agent.session_id
            if agent.process in live_processes:
                assert not agent.process.terminated, agent.session_id
                assert not agent.connection.closed, agent.session_id


class BlockingPromptConnection(FakeConnection):
    """A prompt that stays in flight until the connection is closed, then fails like a dead transport."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.prompt_started = asyncio.Event()
        self._released = asyncio.Event()

    async def prompt(self, *, session_id: str, prompt: list) -> SimpleNamespace:
        del session_id, prompt
        self.prompt_started.set()
        await self._released.wait()
        raise ConnectionError("closed")

    async def close(self) -> None:
        await super().close()
        self._released.set()


async def settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


def add_pending_permission(service: AcpAgentService, *, request_id: str, key: ConversationKey, session_id: str):
    future: asyncio.Future[RequestPermissionResponse] = asyncio.get_running_loop().create_future()
    service._pending_permissions[request_id] = _PendingPermission(
        request_id=request_id,
        key=key,
        acp_session_id=session_id,
        tool_title="run",
        tool_call_id="tc",
        options=(PermissionOption(option_id="ok", name="Allow", kind="allow_once"),),
        future=future,
    )
    return future


async def test_concurrent_new_session_same_chat_leaves_exactly_one_live_process(tmp_path: Path):
    first = Agent("s-first", gated=True)
    second = Agent("s-second")
    fleet = Fleet(first, second)
    service = fleet.service()

    task_first = asyncio.create_task(service.new_session(key=ConversationKey(1), workspace=tmp_path))
    await asyncio.wait_for(first.spawned.wait(), WAIT_SECONDS)
    task_second = asyncio.create_task(service.new_session(key=ConversationKey(1), workspace=tmp_path))
    await settle()
    assert not second.spawned.is_set()  # serialized: the second call waits for the first

    first.gate.set()
    results = await asyncio.wait_for(asyncio.gather(task_first, task_second), WAIT_SECONDS)

    assert results == ["s-first", "s-second"]
    assert first.shut_down
    assert not second.process.terminated
    assert service._live_by_key[ConversationKey(1)].process is second.process
    assert service.get_active_session_context(key=ConversationKey(1)) == ("s-second", tmp_path)
    assert service._key_by_session == {"s-second": ConversationKey(1)}
    fleet.assert_no_leaks(service)

    assert await service.stop(key=ConversationKey(1))
    assert second.shut_down


async def test_concurrent_new_and_load_session_same_chat_leaves_exactly_one_live_process(tmp_path: Path):
    first = Agent("s-new", gated=True)
    second = Agent("s-old")
    fleet = Fleet(first, second)
    service = fleet.service()

    task_new = asyncio.create_task(service.new_session(key=ConversationKey(1), workspace=tmp_path))
    await asyncio.wait_for(first.spawned.wait(), WAIT_SECONDS)
    task_load = asyncio.create_task(
        service.load_session(key=ConversationKey(1), session_id="s-old", workspace=tmp_path)
    )
    await settle()
    first.gate.set()
    await asyncio.wait_for(asyncio.gather(task_new, task_load), WAIT_SECONDS)

    assert first.shut_down
    assert service._live_by_key[ConversationKey(1)].acp_session_id == "s-old"
    assert service.get_active_session_context(key=ConversationKey(1)) == ("s-old", tmp_path)
    fleet.assert_no_leaks(service)
    await service.stop(key=ConversationKey(1))


async def test_slow_new_session_in_one_chat_does_not_block_another_chat(tmp_path: Path):
    slow = Agent("slow", gated=True)
    fast = Agent("fast")
    fleet = Fleet(slow, fast)
    service = fleet.service()

    task_slow = asyncio.create_task(service.new_session(key=ConversationKey(1), workspace=tmp_path))
    await asyncio.wait_for(slow.spawned.wait(), WAIT_SECONDS)

    assert (
        await asyncio.wait_for(service.new_session(key=ConversationKey(2), workspace=tmp_path), WAIT_SECONDS) == "fast"
    )
    slow.gate.set()
    assert await asyncio.wait_for(task_slow, WAIT_SECONDS) == "slow"

    assert set(service._live_by_key) == {ConversationKey(1), ConversationKey(2)}
    fleet.assert_no_leaks(service)
    await service.stop(key=ConversationKey(1))
    await service.stop(key=ConversationKey(2))


async def test_new_session_starts_replacement_before_shutting_down_previous_session(tmp_path: Path):
    old = Agent("s-old")
    new = Agent("s-new", gated=True)
    fleet = Fleet(old, new)
    service = fleet.service()
    await service.new_session(key=ConversationKey(1), workspace=tmp_path)

    task = asyncio.create_task(service.new_session(key=ConversationKey(1), workspace=tmp_path))
    await asyncio.wait_for(new.spawned.wait(), WAIT_SECONDS)

    assert not old.process.terminated  # still live and usable while the replacement starts
    assert service.get_active_session_context(key=ConversationKey(1)) == ("s-old", tmp_path)
    assert (await service.prompt(key=ConversationKey(1), text="hi")) is not None
    assert old.connection.prompt_calls == ["s-old"]

    new.gate.set()
    await asyncio.wait_for(task, WAIT_SECONDS)
    assert old.shut_down
    assert service.get_active_session_context(key=ConversationKey(1)) == ("s-new", tmp_path)
    await service.stop(key=ConversationKey(1))


@pytest.mark.parametrize("failing", ["new", "load", "initialize", "unsupported"])
async def test_failed_replacement_keeps_previous_session_live_and_consistent(tmp_path: Path, failing: str):
    other_workspace = tmp_path / "other"
    old = Agent("s-old")
    broken_connections: dict[str, FakeConnection] = {
        "new": FailingNewSessionConnection(),
        "load": FailingLoadSessionConnection(),
        "initialize": FailingInitializeConnection(),
        "unsupported": FakeConnection(supports_load_session=False),
    }
    broken = Agent("s-broken", broken_connections[failing])
    fleet = Fleet(old, broken)
    state_file = tmp_path / "state.json"
    service = fleet.service(channel_state_file=state_file)
    await service.new_session(key=ConversationKey(1), workspace=tmp_path)
    service._live_by_key[ConversationKey(1)].permission_mode = "approve"
    pending = add_pending_permission(service, request_id="req", key=ConversationKey(1), session_id="s-old")

    with pytest.raises((RequestError, ConnectionError, RuntimeError)):
        if failing == "new":
            await service.new_session(key=ConversationKey(1), workspace=other_workspace)
        else:
            await service.load_session(key=ConversationKey(1), session_id="s-x", workspace=other_workspace)

    assert broken.shut_down
    assert not old.process.terminated
    assert not old.connection.closed
    assert service._live_by_key[ConversationKey(1)].process is old.process
    assert service._live_by_key[ConversationKey(1)].permission_mode == "approve"
    assert service.get_active_session_context(key=ConversationKey(1)) == ("s-old", tmp_path)
    assert service.get_workspace(key=ConversationKey(1)) == tmp_path
    assert service._key_by_session == {"s-old": ConversationKey(1)}
    assert load_session_chat_map(state_file) == {"s-old": 1}
    assert not pending.done()
    assert await service.respond_permission_request(key=ConversationKey(1), request_id="req", action="once")
    assert (await service.prompt(key=ConversationKey(1), text="still works")) is not None
    fleet.assert_no_leaks(service)
    await service.stop(key=ConversationKey(1))


async def test_failed_state_file_write_keeps_previous_session(tmp_path: Path):
    old = Agent("s-old")
    new = Agent("s-new")
    fleet = Fleet(old, new)
    service = fleet.service(channel_state_file=tmp_path / "state.json")
    await service.new_session(key=ConversationKey(1), workspace=tmp_path)

    async def failing_save(**kwargs):
        del kwargs
        raise OSError

    service._save_channel_session_mapping = failing_save
    with pytest.raises(OSError):
        await service.new_session(key=ConversationKey(1), workspace=tmp_path / "other")

    assert new.shut_down
    assert service._live_by_key[ConversationKey(1)].process is old.process
    assert service.get_active_session_context(key=ConversationKey(1)) == ("s-old", tmp_path)
    fleet.assert_no_leaks(service)
    await service.stop(key=ConversationKey(1))


async def test_failed_new_session_without_previous_session_leaves_chat_empty(tmp_path: Path):
    broken = Agent("s-broken", FailingNewSessionConnection())
    fleet = Fleet(broken)
    service = fleet.service()

    with pytest.raises(RequestError):
        await service.new_session(key=ConversationKey(1), workspace=tmp_path)

    assert broken.shut_down
    assert service.get_active_session_context(key=ConversationKey(1)) is None
    assert service.get_workspace(key=ConversationKey(1)) is None
    assert not service._live_by_key


async def test_replacing_session_cancels_pending_permissions_of_that_chat_only(tmp_path: Path):
    old = Agent("s-old")
    new = Agent("s-new")
    fleet = Fleet(old, new)
    service = fleet.service()
    await service.new_session(key=ConversationKey(1), workspace=tmp_path)
    stale = add_pending_permission(service, request_id="stale", key=ConversationKey(1), session_id="s-old")
    other_chat = add_pending_permission(service, request_id="other", key=ConversationKey(2), session_id="s-other")

    await service.new_session(key=ConversationKey(1), workspace=tmp_path)

    assert stale.done()
    assert stale.result().outcome.outcome == "cancelled"
    assert "stale" not in service._pending_permissions
    assert not await service.respond_permission_request(key=ConversationKey(1), request_id="stale", action="once")
    assert not other_chat.done()
    assert "other" in service._pending_permissions
    other_chat.cancel()
    await service.stop(key=ConversationKey(1))


async def test_loading_session_cancels_pending_permissions_of_replaced_session(tmp_path: Path):
    old = Agent("s-old")
    new = Agent("s-new")
    fleet = Fleet(old, new)
    service = fleet.service()
    await service.new_session(key=ConversationKey(1), workspace=tmp_path)
    stale = add_pending_permission(service, request_id="stale", key=ConversationKey(1), session_id="s-old")

    await service.load_session(key=ConversationKey(1), session_id="s-new", workspace=tmp_path)

    assert stale.done()
    assert stale.result().outcome.outcome == "cancelled"
    await service.stop(key=ConversationKey(1))


async def test_loading_the_active_session_again_keeps_its_mappings(tmp_path: Path):
    state_file = tmp_path / "state.json"
    old = Agent("s-same")
    new = Agent("s-same")
    fleet = Fleet(old, new)
    service = fleet.service(channel_state_file=state_file)
    await service.new_session(key=ConversationKey(1), workspace=tmp_path)

    await service.load_session(key=ConversationKey(1), session_id="s-same", workspace=tmp_path)

    assert old.shut_down
    assert service._key_by_session == {"s-same": ConversationKey(1)}
    assert load_session_chat_map(state_file) == {"s-same": 1}
    assert load_last_session_id(state_file) == "s-same"
    await service.stop(key=ConversationKey(1))


async def test_replacement_drops_state_file_mapping_of_previous_session(tmp_path: Path):
    state_file = tmp_path / "state.json"
    fleet = Fleet(Agent("s-old"), Agent("s-new"))
    service = fleet.service(channel_state_file=state_file)
    await service.new_session(key=ConversationKey(1), workspace=tmp_path)

    await service.new_session(key=ConversationKey(1), workspace=tmp_path)

    assert load_session_chat_map(state_file) == {"s-new": 1}
    assert load_last_session_id(state_file) == "s-new"
    await service.stop(key=ConversationKey(1))


async def test_replacement_with_prompt_in_flight_aborts_that_prompt_and_installs_new_session(tmp_path: Path):
    blocking = BlockingPromptConnection(session_id="s-old")
    old = Agent("s-old", blocking)
    new = Agent("s-new")
    fleet = Fleet(old, new)
    service = fleet.service()
    await service.new_session(key=ConversationKey(1), workspace=tmp_path)

    prompt_task = asyncio.create_task(service.prompt(key=ConversationKey(1), text="long"))
    await asyncio.wait_for(blocking.prompt_started.wait(), WAIT_SECONDS)

    assert (
        await asyncio.wait_for(service.new_session(key=ConversationKey(1), workspace=tmp_path), WAIT_SECONDS) == "s-new"
    )
    with pytest.raises(ConnectionError):
        await asyncio.wait_for(prompt_task, WAIT_SECONDS)

    assert old.shut_down
    assert service._live_by_key[ConversationKey(1)].process is new.process
    assert (await service.prompt(key=ConversationKey(1), text="next")) is not None
    await service.stop(key=ConversationKey(1))


async def test_stop_during_slow_new_session_waits_and_then_stops_the_new_session(tmp_path: Path):
    old = Agent("s-old")
    new = Agent("s-new", gated=True)
    fleet = Fleet(old, new)
    service = fleet.service()
    await service.new_session(key=ConversationKey(1), workspace=tmp_path)

    new_task = asyncio.create_task(service.new_session(key=ConversationKey(1), workspace=tmp_path))
    await asyncio.wait_for(new.spawned.wait(), WAIT_SECONDS)
    stop_task = asyncio.create_task(service.stop(key=ConversationKey(1)))
    await settle()
    assert not stop_task.done()
    assert not old.process.terminated

    new.gate.set()
    assert await asyncio.wait_for(new_task, WAIT_SECONDS) == "s-new"
    assert await asyncio.wait_for(stop_task, WAIT_SECONDS) is True

    assert old.shut_down
    assert new.shut_down
    assert not service._live_by_key
    assert service.get_active_session_context(key=ConversationKey(1)) is None
    assert not service._key_by_session


async def test_concurrent_stops_stop_the_session_once(tmp_path: Path):
    agent = Agent("s-one")
    fleet = Fleet(agent)
    service = fleet.service()
    await service.new_session(key=ConversationKey(1), workspace=tmp_path)

    results = await asyncio.wait_for(
        asyncio.gather(service.stop(key=ConversationKey(1)), service.clear(key=ConversationKey(1))),
        WAIT_SECONDS,
    )

    assert sorted(results) == [False, True]
    assert agent.shut_down


async def test_cancelled_waiter_does_not_wedge_the_chat_lock(tmp_path: Path):
    first = Agent("s-first", gated=True)
    second = Agent("s-second")
    fleet = Fleet(first, second)
    service = fleet.service()

    task_first = asyncio.create_task(service.new_session(key=ConversationKey(1), workspace=tmp_path))
    await asyncio.wait_for(first.spawned.wait(), WAIT_SECONDS)
    waiter = asyncio.create_task(service.new_session(key=ConversationKey(1), workspace=tmp_path))
    await settle()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter

    first.gate.set()
    await asyncio.wait_for(task_first, WAIT_SECONDS)
    assert (
        await asyncio.wait_for(service.new_session(key=ConversationKey(1), workspace=tmp_path), WAIT_SECONDS)
        == "s-second"
    )
    assert first.shut_down
    await service.stop(key=ConversationKey(1))


async def test_cancelling_replacement_during_start_keeps_previous_session(tmp_path: Path):
    old = Agent("s-old")
    new = Agent("s-new", gated=True)
    fleet = Fleet(old, new)
    service = fleet.service()
    await service.new_session(key=ConversationKey(1), workspace=tmp_path)

    task = asyncio.create_task(service.new_session(key=ConversationKey(1), workspace=tmp_path))
    await asyncio.wait_for(new.spawned.wait(), WAIT_SECONDS)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert service._live_by_key[ConversationKey(1)].process is old.process
    assert not old.process.terminated
    assert (await asyncio.wait_for(service.stop(key=ConversationKey(1)), WAIT_SECONDS)) is True


async def test_listing_sessions_is_not_blocked_by_a_slow_replacement(tmp_path: Path):
    old = Agent("s-old")
    new = Agent("s-new", gated=True)
    fleet = Fleet(old, new)
    service = fleet.service()
    await service.new_session(key=ConversationKey(1), workspace=tmp_path)
    task = asyncio.create_task(service.new_session(key=ConversationKey(1), workspace=tmp_path))
    await asyncio.wait_for(new.spawned.wait(), WAIT_SECONDS)

    assert await asyncio.wait_for(service.list_resumable_sessions(key=ConversationKey(1)), WAIT_SECONDS) == ()

    new.gate.set()
    await asyncio.wait_for(task, WAIT_SECONDS)
    await service.stop(key=ConversationKey(1))


async def test_failure_shutting_down_replaced_session_does_not_fail_the_replacement(tmp_path: Path, caplog):
    old = Agent("s-old", process=FakeProcess(raise_on_terminate=True))
    new = Agent("s-new")
    fleet = Fleet(old, new)
    service = fleet.service()
    await service.new_session(key=ConversationKey(1), workspace=tmp_path)

    with caplog.at_level("ERROR"):
        assert await service.new_session(key=ConversationKey(1), workspace=tmp_path) == "s-new"

    assert service._live_by_key[ConversationKey(1)].process is new.process
    assert service.get_active_session_context(key=ConversationKey(1)) == ("s-new", tmp_path)
    assert "Failed to shut down replaced ACP session" in caplog.text
    await service.stop(key=ConversationKey(1))


async def test_failure_dropping_state_of_replaced_session_does_not_fail_the_replacement(tmp_path: Path, caplog):
    fleet = Fleet(Agent("s-old"), Agent("s-new"))
    service = fleet.service(channel_state_file=tmp_path / "state.json")
    await service.new_session(key=ConversationKey(1), workspace=tmp_path)

    async def failing_drop(**kwargs):
        del kwargs
        raise OSError

    service._drop_channel_session_mapping = failing_drop
    with caplog.at_level("ERROR"):
        assert await service.new_session(key=ConversationKey(1), workspace=tmp_path) == "s-new"

    assert service.get_active_session_context(key=ConversationKey(1)) == ("s-new", tmp_path)
    assert "Failed to drop state of replaced ACP session" in caplog.text
    del service._drop_channel_session_mapping
    await service.stop(key=ConversationKey(1))


async def test_stop_clears_registry_even_if_shutdown_fails(tmp_path: Path):
    agent = Agent("s-one", process=FakeProcess(raise_on_terminate=True))
    fleet = Fleet(agent)
    service = fleet.service()
    await service.new_session(key=ConversationKey(1), workspace=tmp_path)

    with pytest.raises(OSError):
        await service.stop(key=ConversationKey(1))

    assert not service._live_by_key
    assert service.get_active_session_context(key=ConversationKey(1)) is None
    assert not service._key_by_session
