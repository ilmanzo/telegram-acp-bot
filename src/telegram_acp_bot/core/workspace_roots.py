"""Workspace roots: the directories under which sessions and attachments are confined."""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path


class WorkspaceNotAllowedError(ValueError):
    """Raised when a path resolves outside every allowed workspace root.

    The message shows the path as the user wrote it (never its resolved target, which could
    reveal where a symlink points) and the allowed roots.
    """

    def __init__(self, path: Path, roots: Iterable[Path]) -> None:
        allowed = ", ".join(f"`{root}`" for root in roots)
        super().__init__(f"`{path}` is outside the allowed workspace roots: {allowed}")


def split_roots(raw: str) -> list[str]:
    """Split an `os.pathsep`-separated list of roots, dropping blank entries."""
    return [item.strip() for item in raw.split(os.pathsep) if item.strip()]


def join_roots(roots: Iterable[Path]) -> str:
    """Join *roots* into the `os.pathsep`-separated form read by {py:func}`split_roots`."""
    return os.pathsep.join(str(root) for root in roots)


def resolve_roots(roots: Iterable[str | Path]) -> tuple[Path, ...]:
    """Expand `~` and resolve symlinks and `..` of each root. Roots need not exist."""
    return tuple(Path(root).expanduser().resolve() for root in roots)


def is_within_roots(path: Path, roots: Iterable[Path]) -> bool:
    """Return whether *path*, once resolved, is a root or lives under one.

    *roots* must already be resolved (see {py:func}`resolve_roots`). The check is per path
    component, so `/workshop` is not under `/work`.
    """
    resolved = path.expanduser().resolve()
    return any(resolved.is_relative_to(root) for root in roots)


def resolve_within_roots(path: Path, roots: Iterable[Path]) -> Path:
    """Return *path* resolved (`~`, `..` and symlinks followed) if it is inside a root.

    Callers must use the returned path for any later filesystem work, so a directory is
    never created through an unresolved, possibly symlinked, spelling of the path.

    Raises {py:class}`WorkspaceNotAllowedError` otherwise.
    """
    roots = tuple(roots)
    resolved = path.expanduser().resolve()
    if not any(resolved.is_relative_to(root) for root in roots):
        raise WorkspaceNotAllowedError(path, roots)
    return resolved
