"""Diff-delivery tool for the internal Telegram MCP server."""

from __future__ import annotations

from io import BytesIO
from typing import Any

from mcp.server.fastmcp import FastMCP
from telegram import Bot, InputFile

from telegram_acp_bot.mcp.context import resolve_request_context
from telegram_acp_bot.telegram.constants import MAX_GIT_DIFF_CHARS


def register_diff_tools(mcp: FastMCP) -> None:
    """Register diff tools on the provided MCP server."""

    mcp.tool(
        name="telegram_send_diff",
        description=(
            "Send a code or git diff to the current Telegram chat as a document or formatted message. "
            "If session_id is omitted, the server auto-resolves it when possible. "
            "Diffs larger than 3,500 characters are delivered as a .diff document."
        ),
    )(telegram_send_diff)


async def telegram_send_diff(
    diff_text: str,
    title: str | None = None,
    session_id: str | None = None,
) -> dict[str, object]:
    def fail(error: str) -> dict[str, object]:
        return {"ok": False, "error": error}

    if not diff_text.strip():
        return fail("diff_text cannot be empty")

    context = resolve_request_context(session_id=session_id)
    if isinstance(context, str):
        return fail(context)

    bot = Bot(token=context.token)
    thread_kwargs: dict[str, Any] = {} if context.thread_id is None else {"message_thread_id": context.thread_id}
    clean_title = title or "changes"
    filename = f"{clean_title.replace(' ', '_')}.diff"

    if len(diff_text) > MAX_GIT_DIFF_CHARS:
        input_file = InputFile(BytesIO(diff_text.encode("utf-8")), filename=filename)
        caption = f"Diff: {clean_title} ({len(diff_text)} chars)"
        await bot.send_document(chat_id=context.chat_id, document=input_file, caption=caption, **thread_kwargs)
        delivered_as = "document"
    else:
        formatted = f"*{clean_title}*\n```diff\n{diff_text}\n```"
        await bot.send_message(chat_id=context.chat_id, text=formatted, parse_mode="Markdown", **thread_kwargs)
        delivered_as = "message"

    return {
        "ok": True,
        "session_id": context.session_id,
        "chat_id": context.chat_id,
        "delivered_as": delivered_as,
        "name": filename,
    }
