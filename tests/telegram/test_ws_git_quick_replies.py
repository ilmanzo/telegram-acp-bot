from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from telegram import Update
from telegram.ext import Application

from telegram_acp_bot.acp.echo_service import EchoAgentService
from telegram_acp_bot.acp.models import AgentReply
from telegram_acp_bot.core.session_registry import SessionRegistry
from telegram_acp_bot.mcp.state import save_quick_replies
from telegram_acp_bot.telegram.bridge import TelegramBridge
from telegram_acp_bot.telegram.config import make_config
from tests.telegram.support import (
    TEST_CHAT_ID,
    TEST_KEY,
    DummyCallbackQuery,
    make_bridge,
    make_context,
    make_update,
)

pytestmark = pytest.mark.asyncio


def make_cb_update(query: DummyCallbackQuery, user_id: int = 1) -> Update:
    return cast(
        Update,
        SimpleNamespace(
            effective_user=SimpleNamespace(id=user_id, username=None),
            effective_chat=SimpleNamespace(id=TEST_CHAT_ID, type="private"),
            callback_query=query,
            message=None,
        ),
    )


# --- Workspace Switcher (/ws) Tests ---


async def test_ws_command_access_denied():
    bridge = make_bridge(allowed_ids={99})
    update = make_update(with_message=True)

    await bridge.ws(update, make_context(args=["any"]))

    assert update.message is not None
    assert update.message.replies == ["Access denied for this bot."]


async def test_ws_command_no_workspaces_configured():
    bridge = make_bridge()
    update = make_update(with_message=True)

    await bridge.ws(update, make_context())

    assert update.message is not None
    assert "No workspace aliases configured." in update.message.replies[0]


async def test_ws_command_shows_grid_picker(tmp_path: Path):
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    ws1.mkdir()
    ws2.mkdir()
    config = make_config(
        token="TOKEN",
        allowed_user_ids=[],
        workspace=str(ws1),
        workspaces={"ws1": ws1, "ws2": ws2},
    )
    bridge = TelegramBridge(config=config, agent_service=EchoAgentService(SessionRegistry()))
    update = make_update(with_message=True)

    # Start session in ws1
    await bridge.new_session(update, make_context(args=[str(ws1)]))
    update.message.replies.clear()
    update.message.reply_kwargs.clear()

    await bridge.ws(update, make_context())

    assert update.message is not None
    assert "Select a workspace:" in update.message.replies[0]
    keyboard = update.message.reply_kwargs[0].get("reply_markup")
    assert keyboard is not None
    # ws1 is active, should have checkmark
    flat_buttons = [btn for row in keyboard.inline_keyboard for btn in row]
    assert any(btn.text == "✓ ws1" and btn.callback_data == "ws|ws1" for btn in flat_buttons)
    assert any(btn.text == "ws2" and btn.callback_data == "ws|ws2" for btn in flat_buttons)


async def test_ws_command_switches_by_alias(tmp_path: Path):
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    ws1.mkdir()
    ws2.mkdir()
    config = make_config(
        token="TOKEN",
        allowed_user_ids=[],
        workspace=str(ws1),
        workspaces={"target": ws2},
    )
    bridge = TelegramBridge(config=config, agent_service=EchoAgentService(SessionRegistry()))
    update = make_update(with_message=True)

    await bridge.ws(update, make_context(args=["target"]))

    assert update.message is not None
    assert str(ws2.resolve()) in update.message.replies[0]


async def test_ws_command_switches_by_path(tmp_path: Path):
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    ws1.mkdir()
    ws2.mkdir()
    config = make_config(
        token="TOKEN",
        allowed_user_ids=[],
        workspace=str(ws1),
    )
    bridge = TelegramBridge(config=config, agent_service=EchoAgentService(SessionRegistry()))
    update = make_update(with_message=True)

    await bridge.ws(update, make_context(args=[str(ws2)]))

    assert update.message is not None
    assert str(ws2.resolve()) in update.message.replies[0]


async def test_ws_callback_switches_workspace(tmp_path: Path):
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    ws1.mkdir()
    ws2.mkdir()
    config = make_config(
        token="TOKEN",
        allowed_user_ids=[],
        workspace=str(ws1),
        workspaces={"proj": ws2},
    )
    bridge = TelegramBridge(config=config, agent_service=EchoAgentService(SessionRegistry()))

    query = DummyCallbackQuery("ws|proj")
    update = make_cb_update(query)

    await bridge.on_ws_callback(update, make_context())

    assert query.answers == ["Switched to proj"]
    assert query.edited_text is not None
    assert str(ws2.resolve()) in query.edited_text


async def test_ws_callback_unknown_alias():
    bridge = make_bridge()
    query = DummyCallbackQuery("ws|nonexistent")
    update = make_cb_update(query)

    await bridge.on_ws_callback(update, make_context())

    assert query.answers == ["Unknown workspace alias 'nonexistent'"]


async def test_ws_callback_invalid_data():
    bridge = make_bridge()
    query = DummyCallbackQuery("ws")
    update = make_cb_update(query)

    await bridge.on_ws_callback(update, make_context())

    assert query.answers == ["Invalid workspace action."]


async def test_ws_callback_access_denied():
    bridge = make_bridge(allowed_ids={99})
    query = DummyCallbackQuery("ws|target")
    update = make_cb_update(query)

    await bridge.on_ws_callback(update, make_context())

    assert query.answers == ["Access denied."]


# --- Fast-Path Git Shortcut (/git) Tests ---


async def test_git_command_access_denied():
    bridge = make_bridge(allowed_ids={99})
    update = make_update(with_message=True)

    await bridge.git(update, make_context(args=["status"]))

    assert update.message is not None
    assert update.message.replies == ["Access denied for this bot."]


async def test_git_command_no_active_session():
    bridge = make_bridge()
    update = make_update(with_message=True)

    await bridge.git(update, make_context())

    assert update.message is not None
    assert update.message.replies == ["No active session. Use /new first."]


async def test_git_status_and_diff_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    bridge = make_bridge()
    update = make_update(with_message=True)
    await bridge.new_session(update, make_context(args=[str(tmp_path)]))
    update.message.replies.clear()

    async def fake_run(cwd: Path, cmd: list[str]) -> str:
        if "status" in cmd:
            return " M test.py"
        if "diff" in cmd:
            return "--- a/test.py\n+++ b/test.py"
        if "log" in cmd:
            return "abc1234 Initial commit"
        if "commit" in cmd:
            return "[main abc1234] Test commit"
        return ""

    monkeypatch.setattr(bridge, "_run_git_command", fake_run)

    # Status dirty
    await bridge.git(update, make_context(args=["status"]))
    assert "M test.py" in update.message.replies[0]

    # Diff
    update.message.replies.clear()
    await bridge.git(update, make_context(args=["diff"]))
    assert "--- a/test.py" in update.message.replies[0]

    # Diff staged
    update.message.replies.clear()
    await bridge.git(update, make_context(args=["diff", "--staged"]))
    assert "staged changes" in update.message.replies[0]

    # Log
    update.message.replies.clear()
    await bridge.git(update, make_context(args=["log"]))
    assert "abc1234 Initial commit" in update.message.replies[0]

    # Commit
    update.message.replies.clear()
    await bridge.git(update, make_context(args=["commit", "Test commit"]))
    assert "Test commit" in update.message.replies[0]

    # Commit empty message
    update.message.replies.clear()
    await bridge.git(update, make_context(args=["commit"]))
    assert "Usage: /git commit <commit message>" in update.message.replies[0]

    # Help/Unknown subcommand
    update.message.replies.clear()
    await bridge.git(update, make_context(args=["unknown"]))
    assert "Git shortcuts:" in update.message.replies[0]


async def test_git_status_and_diff_clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    bridge = make_bridge()
    update = make_update(with_message=True)
    await bridge.new_session(update, make_context(args=[str(tmp_path)]))
    update.message.replies.clear()

    async def fake_clean(cwd: Path, cmd: list[str]) -> str:
        return ""

    monkeypatch.setattr(bridge, "_run_git_command", fake_clean)

    await bridge.git(update, make_context(args=["status"]))
    assert "Working tree clean." in update.message.replies[0]

    update.message.replies.clear()
    await bridge.git(update, make_context(args=["diff"]))
    assert "No changes." in update.message.replies[0]


async def test_real_run_git_command_execution(tmp_path: Path):
    result = await TelegramBridge._run_git_command(tmp_path, ["git", "init"])
    assert "Initialized" in result or "Reinitialized" in result or "git" in result

    # Test failure / invalid git command
    fail_result = await TelegramBridge._run_git_command(tmp_path, ["git", "invalid-subcommand-xyz"])
    assert "Error" in fail_result or "invalid" in fail_result

    # Test non-existent command
    os_err = await TelegramBridge._run_git_command(tmp_path, ["non_existent_binary_12345"])
    assert "Git execution error" in os_err


# --- Quick Replies Tests ---


async def test_quick_replies_keyboard_building():
    bridge = make_bridge()
    buttons = [
        {"text": "Next 10", "prompt": "Prossimi 10"},
        {"text": "Simpler", "prompt": "Something simpler"},
        {"text": "Commit", "prompt": "Commit & push"},
    ]
    keyboard = bridge._build_quick_replies_keyboard(buttons)
    expected_rows = 2
    assert len(keyboard.inline_keyboard) == expected_rows
    assert keyboard.inline_keyboard[0][0].text == "Next 10"
    assert keyboard.inline_keyboard[0][1].text == "Simpler"
    assert keyboard.inline_keyboard[1][0].text == "Commit"

    token = keyboard.inline_keyboard[0][0].callback_data.split("|")[1]
    assert bridge._quick_reply_tokens[token] == "Prossimi 10"


async def test_on_quick_reply_callback_queues_prompt():
    bridge = make_bridge()
    bridge._quick_reply_tokens["tok123"] = "My queued prompt"

    query = DummyCallbackQuery("qr|tok123")
    update = make_cb_update(query)

    await bridge.on_quick_reply_callback(update, make_context())

    assert any("Queued:" in ans for ans in query.answers)


async def test_on_quick_reply_callback_sends_answer_to_chat():
    service = EchoAgentService(SessionRegistry())
    bridge = TelegramBridge(
        config=make_config(token="TOKEN", allowed_user_ids=[], workspace="."), agent_service=service
    )
    update = make_update(with_message=True)
    ctx = make_context()
    bridge._app = cast(Application, SimpleNamespace(bot=ctx.bot))
    await bridge.new_session(update, ctx)

    bridge._quick_reply_tokens["tok123"] = "hello quick"
    query = DummyCallbackQuery("qr|tok123")
    await bridge.on_quick_reply_callback(make_cb_update(query), ctx)

    assert len(ctx.bot.sent_messages) == 1
    assert "hello quick" in cast(str, ctx.bot.sent_messages[0]["text"])


async def test_on_quick_reply_callback_expired_and_invalid():
    bridge = make_bridge()

    # Expired token
    query = DummyCallbackQuery("qr|expired")
    update = make_cb_update(query)
    await bridge.on_quick_reply_callback(update, make_context())
    assert query.answers == ["Quick reply expired."]

    # Invalid format
    query2 = DummyCallbackQuery("qr")
    update2 = make_cb_update(query2)
    await bridge.on_quick_reply_callback(update2, make_context())
    assert query2.answers == ["Invalid quick reply."]

    # Access denied
    bridge_denied = make_bridge(allowed_ids={99})
    query3 = DummyCallbackQuery("qr|tok")
    update3 = make_cb_update(query3, user_id=999)
    await bridge_denied.on_quick_reply_callback(update3, make_context())
    assert query3.answers == ["Access denied."]


async def test_dispatch_reply_attaches_quick_replies_from_state_file(tmp_path: Path):
    state_file = tmp_path / "channel_state.json"
    service = EchoAgentService(SessionRegistry())
    service._channel_state_file = state_file
    config = make_config(token="TOKEN", allowed_user_ids=[], workspace=".")
    bridge = TelegramBridge(config=config, agent_service=service)

    update = make_update(with_message=True)
    await bridge.new_session(update, make_context())
    update.message.replies.clear()
    update.message.reply_kwargs.clear()

    session_status = service.get_session_status(key=TEST_KEY)
    assert session_status is not None

    # Save quick replies in state file for this session
    save_quick_replies(
        state_file,
        session_status.session_id,
        [{"text": "Option A", "prompt": "Prompt A"}, {"text": "Option B", "prompt": "Prompt B"}],
    )

    reply = AgentReply(text="Here are your options")
    await bridge._dispatch_reply(key=TEST_KEY, update=update, reply=reply)

    assert update.message.replies == ["Here are your options"]
    assert len(update.message.reply_kwargs) == 1
    reply_markup = update.message.reply_kwargs[0].get("reply_markup")
    assert reply_markup is not None
    assert reply_markup.inline_keyboard[0][0].text == "Option A"
    assert reply_markup.inline_keyboard[0][1].text == "Option B"


async def test_ws_command_shows_grid_picker_odd_workspaces(tmp_path: Path):
    # 3 workspaces to cover `if row: buttons.append(row)`
    ws_map = {f"ws{i}": tmp_path / f"ws{i}" for i in range(3)}
    for p in ws_map.values():
        p.mkdir()
    config = make_config(token="TOKEN", allowed_user_ids=[], workspace=str(ws_map["ws0"]), workspaces=ws_map)
    bridge = TelegramBridge(config=config, agent_service=EchoAgentService(SessionRegistry()))
    update = make_update(with_message=True)

    await bridge.ws(update, make_context())
    assert update.message is not None
    assert "Select a workspace:" in update.message.replies[0]


async def test_ws_command_fails_on_invalid_workspace():
    bridge = make_bridge()
    update = make_update(with_message=True)

    # Path outside allowed roots fails _start_session
    class FailingService(EchoAgentService):
        async def new_session(self, *, key, workspace):
            msg = "bad workspace"
            raise ValueError(msg)

    bridge._agent_service = FailingService(SessionRegistry())
    await bridge.ws(update, make_context(args=["/outside/root"]))
    assert update.message is not None
    assert "Invalid workspace: bad workspace" in update.message.replies[0]


async def test_ws_callback_edge_cases(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    config = make_config(token="TOKEN", allowed_user_ids=[], workspace=str(ws), workspaces={"ws": ws})
    bridge = TelegramBridge(config=config, agent_service=EchoAgentService(SessionRegistry()))

    # query is None
    update_no_query = SimpleNamespace(effective_user=SimpleNamespace(id=1), callback_query=None, message=None)
    await bridge.on_ws_callback(cast(Update, update_no_query), make_context())

    # missing chat (key is None)
    query = DummyCallbackQuery("ws|ws")
    query.message = None
    update_no_chat = SimpleNamespace(
        effective_user=SimpleNamespace(id=1),
        effective_chat=None,
        callback_query=query,
        message=None,
    )
    await bridge.on_ws_callback(cast(Update, update_no_chat), make_context())
    assert query.answers[-1] == "Missing chat."

    # _start_session fails
    class FailingService(EchoAgentService):
        async def new_session(self, *, key, workspace):
            raise RuntimeError("fail")

    bridge._agent_service = FailingService(SessionRegistry())
    query_fail = DummyCallbackQuery("ws|ws")
    update_fail = make_cb_update(query_fail)
    await bridge.on_ws_callback(update_fail, make_context())
    assert query_fail.answers[-1] == "Failed to switch workspace."


async def test_git_diff_long_output_is_split_inline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    bridge = make_bridge()
    update = make_update(with_message=True)
    await bridge.new_session(update, make_context(args=[str(tmp_path)]))
    update.message.replies.clear()

    huge_diff = "diff-line\n" * 1000

    async def fake_huge_diff(cwd: Path, cmd: list[str]) -> str:
        return huge_diff

    monkeypatch.setattr(bridge, "_run_git_command", fake_huge_diff)
    await bridge.git(update, make_context(args=["diff"]))
    assert len(update.message.replies) > 1
    assert update.message.documents == []
    assert "diff-line" in "".join(update.message.replies)


async def test_quick_reply_callback_edge_cases():
    bridge = make_bridge()
    bridge._quick_reply_tokens["tok"] = "test prompt"

    # query is None
    update_no_query = SimpleNamespace(effective_user=SimpleNamespace(id=1), callback_query=None, message=None)
    await bridge.on_quick_reply_callback(cast(Update, update_no_query), make_context())

    # missing chat
    query_no_chat = DummyCallbackQuery("qr|tok")
    query_no_chat.message = None
    update_no_chat = SimpleNamespace(
        effective_user=SimpleNamespace(id=1),
        effective_chat=None,
        callback_query=query_no_chat,
        message=None,
    )
    await bridge.on_quick_reply_callback(cast(Update, update_no_chat), make_context())
    assert query_no_chat.answers[-1] == "Missing chat."

    # lock.locked() -> queues busy prompt
    lock = bridge._prompt_queue.lock(TEST_KEY)
    await lock.acquire()
    try:
        query_busy = DummyCallbackQuery("qr|tok")
        update_busy = make_cb_update(query_busy)
        await bridge.on_quick_reply_callback(update_busy, make_context())
        assert any("Queued:" in ans for ans in query_busy.answers)
    finally:
        lock.release()
