"""Cheap product photos: GET the offer page like a browser and read the images it declares (0 LLM tokens).

Sources, in order: Amazon-style `hiRes`/`large` gallery JSON, AliExpress `imagePathList` / generic `"images": [...]`
arrays in page scripts, JSON-LD `image`, `og:image` / `twitter:image` / `link rel=image_src`. URLs are made
absolute https, AliExpress thumbnail suffixes (`.jpg_50x50.jpg`, `.jpg_220x220q75.jpg_.webp`) are stripped to
the full-size image, tiny thumbnails / icons are dropped (schemas.clean_images) and the list is deduped.

AliExpress item pages are tried as canonical `https://www.aliexpress.com/item/<id>.html`, the mobile
`https://m.aliexpress.com/item/<id>.html` and the stored URL (first one that yields images wins); `window.runParams`
/ `imageModule` / `"imagePathList"` / `"imageUrl"` are parsed. Bot-check / redirect pages are detected and logged
with the reason (status, final URL, size) instead of failing silently.

Used as the "page" step of the executor ladder for `images` tasks (before api-anything / Hermes) and by the
post-discover photo fill (orchestrator.SearchRun.fill_images). Never bypasses bot protection: a CAPTCHA page
simply yields no images.
"""

import asyncio
import html as html_mod
import json
import logging
import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import urljoin

import httpx

from app.config import get_settings
from app.core.executors.base import ExecResult, TaskSpec, Unavailable
from app.core.http import client
from app.core.proxy import proxy_url
from app.core.schemas import clean_images

log = logging.getLogger(__name__)

TIMEOUT_S = 8.0
MAX_BYTES = 4_000_000
LIMIT = 12
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0.0.0 Safari/537.36")
HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,fr;q=0.8,de;q=0.7",
    "Cache-Control": "no-cache",
}

_ATTR = re.compile(r"""(?<![a-zA-Z:_-])([a-zA-Z:_-]+)\s*=\s*("([^"]*)"|'([^']*)')""")
_OPEN = {t: re.compile(rf"<{t}\b", re.IGNORECASE) for t in ("meta", "link", "script")}
_SCRIPT_END = re.compile(r"</script", re.IGNORECASE)
MAX_TAG = 4000  # characters of one tag; a longer one is not a real meta / link tag
MAX_TAGS = 2000
_ARRAYS = re.compile(r""""(?:imagePathList|images|imageList|imageUrls|galleryImages|gallery|summImagePathList)"\s*:"""
                     r"""\s*\[([^\]]{0,30000})\]""")
_KV = re.compile(r""""(?:imageUrl|imgUrl|image_url|imageURL|mainImageUrl|bigImageUrl|originalImageUrl)"\s*:"""
                 r"""\s*"((?:https?:)?(?:\\?/){2}[^"\s]+)\"""")
_ALI_ID = re.compile(r"(?:/item/(?:[^/?#]*/)?|productId=|/i/)(\d{6,})")
_BOT_MARKERS = ("_____tmd_____", "/punish", "x5secdata", "x5step", "captcha", "slide to verify", "unusual traffic",
                "robot check", "verify you are human", "access denied", "type the characters")
_HIRES = re.compile(r""""(?:hiRes|large|mainUrl|zoomUrl|data-old-hires)"\s*:\s*"([^"]+)"|data-old-hires="([^"]+)\"""")
_QUOTED = re.compile(r""""((?:https?:)?(?:\\?/){2}[^"\s]+?)"|'((?:https?:)?//[^'\s]+?)'""")
_IMG_EXT = re.compile(r"\.(?:jpe?g|png|webp|avif)(?:[?_#]|$)", re.IGNORECASE)
# AliExpress CDN size suffix: ".../abc.jpg_50x50.jpg", ".../abc.jpg_220x220q75.jpg_.webp", ".../abc.png_.webp"
_ALI_SUFFIX = re.compile(r"(\.(?:jpe?g|png|webp))_[^/?#]*$", re.IGNORECASE)


def _unescape(u: str) -> str:
    u = html_mod.unescape(u.strip())
    return u.replace("\\/", "/").replace("\\u002F", "/").replace("\\u002f", "/").replace("\\u0026", "&")


def normalize(u: Any, base_url: str = "") -> str | None:
    if not isinstance(u, str) or not u.strip() or u.strip().startswith("data:"):
        return None
    u = _unescape(u)
    if u.startswith("//"):
        u = "https:" + u
    elif not u.startswith(("http://", "https://")):
        if not base_url:
            return None
        u = urljoin(base_url, u)
    if u.startswith("http://"):
        u = "https://" + u[len("http://"):]
    host = u.split("/", 3)[2].lower() if u.count("/") >= 2 else ""
    if "alicdn.com" in host or "aliexpress" in host:
        u = _ALI_SUFFIX.sub(r"\1", u)
    return u


def _ld_images(node: Any, out: list) -> None:
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "image" or (k == "contentUrl" and node.get("@type") == "ImageObject"):
                if isinstance(v, str):
                    out.append(v)
                elif isinstance(v, list):
                    for x in v:
                        out.append(x.get("url") or x.get("contentUrl") if isinstance(x, dict) else x)
                elif isinstance(v, dict):
                    out.append(v.get("url") or v.get("contentUrl"))
            elif isinstance(v, dict | list):
                _ld_images(v, out)
    elif isinstance(node, list):
        for x in node:
            _ld_images(x, out)


def iter_tags(page: str, name: str) -> Iterator[tuple[dict[str, str], int]]:
    """(attributes, end position) of every `<name ...>`. Linear time: the search goes on AFTER each tag and stops at
    the first tag that is never closed (a regex would try again from every `<meta` of a hostile page)."""
    pos = 0
    for _ in range(MAX_TAGS):
        m = _OPEN[name].search(page, pos)
        end = page.find(">", m.end()) if m else -1
        if end < 0:
            return
        pos = end + 1
        if end - m.end() <= MAX_TAG:
            yield {a.group(1).lower(): (a.group(3) if a.group(3) is not None else a.group(4))
                   for a in _ATTR.finditer(page, m.end(), end)}, pos


def ld_json_blocks(page: str) -> Iterator[str]:
    """The text of every `<script type="application/ld+json">`. Linear time, like `iter_tags`."""
    done = 0
    for attrs, start in iter_tags(page, "script"):
        if start < done or (attrs.get("type") or "").strip().lower() != "application/ld+json":
            continue
        end = _SCRIPT_END.search(page, start)
        if not end:
            return
        done = end.end()
        yield page[start:end.start()]


def meta_values(page: str) -> list[tuple[str, str]]:
    """(property / name / itemprop, content) of every meta tag, in page order."""
    return [((a.get("property") or a.get("name") or a.get("itemprop") or "").lower(), a["content"])
            for a, _ in iter_tags(page, "meta") if a.get("content")]


def _meta_images(page: str) -> list[str]:
    out = []
    for key, content in meta_values(page):
        if key in ("og:image", "og:image:secure_url", "og:image:url", "twitter:image", "twitter:image:src",
                   "image"):
            out.append(content)
    out += [a["href"] for a, _ in iter_tags(page, "link") if (a.get("rel") or "").lower() == "image_src"
            and a.get("href")]
    return out


def extract_images(page: str, base_url: str = "", limit: int = LIMIT) -> list[str]:
    """All product images a page declares, best first, normalized and deduped."""
    raw: list = []
    for m in _HIRES.finditer(page):
        raw.append(m.group(1) or m.group(2))
    for m in _ARRAYS.finditer(page):
        for q in _QUOTED.finditer(m.group(1)):
            u = q.group(1) or q.group(2)
            if _IMG_EXT.search(u) or "alicdn" in u or "/images/" in u:
                raw.append(u)
    for m in _KV.finditer(page):
        u = m.group(1)
        if _IMG_EXT.search(u) or "alicdn" in u:
            raw.append(u)
    for block in ld_json_blocks(page):
        try:
            _ld_images(json.loads(block.strip()), raw)
        except (ValueError, RecursionError):
            continue
    meta = _meta_images(page)
    # the declared main image first, then the gallery
    ordered = raw + meta if "aliexpress." in base_url else meta[:1] + raw + meta[1:]  # AliExpress shares its logo
    urls = [n for u in ordered if (n := normalize(u, base_url))]
    return clean_images(urls, limit=limit)


def enabled() -> bool:
    s = get_settings()
    return s.images_direct_fetch and s.hermes_mode != "mock"  # mock mode never touches real sites


def candidate_urls(url: str) -> list[str]:
    """Pages worth trying for one offer: AliExpress items as canonical + mobile + stored URL, others as stored."""
    out = [url]
    host = url.split("/", 3)[2].lower() if url.count("/") >= 2 else ""
    if "aliexpress" in host:
        m = _ALI_ID.search(url)
        if m:
            out = [f"https://www.aliexpress.com/item/{m.group(1)}.html",
                   f"https://m.aliexpress.com/item/{m.group(1)}.html", url]
    return list(dict.fromkeys(out))


def bot_check(page: str, final_url: str = "") -> str | None:
    """Why this page is a bot-check / redirect wall instead of a product page (None when it looks fine)."""
    probe = (final_url + " " + page[:6000]).lower()
    for marker in _BOT_MARKERS:
        if marker in probe:
            return marker
    return None


async def _get(url: str, *, country: str | None, session_key: str) -> httpx.Response:
    proxy = proxy_url(country, session_key or url)
    if proxy:
        async with httpx.AsyncClient(proxy=proxy, headers=HEADERS, follow_redirects=True,
                                     timeout=httpx.Timeout(TIMEOUT_S, connect=4.0)) as c:
            return await c.get(url)
    c = client("pages", headers=HEADERS, follow_redirects=True, timeout=httpx.Timeout(TIMEOUT_S, connect=4.0))
    return await c.get(url)


async def fetch_html(url: str, *, country: str | None = None, session_key: str = "") -> str:
    r = await _get(url, country=country, session_key=session_key)
    if r.status_code >= 400:
        raise Unavailable(f"page {r.status_code}")
    return r.text[:MAX_BYTES]


async def fetch_images(url: str, *, country: str | None = None, session_key: str = "") -> list[str]:
    """Images of one offer (AliExpress: canonical / mobile / stored URL, first with images wins); [] on any
    error (never raises). Every miss is logged with its reason."""
    if not url or not url.startswith(("http://", "https://")):
        return []
    for u in candidate_urls(url):
        try:
            r = await _get(u, country=country, session_key=session_key)
        except httpx.HTTPError as e:
            log.info("page images: %s failed: %s", u[:120], type(e).__name__)
            continue
        if r.status_code >= 400:
            log.info("page images: %s -> HTTP %s", u[:120], r.status_code)
            continue
        page, final = r.text[:MAX_BYTES], str(r.url)
        reason = bot_check(page, final)
        if reason in _BOT_MARKERS[:3]:  # redirected to a punish / captcha wall: its og:image is a logo
            log.info("page images: %s -> bot check (%s), final %s", u[:120], reason, final[:100])
            continue
        images = await asyncio.to_thread(extract_images, page, final)  # CPU-bound: off the event loop
        if images:
            return images
        log.info("page images: %s -> no images (%s, %d bytes, final %s)", u[:120],
                 f"bot check: {reason}" if reason else "no image data", len(page), final[:100])
    return []


async def run(spec: TaskSpec) -> ExecResult:
    if spec.task_type != "images" or not spec.url or spec.context.get("skip_page") or not enabled():
        raise Unavailable("page fetch not applicable")
    images = await fetch_images(spec.url, country=spec.country, session_key=spec.session_key)
    if not images:
        raise Unavailable("no images on the page")
    # agent_tasks.executor only allows cache | api_anything | hermes: a plain page fetch is recorded as the
    # 0-token fast path (api_anything, tier 1)
    return ExecResult(data={"images": images}, executor="api_anything", tier=1,
                      used_proxy=bool(get_settings().proxy_url_template))
