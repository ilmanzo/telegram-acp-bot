"""Forum topics: every topic of a chat is its own conversation with its own session and permissions."""

from __future__ import annotations

# ruff: noqa: F403, F405, I001

from telegram_acp_bot.core.conversation import ConversationKey
from telegram_acp_bot.mcp.state import load_session_thread_map
from tests.acp.support import *
from tests.acp.test_service_replacement import Agent, Fleet, add_pending_permission

GENERAL = ConversationKey(-100)
TOPIC_A = ConversationKey(-100, 7)
TOPIC_B = ConversationKey(-100, 8)


async def test_topics_of_one_chat_have_independent_sessions(tmp_path: Path):
    fleet = Fleet(Agent("s-general"), Agent("s-a"), Agent("s-b"))
    service = fleet.service()

    for key in (GENERAL, TOPIC_A, TOPIC_B):
        await service.new_session(key=key, workspace=tmp_path)

    assert service.get_active_session_context(key=GENERAL) == ("s-general", tmp_path)
    assert service.get_active_session_context(key=TOPIC_A) == ("s-a", tmp_path)
    assert service.get_active_session_context(key=TOPIC_B) == ("s-b", tmp_path)

    assert await service.stop(key=TOPIC_A)

    assert service.get_active_session_context(key=TOPIC_A) is None
    assert service.get_active_session_context(key=TOPIC_B) == ("s-b", tmp_path)
    assert service.get_active_session_context(key=GENERAL) == ("s-general", tmp_path)
    assert await service.set_session_permission_mode(key=TOPIC_B, mode="approve")
    policy_general = service.get_permission_policy(key=GENERAL)
    assert policy_general is not None
    assert policy_general.session_mode != "approve"
    await service.stop(key=GENERAL)
    await service.stop(key=TOPIC_B)


async def test_permission_responses_are_scoped_to_their_topic(tmp_path: Path):
    fleet = Fleet(Agent("s-a"), Agent("s-b"))
    service = fleet.service()
    await service.new_session(key=TOPIC_A, workspace=tmp_path)
    await service.new_session(key=TOPIC_B, workspace=tmp_path)
    pending = add_pending_permission(service, request_id="req", key=TOPIC_A, session_id="s-a")

    assert not await service.respond_permission_request(key=TOPIC_B, request_id="req", action="once")
    assert not await service.respond_permission_request(key=GENERAL, request_id="req", action="once")
    assert not pending.done()
    assert await service.respond_permission_request(key=TOPIC_A, request_id="req", action="once")
    await service.stop(key=TOPIC_A)
    await service.stop(key=TOPIC_B)


async def test_replacing_a_topic_session_cancels_only_its_permissions(tmp_path: Path):
    fleet = Fleet(Agent("s-a"), Agent("s-b"), Agent("s-a2"))
    service = fleet.service()
    await service.new_session(key=TOPIC_A, workspace=tmp_path)
    await service.new_session(key=TOPIC_B, workspace=tmp_path)
    stale = add_pending_permission(service, request_id="stale", key=TOPIC_A, session_id="s-a")
    other = add_pending_permission(service, request_id="other", key=TOPIC_B, session_id="s-b")

    await service.new_session(key=TOPIC_A, workspace=tmp_path)

    assert stale.done()
    assert not other.done()
    await service.stop(key=TOPIC_A)
    await service.stop(key=TOPIC_B)


async def test_state_file_records_the_topic_of_each_session(tmp_path: Path):
    state_file = tmp_path / "state.json"
    fleet = Fleet(Agent("s-general"), Agent("s-a"))
    service = fleet.service(channel_state_file=state_file)

    await service.new_session(key=GENERAL, workspace=tmp_path)
    await service.new_session(key=TOPIC_A, workspace=tmp_path)

    assert load_session_chat_map(state_file) == {"s-general": -100, "s-a": -100}
    assert load_session_thread_map(state_file) == {"s-a": 7}

    await service.stop(key=TOPIC_A)

    assert load_session_chat_map(state_file) == {"s-general": -100}
    assert load_session_thread_map(state_file) == {}
    await service.stop(key=GENERAL)


async def test_state_file_forgets_the_topic_when_a_session_id_moves_to_the_chat(tmp_path: Path):
    state_file = tmp_path / "state.json"
    fleet = Fleet(Agent("same"), Agent("same"))
    service = fleet.service(channel_state_file=state_file)

    await service.new_session(key=TOPIC_A, workspace=tmp_path)
    assert load_session_thread_map(state_file) == {"same": 7}
    await service.new_session(key=GENERAL, workspace=tmp_path)

    assert load_session_thread_map(state_file) == {}
    await service.stop(key=TOPIC_A)
    await service.stop(key=GENERAL)
