"""Forum topics in the MCP state file and tools."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest

from telegram_acp_bot.mcp.context import RequestContext, resolve_request_context
from telegram_acp_bot.mcp.state import (
    load_session_chat_map,
    load_session_thread_map,
    save_last_session_id,
    save_prompt_message_id,
)
from telegram_acp_bot.mcp.tools.attachments import telegram_send_attachment
from telegram_acp_bot.mcp.tools.scheduling import schedule_task
from telegram_acp_bot.scheduled_tasks import ScheduledTaskStore
from tests.mcp.support import (
    ACP_SCHEDULED_TASKS_DB_ENV,
    STATE_FILE_ENV,
    TOKEN_ENV,
    save_session_chat_map,
)

CHAT_ID = -100123
THREAD_ID = 7


def test_state_file_without_threads_key_still_loads(tmp_path: Path):
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"sessions": {"s1": 123}, "last_session_id": "s1"}), encoding="utf-8")

    assert load_session_chat_map(state_file) == {"s1": 123}
    assert load_session_thread_map(state_file) == {}


def test_threads_are_saved_with_the_sessions_and_pruned_with_them(tmp_path: Path):
    state_file = tmp_path / "state.json"

    save_session_chat_map(state_file, {"s1": CHAT_ID, "s2": CHAT_ID}, {"s1": THREAD_ID})
    assert load_session_thread_map(state_file) == {"s1": THREAD_ID}

    save_session_chat_map(state_file, {"s2": CHAT_ID})

    assert load_session_thread_map(state_file) == {}
    assert "threads" not in json.loads(state_file.read_text(encoding="utf-8"))


def test_threads_survive_unrelated_state_updates(tmp_path: Path):
    state_file = tmp_path / "state.json"
    save_session_chat_map(state_file, {"s1": CHAT_ID}, {"s1": THREAD_ID})

    save_last_session_id(state_file, "s1")
    save_prompt_message_id(state_file, "s1", 42)
    save_session_chat_map(state_file, {"s1": CHAT_ID})

    assert load_session_thread_map(state_file) == {"s1": THREAD_ID}


def test_malformed_threads_are_ignored(tmp_path: Path):
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"sessions": {"s1": 1}, "threads": {"s1": "x", "s2": 3}}), encoding="utf-8")

    assert load_session_thread_map(state_file) == {"s2": 3}


def test_request_context_includes_the_topic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state_file = tmp_path / "state.json"
    save_session_chat_map(state_file, {"s1": CHAT_ID, "s2": CHAT_ID}, {"s1": THREAD_ID})
    monkeypatch.setenv(TOKEN_ENV, "TOKEN")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))

    topic = resolve_request_context(session_id="s1")
    general = resolve_request_context(session_id="s2")

    assert topic == RequestContext(
        token="TOKEN", chat_id=CHAT_ID, session_id="s1", prompt_message_id=None, thread_id=THREAD_ID
    )
    assert isinstance(general, RequestContext)
    assert general.thread_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("thread_id", "expected"), [(THREAD_ID, {"message_thread_id": THREAD_ID}), (None, {})])
async def test_send_attachment_goes_to_the_topic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker, thread_id: int | None, expected: dict[str, int]
):
    state_file = tmp_path / "state.json"
    save_session_chat_map(state_file, {"s1": CHAT_ID}, None if thread_id is None else {"s1": thread_id})
    monkeypatch.setenv(TOKEN_ENV, "TOKEN")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))
    bot = mocker.AsyncMock()
    mocker.patch("telegram_acp_bot.mcp.tools.attachments.Bot", return_value=bot)
    payload = base64.b64encode(b"x").decode("ascii")

    await telegram_send_attachment(data_base64=payload, name="a.bin")
    await telegram_send_attachment(data_base64=payload, name="a.png", mime_type="image/png")

    document = bot.send_document.await_args.kwargs
    photo = bot.send_photo.await_args.kwargs
    assert {k: v for k, v in document.items() if k == "message_thread_id"} == expected
    assert {k: v for k, v in photo.items() if k == "message_thread_id"} == expected
    assert document["chat_id"] == photo["chat_id"] == CHAT_ID


@pytest.mark.asyncio
async def test_schedule_task_from_a_topic_is_stored_with_its_topic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state_file = tmp_path / "state.json"
    scheduled_db = tmp_path / "scheduled.sqlite3"
    save_session_chat_map(state_file, {"s1": CHAT_ID}, {"s1": THREAD_ID})
    monkeypatch.setenv(TOKEN_ENV, "TOKEN")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))
    monkeypatch.setenv(ACP_SCHEDULED_TASKS_DB_ENV, str(scheduled_db))

    result = await schedule_task(
        run_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(), mode="notify", notify_text="ping"
    )

    task = ScheduledTaskStore(scheduled_db).get_task(cast(str, result["task_id"]))
    assert task is not None
    assert (task.chat_id, task.message_thread_id) == (CHAT_ID, THREAD_ID)
