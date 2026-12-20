"""`/status` and the prompt timeout notice, as seen from the Telegram bridge."""

from __future__ import annotations

# ruff: noqa: F403, F405, I001

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from telegram_acp_bot.acp.models import AgentPromptTimeoutError, SessionStatus
from telegram_acp_bot.scheduled_tasks import ScheduledTaskStore
from telegram_acp_bot.telegram.constants import BOT_COMMANDS
from tests.telegram.support import *

GROUP_ID = -1001234
TOPIC = ConversationKey(GROUP_ID, 7)
TIMEOUT_SECONDS = 90.0


class StatusService(EchoAgentService):
    """Echo service whose status carries process facts like the ACP service's."""

    def get_session_status(self, *, key: ConversationKey) -> SessionStatus | None:
        status = super().get_session_status(key=key)
        if status is None:
            return None
        return replace(
            status,
            agent_program="codex-acp",
            agent_pid=4242,
            uptime_seconds=3_725,
            rss_bytes=150 * 1024 * 1024,
            prompt_running=True,
            pending_permission_requests=2,
            prompt_timeout_seconds=TIMEOUT_SECONDS,
        )


def group_update(thread_id: int | None = None, *, user_id: int = 1):
    return make_update(chat_id=GROUP_ID, thread_id=thread_id, chat_type="supergroup", user_id=user_id, text="/status")


async def test_status_without_session_is_friendly():
    bridge = make_bridge()
    update = make_update()

    await bridge.status(update, make_context())

    assert update.message.replies == ["No active session. Use /new first."]


async def test_status_reports_runtime_facts_of_the_topic_session(tmp_path: Path):
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    for thread_id in (7, 7, 8):
        store.create_task(
            chat_id=GROUP_ID,
            message_thread_id=thread_id,
            anchor_message_id=1,
            mode="notify",
            notify_text="x",
            run_at=datetime.now(UTC) + timedelta(hours=1),
        )
    service = StatusService(SessionRegistry())
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=service,
        scheduled_task_store=store,
    )
    await service.new_session(key=TOPIC, workspace=tmp_path)
    bridge._prompt_queue.pending_by_key[TOPIC] = object()  # ty: ignore[invalid-assignment]
    update = group_update(7)

    await bridge.status(update, make_context())

    [text] = update.message.replies
    assert f"Workspace: {tmp_path}" in text
    assert "Agent: codex-acp (PID 4242)" in text
    assert "Uptime: 1h 2m 5s" in text
    assert "Memory (RSS): 150.0 MiB" in text
    assert "Prompt: running" in text
    assert "Queued prompts: 1/1" in text
    assert "Scheduled tasks: 2" in text
    assert "Prompt timeout: 90s without agent activity" in text
    assert "Permission mode: approve" in text
    assert "Pending permission requests: 2" in text

    other_topic = group_update(8)
    await bridge.status(other_topic, make_context())
    assert other_topic.message.replies == ["No active session. Use /new first."]


async def test_status_degrades_when_nothing_is_known(tmp_path: Path):
    bridge = make_bridge()
    update = make_update()
    await bridge._agent_service.new_session(key=TEST_KEY, workspace=tmp_path)

    await bridge.status(update, make_context())

    [text] = update.message.replies
    assert "Agent: n/a" in text
    assert "Uptime: n/a" in text
    assert "Memory (RSS): n/a" in text
    assert "Prompt: idle" in text
    assert "Queued prompts: 0/1" in text
    assert "Scheduled tasks: n/a" in text
    assert "Prompt timeout: off" in text
    assert "Pending permission" not in text


async def test_status_requires_access():
    bridge = make_bridge(allowed_ids={42})
    update = make_update(user_id=7)

    await bridge.status(update, make_context())

    assert update.message.replies == ["Access denied for this bot."]


async def test_status_is_a_registered_command():
    assert "status" in dict(BOT_COMMANDS)


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(None, "n/a"), (0, "0s"), (59.9, "59s"), (61, "1m 1s"), (3_600, "1h 0m 0s"), (90_061, "1d 1h 1m 1s")],
)
async def test_format_duration(seconds, expected):
    assert TelegramBridge._format_duration(seconds) == expected


class TimeoutThenOkService(EchoAgentService):
    """First prompt hangs until released and then times out; the next one answers."""

    def __init__(self, *, session_stopped: bool) -> None:
        super().__init__(SessionRegistry())
        self.session_stopped = session_stopped
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.prompts: list[str] = []

    async def prompt(self, *, key: ConversationKey, text: str, images=(), files=()) -> AgentReply | None:
        self.prompts.append(text)
        if len(self.prompts) > 1:
            return AgentReply(text=f"done:{text}")
        self.started.set()
        await self.release.wait()
        if self.session_stopped:
            self._registry.clear(key)
        raise AgentPromptTimeoutError(TIMEOUT_SECONDS, session_stopped=self.session_stopped)


@pytest.mark.parametrize("session_stopped", [False, True])
async def test_prompt_timeout_is_reported_and_the_queued_prompt_still_runs(session_stopped):
    service = TimeoutThenOkService(session_stopped=session_stopped)
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."), agent_service=service
    )
    bot = DummyBot()
    bridge._app = cast(Application, SimpleNamespace(bot=bot))
    await service.new_session(key=TEST_KEY, workspace=Path("."))
    first = make_update(chat_id=TEST_CHAT_ID, text="first", message_id=11)
    second = make_update(chat_id=TEST_CHAT_ID, text="second", message_id=12)
    context = make_context(application=SimpleNamespace(bot=bot))

    task = asyncio.create_task(bridge.on_message(first, context))
    await service.started.wait()
    await bridge.on_message(second, context)
    service.release.set()
    await task
    await asyncio.gather(*bridge._prompt_queue.drain_tasks)

    assert service.prompts == ["first", "second"]
    [notice] = first.message.replies
    assert "no activity for 90s" in notice
    assert ("/new or /resume" in notice) is session_stopped
    assert not bridge._prompt_queue.lock(TEST_KEY).locked()
