"""Step 2 of the ladder: call a learned api-anything operation over its local REST server (0 LLM tokens).

Server: `npx -y api-anything serve --port 8787` (Bearer token from API_ANYTHING_TOKEN / ~/.api-anything/serve-token).
Route:  POST /v1/call/{site}/{op}  body {"args": {...}, "maxTier": 1-3, "maxAgeMs": n}
Reply:  {"ok": true, "data": ...}
        | {"ok": false, "class": "pending", "job": id}
        | {"ok": false, "class": "...", "next": ...}

provider_operations.operation is the op name, optionally "op:argname" when the op's input isn't
called `query` (discover) or `url` (everything else), e.g. "search:keywords".
"""

import asyncio
import logging
import re
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlparse

from app.config import get_settings
from app.core.executors.base import Blocked, ExecResult, TaskSpec, Unavailable
from app.core.http import client
from app.db.postgrest import db, eq

log = logging.getLogger(__name__)

_ops_cache: dict[tuple[str, str], tuple[float, dict | None]] = {}
_consecutive_failures: dict[str, int] = {}
_OPS_TTL_S = 60
_BREAK_AFTER = 3

# Common key aliases seen across sites -> our normalized keys
_ALIASES = {
    "title": ("title", "name", "productName", "product_title", "heading"),
    "url": ("url", "link", "href", "productUrl", "product_url", "permalink"),
    "price": ("price", "currentPrice", "current_price", "salePrice", "sale_price", "amount", "priceValue"),
    "original_price": ("original_price", "originalPrice", "listPrice", "list_price", "wasPrice", "rrp"),
    "currency": ("currency", "currencyCode", "priceCurrency"),
    "image": ("image", "imageUrl", "image_url", "img", "img_url", "imgUrl", "mainImage", "main_image",
              "primaryImage", "picture", "photo", "thumbnail", "thumbnailUrl", "thumbnail_url", "thumb", "src"),
    "images": ("images", "gallery", "imageUrls", "image_urls", "imageList", "image_list", "pictures", "photos",
               "media", "additionalImages", "additional_images", "hiResImages", "galleryImages", "thumbnails"),
    "rating": ("rating", "stars", "averageRating", "ratingValue", "score"),
    "review_count": ("review_count", "reviewCount", "reviews", "ratingCount", "numReviews"),
    "in_stock": ("in_stock", "inStock", "available", "availability", "isAvailable"),
    "shipping_cost": ("shipping_cost", "shipping", "shippingCost", "deliveryCost"),
    "delivery_eta": ("delivery_eta", "delivery", "deliveryTime", "eta", "shippingTime"),
    "seller": ("seller", "merchant", "soldBy", "vendor"),
    "brand": ("brand", "manufacturer", "make"),
    "model": ("model", "modelNumber", "mpn"),
    "gtin": ("gtin", "ean", "upc", "gtin13", "gtin12"),
    "specs": ("specs", "specifications", "attributes", "features", "techSpecs"),
    "description": ("description", "summary", "about"),
}


def _pick(rec: dict, key: str) -> Any:
    for alias in _ALIASES.get(key, (key,)):
        if alias in rec and rec[alias] not in (None, ""):
            return rec[alias]
    return None


def _norm_record(rec: dict, keys: tuple[str, ...]) -> dict:
    return {k: _pick(rec, k) for k in keys}  # type coercion (prices, counts, stock...) happens in the schemas


def _records(data: Any) -> list[dict]:
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    if isinstance(data, dict):
        for k in ("items", "results", "products", "data", "records"):
            if isinstance(data.get(k), list):
                return [r for r in data[k] if isinstance(r, dict)]
        return [data]
    return []


# For ops that return an id instead of a link: (domain contains, id field, product URL pattern)
_ID_URLS = [
    ("amazon.", "asin", "https://www.{domain}/dp/{id}"),
    ("aliexpress.", "productId", "https://www.aliexpress.com/item/{id}.html"),
    ("aliexpress.", "id", "https://www.aliexpress.com/item/{id}.html"),
    ("", "asin", "https://www.{domain}/dp/{id}"),
]
_ASIN = re.compile(r"/(?:dp|gp/product|gp/aw/d)/([A-Z0-9]{10})")


def _absolute(url: Any, domain: str | None) -> Any:
    if isinstance(url, str) and url.startswith("//"):
        return "https:" + url
    if isinstance(url, str) and url.startswith("/") and domain:
        return f"https://www.{domain.removeprefix('www.')}{url}"
    return url


def product_url(rec: dict, domain: str | None) -> str | None:
    url = _absolute(_pick(rec, "url"), domain)
    if url:
        return url
    d = (domain or "").removeprefix("www.")
    for needle, key, pattern in _ID_URLS:
        if needle in d and rec.get(key) and d:
            return pattern.format(domain=d, id=rec[key])
    return None


def image_list(rec: dict, domain: str | None) -> list[str]:
    """Every image a record carries (main image + gallery), as absolute URLs. Cleaning happens in the schemas."""
    out: list = []
    for key in ("image", "images"):
        for alias in _ALIASES[key]:
            v = rec.get(alias)
            if v in (None, "", []):
                continue
            for x in v if isinstance(v, list) else [v]:
                if isinstance(x, dict):
                    x = next((x[k] for k in ("hiRes", "large", "url", "src", "href", "link") if
                              isinstance(x.get(k), str)), None)
                if isinstance(x, str) and x.strip():
                    out.append(_absolute(x.strip(), domain))
    return list(dict.fromkeys(out))


def arg_value(arg: str | None, url: str) -> str:
    """Value for a product op's input, derived from the product URL ('asin' -> B0C3HCD34R, 'url' -> url)."""
    if not arg or arg in ("url", "link", "href", "productUrl", "product_url"):
        return url
    if arg == "asin":
        m = _ASIN.search(url)
        if m:
            return m.group(1)
    q = parse_qs(urlparse(url).query)
    if q.get(arg):
        return q[arg][0]
    last = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]
    return re.sub(r"\.(html?|php|aspx?)$", "", last) or url


def normalize(task_type: str, data: Any, domain: str | None = None) -> dict:
    recs = _records(data)
    if task_type == "discover":
        keys = ("title", "url", "price", "currency", "gtin", "brand", "model", "rating", "review_count")
        items = []
        for r in recs[:10]:
            item = _norm_record(r, keys)
            item["url"] = product_url(r, domain)
            imgs = image_list(r, domain)
            item["image"] = imgs[0] if imgs else None
            item["images"] = imgs
            items.append(item)
        return {"items": items}
    first = recs[0] if recs else {}
    if task_type == "price":
        return _norm_record(first, ("price", "original_price", "currency", "shipping_cost", "in_stock",
                                    "delivery_eta", "seller"))
    if task_type == "images":
        if isinstance(data, list) and all(isinstance(x, str) for x in data):
            return {"images": [_absolute(x, domain) for x in data]}
        if isinstance(data, list) and all(isinstance(x, dict) for x in data) and len(data) > 1 and \
                not any(_pick(x, "title") for x in data):  # a list of image objects
            return {"images": image_list({"images": data}, domain)}
        return {"images": image_list(first, domain)}
    if task_type == "specs":
        out = _norm_record(first, ("brand", "model", "gtin", "specs", "description"))
        specs = out.get("specs")
        if isinstance(specs, list):  # [{"name":..,"value":..}] -> dict
            out["specs"] = {str(s.get("name") or s.get("key")): s.get("value") for s in specs if isinstance(s, dict)}
        out["specs"] = out.get("specs") or {}
        return out
    if task_type == "reviews":
        return _norm_record(first, ("rating", "review_count")) | {"pros": first.get("pros") or [],
                                                                  "cons": first.get("cons") or []}
    return first


async def _operation(provider_id: str, task_type: str) -> dict | None:
    key = (provider_id, task_type)
    hit = _ops_cache.get(key)
    if hit and time.monotonic() - hit[0] < _OPS_TTL_S:
        return hit[1]
    op = await db.select_one(
        "provider_operations",
        filters={"provider_id": eq(provider_id), "task_type": eq(task_type), "status": eq("active")},
        order="success_count.desc",
    )
    _ops_cache[key] = (time.monotonic(), op)
    return op


async def _record(op: dict, ok: bool, latency_ms: int, error: str | None = None) -> None:
    op_id = op["id"]
    now = datetime.now(UTC).isoformat()
    try:
        if ok:
            _consecutive_failures[op_id] = 0
            prev = op.get("avg_latency_ms") or latency_ms
            await db.update("provider_operations", {
                "success_count": op["success_count"] + 1,
                "avg_latency_ms": int(prev * 0.8 + latency_ms * 0.2),
                "last_success_at": now,
            }, {"id": eq(op_id)})
            op["success_count"] += 1
        else:
            n = _consecutive_failures.get(op_id, 0) + 1
            _consecutive_failures[op_id] = n
            values: dict[str, Any] = {"failure_count": op["failure_count"] + 1, "last_failure_at": now,
                                      "last_error": (error or "")[:500]}
            if n >= _BREAK_AFTER:
                values["status"] = "broken"  # learner job will ask Hermes to repair it
                _ops_cache.pop((op["provider_id"], op["task_type"]), None)
            await db.update("provider_operations", values, {"id": eq(op_id)})
            op["failure_count"] += 1
    except Exception as e:  # noqa: BLE001 - stats must never break a search
        log.debug("could not record op stats: %s", e)


async def run(spec: TaskSpec, *, timeout: float) -> ExecResult:
    s = get_settings()
    site = spec.provider.get("api_anything_site")
    if not s.api_anything_enabled or not site:
        raise Unavailable("api-anything disabled or provider has no site")
    op = await _operation(spec.provider["id"], spec.task_type)
    if not op:
        raise Unavailable("no active operation")

    op_name, _, arg_name = op["operation"].partition(":")
    if spec.task_type == "discover" and int(spec.context.get("page") or 1) > 1:
        raise Unavailable("api-anything ops have no paging: the agent loads the next result page")
    if spec.task_type == "discover":
        args = {arg_name or "query": spec.query}
    else:
        if not spec.url:
            raise Unavailable("no url")
        args = {arg_name or "url": arg_value(arg_name, spec.url)}

    http = client("api_anything", base_url=s.api_anything_url.rstrip("/"),
                  headers={"Authorization": f"Bearer {s.api_anything_token}"})
    body = {"args": args, "maxTier": op.get("max_tier") or 2}
    if spec.task_type == "price":
        body["maxAgeMs"] = 15 * 60 * 1000

    t0 = time.monotonic()
    deadline = t0 + timeout
    try:
        r = await http.post(f"/v1/call/{site}/{op_name}", json=body, timeout=timeout)
        res = r.json()
        while not res.get("ok") and res.get("class") == "pending" and time.monotonic() < deadline:
            await asyncio.sleep(0.5)
            r = await http.get(f"/v1/jobs/{res['job']}", timeout=max(deadline - time.monotonic(), 1))
            res = r.json()
    except Exception as e:  # network error / timeout / bad JSON
        await _record(op, False, int((time.monotonic() - t0) * 1000), str(e))
        raise Unavailable(f"api-anything error: {e}") from e

    latency = int((time.monotonic() - t0) * 1000)
    if not res.get("ok"):
        cls = res.get("class", "error")
        await _record(op, False, latency, f"{cls}: {res.get('next') or res.get('reason') or ''}")
        if cls in ("blocked", "challenge"):
            raise Blocked(cls)
        raise Unavailable(f"api-anything {cls}")

    await _record(op, True, latency)
    return ExecResult(
        data=normalize(spec.task_type, res.get("data"), spec.provider.get("domain")),
        executor="api_anything",
        tier=res.get("tier"),
        used_proxy=bool(spec.provider.get("needs_proxy")),
    )
