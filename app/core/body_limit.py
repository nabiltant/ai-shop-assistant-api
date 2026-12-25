"""Refuses a POST /v1/chat without a login token, or a too big one, before the body is read: photos come inside the JSON
body. The token itself is checked later (app/deps.py)."""

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.photo_search import MAX_BYTES, TOO_LARGE

# the photo as base64 (4 characters for 3 bytes) + a 2000 character message, written with JSON escapes at worst
MAX_BODY = (MAX_BYTES + 2) // 3 * 4 + 32_768


class ChatBodyLimit:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"].rstrip("/") != "/v1/chat":
            await self.app(scope, receive, send)
            return
        headers = dict(scope["headers"])
        scheme, _, token = headers.get(b"authorization", b"").partition(b" ")
        if scheme.lower() != b"bearer" or not token.strip():
            await JSONResponse(status_code=401, content={"detail": "missing bearer token"}, headers={
                "WWW-Authenticate": "Bearer", "Connection": "close"})(scope, receive, send)
            return
        refused = JSONResponse(status_code=413, content={"detail": TOO_LARGE}, headers={"Connection": "close"})
        length = headers.get(b"content-length", b"")
        if length.isdigit() and int(length) > MAX_BODY:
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
            if size > MAX_BODY:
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
