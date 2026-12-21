from __future__ import annotations

# ruff: noqa: F403, F405, I001

from datetime import UTC, datetime, timedelta

import httpx
from telegram import Update
from telegramify_markdown import MessageEntity as MarkdownMessageEntity
from telegram.error import NetworkError, TimedOut
from telegram.ext import CommandHandler, MessageHandler, filters

from telegram_acp_bot.scheduled_tasks import MAX_TASK_TEXT_LENGTH, ScheduledTaskStore
from telegram_acp_bot.scheduled_tasks.models import RUN_AT_PAST_TOLERANCE
from telegram_acp_bot.telegram.bridge import TelegramBridge
from telegram_acp_bot.telegram.constants import (
    RESUME_EXPIRED_TEXT,
    RESUME_INVALID_TEXT,
    SCHEDULED_KEYBOARD_MAX_ROWS,
)
from tests.telegram.support import *

TELEGRAM_CALLBACK_DATA_MAX_BYTES = 64


async def test_on_text_plain_reply_when_response_has_no_entities():
    bridge = make_bridge()
    update = make_update(text="hello")
    assert update.message is not None
    update.message.fail_entities = True
    context = make_context()

    await bridge.new_session(update, make_context())
    await bridge.on_message(update, context)

    assert update.message.replies[-1].endswith("hello")
    assert update.message.reply_kwargs[-1] == {}


async def test_on_message_whitespace_only_is_ignored():
    bridge = make_bridge()
    context = make_context()
    init_update = make_update(text="/new")
    await bridge.new_session(init_update, context)

    update = make_update(text="   \n\t  ")
    await bridge.on_message(update, context)

    assert update.message is not None
    assert len(update.message.replies) == 0


async def test_on_message_with_photo_attachment():
    bridge = make_bridge()
    photo = [SimpleNamespace(file_id="p1")]
    update = make_update(photo=photo)
    context = make_context()
    context.bot.files["p1"] = b"abc"

    await bridge.new_session(update, make_context())
    await bridge.on_message(update, context)

    assert update.message is not None
    assert "images=1" in update.message.replies[-1]


async def test_on_message_with_document_attachment():
    bridge = make_bridge()
    document = SimpleNamespace(file_id="d1", mime_type="text/plain", file_name="note.txt")
    update = make_update(document=document)
    context = make_context()
    context.bot.files["d1"] = b"hello from file"

    await bridge.new_session(update, make_context())
    await bridge.on_message(update, context)

    assert update.message is not None
    assert "files=1" in update.message.replies[-1]


async def test_on_message_with_binary_document_attachment():
    bridge = make_bridge()
    document = SimpleNamespace(file_id="bin-doc", mime_type="application/octet-stream", file_name="x.bin")
    update = make_update(document=document)
    context = make_context()
    context.bot.files["bin-doc"] = b"\xff\xfe"

    await bridge.new_session(update, make_context())
    await bridge.on_message(update, context)

    assert update.message is not None
    assert "files=1" in update.message.replies[-1]


async def test_on_message_with_image_document_attachment():
    bridge = make_bridge()
    document = SimpleNamespace(file_id="img-doc", mime_type="image/png", file_name="x.png")
    update = make_update(document=document)
    context = make_context()
    context.bot.files["img-doc"] = b"\x89PNG"

    await bridge.new_session(update, make_context())
    await bridge.on_message(update, context)

    assert update.message is not None
    assert "images=1" in update.message.replies[-1]


async def test_outbound_agent_attachments_are_sent():
    class AttachmentService:
        async def new_session(self, *, key: ConversationKey, workspace):
            del workspace
            return f"s-{key}"

        async def prompt(self, *, key: ConversationKey, text: str, images=(), files=()):
            del key, text, images, files
            return AgentReply(
                text="ok",
                images=(ImagePayload(data_base64=base64.b64encode(b"img").decode("ascii"), mime_type="image/jpeg"),),
                files=(
                    FilePayload(name="out.txt", text_content="content"),
                    FilePayload(name="out.bin", data_base64=base64.b64encode(b"bin").decode("ascii")),
                ),
            )

        def get_workspace(self, *, key: ConversationKey):
            del key

        async def cancel(self, *, key: ConversationKey) -> bool:
            del key
            return False

        async def stop(self, *, key: ConversationKey) -> bool:
            del key
            return False

        async def clear(self, *, key: ConversationKey) -> bool:
            del key
            return False

        def get_permission_policy(self, *, key: ConversationKey):
            del key

        async def set_session_permission_mode(self, *, key: ConversationKey, mode):
            del key, mode
            return False

        async def set_next_prompt_auto_approve(self, *, key: ConversationKey, enabled: bool):
            del key, enabled
            return False

    config = make_config(token="TOKEN", allowed_user_ids=[], workspace=".")
    bridge = TelegramBridge(config=config, agent_service=cast(AgentService, AttachmentService()))
    update = make_update(text="hello")

    await bridge.on_message(update, make_context())

    assert update.message is not None
    assert update.message.replies[-1] == "ok"
    assert len(update.message.photos) == 1
    assert len(update.message.documents) == EXPECTED_OUTBOUND_DOCUMENTS


async def test_on_message_renders_activity_blocks_before_final_reply():
    class ActivityService:
        async def new_session(self, *, key: ConversationKey, workspace):
            del workspace
            return f"s-{key}"

        async def prompt(self, *, key: ConversationKey, text: str, images=(), files=()):
            del key, text, images, files
            return AgentReply(
                text="Done.",
                activity_blocks=(
                    AgentActivityBlock(
                        kind="think",
                        title="Draft plan",
                        status="completed",
                        text="Need to inspect repository files.",
                    ),
                    AgentActivityBlock(
                        kind="execute",
                        title="Run tests",
                        status="completed",
                        text="uv run pytest",
                    ),
                ),
            )

        def get_workspace(self, *, key: ConversationKey):
            del key

        async def cancel(self, *, key: ConversationKey) -> bool:
            del key
            return False

        async def stop(self, *, key: ConversationKey) -> bool:
            del key
            return False

        async def clear(self, *, key: ConversationKey) -> bool:
            del key
            return False

        def get_permission_policy(self, *, key: ConversationKey):
            del key

        async def set_session_permission_mode(self, *, key: ConversationKey, mode):
            del key, mode
            return False

        async def set_next_prompt_auto_approve(self, *, key: ConversationKey, enabled: bool):
            del key, enabled
            return False

    config = make_config(token="TOKEN", allowed_user_ids=[], workspace=".")
    bridge = TelegramBridge(config=config, agent_service=cast(AgentService, ActivityService()))
    update = make_update(text="hello")

    await bridge.on_message(update, make_context())

    assert update.message is not None
    assert len(update.message.replies) == EXPECTED_ACTIVITY_MESSAGES
    assert "💡 Thinking" in update.message.replies[0]
    assert "Draft plan" not in update.message.replies[0]
    assert "⚙️ Running" in update.message.replies[1]
    assert update.message.replies[2] == "Done."


async def test_on_message_sends_live_activity_events_via_app_bot():
    service = LiveActivityService()
    config = make_config(token="TOKEN", allowed_user_ids=[], workspace=".")
    bridge = TelegramBridge(config=config, agent_service=cast(AgentService, service))
    update = make_update(text="hello")
    context = make_context()
    bridge._app = cast(Application, SimpleNamespace(bot=context.bot))

    await bridge.on_message(update, context)

    assert update.message is not None
    assert update.message.replies[-1] == "Final response."
    assert context.bot.sent_messages
    assert "💡 Thinking" in cast(str, context.bot.sent_messages[0]["text"])


async def test_on_message_sets_and_clears_prompt_message_context():
    service = PromptContextService()
    config = make_config(token="TOKEN", allowed_user_ids=[], workspace=".")
    bridge = TelegramBridge(config=config, agent_service=cast(AgentService, service))
    update = make_update(text="hello", message_id=91)

    await bridge.on_message(update, make_context())

    assert service.prompt_message_context == [("s-context", 91), ("s-context", None)]


async def test_on_message_continues_when_setting_prompt_message_context_fails(
    monkeypatch: pytest.MonkeyPatch,
):
    class FailingPromptContextService(PromptContextService):
        async def set_prompt_message_context(self, *, session_id: str, message_id: int | None) -> None:
            del session_id
            if message_id is not None:
                raise RuntimeError
            self.prompt_message_context.append(("s-context", message_id))

    service = FailingPromptContextService()
    config = make_config(token="TOKEN", allowed_user_ids=[], workspace=".")
    bridge = TelegramBridge(config=config, agent_service=cast(AgentService, service))
    update = make_update(text="hello", message_id=91)
    logged: list[str] = []
    monkeypatch.setattr(bridge_module.logger, "exception", lambda message, *args: logged.append(message % args))

    await bridge.on_message(update, make_context())

    assert update.message is not None
    assert update.message.replies[-1] == "ok"
    assert logged == ["Failed to persist prompt message context: session_id=s-context message_id=91"]
    assert service.prompt_message_context == [("s-context", None)]


async def test_on_message_continues_when_clearing_prompt_message_context_fails(
    monkeypatch: pytest.MonkeyPatch,
):
    class FailingPromptContextService(PromptContextService):
        async def set_prompt_message_context(self, *, session_id: str, message_id: int | None) -> None:
            del session_id
            if message_id is None:
                raise RuntimeError
            self.prompt_message_context.append(("s-context", message_id))

    service = FailingPromptContextService()
    config = make_config(token="TOKEN", allowed_user_ids=[], workspace=".")
    bridge = TelegramBridge(config=config, agent_service=cast(AgentService, service))
    update = make_update(text="hello", message_id=91)
    logged: list[str] = []
    monkeypatch.setattr(bridge_module.logger, "exception", lambda message, *args: logged.append(message % args))

    await bridge.on_message(update, make_context())

    assert update.message is not None
    assert update.message.replies[-1] == "ok"
    assert logged == ["Failed to persist prompt message context: session_id=s-context message_id=None"]
    assert service.prompt_message_context == [("s-context", 91)]


async def test_on_message_skips_empty_final_text_reply():
    class EmptyTextService:
        async def new_session(self, *, key: ConversationKey, workspace):
            del workspace
            return f"s-{key}"

        async def prompt(self, *, key: ConversationKey, text: str, images=(), files=()):
            del key, text, images, files
            return AgentReply(text="")

        def get_workspace(self, *, key: ConversationKey):
            del key

        async def cancel(self, *, key: ConversationKey) -> bool:
            del key
            return False

        async def stop(self, *, key: ConversationKey) -> bool:
            del key
            return False

        async def clear(self, *, key: ConversationKey) -> bool:
            del key
            return False

        def get_permission_policy(self, *, key: ConversationKey):
            del key

        async def set_session_permission_mode(self, *, key: ConversationKey, mode):
            del key, mode
            return False

        async def set_next_prompt_auto_approve(self, *, key: ConversationKey, enabled: bool):
            del key, enabled
            return False

    config = make_config(token="TOKEN", allowed_user_ids=[], workspace=".")
    bridge = TelegramBridge(config=config, agent_service=cast(AgentService, EmptyTextService()))
    update = make_update(text="hello")
    context = make_context()

    await bridge.on_message(update, context)

    assert update.message is not None
    assert update.message.replies == []


async def test_on_message_reports_acp_stdio_limit_error():
    class LimitErrorService:
        async def new_session(self, *, key: ConversationKey, workspace):
            del workspace
            return f"s-{key}"

        async def prompt(self, *, key: ConversationKey, text: str, images=(), files=()):
            del key, text, images, files
            raise AgentOutputLimitExceededError(ACP_STDIO_LIMIT_ERROR)

        def get_workspace(self, *, key: ConversationKey):
            del key

        async def cancel(self, *, key: ConversationKey) -> bool:
            del key
            return False

        async def stop(self, *, key: ConversationKey) -> bool:
            del key
            return False

        async def clear(self, *, key: ConversationKey) -> bool:
            del key
            return False

        def get_permission_policy(self, *, key: ConversationKey):
            del key

        async def set_session_permission_mode(self, *, key: ConversationKey, mode):
            del key, mode
            return False

        async def set_next_prompt_auto_approve(self, *, key: ConversationKey, enabled: bool):
            del key, enabled
            return False

    config = make_config(token="TOKEN", allowed_user_ids=[], workspace=".")
    bridge = TelegramBridge(config=config, agent_service=cast(AgentService, LimitErrorService()))
    update = make_update(text="hello")
    context = make_context()

    await bridge.on_message(update, context)

    assert update.message is not None
    assert "Agent output exceeded ACP stdio limit." in update.message.replies[-1]


async def test_on_message_handles_request_error():
    class RequestErrorService:
        async def new_session(self, *, key: ConversationKey, workspace):
            del workspace
            return f"s-{key}"

        async def prompt(self, *, key: ConversationKey, text: str, images=(), files=()):
            del key, images, files
            from acp import RequestError
            import json

            # Support switching behavior based on text input
            if text == "dict":
                err_json = json.dumps({"error": {"message": "Parsed JSON dict message"}})
            else:
                err_json = json.dumps([{"error": {"message": "Parsed JSON array message"}}])

            # We initialize RequestError using the standard constructor since
            # the helper classmethods assume dicts/strings for 'data'.
            raise RequestError(-32600, err_json)

        def get_workspace(self, *, key: ConversationKey):
            del key

        async def cancel(self, *, key: ConversationKey) -> bool:
            del key
            return False

        async def stop(self, *, key: ConversationKey) -> bool:
            del key
            return False

        async def clear(self, *, key: ConversationKey) -> bool:
            del key
            return False

        def get_permission_policy(self, *, key: ConversationKey):
            del key

        async def set_session_permission_mode(self, *, key: ConversationKey, mode):
            del key, mode
            return False

        async def set_next_prompt_auto_approve(self, *, key: ConversationKey, enabled: bool):
            del key, enabled
            return False

    config = make_config(token="TOKEN", allowed_user_ids=[], workspace=".")
    bridge = TelegramBridge(config=config, agent_service=cast(AgentService, RequestErrorService()))
    update = make_update(text="hello")
    context = make_context()

    await bridge.on_message(update, context)

    assert update.message is not None
    assert "Agent prompt failed: Parsed JSON array message" in update.message.replies[-1]

    update = make_update(text="dict")
    await bridge.on_message(update, context)
    assert "Agent prompt failed: Parsed JSON dict message" in update.message.replies[-1]


async def test_on_message_reraises_unrelated_value_error():
    class GenericValueErrorService:
        async def new_session(self, *, key: ConversationKey, workspace):
            del workspace
            return f"s-{key}"

        async def prompt(self, *, key: ConversationKey, text: str, images=(), files=()):
            del key, text, images, files
            raise ValueError("unexpected")

        def get_workspace(self, *, key: ConversationKey):
            del key

        async def cancel(self, *, key: ConversationKey) -> bool:
            del key
            return False

        async def stop(self, *, key: ConversationKey) -> bool:
            del key
            return False

        async def clear(self, *, key: ConversationKey) -> bool:
            del key
            return False

        def get_permission_policy(self, *, key: ConversationKey):
            del key

        async def set_session_permission_mode(self, *, key: ConversationKey, mode):
            del key, mode
            return False

        async def set_next_prompt_auto_approve(self, *, key: ConversationKey, enabled: bool):
            del key, enabled
            return False

    config = make_config(token="TOKEN", allowed_user_ids=[], workspace=".")
    bridge = TelegramBridge(config=config, agent_service=cast(AgentService, GenericValueErrorService()))
    update = make_update(text="hello")
    context = make_context()

    with pytest.raises(ValueError, match="unexpected"):
        await bridge.on_message(update, context)


async def test_on_activity_event_without_app_is_noop():
    bridge = make_bridge()
    block = AgentActivityBlock(kind="think", title="x", status="completed", text="y")
    await bridge.on_activity_event(TEST_KEY, block)


async def test_on_activity_event_markdown_fallback():
    bridge = make_bridge()
    failing_bot = FailingMarkdownBot()
    bridge._app = cast(Application, SimpleNamespace(bot=failing_bot))
    block = AgentActivityBlock(kind="execute", title="Run cmd", status="in_progress", text="")

    await bridge.on_activity_event(TEST_KEY, block)

    assert failing_bot.sent_messages
    assert "parse_mode" not in failing_bot.sent_messages[-1]


async def test_resume_keyboard_limits_to_ten_entries():
    candidates = tuple(
        ResumableSession(
            session_id=f"s-{index}",
            workspace=Path("/tmp/ws"),
            title=f"title {index}",
            updated_at="2026-03-02T12:00:00Z",
        )
        for index in range(12)
    )
    keyboard = TelegramBridge._resume_keyboard(pending=_PendingResumeChoices(candidates=candidates))
    assert len(keyboard.inline_keyboard) == RESUME_KEYBOARD_MAX_ROWS
    assert keyboard.inline_keyboard[0][0].text.startswith("0. ")
    assert keyboard.inline_keyboard[1][0].text.startswith("1. ")


async def test_format_activity_block_read_escapes_markdown_and_removes_read_prefix():
    block = AgentActivityBlock(
        kind="read", title="Read test_telegram_bot.py", status="completed", text="Read test_telegram_bot.py"
    )
    rendered = TelegramBridge._format_activity_block(block, workspace=Path("/tmp/ws"))
    assert "*📖 Reading*" in rendered
    assert "`/tmp/ws/test_telegram_bot.py`" in rendered
    assert "\n\nRead /tmp/ws/test_telegram_bot.py" not in rendered


async def test_format_activity_block_edit_uses_absolute_path_and_removes_edit_prefix():
    block = AgentActivityBlock(kind="edit", title="Edit src/telegram_acp_bot/telegram/bot.py", status="completed")
    rendered = TelegramBridge._format_activity_block(block, workspace=Path("/tmp/ws"))
    assert "*✏️ Editing*" in rendered
    assert "`/tmp/ws/src/telegram_acp_bot/telegram/bot.py`" in rendered
    assert "\n\nEdit /tmp/ws/src/telegram_acp_bot/telegram/bot.py" not in rendered


async def test_format_activity_block_read_without_workspace_keeps_relative_path():
    block = AgentActivityBlock(kind="read", title="Read README.md", status="completed", text="Read README.md")
    rendered = TelegramBridge._format_activity_block(block, workspace=None)
    assert "*📖 Reading*" in rendered
    assert f"`{Path.cwd().resolve() / 'README.md'}`" in rendered
    assert "`README.md`" not in rendered


async def test_format_activity_block_read_prefers_file_uri_path():
    block = AgentActivityBlock(
        kind="read",
        title="Read [@README.md](file:///home/tin/lab/telegram-acp/README.md)",
        status="completed",
    )
    rendered = TelegramBridge._format_activity_block(block, workspace=Path("/tmp/ws"))
    assert "`/home/tin/lab/telegram-acp/README.md`" in rendered


async def test_format_activity_block_preserves_thinking_inline_code():
    block = AgentActivityBlock(
        kind="think",
        title="",
        status="completed",
        text="Checking `README.md` and `docs/index.md`.",
    )
    rendered = TelegramBridge._format_activity_block(block)
    assert "`README.md`" in rendered
    assert "`docs/index.md`" in rendered


async def test_format_activity_block_think_allows_basic_markdown_markers():
    block = AgentActivityBlock(
        kind="think",
        title="",
        status="completed",
        text="Working on **#90** before final patch.",
    )
    rendered = TelegramBridge._format_activity_block(block)
    assert "**#90**" in rendered
    assert r"\*\*#90\*\*" not in rendered


async def test_format_activity_block_execute_wraps_command_as_fenced_code_block():
    block = AgentActivityBlock(kind="execute", title="Run git diff -- README.md docs/index.md", status="in_progress")
    rendered = TelegramBridge._format_activity_block(block)
    assert "⚙️ Running" in rendered
    assert "```\ngit diff -- README.md docs/index.md\n```" in rendered


async def test_format_activity_block_execute_multiline_command_uses_fenced_code_block():
    block = AgentActivityBlock(
        kind="execute",
        title="Run git diff -- README.md \\\n  docs/index.md",
        status="in_progress",
    )
    rendered = TelegramBridge._format_activity_block(block)
    assert "```\ngit diff -- README.md \\\n  docs/index.md\n```" in rendered


async def test_format_activity_block_execute_long_command_uses_fenced_code_block():
    command = (
        "gh api repos/mgaitan/telegram-acp-bot/pulls/67/comments -X POST "
        "-F in_reply_to=2889504154 -f body='Implemented in 55881c9 with detailed context text'"
    )
    block = AgentActivityBlock(kind="execute", title=f"Run {command}", status="in_progress")

    rendered = TelegramBridge._format_activity_block(block)

    assert f"```\n{command}\n```" in rendered


async def test_format_activity_block_execute_command_with_backticks_uses_fenced_code_block():
    command = "gh api -f 'body=implemented in 55881c9. `path` and ACP_TELEGRAM_CHANNEL_ALLOW_PATH'"
    block = AgentActivityBlock(kind="execute", title=f"Run {command}", status="in_progress")

    rendered = TelegramBridge._format_activity_block(block)

    assert f"```\n{command}\n```" in rendered
    assert "\\_" not in rendered


async def test_format_activity_block_execute_command_with_triple_backticks_uses_longer_fence():
    command = "gh api -f 'body=markdown ```code``` example'"
    block = AgentActivityBlock(kind="execute", title=f"Run {command}", status="in_progress")

    rendered = TelegramBridge._format_activity_block(block)

    assert f"````\n{command}\n````" in rendered


async def test_format_activity_block_execute_preserves_escaped_backticks_and_underscores():
    command = r"gh api -f 'body=implemented in 55881c9. \`path\` and ACP_TELEGRAM_CHANNEL_ALLOW_PATH'"
    block = AgentActivityBlock(kind="execute", title=f"Run {command}", status="in_progress")

    rendered = TelegramBridge._format_activity_block(block)

    assert f"```\n{command}\n```" in rendered
    assert r"\`path\`" in rendered
    assert r"\\`path\\`" not in rendered
    assert "ACP_TELEGRAM_CHANNEL_ALLOW_PATH" in rendered


async def test_format_activity_block_search_uses_web_label_when_url_present():
    block = AgentActivityBlock(
        kind="search",
        title='Query: "telegram acp"',
        status="completed",
        text="URL: https://agentclientprotocol.com/",
    )
    rendered = TelegramBridge._format_activity_block(block)
    assert "*🌐 Searching web*" in rendered


async def test_format_activity_block_search_uses_neutral_label_for_local_markers():
    block = AgentActivityBlock(
        kind="search",
        title='Query project for "ACP_TELEGRAM_CHANNEL_ALLOW_PATH"',
        status="completed",
        text="ripgrep in workspace",
    )
    rendered = TelegramBridge._format_activity_block(block)
    assert "*🔎 Querying*" in rendered


async def test_format_activity_block_search_defaults_to_neutral_querying_label():
    block = AgentActivityBlock(
        kind="search",
        title='Query: "send now"',
        status="completed",
        text="",
    )
    rendered = TelegramBridge._format_activity_block(block)
    assert "*🔎 Querying*" in rendered


async def test_format_activity_block_search_report_word_is_not_misclassified_as_repo():
    block = AgentActivityBlock(
        kind="search",
        title='Query: "annual report"',
        status="completed",
        text="",
    )
    rendered = TelegramBridge._format_activity_block(block)
    assert "*🔎 Querying*" in rendered


async def test_format_activity_block_search_uses_neutral_label_for_file_uri():
    block = AgentActivityBlock(
        kind="search",
        title='Query: "config"',
        status="completed",
        text="file:///home/user/project/pyproject.toml",
    )
    rendered = TelegramBridge._format_activity_block(block)
    assert "*🔎 Querying*" in rendered


async def test_format_activity_block_search_renders_patterns_as_inline_code():
    block = AgentActivityBlock(
        kind="search",
        title=r"Search AGENTS\.md|pedidos",
        status="completed",
        text="",
    )

    rendered = TelegramBridge._format_activity_block(block)

    assert r"Search `AGENTS\.md|pedidos`" in rendered


async def test_format_activity_block_search_keeps_escaped_backticks_inside_inline_code():
    block = AgentActivityBlock(
        kind="search",
        title=r"Search foo`bar[baz]_qux",
        status="completed",
        text="",
    )

    rendered = TelegramBridge._format_activity_block(block)

    assert r"Search `foo\`bar[baz]_qux`" in rendered
    assert r"foo\`bar[baz]_qux" in rendered


async def test_format_activity_block_search_list_uses_workspace_root_for_basename_match():
    workspace = Path("/home/tin/lab/custom")
    block = AgentActivityBlock(
        kind="search",
        title="List custom",
        status="completed",
        text="",
    )

    rendered = TelegramBridge._format_activity_block(block, workspace=workspace)

    assert "List `/home/tin/lab/custom`" in rendered
    assert "/home/tin/lab/custom/custom" not in rendered


async def test_format_activity_block_search_list_collapses_duplicate_entries():
    block = AgentActivityBlock(
        kind="search",
        title="List /home/tin/lab/custom/custom, List /home/tin/lab/custom/custom",
        status="completed",
        text="",
    )

    rendered = TelegramBridge._format_activity_block(block)

    assert rendered.count("List `/home/tin/lab/custom/custom`") == 1


async def test_format_activity_block_search_keeps_incomplete_list_marker_as_plain_text():
    block = AgentActivityBlock(
        kind="search",
        title="List ",
        status="completed",
        text="",
    )

    rendered = TelegramBridge._format_activity_block(block)

    assert "List" in rendered


async def test_split_prefixed_items_returns_empty_when_prefix_is_missing():
    assert TelegramBridge._split_prefixed_items("Query project", prefix="List ") == []


async def test_normalize_search_activity_part_keeps_plain_text_when_list_items_are_missing(monkeypatch):
    monkeypatch.setattr(TelegramBridge, "_split_prefixed_items", staticmethod(lambda text, prefix: []))

    assert TelegramBridge._normalize_search_activity_part("List something") == "List something"


async def test_format_activity_block_reply_and_fallback_helpers():
    block = AgentActivityBlock(kind="reply", title="ignored", status="completed", text="final")

    assert TelegramBridge._format_activity_block(block) == "final"
    assert TelegramBridge._activity_label(block) == "✍️ Replying"
    assert TelegramBridge._activity_id(
        AgentActivityBlock(kind="think", title="Title", status="completed", text="")
    ) == ("think:Title")


async def test_format_permission_tool_title_empty_returns_empty():
    assert TelegramBridge._format_permission_tool_title("   ") == ""


async def test_format_permission_tool_title_non_run_keeps_title():
    assert TelegramBridge._format_permission_tool_title("Read README.md") == "Read README.md"


async def test_format_activity_block_execute_multiple_run_segments_use_consecutive_fenced_blocks():
    block = AgentActivityBlock(
        kind="execute",
        title="Run which ffmpeg, Run ffmpeg -y -f x11grab -i :0.0 -frames:v 1 /tmp/screenshot-ffmpeg.png",
        status="in_progress",
    )
    rendered = TelegramBridge._format_activity_block(block)
    expected = "```\nwhich ffmpeg\n```\n```\nffmpeg -y -f x11grab -i :0.0 -frames:v 1 /tmp/screenshot-ffmpeg.png\n```"
    assert expected in rendered


async def test_split_execute_commands_keeps_original_on_empty_segments():
    command = "which ffmpeg, Run "
    assert TelegramBridge._split_execute_commands(command) == [command]


async def test_format_fenced_code_without_language_uses_plain_fence():
    rendered = TelegramBridge._format_fenced_code("echo ok")
    assert rendered == "```\necho ok\n```"


async def test_send_helpers_with_no_message():
    update = make_update(with_message=False)
    image = ImagePayload(data_base64=base64.b64encode(b"img").decode("ascii"), mime_type="image/jpeg")
    file_payload = FilePayload(name="out.txt", text_content="content")

    await make_bridge()._send_attachments(update, AgentReply(text="", images=(image,), files=(file_payload,)))


async def test_reply_activity_block_with_no_message_is_noop():
    update = make_update(with_message=False)
    block = AgentActivityBlock(kind="think", title="t", status="completed", text="x")
    await TelegramBridge._reply_activity_block(update, block)


async def test_reply_activity_block_failed_status_appends_failed_marker():
    update = make_update()
    assert update.message is not None
    block = AgentActivityBlock(kind="other", title="Run command", status="failed", text="boom")

    await TelegramBridge._reply_activity_block(update, block)

    assert update.message.replies[-1].endswith("Failed")


async def test_send_file_with_empty_payload():
    update = make_update()
    assert update.message is not None
    payload = FilePayload(name="empty.bin")
    await Sender.send_file(Sender.reply_to(update.message), payload)
    assert len(update.message.documents) == 1


async def test_on_permission_request_sends_buttons():
    bridge = make_bridge()
    dummy_bot = DummyBot()
    bridge._app = cast(Application, SimpleNamespace(bot=dummy_bot))

    request = PermissionRequest(
        key=TEST_KEY,
        request_id="abc123",
        tool_title="Run ls",
        tool_call_id="call-1",
        available_actions=("always", "once", "deny"),
    )
    await bridge.on_permission_request(request)

    assert len(dummy_bot.sent_messages) == 1
    payload = dummy_bot.sent_messages[0]
    assert payload["chat_id"] == TEST_CHAT_ID
    assert cast(str, payload["text"]).startswith("⚠️ Permission required")
    assert cast(str, payload["text"]).endswith("ls")
    assert "parse_mode" not in payload
    assert "entities" in payload
    markup = payload["reply_markup"]
    assert markup is not None


async def test_on_permission_request_compact_reuses_status_message():
    bridge = make_compact_bridge()
    dummy_bot = DummyBot()
    bridge._app = cast(Application, SimpleNamespace(bot=dummy_bot))
    compact_handler(bridge)._status_msg_id[TEST_KEY] = COMPACT_STATUS_MSG_ID

    request = PermissionRequest(
        key=TEST_KEY,
        request_id="abc123",
        tool_title="Run ls",
        tool_call_id="call-1",
        available_actions=("always", "once", "deny"),
    )
    await bridge.on_permission_request(request)

    assert dummy_bot.sent_messages == []
    assert len(dummy_bot.edited_messages) == 1
    payload = dummy_bot.edited_messages[0]
    assert payload["chat_id"] == TEST_CHAT_ID
    assert payload["message_id"] == COMPACT_STATUS_MSG_ID
    assert cast(str, payload["text"]).startswith("⚠️ Permission required")
    assert payload["reply_markup"] is not None


async def test_on_permission_request_formats_multiline_run_as_code_block():
    bridge = make_bridge()
    dummy_bot = DummyBot()
    bridge._app = cast(Application, SimpleNamespace(bot=dummy_bot))

    request = PermissionRequest(
        key=TEST_KEY,
        request_id="abc-multi",
        tool_title="Run git diff -- README.md \\\n  docs/index.md",
        tool_call_id="call-multi",
        available_actions=("always", "once", "deny"),
    )
    await bridge.on_permission_request(request)

    assert len(dummy_bot.sent_messages) == 1
    payload = dummy_bot.sent_messages[0]
    assert cast(str, payload["text"]).endswith("git diff -- README.md \\\n  docs/index.md")
    assert "parse_mode" not in payload
    assert "entities" in payload


async def test_on_permission_request_markdown_fallback_uses_plain_text():
    bridge = make_bridge()
    failing_bot = FailingMarkdownBot()
    bridge._app = cast(Application, SimpleNamespace(bot=failing_bot))

    request = PermissionRequest(
        key=TEST_KEY,
        request_id="abc-fallback",
        tool_title="Run ls",
        tool_call_id="call-fallback",
        available_actions=("always", "once", "deny"),
    )
    await bridge.on_permission_request(request)

    assert len(failing_bot.sent_messages) == 1
    payload = failing_bot.sent_messages[0]
    assert payload["text"] == "⚠️ Permission required\n\nls"
    assert "parse_mode" not in payload
    assert "entities" not in payload


async def test_on_permission_request_without_app_is_noop():
    bridge = make_bridge()
    request = PermissionRequest(
        key=TEST_KEY,
        request_id="noop",
        tool_title="Run ls",
        tool_call_id="call-noop",
        available_actions=("once", "deny"),
    )
    await bridge.on_permission_request(request)


async def test_on_permission_callback_accepts_action():
    class PermissionService:
        def set_permission_request_handler(self, handler):
            del handler

        async def respond_permission_request(self, *, key: ConversationKey, request_id: str, action: str) -> bool:
            assert key == TEST_KEY
            assert request_id == "req1"
            assert action == "once"
            return True

    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=cast(AgentService, PermissionService()),
    )
    callback = DummyCallbackQuery("perm|req1|once")
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1),
        effective_chat=SimpleNamespace(id=TEST_CHAT_ID),
        callback_query=callback,
        message=None,
    )

    await bridge.on_permission_callback(cast(Update, update), make_context())
    assert callback.answers[-1] == "Approved this time."
    assert callback.edited_text is not None
    assert "Permission required" in callback.edited_text
    assert "Decision: Approved this time." in callback.edited_text


async def test_on_permission_callback_preserves_original_entities():
    class PermissionService:
        def set_permission_request_handler(self, handler):
            del handler

        async def respond_permission_request(self, *, key: ConversationKey, request_id: str, action: str) -> bool:
            assert key == TEST_KEY
            assert request_id == "req-entities"
            assert action == "once"
            return True

    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=cast(AgentService, PermissionService()),
    )
    callback = DummyCallbackQuery("perm|req-entities|once")
    callback.message = SimpleNamespace(
        text="⚠️ Permission required\n\ngit diff -- README.md",
        entities=[MessageEntity(type=MessageEntity.PRE, offset=22, length=22)],
        chat=SimpleNamespace(id=TEST_CHAT_ID),
    )
    update = cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=TEST_CHAT_ID),
            callback_query=callback,
            message=None,
        ),
    )

    await bridge.on_permission_callback(update, make_context())

    assert callback.answers[-1] == "Approved this time."
    assert callback.edited_text is not None
    assert "Decision: Approved this time." in callback.edited_text
    assert "entities" in callback.edited_kwargs
    assert callback.edited_kwargs["entities"] == callback.message.entities


async def test_on_permission_callback_invalid_cases():
    bridge = make_bridge()
    update_no_query = cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=TEST_CHAT_ID),
            callback_query=None,
            message=None,
        ),
    )
    await bridge.on_permission_callback(update_no_query, make_context())

    callback = DummyCallbackQuery("invalid")
    update_invalid = cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=TEST_CHAT_ID),
            callback_query=callback,
            message=None,
        ),
    )
    await bridge.on_permission_callback(update_invalid, make_context())
    assert callback.answers[-1] == "Invalid action."

    callback_bad_action = DummyCallbackQuery("perm|req1|weird")
    update_bad_action = cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=TEST_CHAT_ID),
            callback_query=callback_bad_action,
            message=None,
        ),
    )
    await bridge.on_permission_callback(update_bad_action, make_context())
    assert callback_bad_action.answers[-1] == "Invalid action."

    callback_missing_chat = DummyCallbackQuery("perm|req1|once")
    callback_missing_chat.message = None
    update_missing_chat = cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=None,
            callback_query=callback_missing_chat,
            message=None,
        ),
    )
    await bridge.on_permission_callback(update_missing_chat, make_context())
    assert callback_missing_chat.answers[-1] == "Missing chat."


async def test_on_permission_callback_access_denied():
    bridge = make_bridge(allowed_ids={9})
    callback = DummyCallbackQuery("perm|req1|deny")
    update = cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=TEST_CHAT_ID),
            callback_query=callback,
            message=None,
        ),
    )
    await bridge.on_permission_callback(update, make_context())
    assert callback.answers[-1] == "Access denied."


async def test_on_permission_callback_expired_request():
    class ExpiredService:
        def set_permission_request_handler(self, handler):
            del handler

        async def respond_permission_request(self, *, key: ConversationKey, request_id: str, action: str) -> bool:
            del key, request_id, action
            return False

    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=cast(AgentService, ExpiredService()),
    )
    callback = DummyCallbackQuery("perm|req1|deny")
    update = cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=TEST_CHAT_ID),
            callback_query=callback,
            message=None,
        ),
    )

    await bridge.on_permission_callback(update, make_context())
    assert callback.answers[-1] == "Request expired."


async def test_on_permission_callback_fallback_to_clear_markup_on_edit_error():
    class PermissionService:
        def set_permission_request_handler(self, handler):
            del handler

        async def respond_permission_request(self, *, key: ConversationKey, request_id: str, action: str) -> bool:
            del key, request_id, action
            return True

    class FailingEditCallbackQuery(DummyCallbackQuery):
        async def edit_message_text(self, text: str, **kwargs: object) -> None:
            del text, kwargs
            raise MarkdownFailureError

    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=cast(AgentService, PermissionService()),
    )
    callback = FailingEditCallbackQuery("perm|req1|deny")
    update = cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=TEST_CHAT_ID),
            callback_query=callback,
            message=None,
        ),
    )

    await bridge.on_permission_callback(update, make_context())
    assert callback.answers[-1] == "Denied."
    assert callback.reply_markup_cleared


async def test_on_permission_callback_uses_query_message_chat_when_effective_chat_missing():
    class PermissionService:
        def set_permission_request_handler(self, handler):
            del handler

        async def respond_permission_request(self, *, key: ConversationKey, request_id: str, action: str) -> bool:
            assert key == TEST_KEY
            assert request_id == "req-chat-fallback"
            assert action == "once"
            return True

    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=cast(AgentService, PermissionService()),
    )
    callback = DummyCallbackQuery("perm|req-chat-fallback|once")
    callback.message = SimpleNamespace(text="Permission required\nRun ls", chat=SimpleNamespace(id=TEST_CHAT_ID))
    update = cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=None,
            callback_query=callback,
            message=None,
        ),
    )

    await bridge.on_permission_callback(update, make_context())
    assert callback.answers[-1] == "Approved this time."
    assert callback.edited_text is not None
    assert "Decision: Approved this time." in callback.edited_text


async def test_on_permission_callback_handles_unexpected_exception():
    class FailingService:
        def set_permission_request_handler(self, handler):
            del handler

        async def respond_permission_request(self, *, key: ConversationKey, request_id: str, action: str) -> bool:
            del key, request_id, action
            raise RuntimeError("boom")

    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=cast(AgentService, FailingService()),
    )
    callback = DummyCallbackQuery("perm|req1|once")
    update = cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=TEST_CHAT_ID),
            callback_query=callback,
            message=None,
        ),
    )

    await bridge.on_permission_callback(update, make_context())
    assert callback.answers[-1] == "Permission action failed."


def make_resume_callback_update(
    callback: DummyCallbackQuery, *, effective_chat_id: int | None = TEST_CHAT_ID
) -> Update:
    return cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=None if effective_chat_id is None else SimpleNamespace(id=effective_chat_id),
            callback_query=callback,
            message=DummyMessage("trigger"),
        ),
    )


async def open_resume_picker(bridge: TelegramBridge, bot: DummyBot | None = None) -> list[str]:
    bot = bot or DummyBot()
    bridge._app = cast(Application, SimpleNamespace(bot=bot))
    await bridge.resume_session(make_update(chat_id=TEST_CHAT_ID), make_context())
    markup = cast(InlineKeyboardMarkup, bot.sent_messages[-1]["reply_markup"])
    return [cast(str, button.callback_data) for row in markup.inline_keyboard for button in row]


def make_resume_bridge(service: ResumeService) -> TelegramBridge:
    return TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=cast(AgentService, service),
    )


async def test_resume_keyboard_callback_data_fits_telegram_limit_in_worst_case():
    service = ResumeService()
    service.items = tuple(
        ResumableSession(
            session_id=f"s-{index}",
            workspace=Path("/tmp/ws"),
            title=f"title {index}",
            updated_at="2026-03-02T12:00:00Z",
        )
        for index in range(RESUME_KEYBOARD_MAX_ROWS + 5)
    )
    bridge = make_resume_bridge(service)

    data = await open_resume_picker(bridge)

    assert len(data) == RESUME_KEYBOARD_MAX_ROWS
    assert all(len(item.encode()) <= TELEGRAM_CALLBACK_DATA_MAX_BYTES for item in data)
    assert len(set(data)) == len(data)


async def test_on_resume_callback_no_query_is_ignored():
    bridge = make_resume_bridge(ResumeService())
    update = cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=TEST_CHAT_ID),
            callback_query=None,
            message=None,
        ),
    )
    await bridge.on_resume_callback(update, make_context())


@pytest.mark.parametrize("data", ["resume", "resume|x", "resume|0|x", "resume||0", "resume|abc|0|1", "resume|abc|²"])
async def test_on_resume_callback_malformed_data_is_rejected(data: str):
    service = ResumeService()
    bridge = make_resume_bridge(service)
    await open_resume_picker(bridge)
    callback = DummyCallbackQuery(data)

    await bridge.on_resume_callback(make_resume_callback_update(callback), make_context())

    assert callback.answers[-1] == RESUME_INVALID_TEXT
    assert callback.alerts[-1]
    assert service.loaded is None
    assert TEST_KEY in bridge._pending_resume_choices_by_key


@pytest.mark.parametrize("legacy_data", ["resume|0", "resume|1"])
async def test_on_resume_callback_legacy_index_only_data_loads_nothing(legacy_data: str):
    service = ResumeService()
    bridge = make_resume_bridge(service)
    await open_resume_picker(bridge)
    callback = DummyCallbackQuery(legacy_data)

    await bridge.on_resume_callback(make_resume_callback_update(callback), make_context())

    assert callback.answers[-1] == RESUME_INVALID_TEXT
    assert service.loaded is None
    assert TEST_KEY in bridge._pending_resume_choices_by_key


async def test_on_resume_callback_without_pending_choices_is_expired():
    service = ResumeService()
    bridge = make_resume_bridge(service)
    callback = DummyCallbackQuery("resume|abcd1234|0")

    await bridge.on_resume_callback(make_resume_callback_update(callback), make_context())

    assert callback.answers[-1] == RESUME_EXPIRED_TEXT
    assert callback.alerts[-1]
    assert service.loaded is None


async def test_on_resume_callback_missing_chat():
    bridge = make_resume_bridge(ResumeService())
    callback = DummyCallbackQuery("resume|abcd1234|0")
    callback.message = None

    await bridge.on_resume_callback(make_resume_callback_update(callback, effective_chat_id=None), make_context())

    assert callback.answers[-1] == "Missing chat."


async def test_on_resume_callback_access_denied():
    service = ResumeService()
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[999], workspace="."),
        agent_service=cast(AgentService, service),
    )
    callback = DummyCallbackQuery("resume|abcd1234|0")

    await bridge.on_resume_callback(make_resume_callback_update(callback), make_context())

    assert callback.answers[-1] == "Access denied."
    assert service.loaded is None


async def test_on_resume_callback_index_out_of_range_for_current_nonce():
    service = ResumeService()
    bridge = make_resume_bridge(service)
    data = await open_resume_picker(bridge)
    nonce = data[0].split("|")[1]
    callback = DummyCallbackQuery(f"resume|{nonce}|99")

    await bridge.on_resume_callback(make_resume_callback_update(callback), make_context())

    assert callback.answers[-1] == "Invalid selection."
    assert service.loaded is None


async def test_on_resume_callback_success_consumes_choices_and_double_click_loads_once():
    service = ResumeService()
    bridge = make_resume_bridge(service)
    data = await open_resume_picker(bridge)

    callback = DummyCallbackQuery(data[1])
    await bridge.on_resume_callback(make_resume_callback_update(callback), make_context())

    assert callback.answers[-1] == "Session resumed."
    assert callback.edited_text is not None
    assert "Resumed session: s-resume-2" in callback.edited_text
    assert "Workspace: /tmp/ws2" in callback.edited_text
    assert "Title: Second session" in callback.edited_text
    assert service.loaded == (TEST_KEY, "s-resume-2", Path("/tmp/ws2"))
    assert TEST_KEY not in bridge._pending_resume_choices_by_key

    service.loaded = None
    second = DummyCallbackQuery(data[0])
    await bridge.on_resume_callback(make_resume_callback_update(second), make_context())

    assert second.answers[-1] == RESUME_EXPIRED_TEXT
    assert service.loaded is None


async def test_on_resume_callback_concurrent_double_click_loads_once():
    loading = asyncio.Event()
    release = asyncio.Event()

    class SlowResumeService(ResumeService):
        load_calls = 0

        async def load_session(self, *, key: ConversationKey, session_id: str, workspace: Path) -> str:
            self.load_calls += 1
            loading.set()
            await release.wait()
            return await super().load_session(key=key, session_id=session_id, workspace=workspace)

    service = SlowResumeService()
    bridge = make_resume_bridge(service)
    data = await open_resume_picker(bridge)
    first = DummyCallbackQuery(data[0])
    second = DummyCallbackQuery(data[0])

    first_task = asyncio.create_task(bridge.on_resume_callback(make_resume_callback_update(first), make_context()))
    await loading.wait()
    await bridge.on_resume_callback(make_resume_callback_update(second), make_context())
    release.set()
    await first_task

    assert service.load_calls == 1
    assert second.answers[-1] == RESUME_EXPIRED_TEXT
    assert first.answers[-1] == "Session resumed."


async def test_on_resume_callback_failure_keeps_choices_for_retry():
    service = ResumeService()
    service.fail_load = True
    bridge = make_resume_bridge(service)
    data = await open_resume_picker(bridge)

    callback = DummyCallbackQuery(data[0])
    await bridge.on_resume_callback(make_resume_callback_update(callback), make_context())
    assert callback.answers[-1] == "Failed to resume."
    assert TEST_KEY in bridge._pending_resume_choices_by_key

    service.fail_load = False
    retry = DummyCallbackQuery(data[0])
    await bridge.on_resume_callback(make_resume_callback_update(retry), make_context())
    assert retry.answers[-1] == "Session resumed."
    assert service.loaded == (TEST_KEY, "s-resume-1", Path("/tmp/ws1"))


async def test_on_resume_callback_failure_does_not_restore_over_newer_picker():
    class ReopeningResumeService(ResumeService):
        bridge: TelegramBridge | None = None
        newer_data: list[str] | None = None

        async def load_session(self, *, key: ConversationKey, session_id: str, workspace: Path) -> str:
            assert self.bridge is not None
            self.newer_data = await open_resume_picker(self.bridge)
            raise DummyLoadFailedError

    service = ReopeningResumeService()
    bridge = make_resume_bridge(service)
    service.bridge = bridge
    old_data = await open_resume_picker(bridge)

    await bridge.on_resume_callback(
        make_resume_callback_update(DummyCallbackQuery(old_data[0])),
        make_context(),
    )

    assert service.newer_data is not None
    assert service.newer_data != old_data
    stale = DummyCallbackQuery(old_data[0])
    await bridge.on_resume_callback(make_resume_callback_update(stale), make_context())
    assert stale.answers[-1] == RESUME_EXPIRED_TEXT


async def test_on_resume_callback_stale_keyboard_does_not_load_from_newer_list():
    service = ResumeService()
    bridge = make_resume_bridge(service)
    old_data = await open_resume_picker(bridge)
    service.items = tuple(reversed(service.items))
    new_data = await open_resume_picker(bridge)
    assert old_data != new_data

    stale = DummyCallbackQuery(old_data[0])
    await bridge.on_resume_callback(make_resume_callback_update(stale), make_context())

    assert stale.answers[-1] == RESUME_EXPIRED_TEXT
    assert stale.alerts[-1]
    assert stale.edited_text is None
    assert service.loaded is None
    assert TEST_KEY in bridge._pending_resume_choices_by_key

    fresh = DummyCallbackQuery(new_data[0])
    await bridge.on_resume_callback(make_resume_callback_update(fresh), make_context())

    assert fresh.answers[-1] == "Session resumed."
    assert service.loaded == (TEST_KEY, "s-resume-2", Path("/tmp/ws2"))


async def test_on_resume_callback_keyboard_from_other_chat_is_not_valid_here():
    service = ResumeService()
    bridge = make_resume_bridge(service)
    data = await open_resume_picker(bridge)
    other_chat_id = TEST_CHAT_ID + 1

    callback = DummyCallbackQuery(data[0])
    callback.message = SimpleNamespace(text="x", chat=SimpleNamespace(id=other_chat_id))
    await bridge.on_resume_callback(
        make_resume_callback_update(callback, effective_chat_id=other_chat_id),
        make_context(),
    )

    assert callback.answers[-1] == RESUME_EXPIRED_TEXT
    assert service.loaded is None


async def test_on_resume_callback_fallback_to_clear_markup_on_edit_error():
    class FailingEditCallbackQuery(DummyCallbackQuery):
        async def edit_message_text(self, text: str, **kwargs: object) -> None:
            del text, kwargs
            raise MarkdownFailureError

    service = ResumeService()
    bridge = make_resume_bridge(service)
    data = await open_resume_picker(bridge)
    callback = FailingEditCallbackQuery(data[0])

    await bridge.on_resume_callback(make_resume_callback_update(callback), make_context())

    assert callback.answers[-1] == "Session resumed."
    assert callback.reply_markup_cleared


async def test_on_resume_callback_uses_query_message_chat_when_effective_chat_missing():
    service = ResumeService()
    bridge = make_resume_bridge(service)
    data = await open_resume_picker(bridge)
    callback = DummyCallbackQuery(data[0])

    await bridge.on_resume_callback(make_resume_callback_update(callback, effective_chat_id=None), make_context())

    assert callback.answers[-1] == "Session resumed."


async def test_scheduled_command_lists_pending_tasks_with_cancel_buttons(tmp_path: Path):
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    task = store.create_task(
        chat_id=TEST_CHAT_ID,
        anchor_message_id=42,
        mode="prompt_agent",
        prompt_text="Check for new PR comments and tell me if anything changed.",
        run_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    update = make_update(with_message=True)

    await bridge.scheduled(update, make_context())

    assert update.message is not None
    assert update.message.replies[-1].startswith("Scheduled tasks for this chat:")
    assert "1. prompt_agent" in update.message.replies[-1]
    reply_markup = update.message.reply_kwargs[-1]["reply_markup"]
    assert reply_markup.inline_keyboard[0][0].text == "Cancel 1"
    assert reply_markup.inline_keyboard[0][0].callback_data == f"scheduled|cancel|{task.id}"


async def test_scheduled_command_reports_when_no_tasks_exist(tmp_path: Path):
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    update = make_update(with_message=True)

    await bridge.scheduled(update, make_context())

    assert update.message is not None
    assert update.message.replies == ["No pending or running scheduled tasks for this chat."]


async def test_scheduled_command_handles_access_denied_and_missing_message(tmp_path: Path):
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    store.create_task(
        chat_id=TEST_CHAT_ID,
        anchor_message_id=42,
        mode="notify",
        notify_text="Ping me later",
        run_at=datetime.now(UTC) + timedelta(minutes=5),
    )

    denied_bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[999], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    denied_update = make_update(with_message=True)
    await denied_bridge.scheduled(denied_update, make_context())
    assert denied_update.message is not None
    assert denied_update.message.replies == ["Access denied for this bot."]

    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    await bridge.scheduled(make_update(with_message=False), make_context())

    no_store_bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
    )
    no_store_update = make_update(with_message=True)
    await no_store_bridge.scheduled(no_store_update, make_context())
    assert no_store_update.message is not None
    assert no_store_update.message.replies == ["Scheduled tasks are unavailable."]


async def test_on_scheduled_callback_invalid_cases(tmp_path: Path):
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[999], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )

    update_no_query = cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=TEST_CHAT_ID),
            callback_query=None,
            message=None,
        ),
    )
    await bridge.on_scheduled_callback(update_no_query, make_context())

    callback_denied = DummyCallbackQuery("scheduled|cancel|task-id")
    update_denied = cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=TEST_CHAT_ID),
            callback_query=callback_denied,
            message=None,
        ),
    )
    await bridge.on_scheduled_callback(update_denied, make_context())
    assert callback_denied.answers[-1] == "Access denied."

    bridge_ok = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    callback_invalid = DummyCallbackQuery("scheduled|oops")
    update_invalid = cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=TEST_CHAT_ID),
            callback_query=callback_invalid,
            message=None,
        ),
    )
    await bridge_ok.on_scheduled_callback(update_invalid, make_context())
    assert callback_invalid.answers[-1] == "Invalid action."

    assert bridge_ok._parse_scheduled_callback("scheduled|noop|task-id") is None

    callback_missing_chat = DummyCallbackQuery("scheduled|cancel|task-id")
    callback_missing_chat.message = None
    update_missing_chat = cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=None,
            callback_query=callback_missing_chat,
            message=None,
        ),
    )
    await bridge_ok.on_scheduled_callback(update_missing_chat, make_context())
    assert callback_missing_chat.answers[-1] == "Missing chat."


async def test_on_scheduled_callback_reports_missing_store(tmp_path: Path):
    del tmp_path
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
    )
    callback = DummyCallbackQuery("scheduled|cancel|task-id")
    update = cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=TEST_CHAT_ID),
            callback_query=callback,
            message=None,
        ),
    )

    await bridge.on_scheduled_callback(update, make_context())
    assert callback.answers[-1] == "Scheduled tasks are unavailable."


async def test_on_scheduled_callback_cancels_one_task_and_refreshes_message(tmp_path: Path):
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    task = store.create_task(
        chat_id=TEST_CHAT_ID,
        anchor_message_id=42,
        mode="notify",
        notify_text="Ping me later",
        run_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    callback = DummyCallbackQuery(f"scheduled|cancel|{task.id}")
    update = cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=TEST_CHAT_ID),
            callback_query=callback,
            message=DummyMessage("trigger"),
        ),
    )

    await bridge.on_scheduled_callback(update, make_context())

    stored = store.get_task(task.id)
    assert stored is not None
    assert stored.status == "cancelled"
    assert callback.answers[-1] == "Task cancelled."
    assert callback.edited_text == "No pending or running scheduled tasks for this chat."


async def test_on_scheduled_callback_cancels_all_pending_tasks(tmp_path: Path):
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    first = store.create_task(
        chat_id=TEST_CHAT_ID,
        anchor_message_id=41,
        mode="notify",
        notify_text="first",
        run_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    second = store.create_task(
        chat_id=TEST_CHAT_ID,
        anchor_message_id=42,
        mode="prompt_agent",
        prompt_text="second",
        run_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    callback = DummyCallbackQuery("scheduled|cancel_all|_")
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    update = cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=TEST_CHAT_ID),
            callback_query=callback,
            message=DummyMessage("trigger"),
        ),
    )

    await bridge.on_scheduled_callback(update, make_context())

    first_stored = store.get_task(first.id)
    second_stored = store.get_task(second.id)
    assert callback.answers[-1] == "Cancelled 2 task(s)."
    assert callback.edited_text == "No pending or running scheduled tasks for this chat."
    assert first_stored is not None
    assert second_stored is not None
    assert first_stored.status == "cancelled"
    assert second_stored.status == "cancelled"


async def test_on_scheduled_callback_falls_back_to_editing_reply_markup(tmp_path: Path):
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    task = store.create_task(
        chat_id=TEST_CHAT_ID,
        anchor_message_id=42,
        mode="notify",
        notify_text="Ping me later",
        run_at=datetime.now(UTC) + timedelta(minutes=5),
    )

    class FailingEditCallbackQuery(DummyCallbackQuery):
        async def edit_message_text(self, text: str, **kwargs: object) -> None:
            del text, kwargs
            raise MarkdownFailureError

    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    callback = FailingEditCallbackQuery(f"scheduled|cancel|{task.id}")
    update = cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=TEST_CHAT_ID),
            callback_query=callback,
            message=DummyMessage("trigger"),
        ),
    )

    await bridge.on_scheduled_callback(update, make_context())
    assert callback.answers[-1] == "Task cancelled."
    assert callback.reply_markup_cleared


async def test_on_scheduled_callback_ignores_noop_reply_markup_refresh_error(tmp_path: Path):
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    task = store.create_task(
        chat_id=TEST_CHAT_ID,
        anchor_message_id=42,
        mode="notify",
        notify_text="Ping me later",
        run_at=datetime.now(UTC) + timedelta(minutes=5),
    )

    class NoopRefreshCallbackQuery(DummyCallbackQuery):
        async def edit_message_text(self, text: str, **kwargs: object) -> None:
            del text, kwargs
            raise MarkdownFailureError

        async def edit_message_reply_markup(self, *, reply_markup: object | None = None) -> None:
            del reply_markup
            raise NotModifiedError()

    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    callback = NoopRefreshCallbackQuery(f"scheduled|cancel|{task.id}")
    update = cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=TEST_CHAT_ID),
            callback_query=callback,
            message=DummyMessage("trigger"),
        ),
    )

    await bridge.on_scheduled_callback(update, make_context())

    stored = store.get_task(task.id)
    assert stored is not None
    assert stored.status == "cancelled"
    assert callback.answers[-1] == "Task cancelled."
    assert callback.edited_text is None


async def test_scheduled_helpers_cover_running_groups_and_preview_edges(tmp_path: Path):
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    now = datetime.now(UTC)
    store.create_task(
        chat_id=TEST_CHAT_ID,
        anchor_message_id=41,
        mode="notify",
        notify_text="first pending",
        run_at=now + timedelta(minutes=5),
    )
    running = store.create_task(
        chat_id=TEST_CHAT_ID,
        anchor_message_id=42,
        mode="prompt_agent",
        prompt_text="x" * 120,
        run_at=now - timedelta(minutes=1),
    )
    empty_prompt_task = store.create_task(
        chat_id=TEST_CHAT_ID,
        anchor_message_id=43,
        mode="prompt_agent",
        prompt_text=None,
        run_at=now + timedelta(minutes=7),
    )
    store.claim_due_tasks(now=now)

    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    tasks = await bridge._list_visible_scheduled_tasks(key=TEST_KEY)
    text = bridge._format_scheduled_tasks_text(tasks=tasks)
    keyboard = bridge._scheduled_keyboard(tasks=tasks)

    no_store_bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
    )

    assert "Running:" in text
    assert "1. notify" in text
    assert "3. running" not in text
    assert keyboard is not None
    assert keyboard.inline_keyboard[0][0].text == "Cancel 1"
    assert keyboard.inline_keyboard[-1][0].callback_data == "scheduled|cancel_all|_"
    assert bridge._scheduled_task_preview(running).endswith("...")
    assert bridge._scheduled_task_preview(empty_prompt_task) == "(empty prompt)"
    assert await no_store_bridge._list_visible_scheduled_tasks(key=TEST_KEY) == []


async def test_scheduled_keyboard_reserves_space_for_cancel_all(tmp_path: Path):
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    now = datetime.now(UTC)
    for index in range(12):
        store.create_task(
            chat_id=TEST_CHAT_ID,
            anchor_message_id=100 + index,
            mode="notify",
            notify_text=f"task {index}",
            run_at=now + timedelta(minutes=index + 1),
        )

    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )

    tasks = await bridge._list_visible_scheduled_tasks(key=TEST_KEY)
    keyboard = bridge._scheduled_keyboard(tasks=tasks)

    assert keyboard is not None
    assert len(keyboard.inline_keyboard) == SCHEDULED_KEYBOARD_MAX_ROWS
    assert keyboard.inline_keyboard[0][0].text == "Cancel 1"
    assert keyboard.inline_keyboard[-2][0].text == "Cancel 9"
    assert keyboard.inline_keyboard[-1][0].text == "Cancel all pending"


async def test_cancel_stop_clear_without_session():
    bridge = make_bridge()
    update = make_update()
    context = make_context()

    await bridge.abort(update, context)
    await bridge.cancel(update, context)
    await bridge.stop(update, context)
    await bridge.clear(update, context)
    await bridge.reset(update, context)

    assert update.message is not None
    assert update.message.replies == [
        "No active session. Use /new first.",
        "No active session. Use /new first.",
        "No active session. Use /new first.",
        "No active session. Use /new first.",
        "No active session. Use /new first.",
    ]


async def test_format_activity_block_read_with_absolute_path_keeps_absolute():
    block = AgentActivityBlock(kind="read", title="Read /tmp/absolute.txt", status="completed")
    rendered = TelegramBridge._format_activity_block(block, workspace=Path("/tmp/ws"))
    assert "`/tmp/absolute.txt`" in rendered


async def test_format_read_path_empty_value_returns_empty_text():
    rendered = TelegramBridge._format_read_path("   ", workspace=Path("/tmp/ws"))
    assert rendered == ""


async def test_escape_markdown_preserving_code_escapes_special_chars_outside_code():
    rendered = TelegramBridge._escape_markdown_preserving_code("\\ _ * [ `code_[x]`")
    assert rendered == "\\\\ \\_ \\* \\[ `code_[x]`"


async def test_cancel_stop_clear_with_session():
    bridge = make_bridge()
    update = make_update()

    await bridge.new_session(update, make_context())
    await bridge.cancel(update, make_context())
    await bridge.stop(update, make_context())
    await bridge.clear(update, make_context())

    assert update.message is not None
    assert "Session started:" in update.message.replies[0]
    assert update.message.replies[1:] == [
        "Cancelled current operation.",
        "Stopped current session.",
        "No active session. Use /new first.",
    ]


async def test_clear_with_session():
    bridge = make_bridge()
    update = make_update()

    await bridge.new_session(update, make_context())
    await bridge.clear(update, make_context())

    assert update.message is not None
    assert "Session started:" in update.message.replies[0]
    assert update.message.replies[1] == "Cleared agent context in .."

    # Session is still active after clear
    await bridge.reset(update, make_context())
    assert update.message.replies[2] == "Cleared agent context in .."


async def test_clear_and_reset_when_workspace_is_none(mocker):
    bridge = make_bridge()
    update = make_update()

    await bridge.new_session(update, make_context())
    mocker.patch.object(bridge._agent_service, "get_workspace", return_value=None)
    await bridge.clear(update, make_context())
    assert update.message is not None
    assert update.message.replies[-1] == "Cleared agent context."


async def test_on_text_ignores_empty_message():
    bridge = make_bridge()
    update = make_update(text=None)
    context = make_context()

    await bridge.on_message(update, context)

    assert update.message is not None
    assert update.message.replies == []
    assert context.bot.actions == []


async def test_reply_with_no_message_object():
    bridge = make_bridge()
    update = make_update(with_message=False)

    await bridge.help(update, make_context())


async def test_reply_agent_with_no_message_object():
    update = make_update(with_message=False)
    assert await make_bridge()._reply(update, "x") is None


async def test_reply_without_message_or_chat_returns_none():
    bridge = make_bridge()
    bridge._app = cast(Application, SimpleNamespace(bot=DummyBot()))
    update = cast(Update, SimpleNamespace(effective_chat=None, message=None, callback_query=None))

    assert await bridge._reply(update, "x") is None


async def test_reply_agent_uses_entities_split_flow(monkeypatch: pytest.MonkeyPatch):
    update = make_update()
    assert update.message is not None

    entity = MarkdownMessageEntity(type="bold", offset=0, length=5)
    monkeypatch.setattr(sender_module, "convert", lambda text: (text, [entity]))
    monkeypatch.setattr(
        sender_module,
        "split_entities",
        lambda text, entities, max_utf16_len: [("hello ", entities), ("world", [])],
    )

    await make_bridge()._reply(update, "hello world")

    assert update.message.replies == ["hello ", "world"]
    assert "entities" in update.message.reply_kwargs[0]
    assert "parse_mode" not in update.message.reply_kwargs[0]
    assert update.message.reply_kwargs[1] == {}


async def test_reply_agent_falls_back_to_plain_text_on_convert_error(
    monkeypatch: pytest.MonkeyPatch,
):
    update = make_update()
    assert update.message is not None

    def boom(_: str):
        raise RuntimeError

    monkeypatch.setattr(sender_module, "convert", boom)

    await make_bridge()._reply(update, "*x*")

    assert update.message.reply_kwargs[-1] == {}
    assert update.message.replies[-1] == "*x*"


async def test_reply_falls_back_to_plain_when_entity_send_fails():
    update = make_update()
    assert update.message is not None
    update.message.fail_entities = True

    await make_bridge()._reply(update, "*x*")

    assert "entities" in update.message.reply_kwargs[-2]
    assert update.message.reply_kwargs[-1] == {}
    assert update.message.replies[-1] == "x"


async def test_reply_agent_falls_back_to_plain_when_convert_fails(
    monkeypatch: pytest.MonkeyPatch,
):
    update = make_update()
    assert update.message is not None

    def boom(_: str):
        raise RuntimeError

    monkeypatch.setattr(sender_module, "convert", boom)

    await make_bridge()._reply(update, "*x*")

    assert update.message.reply_kwargs[-1] == {}
    assert update.message.replies[-1] == "*x*"


async def test_send_markdown_to_chat_falls_back_to_plain_when_entity_send_fails():
    bridge = make_bridge()
    failing_bot = FailingMarkdownBot()
    bridge._app = cast(Application, SimpleNamespace(bot=failing_bot))

    await Sender.send_markdown_to_chat(bot=cast(Bot, failing_bot), key=TEST_KEY, text="*bold*")

    assert len(failing_bot.sent_messages) == 1
    payload = failing_bot.sent_messages[0]
    assert payload["text"] == "bold"
    assert "entities" not in payload


async def test_send_markdown_to_chat_without_entities_omits_entities_kwarg():
    dummy_bot = DummyBot()

    await Sender.send_markdown_to_chat(
        bot=cast(Bot, dummy_bot),
        key=TEST_KEY,
        text="plain text",
    )

    assert len(dummy_bot.sent_messages) == 1
    payload = dummy_bot.sent_messages[0]
    assert payload["text"] == "plain text"
    assert "entities" not in payload


async def test_send_markdown_to_chat_falls_back_to_plain_when_convert_fails(monkeypatch: pytest.MonkeyPatch):
    dummy_bot = DummyBot()

    def boom(_: str):
        raise ValueError

    monkeypatch.setattr(sender_module, "convert", boom)

    await Sender.send_markdown_to_chat(
        bot=cast(Bot, dummy_bot),
        key=TEST_KEY,
        text="*bold*",
        reply_markup=InlineKeyboardMarkup([]),
    )

    assert len(dummy_bot.sent_messages) == 1
    payload = dummy_bot.sent_messages[0]
    assert payload["text"] == "*bold*"
    assert payload["reply_markup"] is not None


async def test_on_text_ignores_when_message_is_missing():
    bridge = make_bridge()
    update = make_update(with_message=False)
    context = make_context()

    await bridge.on_message(update, context)
    assert context.bot.actions == []


async def test_key_without_chat_raises():
    update = cast(Update, SimpleNamespace(effective_chat=None))
    with pytest.raises(ChatRequiredError):
        TelegramBridge._key(update)


async def test_active_session_context_returns_none_when_provider_is_not_callable():
    bridge = make_bridge()
    bridge._agent_service = cast(AgentService, SimpleNamespace(get_active_session_context="invalid"))

    assert bridge._active_session_context(key=TEST_KEY) is None


async def test_build_application_installs_handlers():
    bridge = make_bridge()
    config = make_config(token="TOKEN", allowed_user_ids=[], workspace=".")

    app = build_application(config, bridge)
    assert app.handlers
    assert app.update_processor.max_concurrent_updates > 1
    assert isinstance(app.bot.rate_limiter, AIORateLimiter)
    assert bridge.on_error in app.error_handlers


async def test_build_application_ignores_edited_messages():
    bridge = make_bridge()
    config = make_config(token="TOKEN", allowed_user_ids=[], workspace=".")

    app = build_application(config, bridge)
    handlers = app.handlers[0]
    command_handler = next(handler for handler in handlers if isinstance(handler, CommandHandler))
    message_handler = next(handler for handler in handlers if isinstance(handler, MessageHandler))

    edited = Update.de_json(
        {
            "update_id": 1,
            "edited_message": {
                "message_id": 1,
                "date": 0,
                "chat": {"id": 1, "type": "private"},
                "text": "/new",
                "entities": [{"type": "bot_command", "offset": 0, "length": 4}],
            },
        },
        app.bot,
    )
    fresh = Update.de_json(
        {
            "update_id": 2,
            "message": {
                "message_id": 1,
                "date": 0,
                "chat": {"id": 1, "type": "private"},
                "text": "hello",
            },
        },
        app.bot,
    )

    assert command_handler.filters is filters.UpdateType.MESSAGE
    assert message_handler.filters is not None
    assert command_handler.filters.check_update(edited) is False
    assert command_handler.filters.check_update(fresh) is True
    assert message_handler.filters.check_update(edited) is False
    assert message_handler.filters.check_update(fresh) is True


async def test_on_error_logs_the_error(mocker):
    bridge = make_bridge()
    log_error = mocker.patch("telegram_acp_bot.telegram.bridge.logger.error")
    error = RuntimeError("boom")
    context = make_context()
    context.error = error

    await bridge.on_error(None, context)

    log_error.assert_called_once()
    assert log_error.call_args.kwargs["exc_info"] is error


@pytest.mark.parametrize(
    "error",
    [
        httpx.ReadTimeout("The read operation timed out"),
        httpx.ConnectTimeout("Connection timed out"),
        httpx.ConnectError("Failed to connect"),
        NetworkError("Telegram network error"),
        TimedOut(),
    ],
)
async def test_on_error_handles_network_glitches_as_warning(mocker, error):
    bridge = make_bridge()
    log_warning = mocker.patch("telegram_acp_bot.telegram.bridge.logger.warning")
    log_error = mocker.patch("telegram_acp_bot.telegram.bridge.logger.error")
    context = make_context()
    context.error = error

    await bridge.on_error(None, context)

    log_warning.assert_called_once_with("Telegram network glitch (handled): %s", error)
    log_error.assert_not_called()


async def test_run_polling(monkeypatch):
    calls: list[object] = []

    class DummyApp:
        def run_polling(self, *, allowed_updates):
            calls.append(allowed_updates)

    def fake_build_application(config, bridge):
        del config, bridge
        return DummyApp()

    monkeypatch.setattr(app_module, "build_application", fake_build_application)

    config = make_config(token="TOKEN", allowed_user_ids=[], workspace=".")
    bridge = make_bridge()
    assert run_polling(config, bridge) == 0
    assert len(calls) == 1


async def test_run_polling_returns_restart_exit_code(monkeypatch):
    class DummyApp:
        def run_polling(self, *, allowed_updates):
            del allowed_updates

    def fake_build_application(config, bridge):
        del config
        bridge._restart_requested = True
        return DummyApp()

    monkeypatch.setattr(app_module, "build_application", fake_build_application)

    config = make_config(token="TOKEN", allowed_user_ids=[], workspace=".")
    bridge = make_bridge()
    assert run_polling(config, bridge) == RESTART_EXIT_CODE


# ---------------------------------------------------------------------------
# Busy-state tests
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# /schedule command tests
# ---------------------------------------------------------------------------


async def test_schedule_prompt_creates_pending_task(tmp_path: Path):
    anchor_message_id = 77
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    update = make_update(with_message=True, message_id=anchor_message_id)

    await bridge.schedule_prompt(update, make_context(args=["30m", "Check", "for", "new", "PRs"]))

    assert update.message is not None
    reply = update.message.replies[-1]
    assert reply.startswith("Scheduled for ")
    assert "Use /scheduled to view or cancel." in reply

    tasks = store.list_tasks_for_chat(chat_id=TEST_CHAT_ID)
    assert len(tasks) == 1
    task = tasks[0]
    assert task.mode == "prompt_agent"
    assert task.prompt_text == "Check for new PRs"
    assert task.anchor_message_id == anchor_message_id
    assert task.status == "pending"
    now = datetime.now(UTC)
    assert now + timedelta(minutes=29) <= task.run_at <= now + timedelta(minutes=31)


async def test_schedule_prompt_creates_pending_task_from_raw_one_line_message(tmp_path: Path):
    anchor_message_id = 79
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    update = make_update(with_message=True, text="/schedule 30m Check for new PRs", message_id=anchor_message_id)

    await bridge.schedule_prompt(update, make_context(args=["30m", "Check", "for", "new", "PRs"]))

    tasks = store.list_tasks_for_chat(chat_id=TEST_CHAT_ID)
    assert len(tasks) == 1
    assert tasks[0].prompt_text == "Check for new PRs"
    assert tasks[0].anchor_message_id == anchor_message_id


async def test_schedule_prompt_preserves_multiline_prompt_text(tmp_path: Path):
    anchor_message_id = 88
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    update = make_update(with_message=True, text="/schedule 30m First line\nSecond line", message_id=anchor_message_id)

    await bridge.schedule_prompt(update, make_context(args=["30m", "First", "line", "Second", "line"]))

    tasks = store.list_tasks_for_chat(chat_id=TEST_CHAT_ID)
    assert len(tasks) == 1
    assert tasks[0].prompt_text == "First line\nSecond line"
    assert tasks[0].anchor_message_id == anchor_message_id


async def test_schedule_prompt_accepts_all_delay_units(tmp_path: Path):
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    schedule_specs = [("60s", 1), ("2m", 2), ("1h", 60), ("1d", 24 * 60)]
    for spec, _minutes in schedule_specs:
        update = make_update(with_message=True)
        await bridge.schedule_prompt(update, make_context(args=[spec, "Ping"]))
        assert update.message is not None
        assert update.message.replies[-1].startswith("Scheduled for ")
    tasks = store.list_tasks_for_chat(chat_id=TEST_CHAT_ID)
    assert len(tasks) == len(schedule_specs)


async def test_schedule_prompt_accepts_absolute_timestamp(tmp_path: Path):
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    update = make_update(with_message=True)
    iso_ts = "2030-01-01T12:00:00+00:00"

    await bridge.schedule_prompt(update, make_context(args=[iso_ts, "Send", "report"]))

    assert update.message is not None
    assert "2030-01-01 12:00 UTC" in update.message.replies[-1]
    tasks = store.list_tasks_for_chat(chat_id=TEST_CHAT_ID)
    assert tasks[0].prompt_text == "Send report"


async def test_schedule_prompt_accepts_natural_language_time_in_english(tmp_path: Path):
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    update = make_update(with_message=True, text="/schedule tomorrow 9am Send report")

    await bridge.schedule_prompt(update, make_context(args=["tomorrow", "9am", "Send", "report"]))

    tasks = store.list_tasks_for_chat(chat_id=TEST_CHAT_ID)
    assert len(tasks) == 1
    assert tasks[0].prompt_text == "Send report"


async def test_schedule_prompt_accepts_natural_language_time_in_spanish(tmp_path: Path):
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace=".", schedule_languages=["es"]),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    update = make_update(with_message=True, text="/schedule mañana 9am Revisar PR")

    await bridge.schedule_prompt(update, make_context(args=["mañana", "9am", "Revisar", "PR"]))

    tasks = store.list_tasks_for_chat(chat_id=TEST_CHAT_ID)
    assert len(tasks) == 1
    assert tasks[0].prompt_text == "Revisar PR"


async def test_schedule_prompt_uses_effective_message_for_edited_command(tmp_path: Path):
    anchor_message_id = 93
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    effective_message = make_update(
        with_message=True,
        text="/schedule tomorrow 9am Send report",
        message_id=anchor_message_id,
    ).message
    update = make_update(with_message=False)
    update.effective_message = effective_message

    await bridge.schedule_prompt(update, make_context(args=["tomorrow", "9am", "Send", "report"]))

    tasks = store.list_tasks_for_chat(chat_id=TEST_CHAT_ID)
    assert len(tasks) == 1
    assert tasks[0].anchor_message_id == anchor_message_id
    assert tasks[0].prompt_text == "Send report"
    assert effective_message is not None
    assert effective_message.replies[-1].startswith("Scheduled for ")


async def test_schedule_prompt_rejects_invalid_time_spec(tmp_path: Path):
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    update = make_update(with_message=True)

    await bridge.schedule_prompt(update, make_context(args=["notaspec", "Do", "something"]))

    assert update.message is not None
    assert "Usage:" in update.message.replies[-1]
    assert "/schedule" in update.message.replies[-1]
    assert store.list_tasks_for_chat(chat_id=TEST_CHAT_ID) == []


async def test_schedule_prompt_shows_usage_when_no_args(tmp_path: Path):
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    update = make_update(with_message=True)

    await bridge.schedule_prompt(update, make_context(args=[]))

    assert update.message is not None
    assert "Usage:" in update.message.replies[-1]
    assert "/schedule" in update.message.replies[-1]


async def test_schedule_prompt_shows_usage_when_only_time_given(tmp_path: Path):
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    update = make_update(with_message=True)

    await bridge.schedule_prompt(update, make_context(args=["10m"]))

    assert update.message is not None
    assert "Usage:" in update.message.replies[-1]
    assert "/schedule" in update.message.replies[-1]


async def test_schedule_prompt_shows_usage_when_fallback_args_have_blank_prompt(tmp_path: Path):
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    update = make_update(with_message=True)

    await bridge.schedule_prompt(update, make_context(args=["10m", "   "]))

    assert update.message is not None
    assert "Usage:" in update.message.replies[-1]
    assert "/schedule" in update.message.replies[-1]


async def test_schedule_prompt_shows_usage_when_raw_message_has_no_prompt(tmp_path: Path):
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    update = make_update(with_message=True, text="/schedule 10m")

    await bridge.schedule_prompt(update, make_context(args=["10m"]))

    assert update.message is not None
    assert "Usage:" in update.message.replies[-1]
    assert "/schedule" in update.message.replies[-1]


async def test_schedule_prompt_reports_unavailable_without_store():
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
    )
    update = make_update(with_message=True)

    await bridge.schedule_prompt(update, make_context(args=["10m", "Ping"]))

    assert update.message is not None
    assert update.message.replies[-1] == "Scheduled tasks are unavailable."


async def test_schedule_prompt_requires_anchor_message(tmp_path: Path):
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    update = make_update(with_message=False)

    await bridge.schedule_prompt(update, make_context(args=["10m", "Ping"]))

    assert store.list_tasks_for_chat(chat_id=TEST_CHAT_ID) == []


async def test_reply_message_returns_none_without_message():
    assert await TelegramBridge._reply_message(None, "hello") is None


async def test_schedule_prompt_denies_access_for_restricted_users(tmp_path: Path):
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[999], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    update = make_update(with_message=True)

    await bridge.schedule_prompt(update, make_context(args=["10m", "Ping"]))

    assert update.message is not None
    assert update.message.replies[-1] == "Access denied for this bot."
    assert store.list_tasks_for_chat(chat_id=TEST_CHAT_ID) == []


async def test_schedule_prompt_sets_session_id_when_session_is_active(tmp_path: Path):
    anchor_message_id = 55
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    service = PromptContextService()
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=cast(AgentService, service),
        scheduled_task_store=store,
    )
    new_update = make_update(with_message=True)
    await bridge.new_session(new_update, make_context())

    schedule_update = make_update(with_message=True, message_id=anchor_message_id)
    await bridge.schedule_prompt(schedule_update, make_context(args=["5m", "Do", "the", "thing"]))

    tasks = store.list_tasks_for_chat(chat_id=TEST_CHAT_ID)
    assert len(tasks) == 1
    assert tasks[0].session_id == "s-context"
    assert tasks[0].anchor_message_id == anchor_message_id


async def test_schedule_prompt_reports_store_error(tmp_path: Path, mocker):
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    mocker.patch.object(store, "create_task", side_effect=RuntimeError("db error"))
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    update = make_update(with_message=True)

    await bridge.schedule_prompt(update, make_context(args=["5m", "Ping"]))

    assert update.message is not None
    assert update.message.replies[-1] == "Could not save scheduled task."


def _schedule_bridge(tmp_path: Path, *, max_tasks_per_chat: int = 20) -> tuple[TelegramBridge, ScheduledTaskStore]:
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3", max_tasks_per_chat=max_tasks_per_chat)
    store.initialize()
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    return bridge, store


async def test_schedule_prompt_rejects_timestamp_in_the_past(tmp_path: Path):
    bridge, store = _schedule_bridge(tmp_path)
    update = make_update(with_message=True)
    past = (datetime.now(UTC) - RUN_AT_PAST_TOLERANCE - timedelta(minutes=5)).isoformat()

    await bridge.schedule_prompt(update, make_context(args=[past, "Send", "report"]))

    assert update.message is not None
    assert "in the past" in update.message.replies[-1]
    assert store.list_tasks_for_chat(chat_id=TEST_CHAT_ID) == []


async def test_schedule_prompt_rejects_natural_language_time_in_the_past(tmp_path: Path):
    bridge, store = _schedule_bridge(tmp_path)
    update = make_update(with_message=True)

    await bridge.schedule_prompt(update, make_context(args=["yesterday", "Send", "report"]))

    assert update.message is not None
    assert "in the past" in update.message.replies[-1]
    assert store.list_tasks_for_chat(chat_id=TEST_CHAT_ID) == []


async def test_schedule_prompt_accepts_zero_delay_as_run_now(tmp_path: Path):
    bridge, store = _schedule_bridge(tmp_path)
    update = make_update(with_message=True)

    await bridge.schedule_prompt(update, make_context(args=["0s", "Ping"]))

    assert update.message is not None
    assert update.message.replies[-1].startswith("Scheduled for ")
    assert len(store.list_tasks_for_chat(chat_id=TEST_CHAT_ID)) == 1


async def test_schedule_prompt_reports_per_chat_limit(tmp_path: Path):
    bridge, store = _schedule_bridge(tmp_path, max_tasks_per_chat=1)
    await bridge.schedule_prompt(make_update(with_message=True), make_context(args=["5m", "First"]))
    update = make_update(with_message=True)

    await bridge.schedule_prompt(update, make_context(args=["5m", "Second"]))

    assert update.message is not None
    assert "limit 1" in update.message.replies[-1]
    assert "/scheduled" in update.message.replies[-1]
    assert len(store.list_tasks_for_chat(chat_id=TEST_CHAT_ID)) == 1


async def test_schedule_prompt_reports_text_length_limit(tmp_path: Path):
    bridge, store = _schedule_bridge(tmp_path)
    update = make_update(with_message=True)

    await bridge.schedule_prompt(update, make_context(args=["5m", "x" * (MAX_TASK_TEXT_LENGTH + 1)]))

    assert update.message is not None
    assert str(MAX_TASK_TEXT_LENGTH) in update.message.replies[-1]
    assert store.list_tasks_for_chat(chat_id=TEST_CHAT_ID) == []


async def test_schedule_prompt_is_not_blocked_by_a_running_scheduled_prompt(tmp_path: Path):
    """The recursion guard only applies to agent-created tasks, never to the user's own `/schedule`."""
    bridge, store = _schedule_bridge(tmp_path)
    running = store.create_task(
        chat_id=TEST_CHAT_ID, anchor_message_id=1, mode="prompt_agent", prompt_text="a", run_at=datetime.now(UTC)
    )
    assert store.claim_due_tasks(now=datetime.now(UTC))[0].id == running.id
    update = make_update(with_message=True)

    await bridge.schedule_prompt(update, make_context(args=["5m", "Follow", "up"]))

    assert update.message is not None
    assert update.message.replies[-1].startswith("Scheduled for ")


def test_parse_schedule_time_seconds():
    result = TelegramBridge._parse_schedule_time("30s")
    assert result is not None
    now = datetime.now(UTC)
    assert now + timedelta(seconds=29) <= result <= now + timedelta(seconds=31)


def test_parse_schedule_time_minutes():
    result = TelegramBridge._parse_schedule_time("10m")
    assert result is not None
    now = datetime.now(UTC)
    assert now + timedelta(minutes=9) <= result <= now + timedelta(minutes=11)


def test_parse_schedule_time_hours():
    result = TelegramBridge._parse_schedule_time("2h")
    assert result is not None
    now = datetime.now(UTC)
    assert now + timedelta(hours=1, minutes=59) <= result <= now + timedelta(hours=2, minutes=1)


def test_parse_schedule_time_days():
    result = TelegramBridge._parse_schedule_time("1d")
    assert result is not None
    now = datetime.now(UTC)
    assert now + timedelta(hours=23) <= result <= now + timedelta(hours=25)


def test_parse_schedule_time_iso_timestamp():
    result = TelegramBridge._parse_schedule_time("2030-06-15T09:30:00+00:00")
    assert result is not None
    assert (result.year, result.month, result.day, result.hour, result.minute) == (2030, 6, 15, 9, 30)


def test_parse_schedule_time_natural_language_english():
    result = TelegramBridge._parse_schedule_time("tomorrow 9am")
    assert result is not None
    assert result.tzinfo is UTC


def test_parse_schedule_time_natural_language_spanish():
    result = TelegramBridge._parse_schedule_time("mañana 9am", languages=("es",))
    assert result is not None
    assert result.tzinfo is UTC


def test_parse_schedule_time_respects_configured_languages():
    assert TelegramBridge._parse_schedule_time("mañana 9am", languages=("en",)) is None


@pytest.mark.parametrize(
    "spec",
    ["9999-12-31T23:59:59-05:00", "0001-01-01T00:00:00+05:00", "31 dec 9999 23:59 PST", "jan 1 0001 UTC+14"],
)
def test_parse_schedule_time_out_of_range_timestamp_returns_none(spec: str):
    assert TelegramBridge._parse_schedule_time(spec) is None


def test_parse_schedule_time_invalid_returns_none():
    assert TelegramBridge._parse_schedule_time("notvalid") is None
    assert TelegramBridge._parse_schedule_time("10") is None
    assert TelegramBridge._parse_schedule_time("10x") is None
    assert TelegramBridge._parse_schedule_time("2030-06-15T09:30:00") is None  # missing TZ
    assert TelegramBridge._parse_schedule_time(f"{10**20}d") is None


def test_parse_schedule_command_rejects_single_token_raw_message():
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
    )
    update = make_update(with_message=True, text="/schedule")

    assert bridge._parse_schedule_command(update=update, context=make_context(args=[])) is None


async def test_schedule_prompt_shows_usage_when_time_parse_returns_none(tmp_path: Path, mocker):
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    update = make_update(with_message=True)
    mocker.patch.object(
        bridge,
        "_parse_schedule_command",
        return_value=("10m", "Ping"),
    )
    mocker.patch.object(
        TelegramBridge,
        "_parse_schedule_time",
        return_value=None,
    )

    await bridge.schedule_prompt(update, make_context(args=["10m", "Ping"]))

    assert update.message is not None
    assert "Usage:" in update.message.replies[-1]


async def test_abort_command_with_session():
    bridge = make_bridge()
    update = make_update()

    await bridge.new_session(update, make_context())
    await bridge.abort(update, make_context())

    assert update.message is not None
    assert "Session started:" in update.message.replies[0]
    assert update.message.replies[1] == "Aborted current operation."


async def test_abort_command_when_queue_dropped():
    bridge = make_bridge()
    update = make_update(with_message=True)
    # fake prompt in queue
    pending = _PendingPrompt(
        prompt_input=_PromptInput(key=TEST_KEY, text="queued", images=(), files=()),
        update=update,
        token="tok",
    )
    await bridge._prompt_queue.replace_pending(TEST_KEY, pending)

    await bridge.abort(update, make_context())
    assert update.message is not None
    assert update.message.replies[-1] == "Aborted current operation."


async def test_on_abort_callback():
    bridge = make_bridge()
    update = make_update(with_message=True)
    await bridge.new_session(update, make_context())

    # 1. callback query with message
    callback = DummyCallbackQuery("abort|stop")
    callback.message = update.message
    cb_update = cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=TEST_CHAT_ID),
            callback_query=callback,
            message=None,
        ),
    )
    await bridge.on_abort_callback(cb_update, make_context())
    assert callback.answers[-1] == "Aborted."
    assert callback.edited_text == "🛑 Aborted current operation."

    # 2. callback query without message
    callback2 = DummyCallbackQuery("abort|stop")
    callback2.message = None
    cb_update2 = cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=TEST_CHAT_ID),
            callback_query=callback2,
            message=None,
        ),
    )
    await bridge.on_abort_callback(cb_update2, make_context())
    assert callback2.answers[-1] == "Aborted."

    # 3. callback query access denied
    denied_bridge = make_bridge(allowed_ids={999})
    cb_denied = cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=TEST_CHAT_ID),
            callback_query=DummyCallbackQuery("abort|stop"),
            message=None,
        ),
    )
    await denied_bridge.on_abort_callback(cb_denied, make_context())

    # 4. callback query query is None
    no_query = cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=TEST_CHAT_ID),
            callback_query=None,
            message=None,
        ),
    )
    await bridge.on_abort_callback(no_query, make_context())

    # 5. callback query missing chat
    no_chat_query = DummyCallbackQuery("abort|stop")
    no_chat_query.message = None
    no_chat_update = cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=None,
            callback_query=no_chat_query,
            message=None,
        ),
    )
    await bridge.on_abort_callback(no_chat_update, make_context())
    assert no_chat_query.answers[-1] == "Missing chat."
