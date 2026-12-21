"""
Request-ID plumbing: a pure-ASGI middleware that assigns every HTTP
request an id (incoming X-Request-ID header or a fresh short uuid),
stashes it in a ContextVar, and echoes it back as a response header —
plus a logging.Filter so every log line can include the id.
"""

import contextvars
import logging
import uuid

from starlette.datastructures import Headers, MutableHeaders

REQUEST_ID_HEADER = "X-Request-ID"

_request_id_var: contextvars.ContextVar = contextvars.ContextVar(
    "request_id", default="-")


def get_request_id() -> str:
    """The current request's id, or "-" outside a request."""
    return _request_id_var.get()


class RequestIDMiddleware:
    """
    Pure ASGI middleware (not BaseHTTPMiddleware) so the ContextVar is set
    in the same task context the rest of the request runs in.

    The ContextVar is deliberately NOT reset on the way out: the catch-all
    500 handler lives in Starlette's outermost ServerErrorMiddleware and
    runs after this middleware unwinds, and it still needs the id. Each
    request runs in its own asyncio task context, so nothing leaks between
    requests.

    NOTE: ServerErrorMiddleware sends the catch-all 500 response with the
    raw ASGI send, bypassing send_with_request_id entirely, so that handler
    must attach the X-Request-ID header itself (see app.main). The append
    below is therefore skipped when the header is already present, so no
    response ever carries it twice.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = Headers(scope=scope).get(REQUEST_ID_HEADER)
        request_id = incoming or uuid.uuid4().hex[:12]
        _request_id_var.set(request_id)

        async def send_with_request_id(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if REQUEST_ID_HEADER not in headers:
                    headers.append(REQUEST_ID_HEADER, request_id)
            await send(message)

        await self.app(scope, receive, send_with_request_id)


class RequestIDLogFilter(logging.Filter):
    """Adds .request_id to every record so formatters can reference it."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = _request_id_var.get()
        return True
