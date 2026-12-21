"""Constants for the Telegram transport layer."""

from __future__ import annotations

PERMISSION_CALLBACK_PREFIX = "perm"
RESUME_CALLBACK_PREFIX = "resume"
BUSY_CALLBACK_PREFIX = "busy"
SCHEDULED_CALLBACK_PREFIX = "scheduled"
WS_CALLBACK_PREFIX = "ws"
QR_CALLBACK_PREFIX = "qr"
WS_GRID_COLUMNS = 2
QR_GRID_COLUMNS = 2
ABORT_CALLBACK_PREFIX = "abort"
ABORT_CALLBACK_PARTS = 2
ABORT_BUTTON_TEXT = "🛑 Stop"
SPILLOVER_THRESHOLD_CHARS = 3500
SPILLOVER_PREVIEW_CHARS = 1000
SPILLOVER_NOTICE = "\n\n*(Full output attached as document)*"
MAX_GIT_DIFF_CHARS = 3500
CALLBACK_DATA_PARTS = 2
PERMISSION_CALLBACK_PARTS = 3
RESUME_CALLBACK_PARTS = 3
BUSY_CALLBACK_PARTS = 2
SCHEDULED_CALLBACK_PARTS = 3
RESUME_EXPIRED_TEXT = "Selection expired. Run /resume again."
RESUME_INVALID_TEXT = "Invalid selection. Run /resume again."
BUSY_SENT_TEXT = "✅ Sent."
BUSY_QUEUED_TEXT = "⏳ Agent is busy. Your message is queued."
BUSY_STILL_QUEUED_TEXT = "Still queued."
BUSY_REPLACED_TEXT = "↪️ Replaced by a newer message. This one was not sent."
BUSY_NOT_QUEUED_TEXT = "This message is no longer queued."
MAX_RESUME_ARGS = 1
MAX_RESTART_ARGS = 2
RESUME_KEYBOARD_MAX_ROWS = 10
SCHEDULED_KEYBOARD_MAX_ROWS = 10
RESTART_EXIT_CODE = 75
TELEGRAM_MAX_UTF16_MESSAGE_LENGTH = 4096
BOT_COMMANDS: tuple[tuple[str, str], ...] = (
    ("start", "Start or resume in the default workspace"),
    ("new", "Create a new agent session [workspace]"),
    ("resume", "Resume a previous session [N|workspace]"),
    ("schedule", "Schedule a prompt for later [time prompt]"),
    ("scheduled", "List and cancel scheduled follow-ups"),
    ("mode", "Show or set activity mode [normal|compact|verbose]"),
    ("yolo", "Show or toggle YOLO mode [on|off]"),
    ("ws", "Switch workspace via aliases or inline picker [alias]"),
    ("git", "Run fast git operations [status|diff|log|commit]"),
    ("session", "Show the active session workspace"),
    ("status", "Show agent runtime status (PID, memory, queue)"),
    ("abort", "Force-abort the active agent process and clear prompt queue"),
    ("cancel", "Cancel the current agent operation"),
    ("stop", "Stop the current session"),
    ("clear", "Clear agent context without restarting session"),
    ("reset", "Clear agent context without restarting session"),
    ("restart", "Restart the bot [N [workspace]]"),
    ("help", "Show available commands"),
)
SCHEDULE_COMMAND_USAGE = (
    "Usage: `/schedule <time> <prompt>`\n\n"
    "Examples:\n"
    "  `/schedule 30m Check for new PRs`\n"
    "  `/schedule tomorrow 9am Review the build logs`\n"
    "  `/schedule 2h Review the build logs`\n"
    "  `/schedule 1d Send a weekly report`\n\n"
    "Time formats: `30s`, `10m`, `2h`, `1d`, natural-language dates, "
    "or ISO timestamp `2026-04-11T10:00:00+00:00`"
)
KIND_LABELS = {
    "think": "💡 Thinking",
    "execute": "⚙️ Running",
    "read": "📖 Reading",
    "edit": "✏️ Editing",
    "write": "✍️ Writing",
}
SEARCH_LABEL_WEB = "🌐 Searching web"
SEARCH_LABEL_NEUTRAL = "🔎 Querying"
REPLY_LABEL = "✍️ Replying"
ACTIVITY_MODE_CHOICES: tuple[str, ...] = ("normal", "compact", "verbose")
ACTIVITY_MODE_HELP = "normal, compact, or verbose"
