from __future__ import annotations

# ruff: noqa: F403, F405, I001

from tests.acp.support import *
from telegram_acp_bot.core.conversation import ConversationKey
from telegram_acp_bot.core.workspace_roots import WorkspaceNotAllowedError


class Harness:
    """AcpAgentService with fake process/connection that records whether an agent was ever spawned."""

    def __init__(self, roots: list[Path] | None, *, listed: list[SessionInfo] | None = None) -> None:
        self.spawned = 0
        self.connection = FakeConnection(listed_sessions=listed)
        harness = self

        async def fake_spawn(program: str, *args: str, **kwargs):
            del program, args, kwargs
            harness.spawned += 1
            return FakeProcess()

        def fake_connect(client, input_stream, output_stream):
            del input_stream, output_stream
            harness.connection.client = client
            return harness.connection

        self.service = AcpAgentService(
            SessionRegistry(),
            program="agent",
            args=[],
            spawner=fake_spawn,
            connector=fake_connect,
            workspace_roots=roots,
        )


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    return path


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    path = tmp_path / "outside"
    path.mkdir()
    return path


async def test_new_session_inside_root_creates_workspace(root: Path):
    harness = Harness([root])
    await harness.service.new_session(key=ConversationKey(1), workspace=root / "a" / "b")
    assert (root / "a" / "b").is_dir()
    assert harness.connection.cwd == str(root / "a" / "b")


async def test_new_session_at_root_itself_is_allowed(root: Path):
    harness = Harness([root])
    await harness.service.new_session(key=ConversationKey(1), workspace=root)
    assert harness.connection.cwd == str(root)


async def test_new_session_without_roots_is_unrestricted(outside: Path):
    harness = Harness(None)
    await harness.service.new_session(key=ConversationKey(1), workspace=outside / "x")
    assert (outside / "x").is_dir()


async def test_new_session_filesystem_root_is_rejected(root: Path):
    harness = Harness([root])
    with pytest.raises(WorkspaceNotAllowedError):
        await harness.service.new_session(key=ConversationKey(1), workspace=Path("/"))
    assert harness.spawned == 0


async def test_new_session_dotdot_escape_is_rejected_and_creates_nothing(root: Path, tmp_path: Path):
    harness = Harness([root])
    with pytest.raises(WorkspaceNotAllowedError):
        await harness.service.new_session(key=ConversationKey(1), workspace=root / ".." / "escaped" / "deep")
    assert not (tmp_path / "escaped").exists()
    assert harness.spawned == 0


async def test_new_session_sibling_with_prefix_is_rejected(tmp_path: Path, root: Path):
    harness = Harness([root])
    with pytest.raises(WorkspaceNotAllowedError):
        await harness.service.new_session(key=ConversationKey(1), workspace=tmp_path / "workshop" / "x")
    assert not (tmp_path / "workshop").exists()


async def test_new_session_symlink_escape_is_rejected_and_creates_nothing(root: Path, outside: Path):
    (root / "link").symlink_to(outside)
    harness = Harness([root])
    with pytest.raises(WorkspaceNotAllowedError):
        await harness.service.new_session(key=ConversationKey(1), workspace=root / "link" / "newdir")
    assert list(outside.iterdir()) == []
    assert harness.spawned == 0


async def test_new_session_file_outside_root_reports_root_violation_not_file(root: Path, outside: Path):
    target = outside / "file.txt"
    target.write_text("x")
    harness = Harness([root])
    with pytest.raises(WorkspaceNotAllowedError):
        await harness.service.new_session(key=ConversationKey(1), workspace=target)


async def test_new_session_file_inside_root_is_still_rejected(root: Path):
    target = root / "file.txt"
    target.write_text("x")
    harness = Harness([root])
    with pytest.raises(ValueError) as exc_info:
        await harness.service.new_session(key=ConversationKey(1), workspace=target)
    assert not isinstance(exc_info.value, WorkspaceNotAllowedError)


async def test_new_session_detects_symlink_swapped_in_during_mkdir(
    root: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
):
    """Defence in depth: if the path starts pointing outside the roots while it is being created, refuse it."""
    harness = Harness([root])
    target = root / "racy"

    def swapping_mkdir(self: Path, *args, **kwargs):
        del args, kwargs
        self.symlink_to(outside)

    monkeypatch.setattr(Path, "mkdir", swapping_mkdir)
    with pytest.raises(WorkspaceNotAllowedError):
        await harness.service.new_session(key=ConversationKey(1), workspace=target)
    assert harness.spawned == 0


async def test_load_session_outside_root_is_rejected(root: Path, outside: Path):
    harness = Harness([root])
    with pytest.raises(WorkspaceNotAllowedError):
        await harness.service.load_session(key=ConversationKey(1), session_id="s1", workspace=outside / "stored")
    assert not (outside / "stored").exists()
    assert harness.spawned == 0


async def test_load_session_inside_root_works(root: Path):
    harness = Harness([root])
    assert await harness.service.load_session(key=ConversationKey(1), session_id="s1", workspace=root / "p") == "s1"


async def test_list_resumable_with_workspace_outside_root_is_rejected(root: Path, outside: Path):
    harness = Harness([root])
    with pytest.raises(WorkspaceNotAllowedError):
        await harness.service.list_resumable_sessions(key=ConversationKey(1), workspace=outside)
    assert harness.spawned == 0
    assert harness.connection.list_calls == []


async def test_list_resumable_hides_sessions_stored_outside_roots(root: Path, outside: Path):
    (root / "p").mkdir()
    listed = [
        SessionInfo(session_id="in", cwd=str(root / "p"), title="in", updated_at="2026-03-02T12:00:00Z"),
        SessionInfo(session_id="out", cwd=str(outside), title="out", updated_at="2026-03-03T12:00:00Z"),
        SessionInfo(session_id="root-of-all", cwd="/", title="fs", updated_at="2026-03-04T12:00:00Z"),
    ]
    harness = Harness([root], listed=listed)
    sessions = await harness.service.list_resumable_sessions(key=ConversationKey(1))
    assert sessions is not None
    assert [item.session_id for item in sessions] == ["in"]


async def test_list_resumable_without_roots_keeps_every_session(outside: Path):
    listed = [SessionInfo(session_id="out", cwd=str(outside), title="out", updated_at="2026-03-03T12:00:00Z")]
    harness = Harness(None, listed=listed)
    sessions = await harness.service.list_resumable_sessions(key=ConversationKey(1))
    assert sessions is not None
    assert [item.session_id for item in sessions] == ["out"]


async def test_rejects_empty_roots_list():
    with pytest.raises(ValueError, match="workspace_roots"):
        AcpAgentService(SessionRegistry(), program="agent", args=[], workspace_roots=[])
