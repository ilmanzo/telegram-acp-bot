"""Internal data models and protocols for the Telegram transport layer."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from telegram import Update

from telegram_acp_bot.acp.models import (
    AgentActivityBlock,
    AgentReply,
    PermissionDecisionAction,
    PermissionMode,
    PermissionPolicy,
    PermissionRequest,
    PromptFile,
    PromptImage,
    ResumableSession,
    SessionStatus,
)
from telegram_acp_bot.core.conversation import ConversationKey


@dataclass(slots=True, frozen=True)
class _PromptInput:
    key: ConversationKey
    text: str
    images: tuple[PromptImage, ...]
    files: tuple[PromptFile, ...]
    cycle_id: str = field(default_factory=lambda: uuid4().hex[:12])


@dataclass(slots=True, frozen=True)
class _ResumeArgs:
    resume_index: int | None
    workspace: Path | None


@dataclass(slots=True, frozen=True)
class _PendingResumeChoices:
    """Candidates offered by one `/resume` picker, tagged so older pickers can be told apart."""

    candidates: tuple[ResumableSession, ...]
    nonce: str = field(default_factory=lambda: uuid4().hex[:8])


@dataclass(slots=True, frozen=True)
class _RestartArgs:
    resume_index: int | None
    workspace: Path | None


@dataclass(slots=True)
class _PendingPrompt:
    """A user message queued while the agent is busy processing another prompt."""

    prompt_input: _PromptInput
    update: Update
    token: str
    notify_msg_id: int | None = field(default=None)


@dataclass(slots=True, frozen=True)
class _VerboseActivityMessage:
    """Tracked editable message for one verbose activity stream."""

    activity_id: str
    kind: str
    title: str
    message_id: int
    source_text: str


@dataclass(slots=True, frozen=True)
class _QueuedVerboseBlock:
    """Latest queued in-progress block waiting for the next coalesced flush."""

    key: ConversationKey
    slot_key: str
    block: AgentActivityBlock


class ChatRequiredError(ValueError):
    """Raised when a Telegram update does not include a chat object."""


class AgentService(Protocol):
    """Minimal protocol for the agent service consumed by `TelegramBridge`."""

    async def new_session(self, *, key: ConversationKey, workspace: Path) -> str: ...

    async def load_session(self, *, key: ConversationKey, session_id: str, workspace: Path) -> str: ...

    async def list_resumable_sessions(
        self,
        *,
        key: ConversationKey,
        workspace: Path | None = None,
    ) -> tuple[ResumableSession, ...] | None: ...

    async def prompt(
        self,
        *,
        key: ConversationKey,
        text: str,
        images: tuple[PromptImage, ...] = (),
        files: tuple[PromptFile, ...] = (),
    ) -> AgentReply | None: ...

    def get_workspace(self, *, key: ConversationKey) -> Path | None: ...

    def supports_session_loading(self, *, key: ConversationKey) -> bool | None: ...

    async def abort(self, *, key: ConversationKey) -> bool: ...

    async def cancel(self, *, key: ConversationKey) -> bool: ...

    async def stop(self, *, key: ConversationKey) -> bool: ...

    async def clear(self, *, key: ConversationKey) -> bool: ...

    async def reset(self, *, key: ConversationKey) -> bool: ...

    def get_session_status(self, *, key: ConversationKey) -> SessionStatus | None: ...

    def get_permission_policy(self, *, key: ConversationKey) -> PermissionPolicy | None: ...

    async def set_session_permission_mode(self, *, key: ConversationKey, mode: PermissionMode) -> bool: ...

    async def set_next_prompt_auto_approve(self, *, key: ConversationKey, enabled: bool) -> bool: ...

    def set_permission_request_handler(
        self,
        handler: Callable[[PermissionRequest], Awaitable[None]] | None,
    ) -> None: ...

    def set_activity_event_handler(
        self,
        handler: Callable[[ConversationKey, AgentActivityBlock], Awaitable[None]] | None,
    ) -> None: ...

    async def respond_permission_request(
        self,
        *,
        key: ConversationKey,
        request_id: str,
        action: PermissionDecisionAction,
    ) -> bool: ...
