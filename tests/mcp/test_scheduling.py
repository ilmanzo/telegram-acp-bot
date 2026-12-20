"""Tests for MCP scheduling tools."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest

from telegram_acp_bot.scheduled_tasks import (
    ACP_MAX_SCHEDULED_TASKS_PER_CHAT_ENV,
    DEFAULT_MAX_SCHEDULED_TASKS_PER_CHAT,
    MAX_TASK_TEXT_LENGTH,
)
from telegram_acp_bot.scheduled_tasks.models import RUN_AT_PAST_TOLERANCE
from tests.mcp.support import (
    ACP_SCHEDULED_TASKS_DB_ENV,
    STATE_FILE_ENV,
    TEST_SCHEDULED_CHAT_ID,
    TOKEN_ENV,
    ScheduledTaskStore,
    mcp_channel,
    save_session_chat_map,
)


def future_run_at(**delta: float) -> str:
    return (datetime.now(UTC) + timedelta(**(delta or {"hours": 1}))).isoformat()


@pytest.fixture
def scheduling_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the MCP tool at a fresh state file and database; return the database path."""
    state_file = tmp_path / "state.json"
    scheduled_db = tmp_path / "scheduled.sqlite3"
    save_session_chat_map(state_file, {"s1": TEST_SCHEDULED_CHAT_ID})
    monkeypatch.setenv(TOKEN_ENV, "TOKEN")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))
    monkeypatch.setenv(ACP_SCHEDULED_TASKS_DB_ENV, str(scheduled_db))
    monkeypatch.delenv(ACP_MAX_SCHEDULED_TASKS_PER_CHAT_ENV, raising=False)
    return scheduled_db


@pytest.mark.asyncio
async def test_schedule_task_persists_unanchored_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state_file = tmp_path / "state.json"
    scheduled_db = tmp_path / "scheduled.sqlite3"
    save_session_chat_map(state_file, {"s1": 123})
    monkeypatch.setenv(TOKEN_ENV, "TOKEN")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))
    monkeypatch.setenv(ACP_SCHEDULED_TASKS_DB_ENV, str(scheduled_db))

    result = await mcp_channel.schedule_task(
        run_at=future_run_at(),
        mode="notify",
        notify_text="Review the PR now",
    )

    store = ScheduledTaskStore(scheduled_db)
    task = store.get_task(cast(str, result["task_id"]))

    assert result["ok"] is True
    assert result["anchor_message_id"] is None
    assert task is not None
    assert task.chat_id == TEST_SCHEDULED_CHAT_ID
    assert task.session_id == "s1"
    assert task.anchor_message_id is None
    assert task.mode == "notify"
    assert task.notify_text == "Review the PR now"


@pytest.mark.asyncio
async def test_schedule_task_rejects_invalid_timestamp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state_file = tmp_path / "state.json"
    scheduled_db = tmp_path / "scheduled.sqlite3"
    save_session_chat_map(state_file, {"s1": 123})
    monkeypatch.setenv(TOKEN_ENV, "TOKEN")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))
    monkeypatch.setenv(ACP_SCHEDULED_TASKS_DB_ENV, str(scheduled_db))

    result = await mcp_channel.schedule_task(
        run_at="2026-03-30T21:00:00",
        mode="notify",
        notify_text="Review the PR now",
    )

    assert result["ok"] is False
    assert "timezone" in cast(str, result["error"])


@pytest.mark.asyncio
async def test_schedule_task_rejects_invalid_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state_file = tmp_path / "state.json"
    scheduled_db = tmp_path / "scheduled.sqlite3"
    save_session_chat_map(state_file, {"s1": TEST_SCHEDULED_CHAT_ID})
    monkeypatch.setenv(TOKEN_ENV, "TOKEN")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))
    monkeypatch.setenv(ACP_SCHEDULED_TASKS_DB_ENV, str(scheduled_db))

    result = await mcp_channel.schedule_task(
        run_at=future_run_at(),
        mode="later",
        notify_text="Review the PR now",
    )

    assert result["ok"] is False
    assert "mode must be one of" in cast(str, result["error"])


@pytest.mark.asyncio
async def test_schedule_task_requires_notify_text_for_notify_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state_file = tmp_path / "state.json"
    scheduled_db = tmp_path / "scheduled.sqlite3"
    save_session_chat_map(state_file, {"s1": TEST_SCHEDULED_CHAT_ID})
    monkeypatch.setenv(TOKEN_ENV, "TOKEN")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))
    monkeypatch.setenv(ACP_SCHEDULED_TASKS_DB_ENV, str(scheduled_db))

    result = await mcp_channel.schedule_task(
        run_at=future_run_at(),
        mode="notify",
    )

    assert result["ok"] is False
    assert result["error"] == "notify mode requires notify_text"


@pytest.mark.asyncio
async def test_schedule_task_requires_prompt_text_for_prompt_agent_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state_file = tmp_path / "state.json"
    scheduled_db = tmp_path / "scheduled.sqlite3"
    save_session_chat_map(state_file, {"s1": TEST_SCHEDULED_CHAT_ID})
    monkeypatch.setenv(TOKEN_ENV, "TOKEN")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))
    monkeypatch.setenv(ACP_SCHEDULED_TASKS_DB_ENV, str(scheduled_db))

    result = await mcp_channel.schedule_task(
        run_at=future_run_at(),
        mode="prompt_agent",
    )

    assert result["ok"] is False
    assert result["error"] == "prompt_agent mode requires prompt_text"


@pytest.mark.asyncio
async def test_schedule_task_accepts_relative_delay_inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state_file = tmp_path / "state.json"
    scheduled_db = tmp_path / "scheduled.sqlite3"
    save_session_chat_map(state_file, {"s1": TEST_SCHEDULED_CHAT_ID})
    monkeypatch.setenv(TOKEN_ENV, "TOKEN")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))
    monkeypatch.setenv(ACP_SCHEDULED_TASKS_DB_ENV, str(scheduled_db))

    before = mcp_channel.datetime.now(mcp_channel.UTC)
    result = await mcp_channel.schedule_task(
        mode="notify",
        notify_text="Review the PR now",
        delay_minutes=10,
    )
    after = mcp_channel.datetime.now(mcp_channel.UTC)
    scheduled = mcp_channel.parse_utc_timestamp(str(result["run_at"]))

    assert result["ok"] is True
    assert before <= scheduled - mcp_channel.timedelta(minutes=10) <= after


@pytest.mark.asyncio
async def test_schedule_task_rejects_mixed_absolute_and_relative_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state_file = tmp_path / "state.json"
    scheduled_db = tmp_path / "scheduled.sqlite3"
    save_session_chat_map(state_file, {"s1": TEST_SCHEDULED_CHAT_ID})
    monkeypatch.setenv(TOKEN_ENV, "TOKEN")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))
    monkeypatch.setenv(ACP_SCHEDULED_TASKS_DB_ENV, str(scheduled_db))

    result = await mcp_channel.schedule_task(
        run_at=future_run_at(),
        mode="notify",
        notify_text="Review the PR now",
        delay_seconds=30,
    )

    assert result["ok"] is False
    assert result["error"] == "provide either run_at or delay inputs, not both"


@pytest.mark.asyncio
async def test_schedule_task_requires_absolute_or_relative_time_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state_file = tmp_path / "state.json"
    scheduled_db = tmp_path / "scheduled.sqlite3"
    save_session_chat_map(state_file, {"s1": TEST_SCHEDULED_CHAT_ID})
    monkeypatch.setenv(TOKEN_ENV, "TOKEN")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))
    monkeypatch.setenv(ACP_SCHEDULED_TASKS_DB_ENV, str(scheduled_db))

    result = await mcp_channel.schedule_task(
        mode="notify",
        notify_text="Review the PR now",
    )

    assert result["ok"] is False
    assert result["error"] == "provide run_at or at least one delay input"


@pytest.mark.asyncio
async def test_schedule_task_rejects_negative_delay_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state_file = tmp_path / "state.json"
    scheduled_db = tmp_path / "scheduled.sqlite3"
    save_session_chat_map(state_file, {"s1": TEST_SCHEDULED_CHAT_ID})
    monkeypatch.setenv(TOKEN_ENV, "TOKEN")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))
    monkeypatch.setenv(ACP_SCHEDULED_TASKS_DB_ENV, str(scheduled_db))

    result = await mcp_channel.schedule_task(
        mode="notify",
        notify_text="Review the PR now",
        delay_seconds=-1,
    )

    assert result["ok"] is False
    assert result["error"] == "delay inputs must be zero or positive"


@pytest.mark.asyncio
async def test_schedule_task_reports_missing_scheduled_db_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    state_file = tmp_path / "state.json"
    save_session_chat_map(state_file, {"s1": TEST_SCHEDULED_CHAT_ID})
    monkeypatch.setenv(TOKEN_ENV, "TOKEN")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))
    monkeypatch.delenv(ACP_SCHEDULED_TASKS_DB_ENV, raising=False)

    result = await mcp_channel.schedule_task(
        run_at=future_run_at(),
        mode="notify",
        notify_text="Review the PR now",
    )

    assert result["ok"] is False
    assert result["error"] == f"missing {ACP_SCHEDULED_TASKS_DB_ENV}"


@pytest.mark.asyncio
async def test_schedule_task_reports_context_resolution_error(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    monkeypatch.delenv(STATE_FILE_ENV, raising=False)

    result = await mcp_channel.schedule_task(
        run_at=future_run_at(),
        mode="notify",
        notify_text="Review the PR now",
    )

    assert result["ok"] is False
    assert result["error"] == f"missing {TOKEN_ENV}"


MAX_DELAY_SECONDS = int(mcp_channel.MAX_SCHEDULE_HORIZON.total_seconds())


def _resolve(**overrides: str | int | None):
    inputs = {"run_at": None, "delay_seconds": None, "delay_minutes": None, "delay_hours": None} | overrides
    return mcp_channel.resolve_run_at(**inputs)  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"delay_hours": 10**12},
        {"delay_hours": 10**30},
        {"delay_minutes": 10**30},
        {"delay_seconds": 10**30},
        {"delay_seconds": MAX_DELAY_SECONDS + 1},
        {"delay_minutes": MAX_DELAY_SECONDS // 60 + 1},
        {"delay_hours": MAX_DELAY_SECONDS // 3600 + 1},
        {"delay_hours": MAX_DELAY_SECONDS // 3600, "delay_minutes": 60 * 24 * 365, "delay_seconds": 1},
    ],
)
def test_resolve_run_at_rejects_delay_beyond_horizon(kwargs: dict[str, int]):
    with pytest.raises(ValueError, match="at most"):
        _resolve(**kwargs)


def test_resolve_run_at_accepts_delay_at_horizon():
    before = mcp_channel.datetime.now(mcp_channel.UTC)
    result = _resolve(delay_seconds=MAX_DELAY_SECONDS)
    assert result - before <= mcp_channel.MAX_SCHEDULE_HORIZON + mcp_channel.timedelta(seconds=5)


@pytest.mark.parametrize(
    "run_at",
    [
        "9999-12-31T23:59:59+00:00",
        "9999-12-31T23:59:59-05:00",
        "0001-01-01T00:00:00+05:00",
    ],
)
def test_resolve_run_at_rejects_run_at_outside_horizon_or_range(run_at: str):
    with pytest.raises(ValueError, match=r"run_at|date range"):
        _resolve(run_at=run_at)


def test_resolve_run_at_accepts_run_at_within_horizon():
    target = mcp_channel.datetime.now(mcp_channel.UTC) + mcp_channel.timedelta(days=30)
    assert _resolve(run_at=target.isoformat()) == target


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [{"delay_hours": 10**12}, {"run_at": "9999-12-31T23:59:59-05:00"}])
async def test_schedule_task_returns_error_for_out_of_range_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kwargs: dict[str, object],
):
    state_file = tmp_path / "state.json"
    save_session_chat_map(state_file, {"s1": TEST_SCHEDULED_CHAT_ID})
    monkeypatch.setenv(TOKEN_ENV, "TOKEN")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))
    monkeypatch.setenv(ACP_SCHEDULED_TASKS_DB_ENV, str(tmp_path / "scheduled.sqlite3"))

    result = await mcp_channel.schedule_task(mode="notify", notify_text="x", **kwargs)  # ty: ignore[invalid-argument-type]

    assert result["ok"] is False
    assert isinstance(result["error"], str)


@pytest.mark.asyncio
@pytest.mark.usefixtures("scheduling_env")
async def test_schedule_task_rejects_run_at_in_the_past():
    past = (datetime.now(UTC) - RUN_AT_PAST_TOLERANCE - timedelta(minutes=1)).isoformat()

    result = await mcp_channel.schedule_task(mode="notify", notify_text="x", run_at=past)

    assert result["ok"] is False
    assert "in the past" in cast(str, result["error"])


@pytest.mark.asyncio
async def test_schedule_task_accepts_run_at_within_past_tolerance(scheduling_env: Path):
    just_now = (datetime.now(UTC) - RUN_AT_PAST_TOLERANCE / 2).isoformat()

    result = await mcp_channel.schedule_task(mode="notify", notify_text="x", run_at=just_now)

    assert result["ok"] is True
    assert ScheduledTaskStore(scheduling_env).get_task(cast(str, result["task_id"])) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("delay", [{"delay_seconds": 0}, {"delay_minutes": 0}, {"delay_hours": 0}])
async def test_schedule_task_accepts_zero_delay_as_run_now(scheduling_env: Path, delay: dict[str, int]):
    before = datetime.now(UTC)

    result = await mcp_channel.schedule_task(mode="notify", notify_text="x", **delay)  # ty: ignore[invalid-argument-type]

    assert result["ok"] is True
    task = ScheduledTaskStore(scheduling_env).get_task(cast(str, result["task_id"]))
    assert task is not None
    assert before <= task.run_at <= datetime.now(UTC)


@pytest.mark.asyncio
async def test_schedule_task_enforces_default_per_chat_cap(scheduling_env: Path):
    store = ScheduledTaskStore(scheduling_env)
    store.initialize()
    for _ in range(DEFAULT_MAX_SCHEDULED_TASKS_PER_CHAT):
        assert (await mcp_channel.schedule_task(mode="notify", notify_text="x", delay_hours=1))["ok"] is True

    result = await mcp_channel.schedule_task(mode="notify", notify_text="x", delay_hours=1)

    assert result["ok"] is False
    assert f"limit {DEFAULT_MAX_SCHEDULED_TASKS_PER_CHAT}" in cast(str, result["error"])
    assert len(store.list_tasks_for_chat(chat_id=TEST_SCHEDULED_CHAT_ID, limit=100)) == (
        DEFAULT_MAX_SCHEDULED_TASKS_PER_CHAT
    )


@pytest.mark.asyncio
async def test_schedule_task_cap_follows_env_limit(scheduling_env: Path, monkeypatch: pytest.MonkeyPatch):
    del scheduling_env
    monkeypatch.setenv(ACP_MAX_SCHEDULED_TASKS_PER_CHAT_ENV, "2")
    for _ in range(2):
        assert (await mcp_channel.schedule_task(mode="notify", notify_text="x", delay_hours=1))["ok"] is True

    result = await mcp_channel.schedule_task(mode="notify", notify_text="x", delay_hours=1)

    assert result["ok"] is False
    assert "limit 2" in cast(str, result["error"])


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["many", "0", "-3", "1.5"])
async def test_schedule_task_reports_invalid_limit_env(
    scheduling_env: Path, monkeypatch: pytest.MonkeyPatch, value: str
):
    del scheduling_env
    monkeypatch.setenv(ACP_MAX_SCHEDULED_TASKS_PER_CHAT_ENV, value)

    result = await mcp_channel.schedule_task(mode="notify", notify_text="x", delay_hours=1)

    assert result["ok"] is False
    assert ACP_MAX_SCHEDULED_TASKS_PER_CHAT_ENV in cast(str, result["error"])


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "field"), [("notify", "notify_text"), ("prompt_agent", "prompt_text")])
async def test_schedule_task_rejects_overlong_text(scheduling_env: Path, mode: str, field: str):
    del scheduling_env

    result = await mcp_channel.schedule_task(mode=mode, delay_hours=1, **{field: "x" * (MAX_TASK_TEXT_LENGTH + 1)})  # ty: ignore[invalid-argument-type]

    assert result["ok"] is False
    assert str(MAX_TASK_TEXT_LENGTH) in cast(str, result["error"])


def _mark_running_prompt_task(db_path: Path) -> None:
    store = ScheduledTaskStore(db_path)
    store.initialize()
    task = store.create_task(
        chat_id=TEST_SCHEDULED_CHAT_ID,
        mode="prompt_agent",
        prompt_text="scheduled prompt",
        run_at=datetime.now(UTC),
    )
    with sqlite3.connect(db_path) as connection:
        connection.execute("UPDATE scheduled_tasks SET status = 'running' WHERE id = ?", (task.id,))


@pytest.mark.asyncio
async def test_schedule_task_rejects_prompt_agent_while_a_scheduled_prompt_runs(scheduling_env: Path):
    _mark_running_prompt_task(scheduling_env)

    result = await mcp_channel.schedule_task(mode="prompt_agent", prompt_text="again", delay_hours=1)

    assert result["ok"] is False
    assert "scheduled prompt is running" in cast(str, result["error"])
    assert len(ScheduledTaskStore(scheduling_env).list_tasks_for_chat(chat_id=TEST_SCHEDULED_CHAT_ID)) == 1


@pytest.mark.asyncio
async def test_schedule_task_allows_notify_while_a_scheduled_prompt_runs(scheduling_env: Path):
    _mark_running_prompt_task(scheduling_env)

    result = await mcp_channel.schedule_task(mode="notify", notify_text="done", delay_hours=1)

    assert result["ok"] is True


@pytest.mark.asyncio
async def test_schedule_task_allows_prompt_agent_when_no_scheduled_prompt_runs(scheduling_env: Path):
    del scheduling_env

    result = await mcp_channel.schedule_task(mode="prompt_agent", prompt_text="later", delay_hours=1)

    assert result["ok"] is True
