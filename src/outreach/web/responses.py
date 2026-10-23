"""Response bodies carry no detail: `{"ok": true}` or `{"ok": false}`."""

from __future__ import annotations

from starlette.responses import JSONResponse


def reply(status: int = 200) -> JSONResponse:
    return JSONResponse({"ok": status < 300}, status_code=status)
