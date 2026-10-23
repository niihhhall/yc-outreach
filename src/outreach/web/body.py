"""Bounded request body reads: a declared or streamed size over the limit is a 413."""

from __future__ import annotations

from starlette.requests import Request


class PayloadTooLargeError(Exception):
    """The body is over the route's limit (answered 413, no detail)."""


async def read_limited_body(request: Request, limit: int) -> bytes:
    """The raw body, at most `limit` bytes. A Content-Length over the limit is refused
    before anything is read; a chunked body is counted while it streams."""
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > limit:
                raise PayloadTooLargeError
        except ValueError:
            raise PayloadTooLargeError from None  # unparseable length: refuse, never guess
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise PayloadTooLargeError
        chunks.append(chunk)
    return b"".join(chunks)
