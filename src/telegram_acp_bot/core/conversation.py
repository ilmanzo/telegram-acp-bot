"""ConversationKey: the identity of one conversation the bot keeps a session for."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True, frozen=True)
class ConversationKey:
    """A Telegram chat, or one forum topic of a chat.

    Live sessions, prompt queues, activity state and permission requests are all keyed by
    this value, so two topics of the same group never share state.

    `thread_id` is Telegram's `message_thread_id` of a forum topic. It is `None` for private
    chats, groups without topics and the *General* topic of a forum, which are the
    conversations of the whole chat. Reply threads of ordinary groups are not topics and
    never produce a thread id.
    """

    chat_id: int
    thread_id: int | None = None

    def __str__(self) -> str:
        return str(self.chat_id) if self.thread_id is None else f"{self.chat_id}/{self.thread_id}"
