"""Shared state helpers for Telegram MCP tools."""

from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import gettempdir, mkstemp

STATE_FILE_ENV = "ACP_TELEGRAM_CHANNEL_STATE_FILE"
TOKEN_ENV = "ACP_TELEGRAM_BOT_TOKEN"
CHANNEL_WORKSPACE_ROOTS_ENV = "ACP_TELEGRAM_CHANNEL_WORKSPACE_ROOTS"
STATE_FILE_MODE = 0o600


def default_state_file(*, pid: int) -> Path:
    """Return the default state file for a bot process."""

    return Path(gettempdir()) / f"telegram-acp-bot-mcp-state-{pid}.json"


def load_session_chat_map(path: Path) -> dict[str, int]:
    """Load `session_id -> chat_id` mapping from disk."""

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError:
        return {}
    sessions = raw.get("sessions")
    if not isinstance(sessions, dict):
        return {}

    return {key: value for key, value in sessions.items() if isinstance(key, str) and isinstance(value, int)}


def load_session_thread_map(path: Path) -> dict[str, int]:
    """Load `session_id -> message_thread_id` for sessions bound to a forum topic.

    Sessions of private chats, groups without topics and the General topic have no entry.
    State files written before topic support have no `threads` key and load as empty.
    """

    return _clean_int_map(_load_raw_state(path).get("threads"))


def load_prompt_message_id(path: Path, session_id: str) -> int | None:
    """Load the active Telegram prompt message id for an ACP session."""

    prompt_message_ids = _clean_int_map(_load_raw_state(path).get("prompt_message_ids"))
    value = prompt_message_ids.get(session_id)
    return value if isinstance(value, int) else None


def save_session_chat_map(path: Path, mapping: dict[str, int], threads: dict[str, int] | None = None) -> None:
    """Persist `session_id -> chat_id` mapping atomically.

    `threads` maps sessions to forum topics and is written in the same step as `mapping`, so a
    reader never sees a session without its topic. `None` keeps the stored topics of the
    sessions that remain in `mapping`.
    """

    path.parent.mkdir(parents=True, exist_ok=True)
    existing = _load_raw_state(path)
    stored_threads = _clean_int_map(existing.get("threads")) if threads is None else threads
    payload = _state_payload(existing, sessions=mapping)
    payload.pop("threads", None)
    kept_threads = {session_id: thread for session_id, thread in stored_threads.items() if session_id in mapping}
    if kept_threads:
        payload["threads"] = kept_threads
    _write_json_atomic(path, payload)


def load_last_session_id(path: Path) -> str | None:
    """Load the most recent session id used for prompt-side effects."""

    value = _load_raw_state(path).get("last_session_id")
    return value if isinstance(value, str) else None


def save_last_session_id(path: Path, session_id: str | None) -> None:
    """Persist the last active session id while keeping session mappings."""

    path.parent.mkdir(parents=True, exist_ok=True)
    payload = _state_payload(_load_raw_state(path))
    payload.pop("last_session_id", None)
    if session_id is not None:
        payload["last_session_id"] = session_id
    _write_json_atomic(path, payload)


def save_prompt_message_id(path: Path, session_id: str, message_id: int | None) -> None:
    """Persist or clear the active Telegram prompt message id for a session."""

    path.parent.mkdir(parents=True, exist_ok=True)
    existing = _load_raw_state(path)
    payload = _state_payload(existing)
    prompt_message_ids = _clean_int_map(existing.get("prompt_message_ids"))
    if message_id is None:
        prompt_message_ids.pop(session_id, None)
    else:
        prompt_message_ids[session_id] = message_id
    payload.pop("prompt_message_ids", None)
    if prompt_message_ids:
        payload["prompt_message_ids"] = prompt_message_ids
    _write_json_atomic(path, payload)


def save_quick_replies(path: Path, session_id: str, buttons: list[dict[str, str]]) -> None:
    """Persist pending follow-up suggestion buttons for an ACP session."""

    path.parent.mkdir(parents=True, exist_ok=True)
    existing = _load_raw_state(path)
    payload = _state_payload(existing)
    raw_qr = existing.get("quick_replies")
    quick_replies = dict(raw_qr) if isinstance(raw_qr, dict) else {}
    if buttons:
        quick_replies[session_id] = buttons
    else:
        quick_replies.pop(session_id, None)
    payload.pop("quick_replies", None)
    if quick_replies:
        payload["quick_replies"] = quick_replies
    _write_json_atomic(path, payload)


def load_and_clear_quick_replies(path: Path, session_id: str) -> list[dict[str, str]]:
    """Load and immediately clear pending follow-up buttons for a session."""

    existing = _load_raw_state(path)
    raw_qr = existing.get("quick_replies")
    if not isinstance(raw_qr, dict) or session_id not in raw_qr:
        return []
    buttons = raw_qr.get(session_id)
    if not isinstance(buttons, list):
        return []
    cleaned: list[dict[str, str]] = []
    for item in buttons:
        if isinstance(item, dict) and "text" in item:
            prompt = str(item.get("prompt", item["text"]))
            cleaned.append({"text": str(item["text"]), "prompt": prompt})
    save_quick_replies(path, session_id, [])
    return cleaned


def _state_payload(existing: dict[str, object], *, sessions: dict[str, int] | None = None) -> dict[str, object]:
    """Rebuild the state payload from `existing`, dropping anything malformed.

    `sessions` replaces the stored session mapping when given.
    """

    stored_sessions = existing.get("sessions")
    payload: dict[str, object] = {
        "sessions": sessions if sessions is not None else (stored_sessions if isinstance(stored_sessions, dict) else {})
    }
    if isinstance(existing.get("last_session_id"), str):
        payload["last_session_id"] = existing["last_session_id"]
    prompt_message_ids = _clean_int_map(existing.get("prompt_message_ids"))
    if prompt_message_ids:
        payload["prompt_message_ids"] = prompt_message_ids
    threads = _clean_int_map(existing.get("threads"))
    if threads:
        payload["threads"] = threads
    raw_qr = existing.get("quick_replies")
    if isinstance(raw_qr, dict) and raw_qr:
        payload["quick_replies"] = raw_qr
    return payload


def _write_json_atomic(path: Path, payload: dict[str, object]) -> None:
    fd, tmp_raw = mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_raw)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, STATE_FILE_MODE)
        os.replace(tmp, path)
        os.chmod(path, STATE_FILE_MODE)
    finally:
        if tmp.exists():
            tmp.unlink()


def _load_raw_state(path: Path) -> dict[str, object]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError:
        return {}
    return raw if isinstance(raw, dict) else {}


def _clean_int_map(raw: object) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    return {key: value for key, value in raw.items() if isinstance(key, str) and isinstance(value, int)}
