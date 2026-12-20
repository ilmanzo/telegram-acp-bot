from __future__ import annotations

import json
from pathlib import Path

import pytest

from telegram_acp_bot.mcp.state import (
    STATE_FILE_ENV,
    TOKEN_ENV,
    load_and_clear_quick_replies,
    save_session_chat_map,
)
from telegram_acp_bot.mcp.tools.quick_replies import telegram_send_quick_replies

EXPECTED_CHAT_ID = 123
EXPECTED_BUTTONS = 2


@pytest.mark.asyncio
async def test_send_quick_replies_empty_fails():
    res = await telegram_send_quick_replies([])
    assert res["ok"] is False
    assert "cannot be empty" in str(res["error"])


@pytest.mark.asyncio
async def test_send_quick_replies_missing_context(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    monkeypatch.delenv(STATE_FILE_ENV, raising=False)
    res = await telegram_send_quick_replies(["Next 10"])
    assert res["ok"] is False
    assert "missing" in str(res["error"])


@pytest.mark.asyncio
async def test_send_quick_replies_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state_file = tmp_path / "state.json"
    save_session_chat_map(state_file, {"s1": 123})
    monkeypatch.setenv(TOKEN_ENV, "fake-token")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))

    buttons = ["Next 10", {"text": "Commit", "prompt": "Commit and push"}, "  "]
    res = await telegram_send_quick_replies(buttons, session_id="s1")
    assert res["ok"] is True
    assert res["session_id"] == "s1"
    assert res["chat_id"] == EXPECTED_CHAT_ID
    assert res["buttons_count"] == EXPECTED_BUTTONS

    # Verify state persistence and clear
    saved = load_and_clear_quick_replies(state_file, "s1")
    assert saved == [
        {"text": "Next 10", "prompt": "Next 10"},
        {"text": "Commit", "prompt": "Commit and push"},
    ]

    # After clearing, it should be empty
    assert load_and_clear_quick_replies(state_file, "s1") == []


@pytest.mark.asyncio
async def test_send_quick_replies_no_valid_buttons(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state_file = tmp_path / "state.json"
    save_session_chat_map(state_file, {"s1": 123})
    monkeypatch.setenv(TOKEN_ENV, "fake-token")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))

    res = await telegram_send_quick_replies(["   ", {"text": ""}], session_id="s1")
    assert res["ok"] is False
    assert "no valid buttons" in str(res["error"])


def test_state_quick_replies_atomic(tmp_path: Path):
    state_file = tmp_path / "state.json"
    save_session_chat_map(state_file, {"s1": 123})
    assert load_and_clear_quick_replies(state_file, "s1") == []
    assert load_and_clear_quick_replies(state_file, "non-existent") == []


@pytest.mark.asyncio
async def test_send_quick_replies_ignores_invalid_item_types(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state_file = tmp_path / "state.json"
    save_session_chat_map(state_file, {"s1": 123})
    monkeypatch.setenv(TOKEN_ENV, "fake-token")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))

    # 123 is neither str nor dict
    res = await telegram_send_quick_replies(["Valid button", 123], session_id="s1")  # type: ignore[list-item]
    assert res["ok"] is True
    assert res["buttons_count"] == 1


def test_state_load_quick_replies_malformed_not_list(tmp_path: Path):
    state_file = tmp_path / "state.json"
    save_session_chat_map(state_file, {"s1": 123})
    # Write malformed quick_replies where entry is a string not a list
    data = json.loads(state_file.read_text())
    data["quick_replies"] = {"s1": "not-a-list"}
    state_file.write_text(json.dumps(data))

    assert load_and_clear_quick_replies(state_file, "s1") == []
