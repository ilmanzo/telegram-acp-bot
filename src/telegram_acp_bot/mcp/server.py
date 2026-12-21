"""Internal MCP server exposed by the Telegram ACP bot."""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP

from telegram_acp_bot.mcp.tools.attachments import register_attachment_tools
from telegram_acp_bot.mcp.tools.quick_replies import register_quick_replies_tools
from telegram_acp_bot.mcp.tools.reactions import STANDARD_REACTION_EMOJI_LIST, register_reaction_tools
from telegram_acp_bot.mcp.tools.scheduling import register_scheduling_tools

__all__ = ["main", "mcp", "telegram_channel_info"]

mcp = FastMCP(
    name="telegram-channel",
    instructions=(
        "Channel helper tools for Telegram clients. Use these tools when you need channel-specific behavior. "
        "Telegram-native lightweight actions such as reactions can be appropriate for concise acknowledgement, "
        "celebration, or affirmation when a full text reply would be noisier than necessary."
    ),
)


@mcp.tool(
    name="telegram_channel_info",
    description="Return capabilities currently exposed by the Telegram channel MCP server.",
)
def telegram_channel_info() -> dict[str, object]:
    return {
        "supports_attachment_delivery": True,
        "supports_message_reactions": True,
        "supported_reaction_emojis": STANDARD_REACTION_EMOJI_LIST,
        "supports_scheduled_tasks": True,
        "supports_followup_buttons": True,
        "status": "active",
    }


register_attachment_tools(mcp)
register_reaction_tools(mcp)
register_scheduling_tools(mcp)
register_quick_replies_tools(mcp)


def main() -> None:
    """Run the MCP server over stdio."""

    mcp.run("stdio")


if __name__ == "__main__":  # pragma: no cover
    main()
