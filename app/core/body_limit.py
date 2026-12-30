"""Refuses a too big request before the body is parsed and before the login is checked. Every endpoint gets the small
limit, a new one too. The exceptions: /v1/chat (photos come inside the JSON body; it also needs a login token, which is
checked later in app/deps.py) and SELF_LIMITED."""

import re

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api import device
from app.core.photo_search import MAX_BYTES, TOO_LARGE

# the photo as base64 (4 characters for 3 bytes) + a 2000 character message, written with JSON escapes at worst
MAX_BODY = (MAX_BYTES + 2) // 3 * 4 + 32_768
MAX_SMALL_BODY = 32_768  # a 2000 character text, written with JSON escapes at worst (12 bytes each), + the rest
# endpoints that check the login before they read one byte, and then stop at their own limit (app/api/device.py)
SELF_LIMITED = re.compile(r"/v1/device/jobs/[^/]+/result")


class BodyLimit:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in ("GET", "HEAD", "OPTIONS"):
            await self.app(scope, receive, send)
            return
        # the router also accepts a path with a newline at the end (%0A). A path that is not known gets the small limit
        path = scope["path"].rstrip("/\n") if scope["method"] == "POST" else ""
        headers = dict(scope["headers"])
        length = headers.get(b"content-length", b"")
        if SELF_LIMITED.fullmatch(path):
            await self._self_limited(scope, receive, send, int(length) if length.isdigit() else 0)
            return
        limit, detail = MAX_SMALL_BODY, "the request is too large"
        if path == "/v1/chat":
            limit, detail = MAX_BODY, TOO_LARGE
            scheme, _, token = headers.get(b"authorization", b"").partition(b" ")
            if scheme.lower() != b"bearer" or not token.strip():
                await JSONResponse(status_code=401, content={"detail": "missing bearer token"}, headers={
                    "WWW-Authenticate": "Bearer", "Connection": "close"})(scope, receive, send)
                return
        refused = JSONResponse(status_code=413, content={"detail": detail}, headers={"Connection": "close"})
        if length.isdigit() and int(length) > limit:
            await refused(scope, receive, send)
            return
        # the header can be missing (chunked body) or wrong: count what really comes in
        chunks: list[bytes] = []
        size = 0
        more = True
        while more:
            message = await receive()
            if message["type"] != "http.request":
                return  # the client went away
            chunks.append(message.get("body", b""))
            size += len(chunks[-1])
            if size > limit:
                await refused(scope, receive, send)
                return
            more = message.get("more_body", False)
        body: bytes | None = b"".join(chunks)
        chunks.clear()

        async def replay() -> Message:
            nonlocal body
            if body is None:
                return await receive()
            first, body = body, None
            return {"type": "http.request", "body": first, "more_body": False}

        await self.app(scope, replay, send)

    async def _self_limited(self, scope: Scope, receive: Receive, send: Send, length: int) -> None:
        """After an early answer (401: no login) the web server goes on reading the body, without an end. So the rest is
        read here and thrown away, up to the limit of the endpoint; a longer body closes the connection."""
        size = 0
        more = True

        async def counted() -> Message:
            nonlocal size, more
            message = await receive()
            size += len(message.get("body", b""))
            more = message.get("more_body", False)
            return message

        async def answer(message: Message) -> None:
            if message["type"] == "http.response.start":
                while more and max(size, length) <= device.MAX_BODY:
                    await counted()
                if more:
                    message = {**message, "headers": [*message.get("headers", []), (b"connection", b"close")]}
            await send(message)

        await self.app(scope, counted, answer)
