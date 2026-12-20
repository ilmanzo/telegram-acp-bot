"""Group chats and forum topics: sessions, queues, routing and authorization are per topic."""

from __future__ import annotations

# ruff: noqa: F403, F405, I001

from datetime import UTC, datetime, timedelta
from typing import Any

from telegram import Chat, Message, MessageEntity
from telegram.ext import CommandHandler

from telegram_acp_bot.scheduled_tasks import ScheduledTaskDeferredError, ScheduledTaskStore
from telegram_acp_bot.scheduled_tasks.models import ScheduledTaskMode
from telegram_acp_bot.telegram.constants import RESUME_EXPIRED_TEXT
from tests.telegram.support import *

GROUP_ID = -1001234

ANCHOR_ID = 55
THREAD_A = 7
THREAD_B = 8
GENERAL = ConversationKey(GROUP_ID)
TOPIC_A = ConversationKey(GROUP_ID, THREAD_A)
TOPIC_B = ConversationKey(GROUP_ID, THREAD_B)


def group_update(thread_id: int | None = None, *, user_id: int = 1, text: str | None = "hello", **kwargs):
    return make_update(
        chat_id=GROUP_ID, thread_id=thread_id, chat_type="supergroup", user_id=user_id, text=text, **kwargs
    )


def with_bot(bridge: TelegramBridge) -> DummyBot:
    bot = DummyBot()
    bridge._app = cast(Application, SimpleNamespace(bot=bot))
    return bot


def real_message(*, thread_id: int | None, is_topic: bool, chat_id: int = GROUP_ID) -> tuple[Message, DummyBot]:
    bot = DummyBot()
    message = Message(
        message_id=5,
        date=datetime.now(UTC),
        chat=Chat(id=chat_id, type="supergroup"),
        message_thread_id=thread_id,
        is_topic_message=is_topic,
        text="hi",
    )
    message.set_bot(cast(Bot, bot))
    return message, bot


def stored(store: ScheduledTaskStore, task_id: str):
    task = store.get_task(task_id)
    assert task is not None
    return task


# -- conversation key -------------------------------------------------------


async def test_key_uses_the_thread_only_for_topic_messages():
    update = group_update(7)
    assert TelegramBridge._key(update) == TOPIC_A

    update.message.is_topic_message = False  # a reply chain of an ordinary group
    assert update.message.message_thread_id == THREAD_A
    assert TelegramBridge._key(update) == GENERAL

    assert TelegramBridge._key(make_update(chat_id=5)) == ConversationKey(5)


async def test_key_from_callback_uses_the_topic_of_the_button_message():
    callback = DummyCallbackQuery("x")
    callback.message = SimpleNamespace(chat=SimpleNamespace(id=GROUP_ID), is_topic_message=True, message_thread_id=7)
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=GROUP_ID), callback_query=callback)
    assert TelegramBridge._key_from_update_or_query(update=cast(Update, update), query=callback) == TOPIC_A

    chatless = SimpleNamespace(effective_chat=None, callback_query=callback)
    assert TelegramBridge._key_from_update_or_query(update=cast(Update, chatless), query=callback) == TOPIC_A


# -- independent sessions, locks and queues ----------------------------------


async def test_topics_have_independent_sessions(tmp_path: Path):
    bridge = make_bridge()
    workspace_a, workspace_b = tmp_path / "a", tmp_path / "b"

    await bridge.new_session(group_update(7), make_context(args=[str(workspace_a)]))
    await bridge.new_session(group_update(8), make_context(args=[str(workspace_b)]))

    for thread_id, workspace in ((7, workspace_a), (8, workspace_b)):
        update = group_update(thread_id)
        await bridge.session(update, make_context())
        assert update.message.replies == [f"Active session workspace: {workspace}"]
    for update in (group_update(None), make_update(chat_id=GROUP_ID)):
        await bridge.session(update, make_context())
        assert update.message.replies == ["No active session. Use /new first."]

    stop = group_update(7)
    await bridge.stop(stop, make_context())
    assert stop.message.replies == ["Stopped current session."]
    still_b = group_update(8)
    await bridge.session(still_b, make_context())
    assert still_b.message.replies == [f"Active session workspace: {workspace_b}"]


async def test_each_topic_has_its_own_activity_mode():
    bridge = make_bridge()

    update = group_update(7)
    await bridge.mode(update, make_context(args=["verbose"]))

    assert bridge._activity_mode(key=TOPIC_A) == "verbose"
    assert bridge._activity_mode(key=TOPIC_B) == bridge._config.activity_mode
    assert bridge._activity_mode(key=GENERAL) == bridge._config.activity_mode


async def test_a_busy_topic_does_not_block_another_topic():
    bridge = make_bridge()
    bot = with_bot(bridge)
    assert bridge._prompt_queue.lock(TOPIC_A) is not bridge._prompt_queue.lock(TOPIC_B)
    assert bridge._prompt_queue.lock(TOPIC_A) is bridge._prompt_queue.lock(ConversationKey(GROUP_ID, THREAD_A))

    async with bridge._prompt_queue.lock(TOPIC_A):
        queued = group_update(7, text="wait")
        await bridge.on_message(queued, make_context())
        free = group_update(8, text="go")
        await bridge.on_message(free, make_context())

    assert queued.message.replies == []
    assert TOPIC_A in bridge._prompt_queue.pending_by_key
    assert TOPIC_B not in bridge._prompt_queue.pending_by_key
    assert any("go" in reply for reply in free.message.replies)
    busy_notice = bot.sent_messages[-1]
    assert busy_notice["chat_id"] == GROUP_ID
    assert busy_notice["message_thread_id"] == THREAD_A


# -- outgoing routing --------------------------------------------------------


async def test_private_chat_calls_carry_no_thread():
    bridge = make_bridge()
    bot = with_bot(bridge)
    context = make_context()
    update = make_update(text="hello")

    await bridge.on_message(update, context)
    assert context.bot.action_kwargs == [{}]

    async with bridge._prompt_queue.lock(TEST_KEY):
        await bridge.on_message(make_update(text="queued"), make_context())
    assert bot.sent_messages[-1]["chat_id"] == TEST_CHAT_ID
    assert "message_thread_id" not in bot.sent_messages[-1]


async def test_typing_action_goes_to_the_topic():
    bridge = make_bridge()
    context = make_context()

    await bridge.on_message(group_update(7), context)

    assert context.bot.actions == [(GROUP_ID, "typing")]
    assert context.bot.action_kwargs == [{"message_thread_id": THREAD_A}]


async def test_replies_to_a_topic_message_stay_in_the_topic():
    message, bot = real_message(thread_id=7, is_topic=True)

    await Sender.reply_markdown(message, text="hello")

    assert bot.sent_messages[-1]["chat_id"] == GROUP_ID
    assert bot.sent_messages[-1]["message_thread_id"] == THREAD_A


@pytest.mark.parametrize(("thread_id", "is_topic"), [(7, False), (None, False)])
async def test_replies_outside_topics_carry_no_thread(thread_id: int | None, is_topic: bool):
    message, bot = real_message(thread_id=thread_id, is_topic=is_topic)

    await Sender.reply_markdown(message, text="hello")

    assert bot.sent_messages[-1].get("message_thread_id") is None


async def test_chat_target_sends_text_and_attachments_to_the_topic():
    bot = DummyBot()
    target = Sender.chat(cast(Bot, bot), TOPIC_A, reply_to_message_id=ANCHOR_ID)

    await Sender.send_markdown(target, "hello")
    await Sender.send_image(target, ImagePayload(data_base64=base64.b64encode(b"img").decode(), mime_type="image/png"))
    await Sender.send_file(target, FilePayload(name="a.txt", text_content="x"))

    for sent in (bot.sent_messages[0], bot.sent_photos[0], bot.sent_documents[0]):
        assert sent["chat_id"] == GROUP_ID
        assert sent["message_thread_id"] == THREAD_A
        assert sent["reply_to_message_id"] == ANCHOR_ID


async def test_chat_target_without_topic_sends_no_thread():
    bot = DummyBot()
    target = Sender.chat(cast(Bot, bot), GENERAL)

    await Sender.send_markdown(target, "hello")
    await Sender.send_image(target, ImagePayload(data_base64=base64.b64encode(b"img").decode(), mime_type="image/png"))

    assert "message_thread_id" not in bot.sent_messages[0]
    assert "message_thread_id" not in bot.sent_photos[0]


def bridge_for_mode(mode: ActivityMode) -> TelegramBridge:
    config = make_config(token="TOKEN", allowed_user_ids=[], workspace=".", activity_mode=mode)
    return TelegramBridge(config=config, agent_service=EchoAgentService(SessionRegistry()))


@pytest.mark.parametrize("mode", ["normal", "compact", "verbose"])
async def test_activity_blocks_are_sent_to_the_topic(mode: ActivityMode):
    bridge = bridge_for_mode(mode)
    bot = with_bot(bridge)
    block = AgentActivityBlock(kind="execute", title="Run ls", status="completed", text="out", activity_id="a1")

    await bridge.on_activity_event(TOPIC_A, block)

    assert bot.sent_messages
    assert all(sent["message_thread_id"] == THREAD_A for sent in bot.sent_messages)


@pytest.mark.parametrize("mode", ["normal", "compact", "verbose"])
async def test_permission_prompts_are_sent_to_the_topic(mode: ActivityMode):
    bridge = bridge_for_mode(mode)
    bot = with_bot(bridge)
    request = PermissionRequest(
        key=TOPIC_A, request_id="r1", tool_title="Run ls", tool_call_id="t1", available_actions=("once", "deny")
    )

    await bridge.on_permission_request(request)

    assert bot.sent_messages[-1]["chat_id"] == GROUP_ID
    assert bot.sent_messages[-1]["message_thread_id"] == THREAD_A


async def test_resume_picker_is_sent_to_the_topic_and_only_works_there():
    service = ResumeService()
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=cast(AgentService, service),
    )
    bot = with_bot(bridge)

    await bridge.resume_session(group_update(7, text="/resume"), make_context())

    assert bot.sent_messages[-1]["message_thread_id"] == THREAD_A
    markup = cast(InlineKeyboardMarkup, bot.sent_messages[-1]["reply_markup"])
    data = cast(str, markup.inline_keyboard[0][0].callback_data)

    def click(thread_id: int) -> tuple[Update, DummyCallbackQuery]:
        callback = DummyCallbackQuery(data)
        callback.message = SimpleNamespace(
            text="Pick",
            chat=SimpleNamespace(id=GROUP_ID),
            is_topic_message=True,
            message_thread_id=thread_id,
        )
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=GROUP_ID, type="supergroup"),
            callback_query=callback,
            message=None,
        )
        return cast(Update, update), callback

    other_update, other_callback = click(8)
    await bridge.on_resume_callback(other_update, make_context())
    assert other_callback.answers[-1] == RESUME_EXPIRED_TEXT
    assert service.loaded is None

    update, callback = click(7)
    await bridge.on_resume_callback(update, make_context())
    assert callback.answers[-1] == "Session resumed."
    assert service.loaded is not None
    assert service.loaded[0] == TOPIC_A


# -- scheduled tasks ----------------------------------------------------------


def scheduled_bridge(tmp_path: Path, service: Any = None) -> tuple[TelegramBridge, ScheduledTaskStore]:
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    store.initialize()
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."),
        agent_service=service or EchoAgentService(SessionRegistry()),
        scheduled_task_store=store,
    )
    return bridge, store


async def test_schedule_in_a_topic_is_stored_and_listed_per_topic(tmp_path: Path):
    bridge, store = scheduled_bridge(tmp_path)

    await bridge.schedule_prompt(group_update(7, text="/schedule 30m ping"), make_context(args=["30m", "ping"]))

    [task] = store.list_tasks_for_chat(chat_id=GROUP_ID, message_thread_id=7)
    assert task.key == TOPIC_A
    assert store.list_tasks_for_chat(chat_id=GROUP_ID) == []

    in_topic = group_update(7)
    await bridge.scheduled(in_topic, make_context())
    elsewhere = group_update(8)
    await bridge.scheduled(elsewhere, make_context())
    assert "ping" in in_topic.message.replies[-1]
    assert "No pending" in elsewhere.message.replies[-1]


async def test_cancel_all_in_a_topic_leaves_other_topics_alone(tmp_path: Path):
    bridge, store = scheduled_bridge(tmp_path)
    for thread_id in (7, 8):
        store.create_task(
            chat_id=GROUP_ID,
            message_thread_id=thread_id,
            anchor_message_id=1,
            mode="notify",
            notify_text="x",
            run_at=datetime.now(UTC) + timedelta(hours=1),
        )
    callback = DummyCallbackQuery("scheduled|cancel_all|_")
    callback.message = SimpleNamespace(
        text="t", chat=SimpleNamespace(id=GROUP_ID), is_topic_message=True, message_thread_id=7
    )
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1),
        effective_chat=SimpleNamespace(id=GROUP_ID, type="supergroup"),
        callback_query=callback,
        message=None,
    )

    await bridge.on_scheduled_callback(cast(Update, update), make_context())

    assert callback.answers[-1] == "Cancelled 1 task(s)."
    assert store.list_tasks_for_chat(chat_id=GROUP_ID, message_thread_id=7) == []
    assert len(store.list_tasks_for_chat(chat_id=GROUP_ID, message_thread_id=8)) == 1


class RecordingPromptService:
    def __init__(self) -> None:
        self.prompts: list[ConversationKey] = []

    async def prompt(self, *, key: ConversationKey, text: str, images=(), files=()):
        del text, images, files
        self.prompts.append(key)
        return SimpleNamespace(text="Scheduled reply", images=(), files=())

    def get_active_session_context(self, *, key: ConversationKey):
        del key
        return ("session-1", Path("/tmp/workspace"))

    def get_workspace(self, *, key: ConversationKey):
        del key
        return Path("/tmp/workspace")


def due_task(store: ScheduledTaskStore, *, thread_id: int | None, mode: ScheduledTaskMode):
    return store.create_task(
        chat_id=GROUP_ID,
        message_thread_id=thread_id,
        anchor_message_id=ANCHOR_ID,
        mode=mode,
        prompt_text="check" if mode == "prompt_agent" else None,
        notify_text="ping" if mode == "notify" else None,
        run_at=datetime.now(UTC),
    )


@pytest.mark.parametrize(("thread_id", "expected"), [(7, {"message_thread_id": THREAD_A}), (None, {})])
async def test_scheduled_notification_replies_in_its_topic(tmp_path: Path, thread_id: int | None, expected: dict):
    bridge, store = scheduled_bridge(tmp_path)
    bot = with_bot(bridge)

    await bridge.execute_scheduled_task(due_task(store, thread_id=thread_id, mode="notify"))

    sent = bot.sent_messages[-1]
    assert sent["chat_id"] == GROUP_ID
    assert sent["reply_to_message_id"] == ANCHOR_ID
    assert {k: v for k, v in sent.items() if k == "message_thread_id"} == expected


async def test_scheduled_prompt_runs_and_replies_in_its_topic(tmp_path: Path):
    service = RecordingPromptService()
    bridge, store = scheduled_bridge(tmp_path, service)
    bot = with_bot(bridge)

    await bridge.execute_scheduled_task(due_task(store, thread_id=7, mode="prompt_agent"))

    assert service.prompts == [TOPIC_A]
    assert bot.action_kwargs == [{"message_thread_id": THREAD_A}]
    assert bot.sent_messages[-1]["text"] == "Scheduled reply"
    assert bot.sent_messages[-1]["message_thread_id"] == THREAD_A
    assert not bridge._prompt_queue.lock(TOPIC_A).locked()


async def test_scheduled_prompt_only_defers_for_a_busy_topic(tmp_path: Path):
    service = RecordingPromptService()
    bridge, store = scheduled_bridge(tmp_path, service)
    with_bot(bridge)

    async with bridge._prompt_queue.lock(TOPIC_B):
        await bridge.execute_scheduled_task(due_task(store, thread_id=7, mode="prompt_agent"))
        with pytest.raises(ScheduledTaskDeferredError):
            await bridge.execute_scheduled_task(due_task(store, thread_id=8, mode="prompt_agent"))

    assert service.prompts == [TOPIC_A]


# -- authorization ------------------------------------------------------------


def restricted_bridge(service: Any = None) -> TelegramBridge:
    return TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[1], workspace="."),
        agent_service=service or EchoAgentService(SessionRegistry()),
    )


async def test_refusals_in_a_group_stay_silent_but_private_chats_are_told():
    bridge = restricted_bridge()
    group = group_update(7, user_id=2)
    private = make_update(user_id=2, text="hi")

    for update in (group, private):
        await bridge.on_message(update, make_context())
        await bridge.start(update, make_context())

    assert group.message.replies == []
    assert private.message.replies == ["Access denied for this bot."] * 2


async def test_a_non_allowed_group_member_cannot_start_a_session(tmp_path: Path):
    service = RecordingImplicitService()
    bridge = restricted_bridge(service)

    await bridge.on_message(group_update(7, user_id=2), make_context())
    await bridge.new_session(group_update(7, user_id=2), make_context(args=[str(tmp_path)]))

    assert service.new_session_calls == []


class ForbiddenService(EchoAgentService):
    async def respond_permission_request(self, **kwargs: object) -> bool:
        raise AssertionError(kwargs)

    async def cancel(self, **kwargs: object) -> bool:
        raise AssertionError(kwargs)

    async def load_session(self, **kwargs: object) -> str:
        raise AssertionError(kwargs)


@pytest.mark.parametrize(
    ("data", "handler"),
    [
        ("perm|req1|once", "on_permission_callback"),
        ("resume|abcd1234|0", "on_resume_callback"),
        ("scheduled|cancel_all|_", "on_scheduled_callback"),
        ("busy|token", "on_busy_callback"),
    ],
)
async def test_non_allowed_group_member_cannot_press_inline_buttons(data: str, handler: str, tmp_path: Path):
    bridge = restricted_bridge(ForbiddenService(SessionRegistry()))
    bridge._scheduled_task_store = ScheduledTaskStore(tmp_path / "scheduled.sqlite3")
    bridge._scheduled_task_store.initialize()
    store = bridge._scheduled_task_store
    task = store.create_task(
        chat_id=GROUP_ID,
        message_thread_id=7,
        anchor_message_id=1,
        mode="notify",
        notify_text="x",
        run_at=datetime.now(UTC) + timedelta(hours=1),
    )
    callback = DummyCallbackQuery(data)
    callback.message = SimpleNamespace(
        text="t", chat=SimpleNamespace(id=GROUP_ID), is_topic_message=True, message_thread_id=7
    )
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=2, username="intruder"),
        effective_chat=SimpleNamespace(id=GROUP_ID, type="supergroup"),
        callback_query=callback,
        message=None,
    )

    await getattr(bridge, handler)(cast(Update, update), make_context())

    assert callback.answers == ["Access denied."]
    assert stored(store, task.id).status == "pending"


# -- bot commands in groups ---------------------------------------------------


def command_update(text: str, bot_username: str = "mybot") -> Update:
    command_length = len(text.split(maxsplit=1)[0])
    message = Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=GROUP_ID, type="supergroup"),
        text=text,
        entities=[MessageEntity(type="bot_command", offset=0, length=command_length)],
    )
    message.set_bot(cast(Bot, SimpleNamespace(username=bot_username)))
    return Update(update_id=1, message=message)


async def test_commands_addressed_to_the_bot_by_name_are_routed():
    handlers: list[Any] = []
    bridge = make_bridge()
    bridge.install(cast(Application, SimpleNamespace(add_handler=handlers.append, add_error_handler=lambda _: None)))
    new = next(h for h in handlers if isinstance(h, CommandHandler) and "new" in h.commands)

    assert new.check_update(command_update("/new@mybot /tmp/x"))
    assert new.check_update(command_update("/new /tmp/x"))
    assert not new.check_update(command_update("/new@otherbot /tmp/x"))
