"""Offer links for the user's country (pure functions, no I/O).

Products and offers are shared across users, so links are stored as the store returned them and localized when
the user opens them (GET /v1/go, and the same table in the Expo app; keep both in sync with the README):

  - Amazon (any amazon.* marketplace, URL with an ASIN): https://www.<user's marketplace>/dp/<ASIN>
    (tracking / query params dropped). Countries without their own Amazon use amazon.com, except the ones in
    AMAZON_MARKETPLACE that map to a nearby marketplace (MA / DZ / TN -> amazon.fr, AT / CH -> amazon.de, ...).
    A link that is ALREADY on a site that serves the user (regions.amazon_hosts: for Morocco amazon.com and the
    affinity sites amazon.fr / .es / .de / .it) keeps its host, because ASINs differ between marketplaces and the
    search loaded exactly that site for this user.
  - AliExpress (any aliexpress.* host): https://www.aliexpress.com/item/<id>.html (AliExpress picks the user's
    language / currency / shipping country itself).
  - everything else: unchanged.
"""

import re
from urllib.parse import parse_qs, urlparse

from app.core.regions import amazon_hosts, has_own_amazon

AMAZON_DEFAULT = "amazon.com"
AMAZON_MARKETPLACE: dict[str, str] = {
    "US": "amazon.com", "CA": "amazon.ca", "MX": "amazon.com.mx", "BR": "amazon.com.br",
    "GB": "amazon.co.uk", "UK": "amazon.co.uk", "IE": "amazon.co.uk",
    "DE": "amazon.de", "AT": "amazon.de", "CH": "amazon.de", "LI": "amazon.de",
    "FR": "amazon.fr", "MC": "amazon.fr", "LU": "amazon.fr", "BE": "amazon.com.be",
    "MA": "amazon.fr", "DZ": "amazon.fr", "TN": "amazon.fr",
    "ES": "amazon.es", "PT": "amazon.es", "IT": "amazon.it", "NL": "amazon.nl", "PL": "amazon.pl",
    "SE": "amazon.se", "TR": "amazon.com.tr", "EG": "amazon.eg", "AE": "amazon.ae", "SA": "amazon.sa",
    "IN": "amazon.in", "JP": "amazon.co.jp", "AU": "amazon.com.au", "SG": "amazon.sg",
}

_AMAZON_HOST = re.compile(r"(^|\.)amazon\.[a-z.]{2,8}$")
_ASIN = re.compile(r"/(?:dp|gp/product|gp/aw/d|o/ASIN|exec/obidos/ASIN|product)/([A-Z0-9]{10})(?:[/?#]|$)",
                   re.IGNORECASE)
_ALI_HOST = re.compile(r"(^|\.)aliexpress\.[a-z.]{2,8}$")
_ALI_ID = re.compile(r"/(?:item|i)/(?:[^/]+/)?(\d{6,20})\.html", re.IGNORECASE)


def amazon_domain(country: str | None) -> str:
    return AMAZON_MARKETPLACE.get((country or "").strip().upper(), AMAZON_DEFAULT)


def localize_url(url: str, country: str | None) -> str:
    """The same product on the user's store front (see the module docstring). Never raises."""
    try:
        u = urlparse(url.strip())
    except (ValueError, AttributeError):
        return url
    if u.scheme not in ("http", "https") or not u.netloc:
        return url
    host = u.hostname or ""
    if _AMAZON_HOST.search(host):
        m = _ASIN.search(u.path)
        if m:
            served = host.removeprefix("www.")
            if not has_own_amazon(country) and served in amazon_hosts(country):  # MA: amazon.com / amazon.fr as loaded
                return f"https://www.{served}/dp/{m.group(1).upper()}"
            return f"https://www.{amazon_domain(country)}/dp/{m.group(1).upper()}"
        return url
    if _ALI_HOST.search(host):
        m = _ALI_ID.search(u.path)
        pid = m.group(1) if m else (parse_qs(u.query).get("productId") or [None])[0]
        if pid and pid.isdigit():
            return f"https://www.aliexpress.com/item/{pid}.html"
        return url
    return url
