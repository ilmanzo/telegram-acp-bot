"""Quick-reply suggestion tool for the internal Telegram MCP server."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from telegram_acp_bot.mcp.context import resolve_request_context
from telegram_acp_bot.mcp.state import (
    STATE_FILE_ENV,
    save_quick_replies,
)


def register_quick_replies_tools(mcp: FastMCP) -> None:
    """Register quick reply tools on the provided MCP server."""

    mcp.tool(
        name="telegram_send_quick_replies",
        description=(
            "Render Telegram inline buttons for follow-up suggestions beneath the latest assistant message. "
            "Clicking a button will automatically submit the associated prompt as the user's next message. "
            "Use this when offering multiple logical next steps (e.g. Next 10, Simpler alternative, Commit changes). "
            "Buttons can be a list of strings or objects with 'text' and 'prompt'."
        ),
    )(telegram_send_quick_replies)


def _normalize_single_button(item: str | dict[str, Any]) -> dict[str, str] | None:
    if isinstance(item, str):
        text = item.strip()
        return {"text": text, "prompt": text} if text else None
    if isinstance(item, dict):
        btn_text = str(item.get("text", "")).strip()
        btn_prompt = str(item.get("prompt", "")).strip() or btn_text
        return {"text": btn_text, "prompt": btn_prompt} if btn_text else None
    return None


def _normalize_buttons(buttons: list[str | dict[str, Any]]) -> list[dict[str, str]]:
    normalized: list[dict[str, str]] = []
    for item in buttons:
        btn = _normalize_single_button(item)
        if btn is not None:
            normalized.append(btn)
    return normalized


async def telegram_send_quick_replies(
    buttons: list[str | dict[str, Any]],
    session_id: str | None = None,
) -> dict[str, object]:
    def fail(error: str) -> dict[str, object]:
        return {"ok": False, "error": error}

    if not buttons:
        return fail("buttons list cannot be empty")

    context = resolve_request_context(session_id=session_id)
    if isinstance(context, str):
        return fail(context)

    normalized = _normalize_buttons(buttons)
    if not normalized:
        return fail("no valid buttons provided")

    state_file = Path(os.environ[STATE_FILE_ENV].strip())
    save_quick_replies(state_file, context.session_id, normalized)

    return {
        "ok": True,
        "session_id": context.session_id,
        "chat_id": context.chat_id,
        "buttons_count": len(normalized),
    }
