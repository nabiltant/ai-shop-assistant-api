"""Requests per minute (and support messages per day) per client address, for the endpoints that need no login.
The counters live in this process (one API process runs); with more replicas every replica counts for itself."""

import ipaddress
import time
from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import HTTPException, Request, status

from app.config import get_settings

SUPPORT_PER_MINUTE = 10  # every support message is saved, so the limit is much lower
SUPPORT_GUEST_PER_DAY = 5  # saved support messages per address without a login, in any 24 hours
DAY = 86_400
MAX_CLIENTS = 50_000  # more addresses than this in one minute (or day) share one counter

# https://www.cloudflare.com/ips/ (checked 2026-12-24)
_CLOUDFLARE = [ipaddress.ip_network(n) for n in (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22", "141.101.64.0/18", "108.162.192.0/18",
    "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
    "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22", "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32",
    "2405:b500::/32", "2405:8100::/32", "2a06:98c0::/29", "2c0f:f248::/32")]

_minute = -1
_counts: dict[str, int] = {}
_guest_sent: dict[str, list[float]] = {}  # address -> times of its support messages in the last 24 hours


def reset() -> None:
    global _minute
    _minute = -1
    _counts.clear()
    _guest_sent.clear()


def _ip(text: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        ip = ipaddress.ip_address((text or "").strip())
    except ValueError:
        return None
    return getattr(ip, "ipv4_mapped", None) or ip


def client_key(request: Request) -> str:
    """The address that counts as one client. The way in is Cloudflare -> Traefik -> this app:
    * X-Forwarded-For is read only when the direct peer is a private address (Traefik in the Docker network), and only
      its LAST entry, the one Traefik added itself. Everything before it can be written by the client.
    * CF-Connecting-IP is read only when that address belongs to Cloudflare, which always overwrites the header.
    IPv6 clients own a whole /64 network, so they are counted by it."""
    ip = _ip(request.client.host if request.client else None)
    if ip is None or ip.is_private:
        forwarded = ",".join(request.headers.getlist("x-forwarded-for")).rsplit(",", 1)[-1]
        ip = _ip(forwarded) or ip
    if ip is not None and any(ip in net for net in _CLOUDFLARE):
        ip = _ip(request.headers.get("cf-connecting-ip")) or ip
    if ip is None:
        return "unknown"
    return str(ipaddress.ip_network(f"{ip}/64", strict=False)) if ip.version == 6 else str(ip)


def _count(request: Request, limit: int, group: str = "") -> None:
    """429 when this client made more than `limit` requests in the current minute; every group counts for itself."""
    global _minute
    now = time.time()
    if int(now // 60) != _minute:
        _minute = int(now // 60)
        _counts.clear()
    key = group + client_key(request)
    if key not in _counts and len(_counts) >= MAX_CLIENTS:
        key = group + "others"
    _counts[key] = _counts.get(key, 0) + 1
    if _counts[key] > limit:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "too many requests, try again in a minute",
                            headers={"Retry-After": str(60 - int(now % 60))})


async def limit_public(request: Request) -> None:
    """Dependency: at most PUBLIC_RATE_PER_MINUTE requests per client."""
    _count(request, get_settings().public_rate_per_minute)


async def limit_support(request: Request) -> None:
    """Dependency: at most SUPPORT_PER_MINUTE requests per client, counted apart from the other public endpoints."""
    _count(request, SUPPORT_PER_MINUTE, "support:")


def daily_limit(retry_after: float) -> HTTPException:
    return HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "too many messages today, try again later",
                         headers={"Retry-After": str(max(1, int(retry_after)))})


@contextmanager
def guest_support_day(request: Request) -> Iterator[None]:
    """Takes one of the SUPPORT_GUEST_PER_DAY messages of this address (429 when none is left) and gives it back when
    the message is not saved."""
    now = time.time()
    for key, times in list(_guest_sent.items()):
        times[:] = [t for t in times if t > now - DAY]
        if not times:
            del _guest_sent[key]
    key = client_key(request)
    if key not in _guest_sent and len(_guest_sent) >= MAX_CLIENTS:
        key = "others"
    sent = _guest_sent.setdefault(key, [])
    if len(sent) >= SUPPORT_GUEST_PER_DAY:
        raise daily_limit(sent[0] + DAY - now)
    sent.append(now)
    try:
        yield
    except BaseException:
        sent.remove(now)
        raise
