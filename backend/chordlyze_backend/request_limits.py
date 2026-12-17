"""Bound request bodies before anything parses them.

Starlette spools multipart files to disk and FastAPI parses the form before
it resolves the caller, so the per-file checks inside the upload endpoints
ran only after an anonymous client had written its whole body. This runs
first: a recording upload is verified with Spotify before a byte is read,
and every body is cut off at its route's limit.
"""
from __future__ import annotations

import re

import anyio.to_thread
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from . import auth

MEGABYTE = 1024 * 1024
# Charts, lyrics and worker publications are JSON well under this.
DEFAULT_LIMIT = 8 * MEGABYTE
# Each endpoint's own per-file limit plus room for the multipart framing and
# form fields: one 64 MB take, or three 8 MB listening samples.
UPLOAD_LIMITS = (
    (re.compile(r"^/practice_take$"), 65 * MEGABYTE),
    (re.compile(r"^/library/[^/]+/synchronize$"), 25 * MEGABYTE),
)


class RequestLimits:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in ("POST", "PUT", "PATCH", "DELETE"):
            await self.app(scope, receive, send)
            return
        upload_limit = next((limit for route, limit in UPLOAD_LIMITS if route.match(scope["path"])), None)
        limit = upload_limit or DEFAULT_LIMIT
        headers = Headers(scope=scope)
        try:
            if upload_limit is not None:
                await anyio.to_thread.run_sync(auth.current_user, headers.get("authorization"))
            declared = headers.get("content-length")
            if declared is not None and declared.isdigit() and int(declared) > limit:
                raise _too_large(limit)
        except HTTPException as exc:
            await JSONResponse({"detail": exc.detail}, status_code=exc.status_code)(scope, receive, send)
            return
        received = 0

        async def limited_receive():
            # A body sent without a length, or longer than it declared.
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise _too_large(limit)
            return message

        await self.app(scope, limited_receive, send)


def _too_large(limit: int) -> HTTPException:
    return HTTPException(413, f"request exceeds {limit // MEGABYTE} MB")
