from pathlib import Path

from telegram_acp_bot.core.conversation import ConversationKey
from telegram_acp_bot.core.session_registry import SessionRegistry


def test_registry_create_get_clear():
    registry = SessionRegistry()
    key = ConversationKey(10)

    session = registry.create_or_replace(key=key, workspace=Path("/tmp"))
    assert registry.get(key) == session

    registry.clear(key)
    assert registry.get(key) is None


def test_registry_replace_existing_session():
    registry = SessionRegistry()
    key = ConversationKey(20)

    first = registry.create_or_replace(key=key, workspace=Path("/a"))
    second = registry.create_or_replace(key=key, workspace=Path("/b"))

    assert first.session_id != second.session_id
    assert registry.get(key) == second
    assert second.workspace == Path("/b")


def test_registry_keeps_topics_of_one_chat_apart():
    registry = SessionRegistry()
    general = ConversationKey(-100)
    topic_a = ConversationKey(-100, 7)
    topic_b = ConversationKey(-100, 8)

    session_a = registry.create_or_replace(key=topic_a, workspace=Path("/a"))
    session_b = registry.create_or_replace(key=topic_b, workspace=Path("/b"))

    assert registry.get(general) is None
    assert registry.get(topic_a) == session_a
    assert registry.get(topic_b) == session_b

    registry.clear(topic_a)
    assert registry.get(topic_a) is None
    assert registry.get(topic_b) == session_b


def test_conversation_key_str():
    assert str(ConversationKey(5)) == "5"
    assert str(ConversationKey(-100, 7)) == "-100/7"
    assert ConversationKey(5) != ConversationKey(5, 1)
