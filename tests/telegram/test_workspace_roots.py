from __future__ import annotations

# ruff: noqa: F403, F405, I001

from tests.acp.support import AcpAgentService, FakeConnection, FakeProcess, SessionInfo
from tests.telegram.support import *


class Env:
    """Bridge wired to a real AcpAgentService confined to `root`, with a fake agent process."""

    def __init__(self, root: Path, listed: list[SessionInfo] | None = None) -> None:
        self.spawned = 0
        self.connection = FakeConnection(listed_sessions=listed)
        env = self

        async def fake_spawn(program: str, *args: str, **kwargs):
            del program, args, kwargs
            env.spawned += 1
            return FakeProcess()

        def fake_connect(client, input_stream, output_stream):
            del input_stream, output_stream
            env.connection.client = client
            return env.connection

        self.service = AcpAgentService(
            SessionRegistry(),
            program="agent",
            args=[],
            spawner=fake_spawn,
            connector=fake_connect,
            workspace_roots=[root],
        )
        config = make_config(token="T", allowed_user_ids=[], workspace=str(root))
        self.bridge = TelegramBridge(config=config, agent_service=cast(AgentService, self.service))

    async def send(self, command: str, args: list[str]) -> list[str]:
        update = make_update(chat_id=TEST_CHAT_ID)
        await getattr(self.bridge, command)(update, make_context(args=args))
        assert update.message is not None
        return update.message.replies


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    return path


@pytest.mark.parametrize("target", ["/", "/etc", "../../..", "..", "~"])
async def test_new_rejects_escape_with_message_listing_roots(root: Path, target: str):
    env = Env(root)

    replies = await env.send("new_session", [target])

    assert len(replies) == 1
    assert replies[0].startswith("Invalid workspace: ")
    assert "outside the allowed workspace roots" in replies[0]
    assert str(root) in replies[0]
    assert env.spawned == 0


async def test_new_rejects_symlink_escape_and_creates_nothing(root: Path, tmp_path: Path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside)
    env = Env(root)

    replies = await env.send("new_session", ["link/created"])

    assert "outside the allowed workspace roots" in replies[0]
    assert list(outside.iterdir()) == []
    assert str(outside) not in replies[0]


async def test_new_accepts_relative_and_absolute_paths_inside_root(root: Path):
    env = Env(root)

    relative = await env.send("new_session", ["sub/proj"])
    absolute = await env.send("new_session", [str(root / "abs")])

    assert relative[0].startswith("Session started")
    assert absolute[0].startswith("Session started")
    assert (root / "sub" / "proj").is_dir()
    assert (root / "abs").is_dir()


async def test_resume_with_workspace_outside_root_is_rejected(root: Path):
    env = Env(root)

    replies = await env.send("resume_session", ["/etc"])

    assert replies[0].startswith("Failed to list resumable sessions: ")
    assert "outside the allowed workspace roots" in replies[0]
    assert env.spawned == 0


async def test_resume_hides_sessions_stored_outside_roots(root: Path, tmp_path: Path):
    listed = [SessionInfo(session_id="old", cwd=str(tmp_path / "gone"), title="old", updated_at="2026-01-01T00:00:00Z")]
    env = Env(root, listed)

    replies = await env.send("resume_session", [])

    assert replies == ["No resumable sessions found."]


async def test_restart_with_workspace_outside_root_is_rejected(root: Path):
    env = Env(root)

    replies = await env.send("restart", ["0", "/"])

    assert replies[0].startswith("Failed to list resumable sessions: ")
    assert env.spawned == 0


async def test_resume_callback_for_session_whose_workspace_left_the_roots_reports_failure(root: Path, tmp_path: Path):
    env = Env(root)
    chat_id = TEST_CHAT_ID
    stale = ResumableSession(session_id="old", workspace=tmp_path / "gone", title="t", updated_at="")

    update = make_update(chat_id=chat_id)
    resumed = await env.bridge._resume_candidate(update=update, chat_id=chat_id, candidate=stale)

    assert resumed is False
    assert update.message is not None
    assert "outside the allowed workspace roots" in update.message.replies[0]
    assert env.spawned == 0
