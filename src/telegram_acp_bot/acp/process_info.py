"""Best-effort runtime facts about a process, read from `/proc` (Linux only)."""

from __future__ import annotations

from pathlib import Path

_PROC_ROOT = Path("/proc")
_KIB = 1024


def read_rss_bytes(pid: int | None) -> int | None:
    """Return the resident set size of `pid` in bytes, or `None` when it cannot be determined.

    Reads `VmRSS` of `/proc/<pid>/status`. Platforms without procfs, a vanished process and kernel
    threads (no `VmRSS` line) all yield `None`. Only the process itself is measured, not its children.
    """
    if pid is None:
        return None
    try:
        status = (_PROC_ROOT / str(pid) / "status").read_text(encoding="ascii", errors="replace")
    except OSError:
        return None
    for line in status.splitlines():
        if not line.startswith("VmRSS:"):
            continue
        fields = line.split()
        if len(fields) >= 2 and fields[1].isdecimal():  # noqa: PLR2004
            return int(fields[1]) * _KIB
    return None
