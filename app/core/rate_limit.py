"""Requests per minute per client address, for the endpoints that need no login. The counters live in this process (the
stack runs one API process); with more replicas every replica counts for itself."""

import ipaddress
import time

from fastapi import HTTPException, Request, status

from app.config import get_settings

MAX_CLIENTS = 50_000  # more addresses than this in one minute share one counter

# https://www.cloudflare.com/ips/ (checked 2026-12-24)
_CLOUDFLARE = [ipaddress.ip_network(n) for n in (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22", "141.101.64.0/18", "108.162.192.0/18",
    "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
    "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22", "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32",
    "2405:b500::/32", "2405:8100::/32", "2a06:98c0::/29", "2c0f:f248::/32")]

_minute = -1
_counts: dict[str, int] = {}


def reset() -> None:
    global _minute
    _minute = -1
    _counts.clear()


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


async def limit_public(request: Request) -> None:
    """Dependency: 429 when this client made more than PUBLIC_RATE_PER_MINUTE requests in the current minute."""
    global _minute
    now = time.time()
    if int(now // 60) != _minute:
        _minute = int(now // 60)
        _counts.clear()
    key = client_key(request)
    if key not in _counts and len(_counts) >= MAX_CLIENTS:
        key = "others"
    _counts[key] = _counts.get(key, 0) + 1
    if _counts[key] > get_settings().public_rate_per_minute:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "too many requests, try again in a minute",
                            headers={"Retry-After": str(60 - int(now % 60))})
