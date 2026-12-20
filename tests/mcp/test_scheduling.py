"""Tests for MCP scheduling tools."""

from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest

from tests.mcp.support import (
    ACP_SCHEDULED_TASKS_DB_ENV,
    STATE_FILE_ENV,
    TEST_SCHEDULED_CHAT_ID,
    TOKEN_ENV,
    ScheduledTaskStore,
    mcp_channel,
    save_session_chat_map,
)


@pytest.mark.asyncio
async def test_schedule_task_persists_unanchored_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state_file = tmp_path / "state.json"
    scheduled_db = tmp_path / "scheduled.sqlite3"
    save_session_chat_map(state_file, {"s1": 123})
    monkeypatch.setenv(TOKEN_ENV, "TOKEN")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))
    monkeypatch.setenv(ACP_SCHEDULED_TASKS_DB_ENV, str(scheduled_db))

    result = await mcp_channel.schedule_task(
        run_at="2026-03-30T21:00:00+00:00",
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
        run_at="2026-03-30T21:00:00+00:00",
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
        run_at="2026-03-30T21:00:00+00:00",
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
        run_at="2026-03-30T21:00:00+00:00",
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
        run_at="2026-03-30T21:00:00+00:00",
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
        run_at="2026-03-30T21:00:00+00:00",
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
        run_at="2026-03-30T21:00:00+00:00",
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
