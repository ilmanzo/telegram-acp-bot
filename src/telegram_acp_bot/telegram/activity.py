"""Activity-mode strategy handlers for the Telegram transport layer.

Each concrete `_ActivityModeHandler` implements a distinct UX strategy for how
agent activity events are surfaced to the user in Telegram.  The active strategy
for a given chat is selected by `TelegramBridge` at runtime.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import TYPE_CHECKING

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.error import TelegramError

from telegram_acp_bot.acp.models import AgentActivityBlock, PermissionRequest
from telegram_acp_bot.core.conversation import ConversationKey
from telegram_acp_bot.telegram.constants import ABORT_BUTTON_TEXT, ABORT_CALLBACK_PREFIX
from telegram_acp_bot.telegram.models import _QueuedVerboseBlock, _VerboseActivityMessage
from telegram_acp_bot.telegram.sender import Sender

if TYPE_CHECKING:
    from telegram_acp_bot.telegram.bridge import TelegramBridge

VERBOSE_STREAM_TICK_SECONDS = 0.12


class _ActivityModeHandler:
    """Behavioral strategy for one Telegram activity mode."""

    def __init__(self, bridge: TelegramBridge) -> None:
        self._bridge = bridge

    async def on_permission_request(
        self,
        *,
        request: PermissionRequest,
        message: str,
        keyboard: InlineKeyboardMarkup,
    ) -> None:
        app = self._bridge._app
        if app is None:
            return
        await Sender.send_markdown_to_chat(
            bot=app.bot,
            key=request.key,
            text=message,
            reply_markup=keyboard,
        )

    async def on_activity_event(self, *, key: ConversationKey, block: AgentActivityBlock) -> None:
        raise NotImplementedError

    async def finalize_reply(
        self, *, key: ConversationKey, update: Update, text: str, reply_markup: InlineKeyboardMarkup | None = None
    ) -> int | None:
        del key, update, text, reply_markup
        return None

    async def handle_empty_reply(self, *, key: ConversationKey) -> None:
        del key

    async def clear_chat_state(self, *, key: ConversationKey) -> None:
        del key


class _NormalActivityModeHandler(_ActivityModeHandler):
    """Preserve the legacy per-event activity UX without streaming edits."""

    def __init__(self, bridge: TelegramBridge) -> None:
        super().__init__(bridge)
        self._seen_streams_by_key: dict[ConversationKey, set[str]] = {}

    async def on_activity_event(self, *, key: ConversationKey, block: AgentActivityBlock) -> None:
        app = self._bridge._app
        if app is None or block.kind == "reply":
            return
        if block.activity_id:
            if block.status == "in_progress":
                seen = self._seen_streams_by_key.setdefault(key, set())
                if block.activity_id in seen:
                    return
                seen.add(block.activity_id)
            else:
                self._seen_streams_by_key.get(key, set()).discard(block.activity_id)
        workspace = self._bridge._activity_workspace(key=key)
        text = self._bridge._format_activity_block(block, workspace=workspace)
        await Sender.send_markdown_to_chat(bot=app.bot, key=key, text=text)

    async def clear_chat_state(self, *, key: ConversationKey) -> None:
        self._seen_streams_by_key.pop(key, None)


class _CompactActivityModeHandler(_ActivityModeHandler):
    """Single in-place status message during prompt execution.

    Owns all compact state: the status message id, its label, the per-chat lock
    that stops concurrent sends from creating several status messages, and the
    `. .. ...` animation task.
    """

    def __init__(self, bridge: TelegramBridge) -> None:
        super().__init__(bridge)
        self._status_msg_id: dict[ConversationKey, int] = {}
        self._status_locks: dict[ConversationKey, asyncio.Lock] = {}
        # Current status label per chat (for example "⚙️ Running").
        self._status_label: dict[ConversationKey, str] = {}
        self._status_tasks: dict[ConversationKey, asyncio.Task[None]] = {}

    @staticmethod
    def _stop_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton(ABORT_BUTTON_TEXT, callback_data=f"{ABORT_CALLBACK_PREFIX}|stop")]]
        )

    async def on_permission_request(
        self,
        *,
        request: PermissionRequest,
        message: str,
        keyboard: InlineKeyboardMarkup,
    ) -> None:
        app = self._bridge._app
        if app is None:
            return
        lock = self._status_locks.setdefault(request.key, asyncio.Lock())
        async with lock:
            status_msg_id = self._status_msg_id.get(request.key)
            self._cancel_animation(request.key)
            if status_msg_id is not None:
                edited = await Sender.edit_markdown_in_chat(
                    bot=app.bot,
                    chat_id=request.key.chat_id,
                    message_id=status_msg_id,
                    text=message,
                    reply_markup=keyboard,
                )
                if edited:
                    return
                with suppress(TelegramError):
                    await app.bot.delete_message(chat_id=request.key.chat_id, message_id=status_msg_id)

            sent = await Sender.send_markdown_to_chat(
                bot=app.bot,
                key=request.key,
                text=message,
                reply_markup=keyboard,
            )
            if sent is not None:
                self._status_msg_id[request.key] = sent.message_id

    async def on_activity_event(self, *, key: ConversationKey, block: AgentActivityBlock) -> None:
        app = self._bridge._app
        if app is None or block.kind == "reply":
            return
        label = self._bridge._activity_label(block)
        lock = self._status_locks.setdefault(key, asyncio.Lock())
        async with lock:
            self._status_label[key] = label
            status_text = f"{label}."
            existing_msg_id = self._status_msg_id.get(key)
            if existing_msg_id is None:
                with suppress(TelegramError):
                    msg = await Sender.chat(app.bot, key).text(status_text, reply_markup=self._stop_keyboard())
                    existing_msg_id = msg.message_id
                    self._status_msg_id[key] = existing_msg_id
            else:
                with suppress(TelegramError):
                    await app.bot.edit_message_text(
                        chat_id=key.chat_id,
                        message_id=existing_msg_id,
                        text=status_text,
                        reply_markup=self._stop_keyboard(),
                    )
            if existing_msg_id is not None:
                self._ensure_animation(key=key, message_id=existing_msg_id)

    async def finalize_reply(
        self, *, key: ConversationKey, update: Update, text: str, reply_markup: InlineKeyboardMarkup | None = None
    ) -> int | None:
        if self._bridge._app is None or key not in self._status_msg_id:
            return None
        return await self._finalize(key=key, update=update, text=text, reply_markup=reply_markup)

    async def handle_empty_reply(self, *, key: ConversationKey) -> None:
        await self._clear_status(key)

    async def clear_chat_state(self, *, key: ConversationKey) -> None:
        await self._clear_status(key)

    async def _finalize(
        self, *, key: ConversationKey, update: Update, text: str, reply_markup: InlineKeyboardMarkup | None = None
    ) -> int | None:
        """Replace the compact in-progress status message with the final reply.

        Edits the status message in place when possible. Falls back to deleting it
        and delivering the reply as a new message when editing is not possible
        (e.g. reply is too long, Telegram API error).
        """
        app = self._bridge._app
        status_msg_id = self._status_msg_id.pop(key, None)
        self._cancel_animation(key)
        self._status_label.pop(key, None)
        if status_msg_id is not None and app is not None:
            success = await Sender.edit_markdown_in_chat(
                bot=app.bot, chat_id=key.chat_id, message_id=status_msg_id, text=text, reply_markup=reply_markup
            )
            if success:
                return status_msg_id
            with suppress(TelegramError):
                await app.bot.delete_message(chat_id=key.chat_id, message_id=status_msg_id)
        sent_message = await self._bridge._reply(update, text, reply_markup=reply_markup, spillover=True)
        return None if sent_message is None else sent_message.message_id

    async def _clear_status(self, key: ConversationKey) -> None:
        """Delete the in-progress compact status message if one exists."""
        app = self._bridge._app
        status_msg_id = self._status_msg_id.pop(key, None)
        self._cancel_animation(key)
        self._status_label.pop(key, None)
        if status_msg_id is None or app is None:
            return
        with suppress(TelegramError):
            await app.bot.delete_message(chat_id=key.chat_id, message_id=status_msg_id)

    def _cancel_animation(self, key: ConversationKey) -> None:
        task = self._status_tasks.pop(key, None)
        if task is not None:
            task.cancel()

    def _ensure_animation(self, *, key: ConversationKey, message_id: int) -> None:
        task = self._status_tasks.get(key)
        if task is not None and not task.done():
            return
        self._status_tasks[key] = asyncio.create_task(self._animate(key=key, message_id=message_id))

    async def _animate(self, *, key: ConversationKey, message_id: int) -> None:
        """Rotate `. .. ...` on the active compact status message until cancelled."""
        app = self._bridge._app
        if app is None:
            return
        dot_count = 1
        while True:
            await asyncio.sleep(0.6)
            label = self._status_label.get(key)
            current_msg_id = self._status_msg_id.get(key)
            if label is None or current_msg_id != message_id:
                return
            dot_count = dot_count % 3 + 1
            with suppress(TelegramError):
                await app.bot.edit_message_text(
                    chat_id=key.chat_id,
                    message_id=message_id,
                    text=f"{label}{'.' * dot_count}",
                )


class _VerboseActivityModeHandler(_ActivityModeHandler):
    """Track each live activity stream independently and edit it in place."""

    def __init__(self, bridge: TelegramBridge) -> None:
        super().__init__(bridge)
        self._locks: dict[ConversationKey, asyncio.Lock] = {}
        self._messages_by_key: dict[ConversationKey, dict[str, _VerboseActivityMessage]] = {}
        self._pending_by_key: dict[ConversationKey, dict[str, _QueuedVerboseBlock]] = {}
        self._flush_tasks_by_key: dict[ConversationKey, asyncio.Task[None]] = {}

    async def on_activity_event(self, *, key: ConversationKey, block: AgentActivityBlock) -> None:
        app = self._bridge._app
        if app is None:
            return
        slot_key = self._slot_key(block)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            active = self._messages_by_key.get(key, {}).get(slot_key)
            if active is not None and block.text and not block.text.startswith(active.source_text):
                self._clear_message(key=key, slot_key=slot_key)
                self._clear_pending(key=key, slot_key=slot_key)
                active = None
            if block.status == "in_progress":
                if active is None:
                    await self._apply_block_locked(key=key, slot_key=slot_key, block=block)
                    return
                self._pending_by_key.setdefault(key, {})[slot_key] = _QueuedVerboseBlock(
                    key=key,
                    slot_key=slot_key,
                    block=block,
                )
                self._ensure_flush_task(key=key)
                return
            self._clear_pending(key=key, slot_key=slot_key)
            await self._apply_block_locked(key=key, slot_key=slot_key, block=block)

    async def finalize_reply(
        self, *, key: ConversationKey, update: Update, text: str, reply_markup: InlineKeyboardMarkup | None = None
    ) -> int | None:
        del update
        app = self._bridge._app
        if app is None:
            return None
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            self._clear_pending(key=key, slot_key="activity:reply")
            active = self._messages_by_key.get(key, {}).get("activity:reply")
            if active is None:
                return None
            self._clear_message(key=key, slot_key="activity:reply")
            if not text:
                return active.message_id
            chunks = Sender.render_markdown_chunks(text)
            if not chunks:
                return active.message_id
            first_text, first_entities = chunks[0]
            edited = await Sender.edit_rendered_chunk_in_chat(
                bot=app.bot,
                chat_id=key.chat_id,
                message_id=active.message_id,
                text=first_text,
                entities=first_entities,
                reply_markup=reply_markup if len(chunks) == 1 else None,
            )
            if edited:
                await Sender.send_rendered_chunks_to_chat(bot=app.bot, key=key, chunks=chunks[1:])
                return active.message_id
            with suppress(TelegramError):
                await app.bot.delete_message(chat_id=key.chat_id, message_id=active.message_id)
            return None

    async def clear_chat_state(self, *, key: ConversationKey) -> None:
        self._cancel_flush_task(key)
        self._pending_by_key.pop(key, None)
        self._messages_by_key.pop(key, None)

    def _slot_key(self, block: AgentActivityBlock) -> str:
        return f"activity:{self._bridge._activity_id(block)}"

    def _store_message(self, *, key: ConversationKey, slot_key: str, message: _VerboseActivityMessage) -> None:
        self._messages_by_key.setdefault(key, {})[slot_key] = message

    def _clear_message(self, *, key: ConversationKey, slot_key: str) -> None:
        messages = self._messages_by_key.get(key)
        if messages is None:
            return
        messages.pop(slot_key, None)
        if not messages:
            self._messages_by_key.pop(key, None)

    def _clear_pending(self, *, key: ConversationKey, slot_key: str) -> None:
        pending = self._pending_by_key.get(key)
        if pending is None:
            return
        pending.pop(slot_key, None)
        if not pending:
            self._pending_by_key.pop(key, None)
            self._cancel_flush_task(key)

    def _cancel_flush_task(self, key: ConversationKey) -> None:
        task = self._flush_tasks_by_key.pop(key, None)
        if task is not None:
            task.cancel()

    def _ensure_flush_task(self, *, key: ConversationKey) -> None:
        task = self._flush_tasks_by_key.get(key)
        if task is not None and not task.done():
            return
        self._flush_tasks_by_key[key] = asyncio.create_task(self._run_flush_loop(key=key))

    async def _run_flush_loop(self, *, key: ConversationKey) -> None:
        try:
            while True:
                await asyncio.sleep(VERBOSE_STREAM_TICK_SECONDS)
                lock = self._locks.setdefault(key, asyncio.Lock())
                async with lock:
                    pending = self._pending_by_key.get(key)
                    if not pending:
                        self._pending_by_key.pop(key, None)
                        return
                    queued_blocks = list(pending.values())
                    self._pending_by_key.pop(key, None)
                    for queued in queued_blocks:
                        await self._apply_block_locked(
                            key=queued.key,
                            slot_key=queued.slot_key,
                            block=queued.block,
                        )
        finally:
            current = asyncio.current_task()
            task = self._flush_tasks_by_key.get(key)
            if task is current:
                self._flush_tasks_by_key.pop(key, None)

    async def _edit_in_progress_preview(
        self,
        *,
        bot: Bot,
        key: ConversationKey,
        message_id: int,
        text: str,
    ) -> bool:
        preview = Sender.render_markdown_preview_chunk(text)
        if preview is None:
            return False
        preview_text, preview_entities = preview
        return await Sender.edit_rendered_chunk_in_chat(
            bot=bot,
            chat_id=key.chat_id,
            message_id=message_id,
            text=preview_text,
            entities=preview_entities,
        )

    async def _send_in_progress_preview(self, *, bot: Bot, key: ConversationKey, text: str) -> Message | None:
        preview = Sender.render_markdown_preview_chunk(text)
        if preview is None:
            return None
        return await Sender.send_rendered_chunks_to_chat(bot=bot, key=key, chunks=[preview])

    async def _apply_block_locked(self, *, key: ConversationKey, slot_key: str, block: AgentActivityBlock) -> None:
        app = self._bridge._app
        if app is None:
            return
        text = (
            block.text
            if block.kind == "reply"
            else self._bridge._format_activity_block(
                block,
                workspace=self._bridge._activity_workspace(key=key),
            )
        )
        active = self._messages_by_key.get(key, {}).get(slot_key)
        if active is not None:
            if block.status == "in_progress":
                edited = await self._edit_in_progress_preview(
                    bot=app.bot,
                    key=key,
                    message_id=active.message_id,
                    text=text,
                )
            else:
                edited = await Sender.edit_markdown_in_chat(
                    bot=app.bot,
                    chat_id=key.chat_id,
                    message_id=active.message_id,
                    text=text,
                )
            if edited:
                if block.status == "in_progress":
                    self._store_message(
                        key=key,
                        slot_key=slot_key,
                        message=_VerboseActivityMessage(
                            activity_id=active.activity_id,
                            kind=block.kind,
                            title=block.title,
                            message_id=active.message_id,
                            source_text=block.text,
                        ),
                    )
                else:
                    self._clear_message(key=key, slot_key=slot_key)
                return
            self._clear_message(key=key, slot_key=slot_key)

        if block.status == "in_progress":
            sent = await self._send_in_progress_preview(
                bot=app.bot,
                key=key,
                text=text,
            )
        else:
            sent = await Sender.send_markdown_to_chat(bot=app.bot, key=key, text=text)
        if sent is None:
            return
        if block.status == "in_progress":
            self._store_message(
                key=key,
                slot_key=slot_key,
                message=_VerboseActivityMessage(
                    activity_id=self._bridge._activity_id(block),
                    kind=block.kind,
                    title=block.title,
                    message_id=sent.message_id,
                    source_text=block.text,
                ),
            )
            return
        self._clear_message(key=key, slot_key=slot_key)
