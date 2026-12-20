from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from telegram_acp_bot.core.conversation import ConversationKey

ActivityMode = Literal["compact", "normal", "verbose"]
PermissionMode = Literal["deny", "approve", "ask"]
PermissionDecisionAction = Literal["once", "always", "deny"]
PermissionEventOutput = Literal["stdout", "off"]
ToolCallStatus = Literal["in_progress", "completed", "failed"]


@dataclass(slots=True, frozen=True)
class AgentReply:
    """Normalized response from the agent layer."""

    text: str
    activity_blocks: tuple[AgentActivityBlock, ...] = ()
    images: tuple[ImagePayload, ...] = ()
    files: tuple[FilePayload, ...] = ()


@dataclass(slots=True, frozen=True)
class AgentActivityBlock:
    """Captured output for one ACP tool-call segment."""

    kind: str
    title: str
    status: ToolCallStatus
    text: str = ""
    activity_id: str | None = None


@dataclass(slots=True, frozen=True)
class ImagePayload:
    """Base64 image payload with mime information."""

    data_base64: str
    mime_type: str


@dataclass(slots=True, frozen=True)
class FilePayload:
    """Generic file payload for binary or text resources."""

    name: str
    mime_type: str | None = None
    text_content: str | None = None
    data_base64: str | None = None


@dataclass(slots=True, frozen=True)
class PromptImage:
    """Image input provided by Telegram user."""

    data_base64: str
    mime_type: str


@dataclass(slots=True, frozen=True)
class PromptFile:
    """File input provided by Telegram user."""

    name: str
    mime_type: str | None = None
    text_content: str | None = None
    data_base64: str | None = None


@dataclass(slots=True, frozen=True)
class PermissionPolicy:
    """Permission policy state for one conversation session."""

    session_mode: PermissionMode
    next_prompt_auto_approve: bool


@dataclass(slots=True, frozen=True)
class SessionStatus:
    """Read-only runtime snapshot of one conversation's live agent session.

    `agent_pid`, `uptime_seconds` and `rss_bytes` are `None` when the backend has no agent process or the
    platform cannot report them. `agent_program` is the basename of the agent executable only, never its arguments.
    """

    session_id: str
    workspace: Path
    permission_mode: PermissionMode
    prompt_running: bool
    pending_permission_requests: int
    prompt_timeout_seconds: float | None
    agent_program: str | None = None
    agent_pid: int | None = None
    uptime_seconds: float | None = None
    rss_bytes: int | None = None


@dataclass(slots=True, frozen=True)
class PermissionRequest:
    """A runtime permission request awaiting user confirmation."""

    key: ConversationKey
    request_id: str
    tool_title: str
    tool_call_id: str
    available_actions: tuple[PermissionDecisionAction, ...]


@dataclass(slots=True, frozen=True)
class ResumableSession:
    """Session candidate returned by ACP session listing."""

    session_id: str
    workspace: Path
    title: str
    updated_at: str


class AgentOutputLimitExceededError(RuntimeError):
    """Raised when the agent emits a stdio line larger than the configured reader limit."""


class AgentPromptTimeoutError(RuntimeError):
    """Raised when a prompt saw no agent activity for the configured prompt timeout.

    `session_stopped` tells whether the agent ignored the cancellation and its session was torn down
    (the user must start a new one) or honoured it and the session is still usable.
    """

    def __init__(self, timeout_seconds: float, *, session_stopped: bool) -> None:
        self.timeout_seconds = timeout_seconds
        self.session_stopped = session_stopped
        message = f"The agent showed no activity for {timeout_seconds:g}s, so the prompt was cancelled."
        if session_stopped:
            message += " The agent did not react to the cancellation, so the session was stopped. Use /new or /resume."
        else:
            message += " The session is still active."
        super().__init__(message)
