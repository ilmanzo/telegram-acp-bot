"""Forum topics in the scheduled-task store: schema migration and per-topic scoping."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from telegram_acp_bot.scheduled_tasks import ScheduledTaskRejectedError, ScheduledTaskStore
from telegram_acp_bot.scheduled_tasks.store import SCHEMA_VERSION

CHAT_ID = -100123
ANCHOR_FIRST = 9
ANCHOR_SECOND = 10
TOPIC_A = 7
TOPIC_B = 8

LEGACY_SCHEMA = """
CREATE TABLE scheduled_tasks (
    id TEXT PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    session_id TEXT,
    anchor_message_id INTEGER,
    mode TEXT NOT NULL,
    prompt_text TEXT,
    notify_text TEXT,
    run_at TEXT NOT NULL,
    status TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    claimed_at TEXT,
    started_at TEXT,
    finished_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""


@pytest.fixture
def store(tmp_path: Path) -> ScheduledTaskStore:
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3", max_tasks_per_chat=3)
    store.initialize()
    return store


def stored(store: ScheduledTaskStore, task_id: str):
    task = store.get_task(task_id)
    assert task is not None
    return task


def add(store: ScheduledTaskStore, thread_id: int | None, *, anchor: int | None = 1, **kwargs):
    return store.create_task(
        chat_id=CHAT_ID,
        message_thread_id=thread_id,
        anchor_message_id=anchor,
        mode="notify",
        notify_text="x",
        run_at=datetime.now(UTC) + timedelta(hours=1),
        **kwargs,
    )


def test_database_created_before_topics_is_migrated_in_place(tmp_path: Path):
    path = tmp_path / "legacy.sqlite3"
    now = datetime.now(UTC).isoformat()
    with sqlite3.connect(path) as connection:
        connection.execute(LEGACY_SCHEMA)
        connection.execute(
            "INSERT INTO scheduled_tasks (id, chat_id, anchor_message_id, mode, notify_text, run_at, status,"
            " attempt_count, created_at, updated_at) VALUES ('old', ?, 5, 'notify', 'x', ?, 'pending', 0, ?, ?)",
            (CHAT_ID, now, now, now),
        )
        connection.execute("PRAGMA user_version = 1")
    store = ScheduledTaskStore(path)

    store.initialize()
    store.initialize()

    old = store.get_task("old")
    assert old is not None
    assert (old.chat_id, old.message_thread_id, old.anchor_message_id) == (CHAT_ID, None, 5)
    assert add(store, TOPIC_A).message_thread_id == TOPIC_A
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_tasks_are_listed_and_cancelled_per_topic(store: ScheduledTaskStore):
    general = add(store, None)
    topic_a = add(store, TOPIC_A)
    topic_b = add(store, TOPIC_B)

    assert [t.id for t in store.list_tasks_for_chat(chat_id=CHAT_ID)] == [general.id]
    assert [t.id for t in store.list_tasks_for_chat(chat_id=CHAT_ID, message_thread_id=TOPIC_A)] == [topic_a.id]
    assert topic_a.key.thread_id == TOPIC_A

    assert not store.cancel_task(chat_id=CHAT_ID, message_thread_id=TOPIC_B, task_id=topic_a.id)
    assert not store.cancel_task(chat_id=CHAT_ID, task_id=topic_a.id)
    assert store.cancel_task(chat_id=CHAT_ID, message_thread_id=TOPIC_A, task_id=topic_a.id)

    assert store.cancel_pending_tasks_for_chat(chat_id=CHAT_ID, message_thread_id=TOPIC_A) == 0
    assert store.cancel_pending_tasks_for_chat(chat_id=CHAT_ID, message_thread_id=TOPIC_B) == 1
    assert stored(store, topic_b.id).status == "cancelled"
    assert stored(store, general.id).status == "pending"


def test_the_task_cap_is_shared_by_all_topics_of_a_chat(store: ScheduledTaskStore):
    add(store, None)
    add(store, TOPIC_A)
    add(store, TOPIC_B)

    with pytest.raises(ScheduledTaskRejectedError, match="limit 3"):
        add(store, TOPIC_A)


def test_unanchored_tasks_are_bound_within_their_topic(store: ScheduledTaskStore):
    in_a = add(store, TOPIC_A, anchor=None, session_id="s-a")
    in_b = add(store, TOPIC_B, anchor=None, session_id="s-a")
    no_session = add(store, TOPIC_A, anchor=None)

    assert (
        store.bind_unanchored_tasks(
            chat_id=CHAT_ID, message_thread_id=TOPIC_A, session_id="s-a", anchor_message_id=ANCHOR_FIRST
        )
        == 1
    )
    assert (
        store.bind_unanchored_tasks(
            chat_id=CHAT_ID, message_thread_id=TOPIC_A, session_id=None, anchor_message_id=ANCHOR_SECOND
        )
        == 1
    )
    assert (
        store.bind_unanchored_tasks(chat_id=CHAT_ID, message_thread_id=None, session_id="s-a", anchor_message_id=11)
        == 0
    )
    assert stored(store, in_a.id).anchor_message_id == ANCHOR_FIRST
    assert stored(store, no_session.id).anchor_message_id == ANCHOR_SECOND
    assert stored(store, in_b.id).anchor_message_id is None


def test_a_running_prompt_blocks_agent_prompts_only_in_its_own_topic(store: ScheduledTaskStore):
    running = store.create_task(
        chat_id=CHAT_ID,
        message_thread_id=TOPIC_A,
        anchor_message_id=1,
        mode="prompt_agent",
        prompt_text="p",
        run_at=datetime.now(UTC),
    )
    store.claim_due_tasks(now=datetime.now(UTC) + timedelta(seconds=1))
    assert stored(store, running.id).status == "running"

    def agent_prompt(thread_id: int | None):
        return store.create_task(
            chat_id=CHAT_ID,
            message_thread_id=thread_id,
            mode="prompt_agent",
            prompt_text="again",
            run_at=datetime.now(UTC) + timedelta(hours=1),
            from_agent=True,
        )

    with pytest.raises(ScheduledTaskRejectedError, match="running in this conversation"):
        agent_prompt(TOPIC_A)
    assert agent_prompt(TOPIC_B).message_thread_id == TOPIC_B


def test_count_tasks_is_per_conversation_and_status(store: ScheduledTaskStore):
    first, second = add(store, 7), add(store, 7)
    add(store, None)
    store.mark_done(first.id)

    assert store.count_tasks_for_chat(chat_id=CHAT_ID, message_thread_id=7) == 1
    assert store.count_tasks_for_chat(chat_id=CHAT_ID, message_thread_id=7, statuses=("done",)) == 1
    assert store.count_tasks_for_chat(chat_id=CHAT_ID, message_thread_id=7, statuses=()) == 0
    assert store.count_tasks_for_chat(chat_id=CHAT_ID) == 1
    assert store.count_tasks_for_chat(chat_id=CHAT_ID, message_thread_id=8) == 0
    assert second.id != first.id
