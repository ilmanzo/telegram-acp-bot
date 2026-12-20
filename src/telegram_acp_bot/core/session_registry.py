from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from telegram_acp_bot.core.conversation import ConversationKey


@dataclass(slots=True, frozen=True)
class ChatSession:
    """State for one conversation (a chat or a forum topic) bound to one active agent session."""

    key: ConversationKey
    session_id: str
    workspace: Path


class SessionRegistry:
    """In-memory session registry with one active session per conversation."""

    def __init__(self) -> None:
        self._sessions: dict[ConversationKey, ChatSession] = {}

    def create_or_replace(self, *, key: ConversationKey, workspace: Path, session_id: str | None = None) -> ChatSession:
        session = ChatSession(
            key=key,
            session_id=session_id or str(uuid4()),
            workspace=workspace,
        )
        self._sessions[key] = session
        return session

    def get(self, key: ConversationKey) -> ChatSession | None:
        return self._sessions.get(key)

    def clear(self, key: ConversationKey) -> None:
        self._sessions.pop(key, None)
