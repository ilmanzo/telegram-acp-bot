"""SQLite persistence for deferred follow-up tasks."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple, cast
from uuid import uuid4

from telegram_acp_bot.scheduled_tasks.models import (
    DEFAULT_MAX_SCHEDULED_TASKS_PER_CHAT,
    MAX_TASK_TEXT_LENGTH,
    RUN_AT_PAST_TOLERANCE,
    ScheduledTask,
    ScheduledTaskMode,
    ScheduledTaskRejectedError,
    ScheduledTaskStatus,
)

SQLITE_FILE_MODE = 0o600
TIMESTAMP_TIMEZONE_REQUIRED_ERROR = "timestamp must include an explicit timezone offset"
TIMESTAMP_AWARE_REQUIRED_ERROR = "timestamp must be timezone-aware"
TIMESTAMP_OUT_OF_RANGE_ERROR = "timestamp is out of the supported date range"
MAX_TASK_ATTEMPTS = 3
"""Maximum number of times a task may be started before an interruption marks it `failed`."""
SCHEMA_VERSION = 2


class RecoveryResult(NamedTuple):
    """Outcome of requeueing interrupted `running` tasks."""

    requeued: int
    failed: int


def default_scheduled_tasks_db_path() -> Path:
    """Return the default persistent database path for scheduled tasks."""

    xdg_state_home = os.getenv("XDG_STATE_HOME", "").strip()
    state_root = Path(xdg_state_home).expanduser() if xdg_state_home else Path.home() / ".local" / "state"
    return state_root / "telegram-acp-bot" / "scheduled-tasks.sqlite3"


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""

    return datetime.now(UTC)


def parse_utc_timestamp(value: str) -> datetime:
    """Parse an ISO timestamp and normalize it to UTC."""

    normalized = value.strip().replace("Z", "+00:00")
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        raise ValueError(TIMESTAMP_TIMEZONE_REQUIRED_ERROR)
    try:
        return parsed.astimezone(UTC)
    except OverflowError:
        raise ValueError(TIMESTAMP_OUT_OF_RANGE_ERROR) from None


def ensure_run_at_not_in_past(run_at: datetime, *, now: datetime | None = None) -> None:
    """Raise {py:class}`ScheduledTaskRejectedError` when *run_at* is further in the past than the tolerance allows.

    The tolerance is `RUN_AT_PAST_TOLERANCE`. A "run now" request (a delay of zero) is therefore accepted.
    """

    reference = utc_now() if now is None else now
    if run_at < reference - RUN_AT_PAST_TOLERANCE:
        msg = (
            f"run_at {run_at.astimezone(UTC):%Y-%m-%d %H:%M:%S} UTC is in the past; "
            "use a future time (or a delay of zero to run now)"
        )
        raise ScheduledTaskRejectedError(msg)


def format_utc_timestamp(value: datetime) -> str:
    """Serialize a timezone-aware timestamp to an ISO UTC string."""

    if value.tzinfo is None:
        raise ValueError(TIMESTAMP_AWARE_REQUIRED_ERROR)
    return value.astimezone(UTC).isoformat()


class ScheduledTaskStore:
    """SQLite-backed source of truth for deferred follow-up tasks."""

    def __init__(self, path: Path, *, max_tasks_per_chat: int = DEFAULT_MAX_SCHEDULED_TASKS_PER_CHAT) -> None:
        if max_tasks_per_chat <= 0:
            msg = f"max_tasks_per_chat must be positive, got {max_tasks_per_chat}"
            raise ValueError(msg)
        self._path = path
        self._max_tasks_per_chat = max_tasks_per_chat

    @property
    def path(self) -> Path:
        """Return the database path."""

        return self._path

    @property
    def max_tasks_per_chat(self) -> int:
        """Return the cap on `pending` plus `running` tasks per chat."""

        return self._max_tasks_per_chat

    def initialize(self) -> None:
        """Create the database schema if it does not exist yet."""

        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS scheduled_tasks (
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
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS scheduled_tasks_due_idx
                ON scheduled_tasks (status, run_at)
                """
            )
            self._migrate(connection)
        if self._path.exists():
            os.chmod(self._path, SQLITE_FILE_MODE)

    @staticmethod
    def _migrate(connection: sqlite3.Connection) -> None:
        """Apply one-off data migrations, guarded by `PRAGMA user_version`.

        Version 1: `attempt_count` used to also count deferrals, so it is meaningless for rows written by older
        versions. Pending rows restart at 0 and a row left `running` counts as its single in-flight attempt.

        Version 2: adds the nullable `message_thread_id` column (forum topic of the task). Existing rows keep `NULL`,
        which means "the chat itself", exactly where they were delivered before.
        """

        connection.execute("BEGIN IMMEDIATE")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version < 1:
            connection.execute("UPDATE scheduled_tasks SET attempt_count = 0 WHERE status = 'pending'")
            connection.execute("UPDATE scheduled_tasks SET attempt_count = 1 WHERE status = 'running'")
        if version < 2:  # noqa: PLR2004
            columns = {row[1] for row in connection.execute("PRAGMA table_info(scheduled_tasks)")}
            if "message_thread_id" not in columns:
                connection.execute("ALTER TABLE scheduled_tasks ADD COLUMN message_thread_id INTEGER")
        if version < SCHEMA_VERSION:
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        connection.commit()

    def create_task(  # noqa: PLR0913
        self,
        *,
        chat_id: int,
        message_thread_id: int | None = None,
        session_id: str | None = None,
        anchor_message_id: int | None = None,
        mode: ScheduledTaskMode,
        run_at: datetime,
        prompt_text: str | None = None,
        notify_text: str | None = None,
        from_agent: bool = False,
    ) -> ScheduledTask:
        """Insert a new pending deferred task, unless a scheduling limit refuses it.

        This is the single choke point for the limits shared by the MCP tool and `/schedule`. The checks and the insert
        run in one `BEGIN IMMEDIATE` transaction, so concurrent creators, including the MCP server process, cannot
        overshoot a limit.

        Raises {py:class}`ScheduledTaskRejectedError` when:

        - `prompt_text` or `notify_text` is longer than `MAX_TASK_TEXT_LENGTH`;
        - *from_agent* is true, *mode* is `prompt_agent` and a `prompt_agent` task of the conversation (the chat, or
          the forum topic given by *message_thread_id*) is `running`: the agent is executing a scheduled prompt and
          must not queue another one (self-amplifying loop). Direct user requests (`from_agent=False`) are not
          affected, and neither is `notify`;
        - the chat already has `max_tasks_per_chat` tasks that are `pending` or `running`. The cap counts the whole
          chat, so the topics of a group share it.
        """

        for name, text in (("prompt_text", prompt_text), ("notify_text", notify_text)):
            if text is not None and len(text) > MAX_TASK_TEXT_LENGTH:
                msg = f"{name} is {len(text)} characters long; the limit is {MAX_TASK_TEXT_LENGTH}"
                raise ScheduledTaskRejectedError(msg)

        created_at = utc_now()
        task = ScheduledTask(
            id=uuid4().hex,
            chat_id=chat_id,
            message_thread_id=message_thread_id,
            session_id=session_id,
            anchor_message_id=anchor_message_id,
            mode=mode,
            prompt_text=prompt_text,
            notify_text=notify_text,
            run_at=run_at.astimezone(UTC),
            status="pending",
            attempt_count=0,
            last_error=None,
            claimed_at=None,
            started_at=None,
            finished_at=None,
            created_at=created_at,
            updated_at=created_at,
        )
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if from_agent and mode == "prompt_agent":
                self._reject_prompt_while_prompt_running(
                    connection, chat_id=chat_id, message_thread_id=message_thread_id
                )
            self._reject_when_chat_is_full(connection, chat_id=chat_id)
            connection.execute(
                """
                INSERT INTO scheduled_tasks (
                    id,
                    chat_id,
                    message_thread_id,
                    session_id,
                    anchor_message_id,
                    mode,
                    prompt_text,
                    notify_text,
                    run_at,
                    status,
                    attempt_count,
                    last_error,
                    claimed_at,
                    started_at,
                    finished_at,
                    created_at,
                    updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                self._serialize_task(task),
            )
        return task

    @staticmethod
    def _reject_prompt_while_prompt_running(
        connection: sqlite3.Connection, *, chat_id: int, message_thread_id: int | None
    ) -> None:
        running = connection.execute(
            """
            SELECT 1 FROM scheduled_tasks
            WHERE chat_id = ? AND message_thread_id IS ? AND mode = 'prompt_agent' AND status = 'running'
            LIMIT 1
            """,
            (chat_id, message_thread_id),
        ).fetchone()
        if running is not None:
            msg = (
                "a scheduled prompt is running in this conversation, and it cannot schedule another prompt_agent task "
                "(to prevent endless self-scheduling loops); use mode=notify instead, or ask the user to schedule "
                "it with /schedule"
            )
            raise ScheduledTaskRejectedError(msg)

    def _reject_when_chat_is_full(self, connection: sqlite3.Connection, *, chat_id: int) -> None:
        active = connection.execute(
            "SELECT COUNT(*) FROM scheduled_tasks WHERE chat_id = ? AND status IN ('pending', 'running')",
            (chat_id,),
        ).fetchone()[0]
        if active >= self._max_tasks_per_chat:
            msg = (
                f"this chat already has {active} pending or running scheduled tasks "
                f"(limit {self._max_tasks_per_chat}); "
                "cancel some with /scheduled or wait for them to run"
            )
            raise ScheduledTaskRejectedError(msg)

    def get_task(self, task_id: str) -> ScheduledTask | None:
        """Return one task by id."""

        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM scheduled_tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
        return None if row is None else self._row_to_task(row)

    def list_tasks_for_chat(
        self,
        *,
        chat_id: int,
        message_thread_id: int | None = None,
        statuses: tuple[ScheduledTaskStatus, ...] = ("pending", "running"),
        limit: int = 10,
    ) -> list[ScheduledTask]:
        """Return scheduled tasks for one conversation, ordered for user-facing inspection.

        The conversation is the chat plus *message_thread_id*: `None` selects the tasks of the chat itself (private
        chat, group without topics, General topic), an id selects one forum topic.
        """

        if not statuses or limit <= 0:
            return []

        placeholders = ", ".join("?" for _ in statuses)
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT *
                FROM scheduled_tasks
                WHERE chat_id = ? AND message_thread_id IS ? AND status IN ({placeholders})
                ORDER BY
                    CASE status
                        WHEN 'pending' THEN 0
                        WHEN 'running' THEN 1
                        ELSE 2
                    END,
                    run_at,
                    created_at
                LIMIT ?
                """,
                (chat_id, message_thread_id, *statuses, limit),
            ).fetchall()
        return [self._row_to_task(row) for row in rows]

    def count_tasks_for_chat(
        self,
        *,
        chat_id: int,
        message_thread_id: int | None = None,
        statuses: tuple[ScheduledTaskStatus, ...] = ("pending", "running"),
    ) -> int:
        """Count scheduled tasks of one conversation in `statuses` (see {py:meth}`list_tasks_for_chat`)."""

        placeholders = ", ".join("?" for _ in statuses)
        with self._connect() as connection:
            row = connection.execute(
                f"SELECT COUNT(*) FROM scheduled_tasks WHERE chat_id = ? AND message_thread_id IS ? "
                f"AND status IN ({placeholders})",
                (chat_id, message_thread_id, *statuses),
            ).fetchone()
        return int(row[0])

    def cancel_task(self, *, chat_id: int, task_id: str, message_thread_id: int | None = None) -> bool:
        """Cancel one pending task of the given conversation (see {py:meth}`list_tasks_for_chat`)."""

        now = format_utc_timestamp(utc_now())
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE scheduled_tasks
                SET status = 'cancelled',
                    finished_at = ?,
                    updated_at = ?,
                    last_error = NULL
                WHERE id = ?
                  AND chat_id = ?
                  AND message_thread_id IS ?
                  AND status = 'pending'
                """,
                (now, now, task_id, chat_id, message_thread_id),
            )
        return cursor.rowcount > 0

    def cancel_pending_tasks_for_chat(self, *, chat_id: int, message_thread_id: int | None = None) -> int:
        """Cancel all pending tasks of the given conversation (see {py:meth}`list_tasks_for_chat`)."""

        now = format_utc_timestamp(utc_now())
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE scheduled_tasks
                SET status = 'cancelled',
                    finished_at = ?,
                    updated_at = ?,
                    last_error = NULL
                WHERE chat_id = ?
                  AND message_thread_id IS ?
                  AND status = 'pending'
                """,
                (now, now, chat_id, message_thread_id),
            )
        return cursor.rowcount

    def claim_due_tasks(self, *, now: datetime, limit: int = 10) -> list[ScheduledTask]:
        """Atomically move due pending tasks into `running` and return them."""

        claimed_at = format_utc_timestamp(now)
        updated_rows: list[ScheduledTask] = []
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            due_rows = connection.execute(
                """
                SELECT id
                FROM scheduled_tasks
                WHERE status = 'pending' AND anchor_message_id IS NOT NULL AND run_at <= ?
                ORDER BY run_at, created_at
                LIMIT ?
                """,
                (format_utc_timestamp(now), limit),
            ).fetchall()
            if not due_rows:
                connection.commit()
                return []
            task_ids = [str(row["id"]) for row in due_rows]
            placeholders = ", ".join("?" for _ in task_ids)
            connection.execute(
                f"""
                UPDATE scheduled_tasks
                SET status = 'running',
                    attempt_count = attempt_count + 1,
                    claimed_at = ?,
                    started_at = ?,
                    updated_at = ?,
                    last_error = NULL
                WHERE id IN ({placeholders})
                """,
                (claimed_at, claimed_at, claimed_at, *task_ids),
            )
            claimed_rows = connection.execute(
                f"""
                SELECT *
                FROM scheduled_tasks
                WHERE id IN ({placeholders})
                ORDER BY run_at, created_at
                """,
                task_ids,
            ).fetchall()
            connection.commit()
        updated_rows.extend(self._row_to_task(row) for row in claimed_rows)
        return updated_rows

    def release_task(self, task_id: str) -> None:
        """Return a claimed task to `pending` without counting the attempt.

        For tasks that were claimed but deliberately not run (for example the chat was busy). Use
        {py:meth}`requeue_interrupted_task` when the task may have started executing.
        """

        now = format_utc_timestamp(utc_now())
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE scheduled_tasks
                SET status = 'pending',
                    attempt_count = MAX(attempt_count - 1, 0),
                    claimed_at = NULL,
                    started_at = NULL,
                    updated_at = ?
                WHERE id = ? AND status = 'running'
                """,
                (now, task_id),
            )

    def mark_done(self, task_id: str) -> None:
        """Mark a task as completed."""

        now = format_utc_timestamp(utc_now())
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE scheduled_tasks
                SET status = 'done',
                    finished_at = ?,
                    updated_at = ?,
                    last_error = NULL
                WHERE id = ?
                """,
                (now, now, task_id),
            )

    def mark_failed(self, task_id: str, *, error: str) -> None:
        """Mark a task as failed and persist the last error message."""

        now = format_utc_timestamp(utc_now())
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE scheduled_tasks
                SET status = 'failed',
                    finished_at = ?,
                    updated_at = ?,
                    last_error = ?
                WHERE id = ?
                """,
                (now, now, error, task_id),
            )

    def requeue_interrupted_task(self, task_id: str) -> RecoveryResult:
        """Requeue one `running` task that may have started, or fail it once the attempt cap is reached."""

        with self._connect() as connection:
            return self._requeue_interrupted(connection, task_id=task_id)

    def recover_running_tasks(self) -> RecoveryResult:
        """Requeue stale `running` tasks after a restart, failing those that reached the attempt cap."""

        with self._connect() as connection:
            return self._requeue_interrupted(connection, task_id=None)

    @staticmethod
    def _requeue_interrupted(connection: sqlite3.Connection, *, task_id: str | None) -> RecoveryResult:
        now = format_utc_timestamp(utc_now())
        scope = "" if task_id is None else "AND id = ?"
        scope_params = () if task_id is None else (task_id,)
        connection.execute("BEGIN IMMEDIATE")
        failed = connection.execute(
            f"""
            UPDATE scheduled_tasks
            SET status = 'failed',
                finished_at = ?,
                updated_at = ?,
                last_error = 'interrupted before completing on ' || attempt_count
                             || ' attempt(s); giving up (limit ' || ? || ')'
            WHERE status = 'running' AND attempt_count >= ? {scope}
            """,
            (now, now, MAX_TASK_ATTEMPTS, MAX_TASK_ATTEMPTS, *scope_params),
        ).rowcount
        requeued = connection.execute(
            f"""
            UPDATE scheduled_tasks
            SET status = 'pending',
                claimed_at = NULL,
                started_at = NULL,
                updated_at = ?
            WHERE status = 'running' {scope}
            """,
            (now, *scope_params),
        ).rowcount
        connection.commit()
        return RecoveryResult(requeued=requeued, failed=failed)

    def bind_unanchored_tasks(
        self,
        *,
        chat_id: int,
        session_id: str | None,
        anchor_message_id: int,
        message_thread_id: int | None = None,
    ) -> int:
        """Attach pending unanchored tasks for the current conversation/session to one anchor message."""

        now = format_utc_timestamp(utc_now())
        with self._connect() as connection:
            if session_id is None:
                cursor = connection.execute(
                    """
                    UPDATE scheduled_tasks
                    SET anchor_message_id = ?, updated_at = ?
                    WHERE chat_id = ?
                      AND message_thread_id IS ?
                      AND status = 'pending'
                      AND anchor_message_id IS NULL
                      AND session_id IS NULL
                    """,
                    (anchor_message_id, now, chat_id, message_thread_id),
                )
            else:
                cursor = connection.execute(
                    """
                    UPDATE scheduled_tasks
                    SET anchor_message_id = ?, updated_at = ?
                    WHERE chat_id = ?
                      AND message_thread_id IS ?
                      AND status = 'pending'
                      AND anchor_message_id IS NULL
                      AND session_id = ?
                    """,
                    (anchor_message_id, now, chat_id, message_thread_id, session_id),
                )
        return cursor.rowcount

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self._path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    @staticmethod
    def _serialize_task(task: ScheduledTask) -> tuple[object, ...]:
        return (
            task.id,
            task.chat_id,
            task.message_thread_id,
            task.session_id,
            task.anchor_message_id,
            task.mode,
            task.prompt_text,
            task.notify_text,
            format_utc_timestamp(task.run_at),
            task.status,
            task.attempt_count,
            task.last_error,
            None if task.claimed_at is None else format_utc_timestamp(task.claimed_at),
            None if task.started_at is None else format_utc_timestamp(task.started_at),
            None if task.finished_at is None else format_utc_timestamp(task.finished_at),
            format_utc_timestamp(task.created_at),
            format_utc_timestamp(task.updated_at),
        )

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> ScheduledTask:
        def load_timestamp(name: str) -> datetime | None:
            value = row[name]
            return None if value is None else parse_utc_timestamp(str(value))

        return ScheduledTask(
            id=str(row["id"]),
            chat_id=int(row["chat_id"]),
            message_thread_id=None if row["message_thread_id"] is None else int(row["message_thread_id"]),
            session_id=None if row["session_id"] is None else str(row["session_id"]),
            anchor_message_id=None if row["anchor_message_id"] is None else int(row["anchor_message_id"]),
            mode=cast(ScheduledTaskMode, str(row["mode"])),
            prompt_text=None if row["prompt_text"] is None else str(row["prompt_text"]),
            notify_text=None if row["notify_text"] is None else str(row["notify_text"]),
            run_at=parse_utc_timestamp(str(row["run_at"])),
            status=cast(ScheduledTaskStatus, str(row["status"])),
            attempt_count=int(row["attempt_count"]),
            last_error=None if row["last_error"] is None else str(row["last_error"]),
            claimed_at=load_timestamp("claimed_at"),
            started_at=load_timestamp("started_at"),
            finished_at=load_timestamp("finished_at"),
            created_at=parse_utc_timestamp(str(row["created_at"])),
            updated_at=parse_utc_timestamp(str(row["updated_at"])),
        )
