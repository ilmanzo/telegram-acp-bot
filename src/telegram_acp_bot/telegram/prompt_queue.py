"""PromptQueue: per-chat prompt serialization with a single-slot busy queue.

One chat runs one prompt at a time, guarded by a per-chat lock. A prompt that
arrives while the lock is held waits in a single slot, and a newer one replaces
it. Whoever holds the lock is responsible for running the queued prompt;
`PromptQueue.schedule_drain` covers lock holders that do not drain it themselves
(scheduled prompts, failed prompts) so nothing is left stranded.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable
from typing import Protocol

from telegram import Bot, Update

from telegram_acp_bot.telegram.constants import BUSY_REPLACED_TEXT, BUSY_SENT_TEXT
from telegram_acp_bot.telegram.models import _PendingPrompt, _PromptInput

logger = logging.getLogger(__name__)


class NoticeClearer(Protocol):
    """Rewrites the *busy* notification of a prompt that leaves the queue."""

    def __call__(self, pending: _PendingPrompt | None, *, text: str) -> Awaitable[None]: ...


class PromptRunner(Protocol):
    """Runs a prompt, and any prompt queued behind it, while the chat lock is held."""

    def __call__(self, *, chat_id: int, update: Update, bot: Bot, prompt_input: _PromptInput) -> Awaitable[None]: ...


class PromptQueue:
    """Per-chat lock and single-slot pending prompt.

    `run` executes a prompt while the caller holds the chat lock. `clear_notice`
    must tolerate `None` and prompts without a notification.
    """

    def __init__(self, *, run: PromptRunner, clear_notice: NoticeClearer) -> None:
        self._run = run
        self._clear_notice = clear_notice
        self._locks: dict[int, asyncio.Lock] = {}
        self.pending_by_chat: dict[int, _PendingPrompt] = {}
        self.dequeued_by_chat: dict[int, _PendingPrompt] = {}
        self.drain_tasks: set[asyncio.Task[None]] = set()

    def lock(self, chat_id: int) -> asyncio.Lock:
        """Return the lock serializing prompts of `chat_id`."""
        lock = self._locks.get(chat_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[chat_id] = lock
        return lock

    async def replace_pending(self, chat_id: int, pending: _PendingPrompt) -> None:
        """Queue `pending`, marking the prompt it displaces (if any) as replaced."""
        await self._clear_notice(self.pending_by_chat.get(chat_id), text=BUSY_REPLACED_TEXT)
        self.pending_by_chat[chat_id] = pending

    def take_pending(self, chat_id: int) -> _PendingPrompt | None:
        """Pop the queued prompt and remember it as dequeued until `finish_dequeue`.

        Call while holding the chat lock: new messages then observe it held and
        take the queue path instead of racing this pop.
        """
        pending = self.pending_by_chat.pop(chat_id, None)
        if pending is not None:
            self.dequeued_by_chat[chat_id] = pending
        else:
            self.dequeued_by_chat.pop(chat_id, None)
        return pending

    def finish_dequeue(self, chat_id: int) -> None:
        """Forget the dequeued prompt of `chat_id`."""
        self.dequeued_by_chat.pop(chat_id, None)

    def for_token(self, *, chat_id: int, token: str) -> tuple[_PendingPrompt | None, bool]:
        """Find the queued or just-dequeued prompt that owns `token`.

        Returns `(prompt, already_dequeued)`; `(None, False)` when there is none.
        """
        pending = self.pending_by_chat.get(chat_id)
        if pending is not None and pending.token == token:
            return pending, False
        dequeued = self.dequeued_by_chat.get(chat_id)
        if dequeued is not None and dequeued.token == token:
            return dequeued, True
        return None, False

    async def restore(self, *, chat_id: int, pending: _PendingPrompt) -> None:
        """Put a popped prompt back so the post-lock drain still runs it.

        The queue has one slot and a newer prompt replaces an older one (see
        `replace_pending`), so a prompt queued meanwhile wins and the restored
        one is dropped, with its notice marked as replaced and its *Send now*
        button removed.
        """
        if self.pending_by_chat.setdefault(chat_id, pending) is pending:
            return
        await self._clear_notice(pending, text=BUSY_REPLACED_TEXT)

    def schedule_drain(self, *, chat_id: int, bot: Bot) -> None:
        """Run a prompt that is still queued after the chat lock was released.

        The queue is only consumed by the `run` callback, so a lock holder that
        does not drain it (a scheduled prompt, a failed prompt) must call this.
        """
        if chat_id not in self.pending_by_chat:
            return
        task = asyncio.create_task(self._drain_stranded(chat_id=chat_id, bot=bot))
        self.drain_tasks.add(task)
        task.add_done_callback(self.drain_tasks.discard)

    async def _drain_stranded(self, *, chat_id: int, bot: Bot) -> None:
        try:
            async with self.lock(chat_id):
                pending = self.pending_by_chat.pop(chat_id, None)
                if pending is None:
                    return
                await self._clear_notice(pending, text=BUSY_SENT_TEXT)
                await self._run(
                    chat_id=chat_id,
                    update=pending.update,
                    bot=bot,
                    prompt_input=pending.prompt_input,
                )
        except Exception:
            logger.exception("Failed to run queued prompt: chat_id=%s", chat_id)
        finally:
            self.schedule_drain(chat_id=chat_id, bot=bot)
