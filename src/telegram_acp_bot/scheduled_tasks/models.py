"""Domain models for deferred Telegram follow-ups."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from telegram_acp_bot.core.conversation import ConversationKey

ACP_SCHEDULED_TASKS_DB_ENV = "ACP_SCHEDULED_TASKS_DB"
ACP_MAX_SCHEDULED_TASKS_PER_CHAT_ENV = "ACP_MAX_SCHEDULED_TASKS_PER_CHAT"
DEFAULT_MAX_SCHEDULED_TASKS_PER_CHAT = 20
"""Default cap on `pending` plus `running` tasks per chat (all topics of a chat share the cap)."""
MAX_TASK_TEXT_LENGTH = 4000
"""Longest `prompt_text` or `notify_text`, in characters.

Telegram limits a message to 4096 characters, which bounds both a `/schedule` command and a `notify` reminder. 4000
leaves room for the command and time spec, so a prompt typed in Telegram always fits.
"""
RUN_AT_PAST_TOLERANCE = timedelta(seconds=30)
"""How far in the past a `run_at` may be and still count as "now".

Absorbs clock skew and the delay between an agent reading the clock and the tool call arriving. A task this late simply
runs on the next scheduler poll.
"""

ScheduledTaskMode = Literal["notify", "prompt_agent"]
ScheduledTaskStatus = Literal["pending", "running", "done", "failed", "cancelled"]


@dataclass(slots=True, frozen=True)
class ScheduledTask:
    """Persisted deferred task for one Telegram conversation: a chat, or one forum topic of it."""

    id: str
    chat_id: int
    message_thread_id: int | None
    session_id: str | None
    anchor_message_id: int | None
    mode: ScheduledTaskMode
    prompt_text: str | None
    notify_text: str | None
    run_at: datetime
    status: ScheduledTaskStatus
    attempt_count: int
    last_error: str | None
    claimed_at: datetime | None
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime
    updated_at: datetime

    @property
    def key(self) -> ConversationKey:
        """The conversation the task belongs to and replies in."""

        return ConversationKey(self.chat_id, self.message_thread_id)


class ScheduledTaskDeferredError(RuntimeError):
    """Raised when a due task should stay pending and retry later."""


class ScheduledTaskExecutionError(RuntimeError):
    """Raised when a due task cannot be completed successfully."""


class ScheduledTaskRejectedError(ValueError):
    """Raised when a task is refused by a scheduling limit; the message is safe to show to the user or the agent."""
