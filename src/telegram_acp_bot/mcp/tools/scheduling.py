"""Deferred follow-up scheduling tool for the internal Telegram MCP server."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

from mcp.server.fastmcp import FastMCP

from telegram_acp_bot.mcp.context import resolve_request_context
from telegram_acp_bot.scheduled_tasks import (
    ACP_MAX_SCHEDULED_TASKS_PER_CHAT_ENV,
    ACP_SCHEDULED_TASKS_DB_ENV,
    DEFAULT_MAX_SCHEDULED_TASKS_PER_CHAT,
    MAX_TASK_TEXT_LENGTH,
    ScheduledTaskMode,
    ScheduledTaskRejectedError,
    ScheduledTaskStore,
)
from telegram_acp_bot.scheduled_tasks.store import ensure_run_at_not_in_past, parse_utc_timestamp

MISSING_SCHEDULED_DB_ERROR = f"missing {ACP_SCHEDULED_TASKS_DB_ENV}"
RUN_AT_OR_DELAY_ERROR = "provide run_at or at least one delay input"
MIXED_RUN_AT_AND_DELAY_ERROR = "provide either run_at or delay inputs, not both"
NEGATIVE_DELAY_ERROR = "delay inputs must be zero or positive"
MAX_SCHEDULE_HORIZON = timedelta(days=365)
"""Furthest point in the future a task may be scheduled, for both delays and ``run_at``."""
DELAY_TOO_FAR_ERROR = f"total delay must be at most {MAX_SCHEDULE_HORIZON.days} days"
RUN_AT_TOO_FAR_ERROR = f"run_at must be at most {MAX_SCHEDULE_HORIZON.days} days in the future"


def register_scheduling_tools(mcp: FastMCP) -> None:
    """Register scheduling tools on the provided MCP server."""

    mcp.tool(
        name="schedule_task",
        description=(
            "Schedule a one-shot deferred follow-up for the current Telegram chat. "
            "Prefer relative delay inputs for requests such as 'in 30 seconds' or 'in 10 minutes'. "
            "run_at must not be in the past. Texts are limited to "
            f"{MAX_TASK_TEXT_LENGTH} characters and each chat has a cap on pending tasks. "
            "A prompt_agent task cannot be scheduled from inside a scheduled prompt; use notify there."
        ),
    )(schedule_task)


async def schedule_task(  # noqa: PLR0911,PLR0913
    mode: str,
    run_at: str | None = None,
    delay_seconds: int | None = None,
    delay_minutes: int | None = None,
    delay_hours: int | None = None,
    prompt_text: str | None = None,
    notify_text: str | None = None,
    session_id: str | None = None,
) -> dict[str, object]:
    def fail(error: str) -> dict[str, object]:
        return {"ok": False, "error": error}

    context = resolve_request_context(session_id=session_id)
    if isinstance(context, str):
        return fail(context)

    if mode not in {"notify", "prompt_agent"}:
        return fail("mode must be one of: notify, prompt_agent")
    if mode == "notify" and not (notify_text or "").strip():
        return fail("notify mode requires notify_text")
    if mode == "prompt_agent" and not (prompt_text or "").strip():
        return fail("prompt_agent mode requires prompt_text")

    try:
        run_at_dt = resolve_run_at(
            run_at=run_at,
            delay_seconds=delay_seconds,
            delay_minutes=delay_minutes,
            delay_hours=delay_hours,
        )
    except ValueError as exc:
        return fail(str(exc))

    try:
        store = load_scheduled_task_store()
    except RuntimeError as exc:
        return fail(str(exc))
    try:
        task = store.create_task(
            chat_id=context.chat_id,
            message_thread_id=context.thread_id,
            session_id=context.session_id,
            mode=cast(ScheduledTaskMode, mode),
            prompt_text=prompt_text,
            notify_text=notify_text,
            run_at=run_at_dt,
            from_agent=True,
        )
    except ScheduledTaskRejectedError as exc:
        return fail(str(exc))
    return {
        "ok": True,
        "task_id": task.id,
        "chat_id": task.chat_id,
        "anchor_message_id": task.anchor_message_id,
        "run_at": task.run_at.isoformat(),
        "summary": format_scheduled_summary(run_at_dt),
    }


_STORES: dict[tuple[str, int], ScheduledTaskStore] = {}


def load_scheduled_task_store() -> ScheduledTaskStore:
    """Return the initialized scheduled-task store for the configured database, creating it once."""

    db_path_raw = os.getenv(ACP_SCHEDULED_TASKS_DB_ENV, "").strip()
    if not db_path_raw:
        raise RuntimeError(MISSING_SCHEDULED_DB_ERROR)
    max_tasks_per_chat = load_max_tasks_per_chat()
    cache_key = (db_path_raw, max_tasks_per_chat)
    store = _STORES.get(cache_key)
    if store is None:
        store = ScheduledTaskStore(Path(db_path_raw).expanduser(), max_tasks_per_chat=max_tasks_per_chat)
        store.initialize()
        _STORES[cache_key] = store
    return store


def load_max_tasks_per_chat() -> int:
    """Read the per-chat task cap injected by the bot, falling back to the default when unset."""

    raw = os.getenv(ACP_MAX_SCHEDULED_TASKS_PER_CHAT_ENV, "").strip()
    if not raw:
        return DEFAULT_MAX_SCHEDULED_TASKS_PER_CHAT
    try:
        limit = int(raw)
    except ValueError:
        limit = 0
    if limit <= 0:
        msg = f"{ACP_MAX_SCHEDULED_TASKS_PER_CHAT_ENV} must be a positive integer, got {raw!r}"
        raise RuntimeError(msg)
    return limit


def format_scheduled_summary(run_at: datetime) -> str:
    """Render a short summary suitable for the agent's scheduling confirmation."""

    timestamp = run_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    return f"Scheduled for {timestamp}."


def resolve_run_at(
    *,
    run_at: str | None,
    delay_seconds: int | None,
    delay_minutes: int | None,
    delay_hours: int | None,
) -> datetime:
    """Resolve an execution time from an absolute timestamp or relative delay inputs."""

    delays = [value for value in (delay_seconds, delay_minutes, delay_hours) if value is not None]
    if run_at is not None and delays:
        raise ValueError(MIXED_RUN_AT_AND_DELAY_ERROR)
    now = datetime.now(UTC)
    if run_at is not None:
        parsed = parse_utc_timestamp(run_at)
        ensure_run_at_not_in_past(parsed, now=now)
        if parsed - now > MAX_SCHEDULE_HORIZON:
            raise ValueError(RUN_AT_TOO_FAR_ERROR)
        return parsed
    if not delays:
        raise ValueError(RUN_AT_OR_DELAY_ERROR)
    if any(value < 0 for value in delays):
        raise ValueError(NEGATIVE_DELAY_ERROR)
    # Sum as plain ints and bound-check before building a timedelta, which overflows on huge values.
    total_seconds = (delay_seconds or 0) + (delay_minutes or 0) * 60 + (delay_hours or 0) * 3600
    if total_seconds > MAX_SCHEDULE_HORIZON.total_seconds():
        raise ValueError(DELAY_TOO_FAR_ERROR)
    return now + timedelta(seconds=total_seconds)
