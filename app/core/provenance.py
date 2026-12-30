"""Who wrote an offer: our server or the phone of a user. Everybody's searches share one catalog and guests see it
(app/core/storefront.py), so what a phone reports is public only when its account is old enough and writes no flood.

`offers.meta.source` = {"by": "server" | "device", "trusted": bool, "acct": sealed account key (device only),
                        "price_at": when our server read this price from the product page (server only)}
`offers.meta.public` = the last price of a trusted writer, kept while the row holds a price that is not trusted
Rows without a source are older than this rule and count as trusted. Offers can be read by every logged-in user, so the
account is sealed: only this server can tell that two rows come from the same phone."""

import base64
import hashlib
import hmac
import logging
import time
from dataclasses import dataclass
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken

from app.config import get_settings
from app.core import page_cards

log = logging.getLogger(__name__)

VERIFY_KEYS = ("price_verified_at", "price_page", "price_listing", "verify", "price_min", "price_max",
               "price_range_currency")
PUBLIC_KEYS = ("price", "original_price", "currency", "shipping_cost", "in_stock", "last_checked_at")


@dataclass(frozen=True)
class Writer:
    by: str = "server"
    trusted: bool = True  # may change what is known about an existing product
    user_id: str | None = None


SERVER = Writer()


async def phone_writer(user_id: str | None) -> Writer:
    """The phone of this account. An account of unknown age is not trusted. Never raises."""
    try:
        old = await page_cards.old_enough(user_id, get_settings().public_min_account_days)
    except Exception as e:  # noqa: BLE001
        log.warning("account age check failed: %s", type(e).__name__)
        old = False
    return Writer("device", old, str(user_id) if user_id else None)


async def _within_quota(user_id: str | None) -> bool:
    """Counts one offer write of this account today; False over PUBLIC_MAX_OFFERS_PER_DAY."""
    key = f"public:offers:{int(time.time() // 86400)}:{user_id}"
    try:
        return await page_cards.count(key, 2 * 86400) <= get_settings().public_max_offers_per_day
    except Exception as e:  # noqa: BLE001
        log.warning("public offer quota: %s", type(e).__name__)
        return False


# ------------------------------------------------------------------------------------------------ the sealed account
@lru_cache(maxsize=1)
def _box(secret: str) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"offer-source:" + secret.encode()).digest()))


def _account_key(user_id: str | None) -> str:
    secret = get_settings().supabase_service_role_key
    return hmac.new(secret.encode(), str(user_id).encode(), hashlib.sha256).hexdigest()[:24]


def _seal(user_id: str | None) -> str:
    return _box(get_settings().supabase_service_role_key).encrypt(_account_key(user_id).encode()).decode()


def account_of(meta: object) -> str | None:
    """An opaque key of the account that wrote this row; None for the server, old rows and a changed secret."""
    token = _source(meta).get("acct")
    if not token:
        return None
    try:
        return _box(get_settings().supabase_service_role_key).decrypt(str(token)).decode()
    except (InvalidToken, ValueError):
        return None


# --------------------------------------------------------------------------------------------------- reading a row
def _source(meta: object) -> dict:
    src = meta.get("source") if isinstance(meta, dict) else None
    return src if isinstance(src, dict) else {}


def is_trusted(meta: object) -> bool:
    return _source(meta).get("trusted") is not False


def read_by_server(meta: object) -> bool:
    return _source(meta).get("by") == "server"


def server_read_at(meta: object) -> str | None:
    """When our server itself read the price this row holds from the product page. None = somebody else wrote last, or
    the server only saw the listing."""
    return _source(meta).get("price_at") if read_by_server(meta) else None


def not_from_others(meta: object, user_id: str | None) -> bool:
    """The price was not written by the phone of another user. A row without a source is older than the sources."""
    return _source(meta).get("by") != "device" or account_of(meta) == _account_key(user_id)


def was_public(meta: object) -> bool:
    """The listing came from a trusted writer, also when a phone that is not trusted wrote the last price."""
    return is_trusted(meta) or isinstance(meta.get("public"), dict)


def public_row(row: dict) -> dict | None:
    """The offer row as guests may see it; None = only a phone that is not trusted saw this offer."""
    meta = row.get("meta")
    if is_trusted(meta):
        return row
    return {**row, **meta["public"]} if was_public(meta) else None


# --------------------------------------------------------------------------------------------------- writing a row
async def next_meta(old: dict | None, writer: Writer, *, listing: bool) -> dict:
    """The offer's new `meta` when `writer` writes over the row `old` (None = a new offer). `listing`: the writer read
    the product itself (title, link, photo), not only the price of an offer that is there already."""
    meta = dict(old["meta"]) if old and isinstance(old.get("meta"), dict) else {}
    trusted = writer.trusted and (writer.by == "server" or await _within_quota(writer.user_id))
    if trusted and old and not listing and not was_public(meta):
        return meta  # a good price does not make the title and link of an unknown phone trustworthy
    if trusted:
        for k in ("public", *(() if is_trusted(meta) else VERIFY_KEYS)):
            meta.pop(k, None)
    elif old and is_trusted(meta):
        meta["public"] = {k: old.get(k) for k in PUBLIC_KEYS}
    source = {"by": writer.by, "trusted": trusted}
    if writer.by == "device":
        source["acct"] = _seal(writer.user_id)
    return {**meta, "source": source}
