from __future__ import annotations

import asyncio
import sqlite3
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from telegram_acp_bot.scheduled_tasks import (
    ScheduledTask,
    ScheduledTaskRunner,
    ScheduledTaskScheduler,
    ScheduledTaskStore,
)
from telegram_acp_bot.scheduled_tasks.store import MAX_TASK_ATTEMPTS, RecoveryResult
from tests.telegram.support import TEST_CHAT_ID

pytestmark = pytest.mark.asyncio
LEGACY_ATTEMPTS = 40


@pytest.fixture
def store(tmp_path: Path) -> ScheduledTaskStore:
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    return store


def create_due_task(store: ScheduledTaskStore) -> ScheduledTask:
    return store.create_task(
        chat_id=TEST_CHAT_ID,
        anchor_message_id=11,
        mode="prompt_agent",
        prompt_text="poison",
        run_at=datetime.now(UTC) - timedelta(seconds=1),
    )


def claim(store: ScheduledTaskStore, times: int = 1) -> None:
    """Claim the task `times` times, simulating a crash after each claim."""

    for _ in range(times):
        store.recover_running_tasks()
        assert len(store.claim_due_tasks(now=datetime.now(UTC))) == 1


def stored(store: ScheduledTaskStore, task: ScheduledTask) -> ScheduledTask:
    result = store.get_task(task.id)
    assert result is not None
    return result


async def test_recover_below_cap_resets_to_pending_and_keeps_attempt_count(store: ScheduledTaskStore):
    task = create_due_task(store)
    claim(store, MAX_TASK_ATTEMPTS - 1)

    result = store.recover_running_tasks()

    restored = stored(store, task)
    assert result == RecoveryResult(requeued=1, failed=0)
    assert restored.status == "pending"
    assert restored.attempt_count == MAX_TASK_ATTEMPTS - 1
    assert restored.claimed_at is None
    assert restored.started_at is None


async def test_recover_at_cap_marks_task_failed_with_clear_error(store: ScheduledTaskStore):
    task = create_due_task(store)
    claim(store, MAX_TASK_ATTEMPTS)

    result = store.recover_running_tasks()

    failed = stored(store, task)
    assert result == RecoveryResult(requeued=0, failed=1)
    assert failed.status == "failed"
    assert failed.finished_at is not None
    assert failed.last_error is not None
    assert str(MAX_TASK_ATTEMPTS) in failed.last_error
    assert "interrupted" in failed.last_error


async def test_recover_ignores_tasks_that_are_not_running(store: ScheduledTaskStore):
    pending = create_due_task(store)

    assert store.recover_running_tasks() == RecoveryResult(requeued=0, failed=0)
    assert stored(store, pending).status == "pending"


async def test_poison_task_stops_after_attempt_cap_across_restarts(tmp_path: Path):
    path = tmp_path / "scheduled.sqlite3"
    ScheduledTaskStore(path).initialize()
    task = create_due_task(ScheduledTaskStore(path))
    executions = 0

    for _ in range(MAX_TASK_ATTEMPTS + 3):
        restarted = ScheduledTaskStore(path)
        restarted.initialize()
        restarted.recover_running_tasks()
        executions += len(restarted.claim_due_tasks(now=datetime.now(UTC)))
        # process dies here: the row is left `running`

    restarted = ScheduledTaskStore(path)
    restarted.recover_running_tasks()
    final = stored(restarted, task)
    assert executions == MAX_TASK_ATTEMPTS
    assert final.status == "failed"
    assert restarted.claim_due_tasks(now=datetime.now(UTC)) == []


async def test_release_task_refunds_attempt_so_deferrals_never_exhaust_the_cap(store: ScheduledTaskStore):
    task = create_due_task(store)

    for _ in range(MAX_TASK_ATTEMPTS * 3):
        assert len(store.claim_due_tasks(now=datetime.now(UTC))) == 1
        store.release_task(task.id)

    released = stored(store, task)
    assert released.status == "pending"
    assert released.attempt_count == 0


async def test_release_task_ignores_tasks_that_are_not_running(store: ScheduledTaskStore):
    task = create_due_task(store)

    store.release_task(task.id)

    assert stored(store, task).attempt_count == 0
    claim(store)
    store.mark_done(task.id)
    store.release_task(task.id)
    done = stored(store, task)
    assert done.status == "done"
    assert done.attempt_count == 1


async def test_requeue_interrupted_task_below_cap_goes_back_to_pending(store: ScheduledTaskStore):
    task = create_due_task(store)
    claim(store)

    result = store.requeue_interrupted_task(task.id)

    assert result == RecoveryResult(requeued=1, failed=0)
    assert stored(store, task).status == "pending"
    assert stored(store, task).attempt_count == 1


async def test_requeue_interrupted_task_at_cap_marks_failed(store: ScheduledTaskStore):
    task = create_due_task(store)
    claim(store, MAX_TASK_ATTEMPTS)

    result = store.requeue_interrupted_task(task.id)

    assert result == RecoveryResult(requeued=0, failed=1)
    assert stored(store, task).status == "failed"


async def test_requeue_interrupted_task_only_touches_the_given_task(store: ScheduledTaskStore):
    first = create_due_task(store)
    second = create_due_task(store)
    assert len(store.claim_due_tasks(now=datetime.now(UTC))) == 2  # noqa: PLR2004

    store.requeue_interrupted_task(first.id)

    assert stored(store, first).status == "pending"
    assert stored(store, second).status == "running"


async def test_cancelled_run_releases_task_and_reraises(store: ScheduledTaskStore):
    task = create_due_task(store)
    claimed = store.claim_due_tasks(now=datetime.now(UTC))
    started = asyncio.Event()

    async def executor(_: ScheduledTask) -> None:
        started.set()
        await asyncio.Event().wait()

    scheduler = ScheduledTaskScheduler(store=store, runner=ScheduledTaskRunner(executor))
    run = asyncio.create_task(scheduler._run_claimed_task(claimed[0]))
    await started.wait()

    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run

    released = stored(store, task)
    assert released.status == "pending"
    assert released.claimed_at is None
    assert released.attempt_count == 1


async def test_cancelled_run_at_cap_is_marked_failed(store: ScheduledTaskStore):
    task = create_due_task(store)
    claim(store, MAX_TASK_ATTEMPTS)
    started = asyncio.Event()

    async def executor(_: ScheduledTask) -> None:
        started.set()
        await asyncio.Event().wait()

    scheduler = ScheduledTaskScheduler(store=store, runner=ScheduledTaskRunner(executor))
    run = asyncio.create_task(scheduler._run_claimed_task(stored(store, task)))
    await started.wait()

    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run

    assert stored(store, task).status == "failed"


async def test_graceful_shutdown_loop_stops_rerunning_task_after_cap(tmp_path: Path):
    path = tmp_path / "scheduled.sqlite3"
    seed = ScheduledTaskStore(path)
    seed.initialize()
    task = create_due_task(seed)
    executions = 0

    async def executor(_: ScheduledTask) -> None:
        nonlocal executions
        executions += 1
        started.set()
        await asyncio.Event().wait()

    for _ in range(MAX_TASK_ATTEMPTS + 2):
        started = asyncio.Event()
        scheduler = ScheduledTaskScheduler(
            store=ScheduledTaskStore(path),
            runner=ScheduledTaskRunner(executor),
            poll_interval_seconds=0.01,
        )
        await scheduler.start()
        with suppress(TimeoutError):
            async with asyncio.timeout(0.1):
                await started.wait()
        await scheduler.stop()

    assert executions == MAX_TASK_ATTEMPTS
    final = stored(seed, task)
    assert final.status == "failed"
    assert final.last_error is not None


async def test_scheduler_start_logs_failed_recoveries(store: ScheduledTaskStore, caplog: pytest.LogCaptureFixture):
    create_due_task(store)
    claim(store, MAX_TASK_ATTEMPTS)
    scheduler = ScheduledTaskScheduler(store=store, runner=ScheduledTaskRunner(lambda _: asyncio.sleep(0)))

    with caplog.at_level("WARNING"):
        await scheduler.start()
        await scheduler.stop()

    assert "Gave up on 1 scheduled task" in caplog.text


def attempt_count(store: ScheduledTaskStore, task_id: str) -> int:
    task = store.get_task(task_id)
    assert task is not None
    return task.attempt_count


def make_legacy_db(path: Path) -> None:
    store = ScheduledTaskStore(path)
    store.initialize()
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version = 0")


def insert_row(path: Path, *, task_id: str, status: str, attempt_count: int) -> None:
    now = datetime.now(UTC).isoformat()
    with sqlite3.connect(path) as connection:
        connection.execute(
            """
            INSERT INTO scheduled_tasks (
                id, chat_id, anchor_message_id, mode, notify_text, run_at,
                status, attempt_count, created_at, updated_at
            )
            VALUES (?, ?, 1, 'notify', 'x', ?, ?, ?, ?, ?)
            """,
            (task_id, TEST_CHAT_ID, now, status, attempt_count, now, now),
        )


async def test_initialize_migrates_legacy_attempt_counts_once(tmp_path: Path):
    path = tmp_path / "scheduled.sqlite3"
    make_legacy_db(path)
    insert_row(path, task_id="deferred", status="pending", attempt_count=LEGACY_ATTEMPTS)
    insert_row(path, task_id="inflight", status="running", attempt_count=LEGACY_ATTEMPTS)
    insert_row(path, task_id="done", status="done", attempt_count=LEGACY_ATTEMPTS)
    store = ScheduledTaskStore(path)

    store.initialize()

    assert attempt_count(store, "deferred") == 0
    assert attempt_count(store, "inflight") == 1
    assert attempt_count(store, "done") == LEGACY_ATTEMPTS

    # A second initialize (e.g. from the MCP server process) must not reset counters again.
    insert_row(path, task_id="later", status="running", attempt_count=2)
    store.initialize()
    assert attempt_count(store, "later") == 2  # noqa: PLR2004
