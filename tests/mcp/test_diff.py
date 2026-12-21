"""Tests for MCP diff delivery tools."""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.fastmcp import FastMCP

from telegram_acp_bot.mcp.tools.diff import register_diff_tools, telegram_send_diff
from tests.mcp.support import (
    STATE_FILE_ENV,
    TOKEN_ENV,
    save_last_session_id,
    save_session_chat_map,
)


@pytest.mark.asyncio
async def test_telegram_send_diff_empty():
    result = await telegram_send_diff(diff_text="   ")
    assert result["ok"] is False
    assert result["error"] == "diff_text cannot be empty"


@pytest.mark.asyncio
async def test_telegram_send_diff_missing_context(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    result = await telegram_send_diff(diff_text="diff --git a/x b/x")
    assert result["ok"] is False
    assert "token" in str(result["error"]).lower() or "missing" in str(result["error"]).lower()


@pytest.mark.asyncio
async def test_telegram_send_diff_short_as_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker):
    state_file = tmp_path / "state.json"
    save_session_chat_map(state_file, {"s1": 123})
    save_last_session_id(state_file, "s1")
    monkeypatch.setenv(TOKEN_ENV, "TOKEN")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))

    bot = mocker.AsyncMock()
    mocker.patch("telegram_acp_bot.mcp.tools.diff.Bot", return_value=bot)

    diff = "--- a/x\n+++ b/x\n@@ -1 +1 @@\n-old\n+new"
    result = await telegram_send_diff(diff_text=diff, title="my change")

    assert result["ok"] is True
    assert result["delivered_as"] == "message"
    assert result["name"] == "my_change.diff"
    bot.send_message.assert_awaited_once()
    bot.send_document.assert_not_called()


@pytest.mark.asyncio
async def test_telegram_send_diff_long_as_document(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker):
    state_file = tmp_path / "state.json"
    save_session_chat_map(state_file, {"s1": 123}, {"s1": 456})
    monkeypatch.setenv(TOKEN_ENV, "TOKEN")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))

    bot = mocker.AsyncMock()
    mocker.patch("telegram_acp_bot.mcp.tools.diff.Bot", return_value=bot)

    huge_diff = "--- a/file\n+++ b/file\n" + ("+line\n" * 600)
    result = await telegram_send_diff(diff_text=huge_diff, session_id="s1")

    assert result["ok"] is True
    assert result["delivered_as"] == "document"
    assert result["name"] == "changes.diff"
    bot.send_document.assert_awaited_once()
    bot.send_message.assert_not_called()


def test_register_diff_tools():
    app = FastMCP("test")
    register_diff_tools(app)
    assert "telegram_send_diff" in app._tool_manager._tools
