from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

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
from telegram_acp_bot.core.session_registry import SessionRegistry


class EchoAgentService:
    """Minimal async service used as ACP placeholder for the first MVP."""

    def __init__(self, registry: SessionRegistry) -> None:
        self._registry = registry
        self._session_permission_mode: dict[ConversationKey, PermissionMode] = {}
        self._next_prompt_auto_approve: dict[ConversationKey, bool] = {}
        self._permission_prompt_handler: Callable[[PermissionRequest], Awaitable[None]] | None = None
        self._activity_event_handler: Callable[[ConversationKey, AgentActivityBlock], Awaitable[None]] | None = None

    async def new_session(self, *, key: ConversationKey, workspace: Path) -> str:
        workspace = self._prepare_workspace(workspace)
        session = self._registry.create_or_replace(key=key, workspace=workspace)
        self._session_permission_mode[key] = "approve"
        self._next_prompt_auto_approve[key] = False
        return session.session_id

    async def load_session(self, *, key: ConversationKey, session_id: str, workspace: Path) -> str:
        del session_id
        return await self.new_session(key=key, workspace=workspace)

    async def list_resumable_sessions(
        self,
        *,
        key: ConversationKey,
        workspace: Path | None = None,
    ) -> tuple[ResumableSession, ...] | None:
        session = self._registry.get(key)
        if session is None:
            return ()
        normalized_workspace = self._normalize_workspace(workspace)
        if normalized_workspace is not None and session.workspace != normalized_workspace:
            return ()
        return (
            ResumableSession(
                session_id=session.session_id,
                workspace=session.workspace,
                title="Echo session",
                updated_at="",
            ),
        )

    async def prompt(
        self,
        *,
        key: ConversationKey,
        text: str,
        images: tuple[PromptImage, ...] = (),
        files: tuple[PromptFile, ...] = (),
    ) -> AgentReply | None:
        session = self._registry.get(key)
        if session is None:
            return None

        media_hint = f" [images={len(images)} files={len(files)}]" if images or files else ""
        short_id = session.session_id.split("-", maxsplit=1)[0]
        return AgentReply(text=f"[{short_id}] {text}{media_hint}".strip())

    def get_workspace(self, *, key: ConversationKey) -> Path | None:
        session = self._registry.get(key)
        return None if session is None else session.workspace

    def get_active_session_context(self, *, key: ConversationKey) -> tuple[str, Path] | None:
        session = self._registry.get(key)
        if session is None:
            return None
        return session.session_id, session.workspace

    def supports_session_loading(self, *, key: ConversationKey) -> bool | None:
        del key
        return True

    async def abort(self, *, key: ConversationKey) -> bool:
        return await self.cancel(key=key)

    async def cancel(self, *, key: ConversationKey) -> bool:
        return self._registry.get(key) is not None

    async def stop(self, *, key: ConversationKey) -> bool:
        if self._registry.get(key) is None:
            return False
        self._registry.clear(key)
        self._session_permission_mode.pop(key, None)
        self._next_prompt_auto_approve.pop(key, None)
        return True

    async def clear(self, *, key: ConversationKey) -> bool:
        return self._registry.get(key) is not None

    async def reset(self, *, key: ConversationKey) -> bool:
        return await self.clear(key=key)

    def get_session_status(self, *, key: ConversationKey) -> SessionStatus | None:
        session = self._registry.get(key)
        if session is None:
            return None
        return SessionStatus(
            session_id=session.session_id,
            workspace=session.workspace,
            permission_mode=self._session_permission_mode.get(key, "deny"),
            prompt_running=False,
            pending_permission_requests=0,
            prompt_timeout_seconds=None,
        )

    def get_permission_policy(self, *, key: ConversationKey) -> PermissionPolicy | None:
        if self._registry.get(key) is None:
            return None
        return PermissionPolicy(
            session_mode=self._session_permission_mode.get(key, "deny"),
            next_prompt_auto_approve=self._next_prompt_auto_approve.get(key, False),
        )

    async def set_session_permission_mode(self, *, key: ConversationKey, mode: PermissionMode) -> bool:
        if self._registry.get(key) is None:
            return False
        self._session_permission_mode[key] = mode
        return True

    async def set_next_prompt_auto_approve(self, *, key: ConversationKey, enabled: bool) -> bool:
        if self._registry.get(key) is None:
            return False
        self._next_prompt_auto_approve[key] = enabled
        return True

    def set_permission_request_handler(
        self,
        handler: Callable[[PermissionRequest], Awaitable[None]] | None,
    ) -> None:
        self._permission_prompt_handler = handler

    def set_activity_event_handler(
        self,
        handler: Callable[[ConversationKey, AgentActivityBlock], Awaitable[None]] | None,
    ) -> None:
        self._activity_event_handler = handler

    async def respond_permission_request(
        self,
        *,
        key: ConversationKey,
        request_id: str,
        action: PermissionDecisionAction,
    ) -> bool:
        del key, request_id, action
        return False

    @staticmethod
    def _prepare_workspace(workspace: Path) -> Path:
        resolved = workspace.expanduser()
        if resolved.exists() and not resolved.is_dir():
            raise ValueError(resolved)
        resolved.mkdir(parents=True, exist_ok=True)
        return resolved

    @staticmethod
    def _normalize_workspace(workspace: Path | None) -> Path | None:
        if workspace is None:
            return None
        return workspace.expanduser().resolve()
