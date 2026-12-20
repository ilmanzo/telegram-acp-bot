"""Scheduling limits enforced by the store: per-chat cap, text length, recursion guard, past `run_at`."""

from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from telegram_acp_bot.scheduled_tasks import (
    DEFAULT_MAX_SCHEDULED_TASKS_PER_CHAT,
    MAX_TASK_TEXT_LENGTH,
    ScheduledTask,
    ScheduledTaskMode,
    ScheduledTaskRejectedError,
    ScheduledTaskStore,
)
from telegram_acp_bot.scheduled_tasks.models import RUN_AT_PAST_TOLERANCE
from telegram_acp_bot.scheduled_tasks.store import ensure_run_at_not_in_past

CHAT_ID = 1001
OTHER_CHAT_ID = 1002
LIMIT = 3
CONCURRENT_LIMIT = 5
CONCURRENT_ATTEMPTS = 24
PROCESS_WORKERS = 6


def make_store(tmp_path: Path, *, limit: int = LIMIT) -> ScheduledTaskStore:
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3", max_tasks_per_chat=limit)
    store.initialize()
    return store


def create(
    store: ScheduledTaskStore,
    *,
    chat_id: int = CHAT_ID,
    mode: ScheduledTaskMode = "notify",
    from_agent: bool = False,
    text: str = "hello",
) -> ScheduledTask:
    return store.create_task(
        chat_id=chat_id,
        mode=mode,
        run_at=datetime.now(UTC) + timedelta(hours=1),
        notify_text=text if mode == "notify" else None,
        prompt_text=text if mode == "prompt_agent" else None,
        from_agent=from_agent,
    )


def set_status(store: ScheduledTaskStore, task_id: str, status: str) -> None:
    with sqlite3.connect(store.path) as connection:
        connection.execute("UPDATE scheduled_tasks SET status = ? WHERE id = ?", (status, task_id))


def count_active(store: ScheduledTaskStore) -> int:
    return len(store.list_tasks_for_chat(chat_id=CHAT_ID, limit=1000))


def create_with_own_store(db_path: str, limit: int) -> str:
    """Create one task through a fresh store (own connection); runs in threads and in worker processes."""
    store = ScheduledTaskStore(Path(db_path), max_tasks_per_chat=limit)
    try:
        create(store)
    except ScheduledTaskRejectedError:
        return "rejected"
    return "created"


def test_default_limit_is_twenty(tmp_path: Path):
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")

    assert DEFAULT_MAX_SCHEDULED_TASKS_PER_CHAT == 20  # noqa: PLR2004
    assert store.max_tasks_per_chat == DEFAULT_MAX_SCHEDULED_TASKS_PER_CHAT


@pytest.mark.parametrize("limit", [0, -1])
def test_store_rejects_non_positive_limit(tmp_path: Path, limit: int):
    with pytest.raises(ValueError, match="max_tasks_per_chat"):
        ScheduledTaskStore(tmp_path / "scheduled.sqlite3", max_tasks_per_chat=limit)


def test_create_task_rejects_beyond_per_chat_cap_with_limit_in_message(tmp_path: Path):
    store = make_store(tmp_path)
    for _ in range(LIMIT):
        create(store)

    with pytest.raises(ScheduledTaskRejectedError) as exc_info:
        create(store)

    message = str(exc_info.value)
    assert f"limit {LIMIT}" in message
    assert "/scheduled" in message
    assert count_active(store) == LIMIT


def test_cap_is_per_chat(tmp_path: Path):
    store = make_store(tmp_path)
    for _ in range(LIMIT):
        create(store)

    create(store, chat_id=OTHER_CHAT_ID)


def test_cap_counts_pending_and_running_only(tmp_path: Path):
    store = make_store(tmp_path)
    tasks = [create(store) for _ in range(LIMIT)]
    set_status(store, tasks[0].id, "running")
    with pytest.raises(ScheduledTaskRejectedError):
        create(store)

    set_status(store, tasks[0].id, "done")
    set_status(store, tasks[1].id, "failed")
    set_status(store, tasks[2].id, "cancelled")
    for _ in range(LIMIT):
        create(store)

    with pytest.raises(ScheduledTaskRejectedError):
        create(store)


def test_cancelling_frees_a_slot(tmp_path: Path):
    store = make_store(tmp_path)
    tasks = [create(store) for _ in range(LIMIT)]

    assert store.cancel_task(chat_id=CHAT_ID, task_id=tasks[0].id)

    create(store)


def test_concurrent_creation_from_threads_never_exceeds_cap(tmp_path: Path):
    store = make_store(tmp_path, limit=CONCURRENT_LIMIT)
    barrier = threading.Barrier(CONCURRENT_ATTEMPTS)

    def attempt(_: int) -> str:
        barrier.wait()
        return create_with_own_store(str(store.path), CONCURRENT_LIMIT)

    with ThreadPoolExecutor(max_workers=CONCURRENT_ATTEMPTS) as pool:
        outcomes = list(pool.map(attempt, range(CONCURRENT_ATTEMPTS)))

    assert outcomes.count("created") == CONCURRENT_LIMIT
    assert outcomes.count("rejected") == CONCURRENT_ATTEMPTS - CONCURRENT_LIMIT
    assert count_active(store) == CONCURRENT_LIMIT


def test_concurrent_creation_from_processes_never_exceeds_cap(tmp_path: Path):
    """The MCP server is a separate process from the bot, so the cap must hold across processes."""
    store = make_store(tmp_path, limit=CONCURRENT_LIMIT)
    db_paths = [str(store.path)] * CONCURRENT_ATTEMPTS
    limits = [CONCURRENT_LIMIT] * CONCURRENT_ATTEMPTS

    with ProcessPoolExecutor(max_workers=PROCESS_WORKERS) as pool:
        outcomes = list(pool.map(create_with_own_store, db_paths, limits))

    assert outcomes.count("created") == CONCURRENT_LIMIT
    assert count_active(store) == CONCURRENT_LIMIT


@pytest.mark.parametrize("mode", ["notify", "prompt_agent"])
def test_create_task_accepts_text_at_max_length(tmp_path: Path, mode: ScheduledTaskMode):
    create(make_store(tmp_path), mode=mode, text="x" * MAX_TASK_TEXT_LENGTH)


@pytest.mark.parametrize("mode", ["notify", "prompt_agent"])
def test_create_task_rejects_text_over_max_length(tmp_path: Path, mode: ScheduledTaskMode):
    store = make_store(tmp_path)

    with pytest.raises(ScheduledTaskRejectedError) as exc_info:
        create(store, mode=mode, text="x" * (MAX_TASK_TEXT_LENGTH + 1))

    assert str(MAX_TASK_TEXT_LENGTH) in str(exc_info.value)
    assert count_active(store) == 0


def test_agent_cannot_schedule_prompt_while_prompt_task_runs(tmp_path: Path):
    store = make_store(tmp_path)
    running = create(store, mode="prompt_agent")
    set_status(store, running.id, "running")

    with pytest.raises(ScheduledTaskRejectedError) as exc_info:
        create(store, mode="prompt_agent", from_agent=True)

    assert "notify" in str(exc_info.value)
    assert count_active(store) == 1


def test_agent_can_schedule_prompt_when_no_prompt_task_runs(tmp_path: Path):
    store = make_store(tmp_path)
    pending = create(store, mode="prompt_agent")

    create(store, mode="prompt_agent", from_agent=True)

    set_status(store, pending.id, "done")
    create(store, mode="prompt_agent", from_agent=True)


def test_agent_can_schedule_notify_while_prompt_task_runs(tmp_path: Path):
    store = make_store(tmp_path)
    running = create(store, mode="prompt_agent")
    set_status(store, running.id, "running")

    create(store, mode="notify", from_agent=True)


def test_running_notify_task_does_not_block_agent_prompts(tmp_path: Path):
    store = make_store(tmp_path)
    running = create(store, mode="notify")
    set_status(store, running.id, "running")

    create(store, mode="prompt_agent", from_agent=True)


def test_running_prompt_task_in_another_chat_does_not_block(tmp_path: Path):
    store = make_store(tmp_path)
    running = create(store, chat_id=OTHER_CHAT_ID, mode="prompt_agent")
    set_status(store, running.id, "running")

    create(store, mode="prompt_agent", from_agent=True)


def test_user_created_prompt_is_not_blocked_by_running_prompt(tmp_path: Path):
    """`/schedule` is user-initiated, so the recursion guard must not apply to it."""
    store = make_store(tmp_path)
    running = create(store, mode="prompt_agent")
    set_status(store, running.id, "running")

    create(store, mode="prompt_agent", from_agent=False)


def test_cap_still_applies_to_agent_notify_while_prompt_runs(tmp_path: Path):
    store = make_store(tmp_path)
    running = create(store, mode="prompt_agent")
    set_status(store, running.id, "running")
    create(store)
    create(store)

    with pytest.raises(ScheduledTaskRejectedError, match="limit"):
        create(store, from_agent=True)


def test_ensure_run_at_not_in_past_accepts_now_and_future():
    now = datetime.now(UTC)

    ensure_run_at_not_in_past(now, now=now)
    ensure_run_at_not_in_past(now + timedelta(days=1), now=now)


def test_ensure_run_at_not_in_past_tolerates_small_clock_skew():
    now = datetime.now(UTC)

    ensure_run_at_not_in_past(now - RUN_AT_PAST_TOLERANCE, now=now)


def test_ensure_run_at_not_in_past_rejects_older_timestamps():
    now = datetime.now(UTC)

    with pytest.raises(ScheduledTaskRejectedError, match="in the past"):
        ensure_run_at_not_in_past(now - RUN_AT_PAST_TOLERANCE - timedelta(seconds=1), now=now)


def test_ensure_run_at_not_in_past_defaults_to_current_time():
    with pytest.raises(ScheduledTaskRejectedError):
        ensure_run_at_not_in_past(datetime.now(UTC) - timedelta(days=1))
    ensure_run_at_not_in_past(datetime.now(UTC) + timedelta(days=1))
