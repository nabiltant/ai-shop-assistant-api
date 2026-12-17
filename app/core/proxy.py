"""Rotating residential proxy URLs, per country and sticky per (search, provider)."""

import hashlib

from app.config import get_settings


def proxy_url(country: str | None, session_key: str) -> str | None:
    tpl = get_settings().proxy_url_template
    if not tpl:
        return None
    session = hashlib.sha1(session_key.encode()).hexdigest()[:12]
    return tpl.format(country=(country or "us").lower(), session=session)


def redact(url: str | None) -> str | None:
    """Hide credentials when a proxy URL must be logged or shown to an agent transcript."""
    if not url or "@" not in url:
        return url
    scheme, _, rest = url.partition("://")
    return f"{scheme}://***@{rest.split('@', 1)[1]}"
