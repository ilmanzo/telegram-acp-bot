from __future__ import annotations

import base64
import logging
from types import SimpleNamespace
from typing import cast

import pytest
from telegram import Bot, InlineKeyboardMarkup, InputFile
from telegram.error import BadRequest, NetworkError, RetryAfter
from telegram.ext import Application

from telegram_acp_bot.acp.models import AgentReply, FilePayload, ImagePayload
from telegram_acp_bot.telegram import sender as sender_module
from telegram_acp_bot.telegram.constants import MAX_INLINE_MESSAGES, TELEGRAM_MAX_UTF16_MESSAGE_LENGTH
from telegram_acp_bot.telegram.sender import Sender, is_diff_text
from tests.telegram.support import TEST_KEY, DummyBot, make_bridge, make_update

pytestmark = pytest.mark.asyncio

RETRY_AFTER_SECONDS = 30
ANCHOR_MESSAGE_ID = 7
TWO_ATTACHMENTS = 2


def _image(mime_type: str = "image/jpeg", data: bytes = b"img") -> ImagePayload:
    return ImagePayload(data_base64=base64.b64encode(data).decode("ascii"), mime_type=mime_type)


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


@pytest.mark.parametrize(
    ("mime_type", "filename"),
    [
        ("image/jpeg", "agent-image.jpg"),
        ("image/png", "agent-image.png"),
        ("image/gif", "agent-image.gif"),
        ("image/x-unknown-thing", "agent-image.bin"),
        ("", "agent-image.bin"),
    ],
)
async def test_send_image_filename_extension_from_mime_type(mime_type, filename):
    update = make_update()
    assert update.message is not None

    await Sender.send_image(Sender.reply_to(update.message), _image(mime_type))

    photo = cast(InputFile, update.message.photos[0])
    assert photo.filename == filename


async def test_send_image_to_chat_filename_extension_from_mime_type():
    bot = DummyBot()

    await Sender.send_image(Sender.chat(cast(Bot, bot), TEST_KEY, reply_to_message_id=None), _image("image/png"))

    assert cast(InputFile, bot.sent_photos[0]["photo"]).filename == "agent-image.png"


async def test_failed_photo_falls_back_to_document_and_text_is_delivered():
    bridge = make_bridge()
    update = make_update()
    assert update.message is not None
    update.message.photo_error = BadRequest("Photo_invalid_dimensions")
    reply = AgentReply(text="the text", images=(_image(),))

    await bridge._dispatch_reply(key=TEST_KEY, update=update, reply=reply)

    assert update.message.photos == []
    assert [cast(InputFile, doc).filename for doc in update.message.documents] == ["agent-image.jpg"]
    assert update.message.replies == ["the text"]


async def test_failed_photo_and_failed_document_fallback_still_deliver_text(caplog):
    bridge = make_bridge()
    update = make_update()
    assert update.message is not None
    update.message.photo_error = BadRequest("Photo_invalid_dimensions")
    update.message.document_error = BadRequest("Wrong file")
    reply = AgentReply(text="the text", images=(_image(),))

    with caplog.at_level(logging.WARNING, logger=sender_module.logger.name):
        await bridge._dispatch_reply(key=TEST_KEY, update=update, reply=reply)

    assert update.message.replies == ["the text"]
    assert "Failed to send image" in caplog.text


@pytest.mark.parametrize("error", [RetryAfter(RETRY_AFTER_SECONDS), NetworkError("down")])
async def test_non_badrequest_photo_error_is_logged_without_document_fallback(error):
    bridge = make_bridge()
    update = make_update()
    assert update.message is not None
    update.message.photo_error = error
    reply = AgentReply(text="the text", images=(_image(),))

    await bridge._dispatch_reply(key=TEST_KEY, update=update, reply=reply)

    assert update.message.documents == []
    assert update.message.replies == ["the text"]


async def test_failed_file_does_not_block_other_attachments_or_text(caplog):
    bridge = make_bridge()
    update = make_update()
    assert update.message is not None
    update.message.document_error = BadRequest("File too big")
    reply = AgentReply(
        text="the text",
        images=(_image(), _image()),
        files=(FilePayload(name="a.txt", text_content="a"), FilePayload(name="b.txt", text_content="b")),
    )

    with caplog.at_level(logging.WARNING, logger=sender_module.logger.name):
        await bridge._dispatch_reply(key=TEST_KEY, update=update, reply=reply)

    assert len(update.message.photos) == TWO_ATTACHMENTS
    assert update.message.replies == ["the text"]
    assert caplog.text.count("Failed to send file") == TWO_ATTACHMENTS


async def test_invalid_base64_image_is_skipped_and_text_is_delivered():
    bridge = make_bridge()
    update = make_update()
    assert update.message is not None
    reply = AgentReply(text="the text", images=(ImagePayload(data_base64="!!not base64!!", mime_type="image/png"),))

    await bridge._dispatch_reply(key=TEST_KEY, update=update, reply=reply)

    assert update.message.photos == []
    assert update.message.replies == ["the text"]


async def test_invalid_base64_file_is_skipped():
    update = make_update()
    assert update.message is not None

    await Sender.send_file(Sender.reply_to(update.message), FilePayload(name="x.bin", data_base64="!!not base64!!"))

    assert update.message.documents == []


async def test_invalid_base64_file_to_chat_is_skipped():
    bot = DummyBot()

    await Sender.send_file(
        Sender.chat(cast(Bot, bot), TEST_KEY, reply_to_message_id=None),
        FilePayload(name="x.bin", data_base64="!!not base64!!"),
    )

    assert bot.sent_documents == []


async def test_send_image_to_chat_falls_back_to_document_on_bad_request():
    bot = DummyBot()
    bot.photo_error = BadRequest("Photo_invalid_dimensions")

    await Sender.send_image(Sender.chat(cast(Bot, bot), TEST_KEY, reply_to_message_id=ANCHOR_MESSAGE_ID), _image())

    assert len(bot.sent_documents) == 1
    assert bot.sent_documents[0]["reply_to_message_id"] == ANCHOR_MESSAGE_ID
    assert cast(InputFile, bot.sent_documents[0]["document"]).filename == "agent-image.jpg"


async def test_send_image_to_chat_without_reply_target_falls_back_to_document():
    bot = DummyBot()
    bot.photo_error = BadRequest("Photo_invalid_dimensions")

    await Sender.send_image(Sender.chat(cast(Bot, bot), TEST_KEY, reply_to_message_id=None), _image())

    assert len(bot.sent_documents) == 1
    assert "reply_to_message_id" not in bot.sent_documents[0]


async def test_send_agent_reply_to_chat_delivers_text_when_attachments_fail():
    bridge = make_bridge()
    bot = DummyBot()
    bot.photo_error = RetryAfter(RETRY_AFTER_SECONDS)
    bot.document_error = BadRequest("File too big")
    bridge._app = cast(Application, SimpleNamespace(bot=bot))
    reply = AgentReply(text="the text", images=(_image(),), files=(FilePayload(name="a.txt", text_content="a"),))

    await bridge._send_agent_reply_to_chat(key=TEST_KEY, reply_to_message_id=ANCHOR_MESSAGE_ID, reply=reply)

    assert [message["text"] for message in bot.sent_messages] == ["the text"]


async def test_send_file_to_chat_failure_is_logged_not_raised():
    bot = DummyBot()
    bot.document_error = BadRequest("File too big")

    await Sender.send_file(
        Sender.chat(cast(Bot, bot), TEST_KEY, reply_to_message_id=None), FilePayload(name="a.txt", text_content="a")
    )

    assert bot.sent_documents == []


def _long_text() -> str:
    # Astral characters count as 2 UTF-16 units each.
    line = "😀" * 100 + "\n"
    return line * 60


async def test_reply_markdown_fallback_splits_long_plain_text(mocker):
    mocker.patch.object(sender_module, "convert", side_effect=RuntimeError("bad"))
    update = make_update()
    assert update.message is not None
    text = _long_text()
    assert _utf16_len(text) > TELEGRAM_MAX_UTF16_MESSAGE_LENGTH

    first = await Sender.reply_markdown(update.message, text=text)

    assert len(update.message.replies) > 1
    assert all(_utf16_len(chunk) <= TELEGRAM_MAX_UTF16_MESSAGE_LENGTH for chunk in update.message.replies)
    assert "".join(update.message.replies) == text
    assert first is not None
    assert first.message_id == update.message.message_id + 1


async def test_reply_markdown_fallback_short_text_is_sent_once(mocker):
    mocker.patch.object(sender_module, "convert", side_effect=RuntimeError("bad"))
    update = make_update()
    assert update.message is not None

    await Sender.reply_markdown(update.message, text="short")

    assert update.message.replies == ["short"]


async def test_send_markdown_to_chat_fallback_splits_long_plain_text(mocker):
    mocker.patch.object(sender_module, "convert", side_effect=RuntimeError("bad"))
    bot = DummyBot()
    text = _long_text()

    first = await Sender.send_markdown_to_chat(
        bot=cast(Bot, bot), key=TEST_KEY, text=text, reply_to_message_id=ANCHOR_MESSAGE_ID
    )

    sent = [cast(str, message["text"]) for message in bot.sent_messages]
    assert len(sent) > 1
    assert all(_utf16_len(chunk) <= TELEGRAM_MAX_UTF16_MESSAGE_LENGTH for chunk in sent)
    assert "".join(sent) == text
    assert first is not None
    assert first.message_id == 1


async def test_send_markdown_to_chat_fallback_keeps_reply_markup_on_first_chunk_only(mocker):
    mocker.patch.object(sender_module, "convert", side_effect=RuntimeError("bad"))
    bot = DummyBot()
    markup = cast(InlineKeyboardMarkup, object())

    await Sender.send_markdown_to_chat(bot=cast(Bot, bot), key=TEST_KEY, text=_long_text(), reply_markup=markup)

    assert bot.sent_messages[0]["reply_markup"] is markup
    assert all(message.get("reply_markup") is None for message in bot.sent_messages[1:])


async def test_reply_target_forwards_reply_markup():
    update = make_update()
    assert update.message is not None
    markup = cast(InlineKeyboardMarkup, object())

    await Sender.send_markdown(Sender.reply_to(update.message), "hello", reply_markup=markup)

    assert update.message.reply_kwargs[0]["reply_markup"] is markup


async def test_is_diff_text():
    assert is_diff_text("diff --git a/foo b/foo\nindex 123..456") is True
    assert is_diff_text("--- a/foo\n+++ b/foo\n@@ -1,3 +1,3 @@") is True
    assert is_diff_text("Index: foo.txt\n===...\n--- foo.txt") is True
    assert is_diff_text("some header\nline 1\n@@ -1 +1 @@\nline 2") is True
    assert is_diff_text("Just regular chat text\nSecond line\nThird line") is False
    assert is_diff_text("short") is False


async def test_long_reply_within_inline_limit_is_split_without_attachment(mocker):
    mocker.patch.object(sender_module, "convert", side_effect=RuntimeError("bad"))
    update = make_update()
    assert update.message is not None
    text = _long_text()
    chunks = len(Sender.render_markdown_chunks_or_plain(text))
    assert 1 < chunks <= MAX_INLINE_MESSAGES

    await Sender.reply_markdown(update.message, text=text)

    assert len(update.message.replies) == chunks
    assert update.message.documents == []


async def test_overflowing_reply_sends_first_message_and_document(mocker):
    mocker.patch.object(sender_module, "convert", side_effect=RuntimeError("bad"))
    update = make_update()
    assert update.message is not None
    text = _long_text() * (MAX_INLINE_MESSAGES + 1)

    await Sender.reply_markdown(update.message, text=text)

    assert len(update.message.replies) == 1
    assert len(update.message.documents) == 1
    assert cast(InputFile, update.message.documents[0]).filename == "output.txt"
    assert update.message.document_captions == [f"Full output attached ({len(text)} characters)."]


async def test_overflowing_diff_is_attached_as_diff_document(mocker):
    mocker.patch.object(sender_module, "convert", side_effect=RuntimeError("bad"))
    update = make_update()
    assert update.message is not None
    diff_text = "diff --git a/x b/x\n" + ("+line\n" * (10 * TELEGRAM_MAX_UTF16_MESSAGE_LENGTH))

    await Sender.reply_markdown(update.message, text=diff_text)

    assert len(update.message.replies) == 1
    assert cast(InputFile, update.message.documents[0]).filename == "output.diff"


async def test_overflowing_reply_document_failure_is_logged(mocker, caplog):
    mocker.patch.object(sender_module, "convert", side_effect=RuntimeError("bad"))
    bot = DummyBot()
    bot.document_error = BadRequest("File too big")
    text = _long_text() * (MAX_INLINE_MESSAGES + 1)

    first = await Sender.send_markdown_to_chat(bot=cast(Bot, bot), key=TEST_KEY, text=text)

    assert first is not None
    assert len(bot.sent_messages) == 1
    assert bot.sent_documents == []
    assert "Failed to send overflow document" in caplog.text


async def test_overflowing_reply_sends_document_with_caption_to_chat(mocker):
    mocker.patch.object(sender_module, "convert", side_effect=RuntimeError("bad"))
    bot = DummyBot()
    text = _long_text() * (MAX_INLINE_MESSAGES + 1)

    await Sender.send_markdown_to_chat(
        bot=cast(Bot, bot), key=TEST_KEY, text=text, reply_to_message_id=ANCHOR_MESSAGE_ID
    )

    assert len(bot.sent_messages) == 1
    assert len(bot.sent_documents) == 1
    assert bot.sent_documents[0]["caption"] == f"Full output attached ({len(text)} characters)."
    assert bot.sent_documents[0]["reply_to_message_id"] == ANCHOR_MESSAGE_ID


async def test_rendered_fenced_block_splits_across_inline_chunks():
    update = make_update()
    assert update.message is not None
    code = "\n".join(f"line {index}" for index in range(1500))
    text = f"Here is the change:\n```diff\n{code}\n```"

    await Sender.reply_markdown(update.message, text=text)

    assert 1 < len(update.message.replies) <= MAX_INLINE_MESSAGES
    assert update.message.documents == []
    joined = "".join(update.message.replies)
    assert "line 0" in joined
    assert "line 1499" in joined
    for kwargs in update.message.reply_kwargs:
        entities = kwargs.get("entities")
        if entities is None:
            continue
        for entity in cast(list[object], entities):
            assert entity.offset + entity.length <= len(
                update.message.replies[update.message.reply_kwargs.index(kwargs)]
            )
