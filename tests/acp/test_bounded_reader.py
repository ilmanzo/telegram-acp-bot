import asyncio

import pytest

from telegram_acp_bot.acp.bounded_reader import BoundedLineReader

pytestmark = pytest.mark.asyncio

LIMIT = 16


def make_reader(
    *chunks: bytes, eof: bool = True, inner_limit: int = LIMIT
) -> tuple[asyncio.StreamReader, BoundedLineReader]:
    inner = asyncio.StreamReader(limit=inner_limit)
    for chunk in chunks:
        inner.feed_data(chunk)
    if eof:
        inner.feed_eof()
    return inner, BoundedLineReader(inner, LIMIT)


async def test_returns_lines_within_limit():
    _, reader = make_reader(b"one\ntwo\n")

    assert await reader.readline() == b"one\n"
    assert await reader.readuntil(b"\n") == b"two\n"
    assert not reader.overflowed


async def test_accepts_line_of_exactly_limit_bytes():
    _, reader = make_reader(b"x" * LIMIT + b"\n")

    assert await reader.readline() == b"x" * LIMIT + b"\n"
    assert not reader.overflowed


async def test_oversize_line_with_separator_raises_and_flags_overflow():
    _, reader = make_reader(b"x" * (LIMIT + 1) + b"\nafter\n")

    with pytest.raises(ValueError, match="stdio limit"):
        await reader.readline()
    assert reader.overflowed


async def test_oversize_line_without_separator_raises_and_flags_overflow():
    _, reader = make_reader(b"x" * (LIMIT * 4), eof=False)

    with pytest.raises(ValueError, match="stdio limit"):
        await reader.readuntil(b"\n")
    assert reader.overflowed


async def test_cap_is_enforced_even_if_inner_limit_is_larger():
    _, reader = make_reader(b"x" * (LIMIT + 1) + b"\n", inner_limit=1024)

    with pytest.raises(ValueError, match="stdio limit"):
        await reader.readline()
    assert reader.overflowed


async def test_stays_failed_after_overflow(caplog):
    _, reader = make_reader(b"x" * (LIMIT + 1) + b"\nsmall\n")
    with pytest.raises(ValueError, match="stdio limit"):
        await reader.readline()

    with pytest.raises(ValueError, match="stdio limit"):
        await reader.readline()
    assert caplog.text.count("exceeded the stdio limit") == 1


async def test_delegates_other_reads_to_wrapped_reader():
    inner, reader = make_reader(b"abcdef")

    assert await reader.readexactly(2) == b"ab"
    assert await reader.read(2) == b"cd"
    assert not reader.at_eof()
    assert await reader.read() == b"ef"
    assert reader.at_eof()
    assert inner.at_eof()


async def test_real_eof_is_not_an_overflow():
    _, reader = make_reader(b"partial")

    assert await reader.readline() == b"partial"
    assert await reader.readline() == b""
    assert not reader.overflowed
