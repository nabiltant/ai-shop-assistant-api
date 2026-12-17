"""Shared httpx clients (one connection pool per upstream), created lazily, closed on shutdown."""

import httpx

_clients: dict[str, httpx.AsyncClient] = {}


def client(name: str, **kwargs) -> httpx.AsyncClient:
    c = _clients.get(name)
    if c is None or c.is_closed:
        kwargs.setdefault("timeout", httpx.Timeout(30.0, connect=5.0))
        kwargs.setdefault("limits", httpx.Limits(max_connections=100, max_keepalive_connections=20))
        # retries cover connection setup only (DNS blips, refused connects), never a sent request
        kwargs.setdefault("transport", httpx.AsyncHTTPTransport(retries=3, limits=kwargs["limits"]))
        c = httpx.AsyncClient(**kwargs)
        _clients[name] = c
    return c


async def close_all() -> None:
    for c in list(_clients.values()):
        await c.aclose()
    _clients.clear()
