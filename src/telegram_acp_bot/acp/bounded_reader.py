"""Line reader that enforces the ACP stdio size cap regardless of `agent-client-protocol` version."""

from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger(__name__)


class BoundedLineReader(asyncio.StreamReader):
    """Wrap an `asyncio.StreamReader` and cap the length of each line.

    `agent-client-protocol` handles an oversize line differently per release: 0.9.x rejects the
    pending requests with the `ValueError` raised by `StreamReader.readline`, 0.10.x closes the
    connection with a generic `ConnectionError`, and 0.11+ keeps buffering the line without any cap.
    This wrapper makes the cap uniform: a line longer than `limit` bytes sets {py:attr}`overflowed`
    and raises `ValueError` from the read, which every supported release treats as a fatal
    transport error. The caller then maps the failure to a dedicated error via `overflowed`.

    It subclasses `asyncio.StreamReader` because `agent-client-protocol` checks for that type, but
    holds no data of its own: every read is delegated to the wrapped reader.
    """

    def __init__(self, reader: asyncio.StreamReader, limit: int) -> None:
        super().__init__(limit=limit)
        self._reader = reader
        self._limit = limit
        self.overflowed = False

    async def read(self, n: int = -1) -> bytes:
        return await self._reader.read(n)

    async def readexactly(self, n: int) -> bytes:
        return await self._reader.readexactly(n)

    def at_eof(self) -> bool:
        return self._reader.at_eof()

    async def readuntil(self, separator: bytes = b"\n") -> bytes:  # ty: ignore[incompatible-method-override]
        if self.overflowed:
            raise self._overflow_error()
        try:
            line = await self._reader.readuntil(separator)
        except asyncio.LimitOverrunError:
            raise self._overflow_error() from None
        if len(line) - len(separator) > self._limit:
            raise self._overflow_error()
        return line

    async def readline(self) -> bytes:
        try:
            return await self.readuntil(b"\n")
        except asyncio.IncompleteReadError as exc:
            return exc.partial

    def _overflow_error(self) -> ValueError:
        if not self.overflowed:
            self.overflowed = True
            logger.warning("ACP agent output line exceeded the stdio limit of %s bytes", self._limit)
        return ValueError(f"ACP agent output line exceeds the stdio limit of {self._limit} bytes")
