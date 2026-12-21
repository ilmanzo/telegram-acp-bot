"""PromptQueue: per-conversation prompt serialization with a single-slot busy queue.

One conversation (a chat, or a forum topic of it) runs one prompt at a time, guarded by a per-conversation lock.
A prompt that arrives while the lock is held waits in a single slot, and a newer one replaces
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

from telegram_acp_bot.core.conversation import ConversationKey
from telegram_acp_bot.telegram.constants import BUSY_NOT_QUEUED_TEXT, BUSY_REPLACED_TEXT, BUSY_SENT_TEXT
from telegram_acp_bot.telegram.models import _PendingPrompt, _PromptInput

logger = logging.getLogger(__name__)


class NoticeClearer(Protocol):
    """Rewrites the *busy* notification of a prompt that leaves the queue."""

    def __call__(self, pending: _PendingPrompt | None, *, text: str) -> Awaitable[None]: ...


class PromptRunner(Protocol):
    """Runs a prompt, and any prompt queued behind it, while the conversation lock is held."""

    def __call__(
        self, *, key: ConversationKey, update: Update, bot: Bot, prompt_input: _PromptInput
    ) -> Awaitable[None]: ...


class PromptQueue:
    """Per-conversation lock and single-slot pending prompt.

    `run` executes a prompt while the caller holds the chat lock. `clear_notice`
    must tolerate `None` and prompts without a notification.
    """

    def __init__(self, *, run: PromptRunner, clear_notice: NoticeClearer) -> None:
        self._run = run
        self._clear_notice = clear_notice
        self._locks: dict[ConversationKey, asyncio.Lock] = {}
        self.pending_by_key: dict[ConversationKey, _PendingPrompt] = {}
        self.dequeued_by_key: dict[ConversationKey, _PendingPrompt] = {}
        self.drain_tasks: set[asyncio.Task[None]] = set()

    def lock(self, key: ConversationKey) -> asyncio.Lock:
        """Return the lock serializing prompts of `key`."""
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    async def replace_pending(self, key: ConversationKey, pending: _PendingPrompt) -> None:
        """Queue `pending`, marking the prompt it displaces (if any) as replaced."""
        await self._clear_notice(self.pending_by_key.get(key), text=BUSY_REPLACED_TEXT)
        self.pending_by_key[key] = pending

    def take_pending(self, key: ConversationKey) -> _PendingPrompt | None:
        """Pop the queued prompt and remember it as dequeued until `finish_dequeue`.

        Call while holding the chat lock: new messages then observe it held and
        take the queue path instead of racing this pop.
        """
        pending = self.pending_by_key.pop(key, None)
        if pending is not None:
            self.dequeued_by_key[key] = pending
        else:
            self.dequeued_by_key.pop(key, None)
        return pending

    async def drop_pending(self, key: ConversationKey) -> bool:
        """Drop any pending or dequeued prompt for `key`, clearing notification if present."""
        pending = self.pending_by_key.pop(key, None)
        dequeued = self.dequeued_by_key.pop(key, None)
        target = pending or dequeued
        if target is not None:
            await self._clear_notice(target, text=BUSY_NOT_QUEUED_TEXT)
            return True
        return False

    def finish_dequeue(self, key: ConversationKey) -> None:
        """Forget the dequeued prompt of `key`."""
        self.dequeued_by_key.pop(key, None)

    def for_token(self, *, key: ConversationKey, token: str) -> tuple[_PendingPrompt | None, bool]:
        """Find the queued or just-dequeued prompt that owns `token`.

        Returns `(prompt, already_dequeued)`; `(None, False)` when there is none.
        """
        pending = self.pending_by_key.get(key)
        if pending is not None and pending.token == token:
            return pending, False
        dequeued = self.dequeued_by_key.get(key)
        if dequeued is not None and dequeued.token == token:
            return dequeued, True
        return None, False

    async def restore(self, *, key: ConversationKey, pending: _PendingPrompt) -> None:
        """Put a popped prompt back so the post-lock drain still runs it.

        The queue has one slot and a newer prompt replaces an older one (see
        `replace_pending`), so a prompt queued meanwhile wins and the restored
        one is dropped, with its notice marked as replaced and its *Send now*
        button removed.
        """
        if self.pending_by_key.setdefault(key, pending) is pending:
            return
        await self._clear_notice(pending, text=BUSY_REPLACED_TEXT)

    def schedule_drain(self, *, key: ConversationKey, bot: Bot) -> None:
        """Run a prompt that is still queued after the chat lock was released.

        The queue is only consumed by the `run` callback, so a lock holder that
        does not drain it (a scheduled prompt, a failed prompt) must call this.
        """
        if key not in self.pending_by_key:
            return
        task = asyncio.create_task(self._drain_stranded(key=key, bot=bot))
        self.drain_tasks.add(task)
        task.add_done_callback(self.drain_tasks.discard)

    async def _drain_stranded(self, *, key: ConversationKey, bot: Bot) -> None:
        try:
            async with self.lock(key):
                pending = self.pending_by_key.pop(key, None)
                if pending is None:
                    return
                await self._clear_notice(pending, text=BUSY_SENT_TEXT)
                await self._run(
                    key=key,
                    update=pending.update,
                    bot=bot,
                    prompt_input=pending.prompt_input,
                )
        except Exception:
            logger.exception("Failed to run queued prompt: key=%s", key)
        finally:
            self.schedule_drain(key=key, bot=bot)
