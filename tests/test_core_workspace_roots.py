from __future__ import annotations

import os
from pathlib import Path

import pytest

from telegram_acp_bot.core.workspace_roots import (
    WorkspaceNotAllowedError,
    is_within_roots,
    join_roots,
    resolve_roots,
    resolve_within_roots,
    split_roots,
)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    return path


def test_path_inside_root_is_allowed(root: Path):
    assert resolve_within_roots(root / "proj", (root,)) == root / "proj"


def test_path_equal_to_root_is_allowed(root: Path):
    assert resolve_within_roots(root, (root,)) == root


def test_root_with_trailing_slash_and_dots_is_normalized(root: Path):
    roots = resolve_roots([f"{root}/", f"{root}/sub/.."])
    assert roots == (root, root)


def test_filesystem_root_is_rejected_for_narrow_root(root: Path):
    with pytest.raises(WorkspaceNotAllowedError):
        resolve_within_roots(Path("/"), (root,))


def test_filesystem_root_as_root_allows_everything(root: Path, tmp_path: Path):
    roots = resolve_roots(["/"])
    assert resolve_within_roots(tmp_path / "anywhere", roots) == tmp_path / "anywhere"
    assert resolve_within_roots(Path("/"), roots) == Path("/").resolve()


def test_dotdot_escape_is_rejected(root: Path):
    with pytest.raises(WorkspaceNotAllowedError):
        resolve_within_roots(root / ".." / ".." / "..", (root,))


def test_dotdot_that_stays_inside_is_allowed(root: Path):
    assert resolve_within_roots(root / "a" / ".." / "b", (root,)) == root / "b"


def test_dotdot_through_missing_directory_cannot_escape(root: Path):
    with pytest.raises(WorkspaceNotAllowedError):
        resolve_within_roots(root / "missing" / ".." / ".." / "other", (root,))


def test_sibling_with_root_as_string_prefix_is_rejected(tmp_path: Path):
    work = tmp_path / "work"
    workshop = tmp_path / "workshop"
    work.mkdir()
    workshop.mkdir()
    with pytest.raises(WorkspaceNotAllowedError):
        resolve_within_roots(workshop, (work,))
    assert not is_within_roots(tmp_path / "work-evil", (work,))


def test_symlink_inside_root_pointing_outside_is_rejected(root: Path, tmp_path: Path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside)
    with pytest.raises(WorkspaceNotAllowedError):
        resolve_within_roots(root / "link", (root,))
    with pytest.raises(WorkspaceNotAllowedError):
        resolve_within_roots(root / "link" / "new-child", (root,))


def test_symlink_inside_root_pointing_inside_is_allowed(root: Path):
    (root / "real").mkdir()
    (root / "alias").symlink_to(root / "real")
    assert resolve_within_roots(root / "alias", (root,)) == root / "real"


def test_symlinked_root_is_resolved(root: Path, tmp_path: Path):
    alias = tmp_path / "alias"
    alias.symlink_to(root)
    roots = resolve_roots([alias])
    assert roots == (root,)
    assert resolve_within_roots(alias / "proj", roots) == root / "proj"


def test_non_existent_root_is_usable(tmp_path: Path):
    roots = resolve_roots([tmp_path / "later"])
    assert resolve_within_roots(tmp_path / "later" / "proj", roots) == tmp_path / "later" / "proj"
    with pytest.raises(WorkspaceNotAllowedError):
        resolve_within_roots(tmp_path / "elsewhere", roots)


def test_any_of_several_roots_allows(tmp_path: Path):
    first = tmp_path / "a"
    second = tmp_path / "b"
    assert resolve_within_roots(second / "x", (first, second)) == second / "x"


def test_tilde_is_expanded(monkeypatch: pytest.MonkeyPatch, root: Path, tmp_path: Path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert resolve_roots(["~/work"]) == (root,)
    assert resolve_within_roots(Path("~/work/proj"), (root,)) == root / "proj"
    with pytest.raises(WorkspaceNotAllowedError):
        resolve_within_roots(Path("~"), (root,))


def test_relative_path_resolves_against_cwd(monkeypatch: pytest.MonkeyPatch, root: Path):
    monkeypatch.chdir(root)
    assert resolve_within_roots(Path("proj"), (root,)) == root / "proj"
    with pytest.raises(WorkspaceNotAllowedError):
        resolve_within_roots(Path(".."), (root,))


def test_error_lists_roots_but_not_symlink_target(root: Path, tmp_path: Path):
    secret = tmp_path / "secret-target"
    secret.mkdir()
    (root / "link").symlink_to(secret)
    with pytest.raises(WorkspaceNotAllowedError) as exc_info:
        resolve_within_roots(root / "link", (root,))
    message = str(exc_info.value)
    assert f"`{root}`" in message
    assert "secret-target" not in message
    assert str(root / "link") in message


def test_error_is_a_value_error(root: Path):
    with pytest.raises(ValueError, match="allowed workspace roots"):
        resolve_within_roots(Path("/"), (root,))


def test_split_roots_uses_pathsep_and_drops_blanks():
    raw = os.pathsep.join(["/a", " ", "", " /b "])
    assert split_roots(raw) == ["/a", "/b"]
    assert split_roots("") == []


def test_join_roots_round_trips(root: Path):
    assert split_roots(join_roots((root, Path("/tmp/x")))) == [str(root), "/tmp/x"]
