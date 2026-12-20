"""Tests for MCP attachment delivery tools."""

from __future__ import annotations

import base64
import os
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from telegram_acp_bot.mcp.state import CHANNEL_WORKSPACE_ROOTS_ENV
from telegram_acp_bot.mcp.tools.attachments import MAX_ATTACHMENT_BYTES
from tests.mcp.support import STATE_FILE_ENV, TOKEN_ENV, mcp_channel, save_last_session_id, save_session_chat_map


@pytest.mark.asyncio
async def test_send_attachment_from_path_as_photo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker):
    state_file = tmp_path / "state.json"
    image_file = tmp_path / "webcam.jpg"
    image_file.write_bytes(b"jpeg")
    save_session_chat_map(state_file, {"s1": 123})
    monkeypatch.setenv(TOKEN_ENV, "TOKEN")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))
    monkeypatch.setenv(mcp_channel.ALLOW_PATH_ENV, "1")
    monkeypatch.setenv(CHANNEL_WORKSPACE_ROOTS_ENV, str(tmp_path))
    bot = mocker.AsyncMock()
    mocker.patch("telegram_acp_bot.mcp.tools.attachments.Bot", return_value=bot)

    result = await mcp_channel.telegram_send_attachment(path=str(image_file))

    assert result["ok"] is True
    assert result["delivered_as"] == "photo"
    assert result["session_id"] == "s1"
    bot.send_photo.assert_awaited_once()
    bot.send_document.assert_not_called()


@pytest.mark.asyncio
async def test_send_attachment_from_base64_as_document(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker):
    state_file = tmp_path / "state.json"
    save_session_chat_map(state_file, {"s1": 123})
    save_last_session_id(state_file, "s1")
    monkeypatch.setenv(TOKEN_ENV, "TOKEN")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))
    bot = mocker.AsyncMock()
    mocker.patch("telegram_acp_bot.mcp.tools.attachments.Bot", return_value=bot)

    result = await mcp_channel.telegram_send_attachment(
        session_id="s1",
        data_base64=base64.b64encode(b"payload").decode("ascii"),
        name="artifact.bin",
    )

    assert result["ok"] is True
    assert result["delivered_as"] == "document"
    bot.send_document.assert_awaited_once()
    bot.send_photo.assert_not_called()


@pytest.mark.asyncio
async def test_send_attachment_infers_last_active_session_when_multiple(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker
):
    expected_chat_id = 456
    state_file = tmp_path / "state.json"
    save_session_chat_map(state_file, {"s1": 123, "s2": expected_chat_id})
    save_last_session_id(state_file, "s2")
    monkeypatch.setenv(TOKEN_ENV, "TOKEN")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))
    bot = mocker.AsyncMock()
    mocker.patch("telegram_acp_bot.mcp.tools.attachments.Bot", return_value=bot)

    result = await mcp_channel.telegram_send_attachment(
        data_base64=base64.b64encode(b"payload").decode("ascii"),
        name="artifact.bin",
    )

    assert result["ok"] is True
    assert result["session_id"] == "s2"
    assert result["chat_id"] == expected_chat_id
    bot.send_document.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_attachment_rejects_missing_session_mapping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state_file = tmp_path / "state.json"
    save_session_chat_map(state_file, {})
    monkeypatch.setenv(TOKEN_ENV, "TOKEN")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))
    monkeypatch.setenv(mcp_channel.ALLOW_PATH_ENV, "1")

    result = await mcp_channel.telegram_send_attachment(session_id="unknown", path=str(tmp_path / "x.jpg"))
    assert result["ok"] is False
    assert "unknown session_id" in cast(str, result["error"])


@pytest.mark.asyncio
async def test_send_attachment_rejects_invalid_base64_payload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state_file = tmp_path / "state.json"
    save_session_chat_map(state_file, {"s1": 123})
    monkeypatch.setenv(TOKEN_ENV, "TOKEN")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))

    result = await mcp_channel.telegram_send_attachment(session_id="s1", data_base64="***not-base64***")

    assert result["ok"] is False
    assert result["error"] == "invalid base64 payload"


def test_load_attachment_bytes_rejects_missing_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(CHANNEL_WORKSPACE_ROOTS_ENV, str(tmp_path))
    result = mcp_channel._load_attachment_bytes(path=str(tmp_path / "missing.bin"), data_base64=None, name=None)
    assert isinstance(result, str)
    assert result.startswith("file not found:")


def test_load_attachment_bytes_requires_exactly_one_source():
    assert (
        mcp_channel._load_attachment_bytes(path=None, data_base64=None, name=None)
        == "provide exactly one of `path` or `data_base64`"
    )
    assert (
        mcp_channel._load_attachment_bytes(path="artifact.bin", data_base64="cGF5bG9hZA==", name=None)
        == "provide exactly one of `path` or `data_base64`"
    )


@pytest.mark.asyncio
async def test_send_attachment_rejects_path_when_not_enabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state_file = tmp_path / "state.json"
    save_session_chat_map(state_file, {"s1": 123})
    monkeypatch.setenv(TOKEN_ENV, "TOKEN")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))
    monkeypatch.delenv(mcp_channel.ALLOW_PATH_ENV, raising=False)

    result = await mcp_channel.telegram_send_attachment(session_id="s1", path=str(tmp_path / "x.jpg"))
    assert result["ok"] is False
    assert "`path` input is disabled by default" in cast(str, result["error"])


@pytest.mark.asyncio
async def test_send_attachment_uses_overridden_name_for_mime_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker
):
    state_file = tmp_path / "state.json"
    binary_file = tmp_path / "payload.bin"
    binary_file.write_bytes(b"jpeg")
    save_session_chat_map(state_file, {"s1": 123})
    monkeypatch.setenv(TOKEN_ENV, "TOKEN")
    monkeypatch.setenv(STATE_FILE_ENV, str(state_file))
    monkeypatch.setenv(mcp_channel.ALLOW_PATH_ENV, "1")
    monkeypatch.setenv(CHANNEL_WORKSPACE_ROOTS_ENV, str(tmp_path))
    bot = mocker.AsyncMock()
    mocker.patch("telegram_acp_bot.mcp.tools.attachments.Bot", return_value=bot)

    result = await mcp_channel.telegram_send_attachment(path=str(binary_file), name="forced.jpg")

    assert result["ok"] is True
    assert result["delivered_as"] == "photo"
    bot.send_photo.assert_awaited_once()


@pytest.fixture
def roots_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "work"
    root.mkdir()
    monkeypatch.setenv(CHANNEL_WORKSPACE_ROOTS_ENV, str(root))
    return root


def test_load_attachment_bytes_reads_file_inside_root(roots_dir: Path):
    target = roots_dir / "sub" / "a.txt"
    target.parent.mkdir()
    target.write_bytes(b"data")

    result = mcp_channel._load_attachment_bytes(path=str(target), data_base64=None, name=None)

    assert not isinstance(result, str)
    assert result.raw == b"data"


def test_load_attachment_bytes_rejects_file_outside_root(roots_dir: Path, tmp_path: Path):
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"s3cret")

    result = mcp_channel._load_attachment_bytes(path=str(secret), data_base64=None, name=None)

    assert isinstance(result, str)
    assert "outside the allowed workspace roots" in result


def test_load_attachment_bytes_outside_root_does_not_reveal_existence(roots_dir: Path, tmp_path: Path):
    existing = tmp_path / "exists.txt"
    existing.write_bytes(b"x")
    missing = tmp_path / "missing.txt"

    first = mcp_channel._load_attachment_bytes(path=str(existing), data_base64=None, name=None)
    second = mcp_channel._load_attachment_bytes(path=str(missing), data_base64=None, name=None)

    assert isinstance(first, str)
    assert isinstance(second, str)
    assert first.replace("exists.txt", "X") == second.replace("missing.txt", "X")


def test_load_attachment_bytes_rejects_dotdot_escape(roots_dir: Path, tmp_path: Path):
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"s3cret")

    result = mcp_channel._load_attachment_bytes(path=str(roots_dir / ".." / "secret.txt"), data_base64=None, name=None)

    assert isinstance(result, str)
    assert "outside the allowed workspace roots" in result


def test_load_attachment_bytes_rejects_symlink_escape(roots_dir: Path, tmp_path: Path):
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"s3cret")
    (roots_dir / "innocent.txt").symlink_to(secret)

    result = mcp_channel._load_attachment_bytes(path=str(roots_dir / "innocent.txt"), data_base64=None, name=None)

    assert isinstance(result, str)
    assert "outside the allowed workspace roots" in result


def test_load_attachment_bytes_rejects_sibling_with_root_prefix(roots_dir: Path, tmp_path: Path):
    sibling = tmp_path / "workshop"
    sibling.mkdir()
    (sibling / "a.txt").write_bytes(b"x")

    result = mcp_channel._load_attachment_bytes(path=str(sibling / "a.txt"), data_base64=None, name=None)

    assert isinstance(result, str)
    assert "outside the allowed workspace roots" in result


def test_load_attachment_bytes_accepts_any_of_several_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    first, second = tmp_path / "one", tmp_path / "two"
    first.mkdir()
    second.mkdir()
    (second / "a.txt").write_bytes(b"x")
    monkeypatch.setenv(CHANNEL_WORKSPACE_ROOTS_ENV, os.pathsep.join([str(first), str(second)]))

    result = mcp_channel._load_attachment_bytes(path=str(second / "a.txt"), data_base64=None, name=None)

    assert not isinstance(result, str)


@pytest.mark.parametrize("value", [None, "", " ", os.pathsep])
def test_load_attachment_bytes_fails_closed_without_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value):
    target = tmp_path / "a.txt"
    target.write_bytes(b"x")
    if value is None:
        monkeypatch.delenv(CHANNEL_WORKSPACE_ROOTS_ENV, raising=False)
    else:
        monkeypatch.setenv(CHANNEL_WORKSPACE_ROOTS_ENV, value)

    result = mcp_channel._load_attachment_bytes(path=str(target), data_base64=None, name=None)

    assert isinstance(result, str)
    assert CHANNEL_WORKSPACE_ROOTS_ENV in result


def test_load_attachment_bytes_filesystem_root_restores_unrestricted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    target = tmp_path / "a.txt"
    target.write_bytes(b"x")
    monkeypatch.setenv(CHANNEL_WORKSPACE_ROOTS_ENV, "/")

    assert not isinstance(mcp_channel._load_attachment_bytes(path=str(target), data_base64=None, name=None), str)


def test_load_attachment_bytes_rejects_file_over_size_cap(roots_dir: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("telegram_acp_bot.mcp.tools.attachments.MAX_ATTACHMENT_BYTES", 4)
    big = roots_dir / "big.bin"
    big.write_bytes(b"12345")
    exact = roots_dir / "exact.bin"
    exact.write_bytes(b"1234")

    result = mcp_channel._load_attachment_bytes(path=str(big), data_base64=None, name=None)
    ok = mcp_channel._load_attachment_bytes(path=str(exact), data_base64=None, name=None)

    assert isinstance(result, str)
    assert "too large" in result
    assert not isinstance(ok, str)


def test_load_attachment_bytes_size_check_does_not_read_the_file(roots_dir: Path, mocker):
    big = roots_dir / "big.bin"
    big.write_bytes(b"x" * 10)
    mocker.patch("telegram_acp_bot.mcp.tools.attachments.MAX_ATTACHMENT_BYTES", 4)
    read_bytes = mocker.spy(Path, "read_bytes")
    open_spy = mocker.spy(Path, "open")

    result = mcp_channel._load_attachment_bytes(path=str(big), data_base64=None, name=None)

    assert isinstance(result, str)
    read_bytes.assert_not_called()
    open_spy.assert_not_called()


def test_load_attachment_bytes_reports_file_growing_past_cap(roots_dir: Path, mocker):
    target = roots_dir / "grows.bin"
    target.write_bytes(b"123456789")
    mocker.patch("telegram_acp_bot.mcp.tools.attachments.MAX_ATTACHMENT_BYTES", 4)
    mocker.patch.object(Path, "stat", return_value=SimpleNamespace(st_size=1))

    result = mcp_channel._load_attachment_bytes(path=str(target), data_base64=None, name=None)

    assert isinstance(result, str)
    assert "too large" in result


def test_default_attachment_cap_is_telegram_upload_limit():
    assert MAX_ATTACHMENT_BYTES == 50 * 1024 * 1024
