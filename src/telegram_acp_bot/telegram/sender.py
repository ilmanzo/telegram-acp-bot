"""Sender: Markdown rendering, chunking and delivery of messages and attachments to Telegram.

Every outbound path goes through one of two *targets*: replying to an incoming
`Message` or sending to a conversation (chat or forum topic) with `Bot`. Both expose the same three operations
(text, photo, document), so rendering, chunking, entity fallback and attachment
fallback exist once.
"""

from __future__ import annotations

import base64
import logging
import mimetypes
from dataclasses import dataclass
from io import BytesIO
from typing import Any, Protocol

from telegram import Bot, InlineKeyboardMarkup, InputFile, Message, MessageEntity
from telegram.constants import ChatAction
from telegram.error import BadRequest, TelegramError
from telegramify_markdown import MessageEntity as MarkdownMessageEntity
from telegramify_markdown import convert, split_entities, utf16_len

from telegram_acp_bot.acp.models import AgentReply, FilePayload, ImagePayload
from telegram_acp_bot.core.conversation import ConversationKey
from telegram_acp_bot.telegram.constants import (
    SPILLOVER_NOTICE,
    SPILLOVER_PREVIEW_CHARS,
    SPILLOVER_THRESHOLD_CHARS,
    TELEGRAM_MAX_UTF16_MESSAGE_LENGTH,
)

logger = logging.getLogger(__name__)

# `mimetypes.guess_extension("image/jpeg")` is ".jpe" on some platforms and Python versions.
_IMAGE_EXTENSION_OVERRIDES = {"image/jpeg": "jpg"}

type RenderedChunk = tuple[str, list[MessageEntity] | None]


_MIN_DIFF_SAMPLE_LINES = 3
_MAX_DIFF_HEADER_SEARCH_LINES = 10


def is_diff_text(text: str) -> bool:
    """Detect whether `text` is predominantly a diff."""
    stripped = text.strip()
    if stripped.startswith(("diff --git", "--- ", "Index: ")):
        return True
    lines = stripped.splitlines()
    return len(lines) >= _MIN_DIFF_SAMPLE_LINES and any(
        line.startswith("@@ ") for line in lines[:_MAX_DIFF_HEADER_SEARCH_LINES]
    )


def format_spillover_preview(text: str, max_chars: int = SPILLOVER_PREVIEW_CHARS) -> str:
    """Create a truncated preview of `text` with a spillover notice."""
    if len(text) <= max_chars:
        return text + SPILLOVER_NOTICE
    cutoff = text.rfind("\n", 0, max_chars)
    if cutoff <= 0:
        cutoff = max_chars
    preview = text[:cutoff].rstrip()
    if preview.count("```") % 2 != 0:
        preview += "\n```"
    return preview + SPILLOVER_NOTICE


class SendTarget(Protocol):
    """Where outbound content goes: a reply to a message, or a chat."""

    async def text(
        self,
        text: str,
        *,
        entities: list[MessageEntity] | None = None,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> Message: ...

    async def photo(self, input_file: InputFile) -> object: ...

    async def document(self, input_file: InputFile) -> object: ...


@dataclass(frozen=True)
class _ReplyTarget:
    """Reply to an incoming message (`Message.reply_*`)."""

    message: Message

    async def text(
        self,
        text: str,
        *,
        entities: list[MessageEntity] | None = None,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> Message:
        kwargs: dict[str, Any] = {}
        if entities is not None:
            kwargs["entities"] = entities
        if reply_markup is not None:
            kwargs["reply_markup"] = reply_markup
        return await self.message.reply_text(text, **kwargs)

    async def photo(self, input_file: InputFile) -> object:
        return await self.message.reply_photo(photo=input_file)

    async def document(self, input_file: InputFile) -> object:
        return await self.message.reply_document(document=input_file)


@dataclass(frozen=True)
class _ChatTarget:
    """Send to a conversation (`Bot.send_*`), optionally anchored to an earlier message.

    Unlike `Message.reply_*`, `Bot.send_*` does not infer the forum topic, so it is always passed explicitly.
    """

    bot: Bot
    key: ConversationKey
    reply_to_message_id: int | None = None

    def _reply_kwargs(self) -> dict[str, Any]:
        kwargs = Sender.thread_kwargs(self.key)
        if self.reply_to_message_id is not None:
            kwargs["reply_to_message_id"] = self.reply_to_message_id
            kwargs["allow_sending_without_reply"] = True
        return kwargs

    async def text(
        self,
        text: str,
        *,
        entities: list[MessageEntity] | None = None,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> Message:
        kwargs = self._reply_kwargs()
        if entities is not None:
            kwargs["entities"] = entities
        return await self.bot.send_message(chat_id=self.key.chat_id, text=text, reply_markup=reply_markup, **kwargs)

    async def photo(self, input_file: InputFile) -> object:
        return await self.bot.send_photo(chat_id=self.key.chat_id, photo=input_file, **self._reply_kwargs())

    async def document(self, input_file: InputFile) -> object:
        return await self.bot.send_document(chat_id=self.key.chat_id, document=input_file, **self._reply_kwargs())


class Sender:
    """Stateless namespace for rendering and delivering content to Telegram."""

    @staticmethod
    def reply_to(message: Message) -> SendTarget:
        """Target that replies to `message`."""
        return _ReplyTarget(message)

    @staticmethod
    def chat(bot: Bot, key: ConversationKey, *, reply_to_message_id: int | None = None) -> SendTarget:
        """Target that sends to the conversation `key`, replying to `reply_to_message_id` when given."""
        return _ChatTarget(bot, key, reply_to_message_id)

    @staticmethod
    def thread_kwargs(key: ConversationKey) -> dict[str, Any]:
        """`Bot.send_*` keyword arguments that route a message into the forum topic of `key`.

        Empty outside topics, so private chats are called exactly as before.
        """
        return {} if key.thread_id is None else {"message_thread_id": key.thread_id}

    @staticmethod
    async def send_typing(bot: Bot, key: ConversationKey) -> None:
        """Show the *typing* chat action in the conversation `key`."""
        await bot.send_chat_action(chat_id=key.chat_id, action=ChatAction.TYPING, **Sender.thread_kwargs(key))

    # -- rendering -------------------------------------------------------

    @staticmethod
    def _to_telegram_entity(entity: MarkdownMessageEntity) -> MessageEntity:
        return MessageEntity(
            type=entity.type,
            offset=entity.offset,
            length=entity.length,
            url=entity.url,
            language=entity.language,
            custom_emoji_id=entity.custom_emoji_id,
        )

    @staticmethod
    def render_markdown_chunks(text: str) -> list[RenderedChunk]:
        """Render Markdown `text` into Telegram-sized chunks with entities."""
        rendered_text, rendered_entities = convert(text)
        chunks = split_entities(rendered_text, rendered_entities, max_utf16_len=TELEGRAM_MAX_UTF16_MESSAGE_LENGTH)
        rendered_chunks: list[RenderedChunk] = []
        for chunk_text, chunk_entities in chunks:
            if chunk_entities:
                rendered_chunks.append((chunk_text, [Sender._to_telegram_entity(entity) for entity in chunk_entities]))
                continue
            rendered_chunks.append((chunk_text, None))
        return rendered_chunks

    @staticmethod
    def render_markdown_chunks_or_plain(text: str) -> list[RenderedChunk]:
        """Render `text` as Telegram entities, or as plain chunks when rendering fails.

        Plain chunks obey the same UTF-16 limit as rendered ones, so a long reply is
        split instead of being rejected by Telegram as too long.
        """
        try:
            return Sender.render_markdown_chunks(text)
        except (RuntimeError, ValueError, TypeError):
            logger.warning("Markdown rendering failed; sending plain text", exc_info=True)
            plain_chunks = split_entities(text, [], max_utf16_len=TELEGRAM_MAX_UTF16_MESSAGE_LENGTH)
            return [(chunk_text, None) for chunk_text, _ in plain_chunks]

    @staticmethod
    def render_markdown_preview_chunk(text: str) -> RenderedChunk | None:
        """Render only the first chunk of `text`, truncating plain text when rendering fails."""
        try:
            chunks = Sender.render_markdown_chunks(text)
        except (RuntimeError, ValueError, TypeError):
            return (Sender._truncate_preview_text(text), None)
        if not chunks:
            return None
        return chunks[0]

    @staticmethod
    def _truncate_preview_text(text: str) -> str:
        if utf16_len(text) <= TELEGRAM_MAX_UTF16_MESSAGE_LENGTH:
            return text
        suffix = "..."
        max_units = TELEGRAM_MAX_UTF16_MESSAGE_LENGTH - utf16_len(suffix)
        preview_chars: list[str] = []
        current_units = 0
        for char in text:
            char_units = utf16_len(char)
            if current_units + char_units > max_units:
                break
            preview_chars.append(char)
            current_units += char_units
        return "".join(preview_chars).rstrip() + suffix

    # -- text delivery ---------------------------------------------------

    @staticmethod
    async def send_chunks(
        target: SendTarget,
        chunks: list[RenderedChunk],
        *,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> Message | None:
        """Send rendered chunks, retrying a chunk without entities when Telegram rejects them.

        `reply_markup` is attached to the first chunk only. Returns the first sent message.
        """
        first_message: Message | None = None
        for index, (chunk_text, chunk_entities) in enumerate(chunks):
            current_reply_markup = reply_markup if index == 0 else None
            if chunk_entities:
                try:
                    sent_message = await target.text(
                        chunk_text, entities=chunk_entities, reply_markup=current_reply_markup
                    )
                except TelegramError:
                    sent_message = await target.text(chunk_text, reply_markup=current_reply_markup)
            else:
                sent_message = await target.text(chunk_text, reply_markup=current_reply_markup)
            if first_message is None:
                first_message = sent_message
        return first_message

    @staticmethod
    async def send_markdown_with_spillover(
        target: SendTarget,
        text: str,
        *,
        reply_markup: InlineKeyboardMarkup | None = None,
        threshold: int = SPILLOVER_THRESHOLD_CHARS,
        filename: str | None = None,
    ) -> Message | None:
        """Send `text` as markdown; if it exceeds `threshold`, send a preview and attach full document."""
        if len(text) <= threshold:
            return await Sender.send_markdown(target, text, reply_markup=reply_markup)

        doc_filename = filename or ("output.diff" if is_diff_text(text) else "output.txt")
        preview_text = format_spillover_preview(text)
        first_message = await Sender.send_markdown(target, preview_text, reply_markup=reply_markup)

        input_file = InputFile(BytesIO(text.encode("utf-8")), filename=doc_filename)
        try:
            await target.document(input_file)
        except TelegramError:
            logger.warning("Failed to send spillover document %r", doc_filename, exc_info=True)

        return first_message

    @staticmethod
    async def send_markdown(  # noqa: PLR0913
        target: SendTarget,
        text: str,
        *,
        reply_markup: InlineKeyboardMarkup | None = None,
        spillover: bool = False,
        spillover_threshold: int = SPILLOVER_THRESHOLD_CHARS,
        spillover_filename: str | None = None,
    ) -> Message | None:
        """Render Markdown `text` (plain on failure) and send it to `target`."""
        if spillover and len(text) > spillover_threshold:
            return await Sender.send_markdown_with_spillover(
                target,
                text,
                reply_markup=reply_markup,
                threshold=spillover_threshold,
                filename=spillover_filename,
            )
        return await Sender.send_chunks(target, Sender.render_markdown_chunks_or_plain(text), reply_markup=reply_markup)

    @staticmethod
    async def reply_markdown(  # noqa: PLR0913
        message: Message,
        *,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
        spillover: bool = False,
        spillover_threshold: int = SPILLOVER_THRESHOLD_CHARS,
        spillover_filename: str | None = None,
    ) -> Message | None:
        """Reply to `message` with Markdown `text`. Returns the first sent message."""
        return await Sender.send_markdown(
            Sender.reply_to(message),
            text,
            reply_markup=reply_markup,
            spillover=spillover,
            spillover_threshold=spillover_threshold,
            spillover_filename=spillover_filename,
        )

    @staticmethod
    async def send_markdown_to_chat(  # noqa: PLR0913
        *,
        bot: Bot,
        key: ConversationKey,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
        reply_to_message_id: int | None = None,
        spillover: bool = False,
        spillover_threshold: int = SPILLOVER_THRESHOLD_CHARS,
        spillover_filename: str | None = None,
    ) -> Message | None:
        """Send Markdown `text` to a conversation. Returns the first sent message."""
        return await Sender.send_markdown(
            Sender.chat(bot, key, reply_to_message_id=reply_to_message_id),
            text,
            reply_markup=reply_markup,
            spillover=spillover,
            spillover_threshold=spillover_threshold,
            spillover_filename=spillover_filename,
        )

    @staticmethod
    async def send_rendered_chunks_to_chat(
        *,
        bot: Bot,
        key: ConversationKey,
        chunks: list[RenderedChunk],
        reply_markup: InlineKeyboardMarkup | None = None,
        reply_to_message_id: int | None = None,
    ) -> Message | None:
        """Send already rendered chunks to a conversation. Returns the first sent message."""
        return await Sender.send_chunks(
            Sender.chat(bot, key, reply_to_message_id=reply_to_message_id),
            chunks,
            reply_markup=reply_markup,
        )

    # -- editing ---------------------------------------------------------

    @staticmethod
    def _is_not_modified_error(error: TelegramError) -> bool:
        return "message is not modified" in str(error).lower()

    @staticmethod
    async def edit_rendered_chunk_in_chat(  # noqa: PLR0913
        *,
        bot: Bot,
        chat_id: int,
        message_id: int,
        text: str,
        entities: list[MessageEntity] | None,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> bool:
        """Edit a message with one rendered chunk, retrying without entities on failure.

        Returns `True` when the message ends up with the wanted content.
        """
        if entities:
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=text,
                    entities=entities,
                    reply_markup=reply_markup,
                )
            except TelegramError as exc:
                if Sender._is_not_modified_error(exc):
                    return True
            else:
                return True
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                reply_markup=reply_markup,
            )
        except TelegramError as exc:
            return bool(Sender._is_not_modified_error(exc))
        return True

    @staticmethod
    async def edit_markdown_in_chat(
        *,
        bot: Bot,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> bool:
        """Edit an existing chat message in place with markdown content.

        Returns `True` when the message was successfully updated, `False` when
        editing is not possible (API error, or content spans multiple chunks).
        Multi-chunk content signals to the caller to fall back to normal delivery.
        """
        try:
            chunks = Sender.render_markdown_chunks(text)
        except (RuntimeError, ValueError, TypeError):
            try:
                await bot.edit_message_text(
                    chat_id=chat_id, message_id=message_id, text=text, reply_markup=reply_markup
                )
            except TelegramError as exc:
                return bool(Sender._is_not_modified_error(exc))
            else:
                return True
        if len(chunks) != 1:
            return False
        chunk_text, chunk_entities = chunks[0]
        return await Sender.edit_rendered_chunk_in_chat(
            bot=bot,
            chat_id=chat_id,
            message_id=message_id,
            text=chunk_text,
            entities=chunk_entities,
            reply_markup=reply_markup,
        )

    # -- attachments -----------------------------------------------------

    @staticmethod
    def _decode_base64(data: str, *, what: str) -> bytes | None:
        try:
            return base64.b64decode(data)
        except ValueError:
            logger.warning("Skipping %s: invalid base64 payload", what)
            return None

    @staticmethod
    def _image_filename(mime_type: str) -> str:
        mime = mime_type.partition(";")[0].strip().lower()
        extension = _IMAGE_EXTENSION_OVERRIDES.get(mime) or (mimetypes.guess_extension(mime) or ".bin").lstrip(".")
        return f"agent-image.{extension}"

    @staticmethod
    def _file_payload_bytes(payload: FilePayload) -> bytes | None:
        if payload.text_content is not None:
            return payload.text_content.encode("utf-8")
        if payload.data_base64 is not None:
            return Sender._decode_base64(payload.data_base64, what=f"file {payload.name!r}")
        return b""

    @staticmethod
    async def send_image(target: SendTarget, payload: ImagePayload) -> None:
        """Send an agent image, never raising so the text reply is still delivered.

        Telegram rejects some images as photos (size, dimensions); those are retried as
        documents. Any other Telegram error (rate limit, network) is logged and the
        image is dropped. Rate limiting itself is handled by the application's
        `AIORateLimiter`, which pauses the following text send.
        """
        raw = Sender._decode_base64(payload.data_base64, what="image")
        if raw is None:
            return
        input_file = InputFile(BytesIO(raw), filename=Sender._image_filename(payload.mime_type))
        try:
            await target.photo(input_file)
        except BadRequest as exc:
            logger.warning("Telegram rejected image as photo (%s); sending it as document", exc)
        except TelegramError:
            logger.warning("Failed to send image", exc_info=True)
            return
        else:
            return
        try:
            await target.document(input_file)
        except TelegramError:
            logger.warning("Failed to send image as document", exc_info=True)

    @staticmethod
    async def send_file(target: SendTarget, payload: FilePayload) -> None:
        """Send an agent file as a document, logging instead of raising on Telegram errors."""
        raw = Sender._file_payload_bytes(payload)
        if raw is None:
            return
        input_file = InputFile(BytesIO(raw), filename=payload.name)
        try:
            await target.document(input_file)
        except TelegramError:
            logger.warning("Failed to send file %r", payload.name, exc_info=True)

    @staticmethod
    async def send_attachments(target: SendTarget, reply: AgentReply) -> None:
        """Send every image, then every file, of `reply` to `target`."""
        for image in reply.images:
            await Sender.send_image(target, image)
        for file_payload in reply.files:
            await Sender.send_file(target, file_payload)
