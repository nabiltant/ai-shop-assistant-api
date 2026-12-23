"""Values that go into a Hermes prompt or into a command Hermes is told to run.

Hermes has a terminal, so a link from a phone, a search text or a learned name must never be able to end the
command it is put in, nor start a new line in the prompt."""

import re
import shlex
import unicodedata
from urllib.parse import quote, urlsplit

# characters a shell acts on. `&`, `?`, `=` and `%` are part of normal links: they stay, the command quoting covers them
_SHELL = re.compile(r"""[\s"'`$;|<>(){}!*^]""")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,99}")
_BAD_HOST = re.compile(r"[^\w.\-:\[\]]")


def _hidden(ch: str) -> bool:
    """Control, format (zero width, text direction), surrogate, line and paragraph separator characters."""
    return unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Zl", "Zp")


def one_line(value: object, limit: int = 300) -> str:
    """The value as one plain line: hidden characters and line breaks become spaces."""
    text = "".join(" " if _hidden(ch) else ch for ch in str(value if value is not None else ""))
    return " ".join(text.split())[:limit]


def safe_url(url: object) -> str | None:
    """The link with shell characters percent-encoded (same page), or None when it must be refused: hidden characters,
    a backslash, a strange host, not http(s)."""
    if not isinstance(url, str) or "\\" in url or any(_hidden(ch) for ch in url):
        return None
    url = url.strip()
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or _BAD_HOST.search(parts.netloc):
            return None
    except ValueError:
        return None
    return _SHELL.sub(lambda m: "".join(f"%{b:02X}" for b in m[0].encode()) if m[0] in "'()*!" else quote(m[0]), url)


def call_command(cli: object, site: object, operation: object, arg: object, value: object, max_tier: object) -> str:
    """`<cli> call <site> <operation> <arg>=<value> --max-tier <n>` with every value quoted for the shell.
    `cli` is our own command prefix from the install step (several words). ValueError when a part is unusable."""
    cli, value = str(cli or "api-anything"), str(value)
    names = [str(x or "") for x in (site, operation, arg)]
    if any(_hidden(ch) for ch in cli + value) or not all(_NAME.fullmatch(n) for n in names):
        raise ValueError("unsafe value for a command")
    return (f"{cli} call {shlex.quote(names[0])} {shlex.quote(names[1])} {shlex.quote(f'{names[2]}={value}')} "
            f"--max-tier {int(max_tier or 2)}")
