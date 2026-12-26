"""Pydantic contracts: API bodies, parsed intent, and the normalized JSON every executor must return."""

import html
import re
from datetime import time
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, Field, field_validator, model_validator

TaskType = Literal["discover", "price", "images", "specs", "reviews", "summary"]
Frequency = Literal["daily", "weekly", "custom"]

_PRICE_CHARS = re.compile(r"[^\d.,\-]")


def parse_price(v: Any) -> float | None:
    """'€1.299,00' -> 1299.0, '$1,299.99' -> 1299.99, '249' -> 249.0, None/'' -> None."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, int | float):
        return float(v)
    s = _PRICE_CHARS.sub("", str(v))
    if not s or not re.search(r"\d", s):
        return None
    if "." in s and "," in s:
        dec = "." if s.rfind(".") > s.rfind(",") else ","
        thou = "," if dec == "." else "."
        s = s.replace(thou, "").replace(dec, ".")
    elif "," in s:
        head, _, tail = s.rpartition(",")
        s = f"{head.replace(',', '')}.{tail}" if len(tail) in (1, 2) else s.replace(",", "")
    elif s.count(".") > 1 or (s.count(".") == 1 and len(s.rpartition(".")[2]) == 3):
        s = s.replace(".", "")
    try:
        return round(float(s), 2)
    except ValueError:
        return None


Price = Annotated[float | None, BeforeValidator(parse_price)]


def _is_http(v: str | None) -> str | None:
    if v is None:
        return None
    v = str(v).strip()
    if v.startswith("//"):
        v = "https:" + v
    return v if v.startswith(("http://", "https://")) else None


HttpStr = Annotated[str | None, BeforeValidator(_is_http)]

# ---------------------------------------------------------------- product images
_IMG_SKIP = re.compile(
    r"((^|/)(icon|logo|favicon|blank|spacer|placeholder|transparent|spinner|avatar|flag|badge)s?([-_./]|$)"
    # Amazon's own graphics are under /images/G/, eBay's photos under /images/g/
    # "pixel.png" is a tracking dot, "pixel-9-pro.jpg" is a phone
    r"|(^|/)(?:tracking[-_])?pixel([./]|$)|(transparent|gr[ea]y)[-_]?(pixel|background)|no[-_]?(image|photo|picture)\b"
    r"|sprite|1x1|beacon|/ads?/|/tracking/|/tfs/|(?-i:/images/G/)|\.svg$|\.gif$|\.ico$)",
    re.IGNORECASE,
)
# "50x50", also "50x50q75", but not inside a file id ("81x7KpLm3pL" is an Amazon photo, not 81 x 7 pixels)
_IMG_DIM = re.compile(r"(?<![A-Za-z\d])(\d{1,4})x(\d{1,4})(?=q\d|[^A-Za-z\d]|$)")
_FILE_DIM = re.compile(r"/(\d{1,4})x(\d{1,4})\.(?:png|jpe?g|webp|gif)$", re.IGNORECASE)  # AliExpress icons and banners
# pictures many products of one store share: AliExpress logos (share image, page header, "Choice" badge)
_STORE_LOGOS = re.compile(r"HTB18eCBQXXXXXXfXXXX760XFXXXa|Sbd1efe80605e4673a2ecb3cf4320df13C|"
                          r"S9e9c6a1256f14dfbab49944e1866d4516")
_IMG_WIDTH = re.compile(r"[?&](?:w|width|h|height|size|sz)=(\d{1,4})\b", re.IGNORECASE)
# Amazon-style size tokens: "._AC_US40_.jpg", "._SX679_.jpg", "._AC_UY218_.jpg" -> the full-size original
_AMZ_SIZE = re.compile(r"\._[A-Za-z0-9,_-]+_\.(jpe?g|png|webp)", re.IGNORECASE)
# AliExpress / alicdn CDN size suffix: ".../abc.jpg_50x50.jpg", ".../abc.jpg_220x220q75.jpg_.webp" -> ".../abc.jpg"
_ALI_SIZE = re.compile(r"(\.(?:jpe?g|png|webp))_[^/?#]*$", re.IGNORECASE)


def junk_image(url: str) -> bool:
    """A store logo, sprite, icon, banner or blank picture: never a product photo. Mirrors junkImage in extractor.js."""
    path = url.split("?", 1)[0].split("#", 1)[0]
    if _IMG_SKIP.search("/" + path.partition("://")[2].partition("/")[2]) or _STORE_LOGOS.search(path):
        return True
    words = [w for w in re.split(r"[-_.]+", path.rpartition("/")[2].lower().rpartition(".")[0]) if w]
    if len(words) <= 3 and "logo" in (words[:1] + words[-1:]):  # "store-logo.png", not "nike-big-logo-tee-black.jpg"
        return True
    m = _FILE_DIM.search(path)
    if m:
        w, h = int(m.group(1)), int(m.group(2))
        return min(w, h) < 70 or max(w, h) > 3.2 * min(w, h)
    return False


_AD_WORDS = r"(?:sponsored|sponsoris[ée]e?|gesponsert|patrocinado|sponsorizzato|gesponsord|sponsorowane)"
# "SponsoredFishing Lures": the label is glued to the title (a capital, digit or quote follows: never one word)
_AD_GLUED = re.compile(r"^(?:Sponsored|SPONSORED|Sponsoris[ée]e?|Gesponsert|Patrocinado|Sponsorizzato|Gesponsord|"
                       r"Sponsorowane)(?=[A-Z0-9À-Þ\"'“(\[\u0600-\u06ff])")
_AD_LEAD = re.compile(rf"^{_AD_WORDS}(?:\s+ad)?\s*[:\-–—·|]\s*|^{_AD_WORDS}\s+(?=\S{{2}})", re.IGNORECASE)
_AD_NOTE = re.compile(r"^you.re seeing this ad based on .{0,90}?(?:leave ad feedback|let us know)\.?\s*", re.IGNORECASE)


def clean_title(title: Any) -> str:
    """A shop title without the "Sponsored" label and with real characters for HTML entities (`&quot;`, `&amp;#39;`)."""
    t = str(title or "")
    if "&" in t:
        t = html.unescape(html.unescape(t))
    t = re.sub(r"\s+", " ", t).strip()
    for _ in range(3):
        t = _AD_NOTE.sub("", _AD_LEAD.sub("", _AD_GLUED.sub("", t).strip())).strip()
    return t


_AMZ_PAGE_HOST = re.compile(r"https://(?:www\.)?amazon\.[a-z.]+/")


def _image_url(v: Any) -> str | None:
    """One image entry (string or {"url"/"src"/"large"/...} object) -> absolute https URL, or None."""
    if isinstance(v, dict):
        for k in ("hiRes", "hires", "large", "zoom", "full", "original", "url", "src", "href", "link", "main",
                  "thumb", "thumbnail"):
            if isinstance(v.get(k), str | dict):
                return _image_url(v[k])
        return None
    if not isinstance(v, str):
        return None
    u = v.strip()
    if u.startswith("//"):
        u = "https:" + u
    elif u.startswith("http://"):
        u = "https://" + u[len("http://"):]  # the app (iOS ATS) only loads https
    if not u.startswith("https://") or " " in u or len(u) > 2000:
        return None
    path = u.split("?", 1)[0].split("#", 1)[0]
    # a srcset URL cut at its commas resolves to "https://www.amazon.com/789_FMwebp_QL65_.jpg": never a photo
    if _AMZ_PAGE_HOST.match(u) and "/images/" not in path:
        return None
    if junk_image(u):
        return None
    if "media-amazon.com" in u or "images-amazon.com" in u or "ssl-images-amazon" in u:
        u = _AMZ_SIZE.sub(r".\1", u)  # thumbnail -> full-size image
    elif "alicdn.com" in u or "aliexpress-media.com" in u:
        u = _ALI_SIZE.sub(r"\1", u)  # ".jpg_220x220q75.jpg_.webp" -> ".jpg"
    for m in _IMG_DIM.finditer(u):
        w, h = int(m.group(1)), int(m.group(2))
        if w < 100 and h < 100:
            return None
    m = _IMG_WIDTH.search(u)
    if m and int(m.group(1)) < 100:
        return None
    return u


def clean_images(*sources: Any, limit: int = 12) -> list[str]:
    """Merge image lists / single images into absolute https URLs: deduped, order kept, no icons or sprites."""
    out: list[str] = []
    for src in sources:
        items = src if isinstance(src, list | tuple) else [src]
        for v in items:
            u = _image_url(v)
            if u and u not in out:
                out.append(u)
            if len(out) >= limit:
                return out
    return out


def parse_count(v: Any) -> int | None:
    """'84,592' -> 84592, '1.2k' -> 1200, '12 Bewertungen' -> 12."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, int | float):
        return int(v)
    t = str(v).strip().lower()
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*([km])\b", t)
    if m:
        return int(float(m.group(1).replace(",", ".")) * (1000 if m.group(2) == "k" else 1_000_000))
    digits = re.sub(r"\D", "", t.split("(")[0]) or re.sub(r"\D", "", t)
    return int(digits) if digits else None


def parse_rating(v: Any) -> float | None:
    """'4,6 von 5 Sternen' -> 4.6, '4.6 out of 5' -> 4.6."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, int | float):
        r = float(v)
    else:
        m = re.search(r"\d+(?:[.,]\d+)?", str(v))
        if not m:
            return None
        r = float(m.group(0).replace(",", "."))
    return round(r, 2) if 0 <= r <= 5 else None


_OUT = ("out of stock", "unavailable", "not available", "sold out", "nicht verfügbar", "nicht lieferbar",
        "ausverkauft", "derzeit nicht", "épuisé", "indisponible", "rupture", "agotado", "no disponible")
_IN = ("in stock", "available", "auf lager", "lieferbar", "verfügbar", "en stock", "disponible", "add to cart",
       "in den einkaufswagen", "only", "nur noch")


def parse_stock(v: Any) -> bool | None:
    if v is None or isinstance(v, bool):
        return v
    if isinstance(v, int | float):
        return v > 0
    t = str(v).strip().lower()
    if t in ("true", "yes", "1"):
        return True
    if t in ("false", "no", "0"):
        return False
    if any(w in t for w in _OUT):
        return False
    if any(w in t for w in _IN):
        return True
    return None


_SYMBOLS = {"US$": "USD", "CA$": "CAD", "AU$": "AUD", "NZ$": "NZD", "HK$": "HKD", "R$": "BRL", "S$": "SGD",
            "€": "EUR", "$": "USD", "£": "GBP", "¥": "JPY", "₹": "INR", "CHF": "CHF", "د.م": "MAD", "درهم": "MAD"}
# words / abbreviations a shop writes next to a price ("DH41.76", "41,76 Dhs", "Dirham")
_WORDS = ((re.compile(r"(?<![A-Za-z])dhs?(?![A-Za-z])|(?<![A-Za-z])dirhams?(?![A-Za-z])", re.IGNORECASE), "MAD"),)
_ISO = {"EUR", "USD", "GBP", "MAD", "CHF", "AED", "SAR", "EGP", "INR", "CAD", "AUD", "PLN", "SEK", "NOK", "DKK",
        "TRY", "JPY", "DZD", "TND", "BRL", "MXN", "CNY", "KRW", "SGD", "HKD", "NZD", "ZAR", "CZK", "HUF", "RON",
        "QAR", "KWD", "ILS", "RUB", "NGN", "KES", "BHD", "OMR", "JOD", "LBP", "THB", "MYR", "IDR", "PHP"}


def parse_currency(v: Any) -> str | None:
    """'EUR (from € symbol)' -> 'EUR', '€' -> 'EUR', 'DH41.76' / '41.76DH' / 'MAD41.76' -> 'MAD', 'US$37.49' ->
    'USD', garbled/unknown -> None (caller falls back). Codes and words may be glued to the number."""
    if not v:
        return None
    t = str(v)
    codes = re.findall(r"(?<![A-Za-z])([A-Z]{3})(?![A-Za-z])", t)  # glued to digits is fine: MAD41.76, 41.76MAD
    for c in codes:
        if c in _ISO:
            return c
    for sym in ("US$", "CA$", "AU$", "NZ$", "HK$", "R$", "S$"):  # before the bare dollar sign
        if sym in t:
            return _SYMBOLS[sym]
    t2 = re.sub(r"\b(US|CA|AU|NZ|HK|SG|C|A|S)\s?\$", lambda m: {"US": "US$", "CA": "CA$", "C": "CA$", "AU": "AU$",
                                                                "A": "AU$", "NZ": "NZ$", "HK": "HK$", "SG": "S$",
                                                                "S": "S$"}[m.group(1)], t)
    if t2 != t:
        for sym in ("US$", "CA$", "AU$", "NZ$", "HK$", "S$"):
            if sym in t2:
                return _SYMBOLS[sym]
    for rx, code in _WORDS:
        if rx.search(t):
            return code
    for sym, code in _SYMBOLS.items():
        if sym in t:
            return code
    return codes[0] if codes else None


Count = Annotated[int | None, BeforeValidator(parse_count)]
Rating = Annotated[float | None, BeforeValidator(parse_rating)]
Stock = Annotated[bool | None, BeforeValidator(parse_stock)]
Currency = Annotated[str | None, BeforeValidator(parse_currency)]


# ---------------------------------------------------------------- intent
class ScheduleDraft(BaseModel):
    title: str
    prompt: str
    frequency: Frequency = "daily"
    time_of_day: str = "09:00"
    days_of_week: list[int] = Field(default_factory=list)
    cron_expression: str | None = None


IntentKind = Literal["chat", "research", "schedule", "answer"]
# How the results are selected: "specific" = the user named one concrete product (same product, many stores),
# "broad" = a category / opinion question (a variety of distinct products). Default "broad" keeps older
# intents (stored in searches.intent / research offers) working unchanged.
QueryMode = Literal["specific", "broad"]
FollowUpType = Literal["refine", "best", "compare", "cheapest", "top_rated", "fastest", "detail", "feature",
                       "price", "stock", "delivery", "track", "rated", "feedback"]


def _kind(v: Any) -> Any:
    return "research" if v in ("search", "product") else v  # "search" = the old name of "research"


class FollowUp(BaseModel):
    """A message that refers to the conversation's previous research (see app/core/followup.py).
    kind=research + type=refine: a new offer built from the previous intent; kind=answer: answered from the
    stored results. `refs` are 1-based ranks ("the second one" -> [2])."""

    type: FollowUpType
    refs: list[int] = Field(default_factory=list)
    feature: str | None = None
    change: str | None = None  # refine: cheaper | budget | brands | exclude | must_have | more | premium |
    # location | stores


class Location(BaseModel):
    """Where the user wants the product to be available ("In Morocco", "near Casablanca"): a CONSTRAINT of the
    research, never a product. `country` is an ISO 3166-1 alpha-2 code, `text` a display name."""

    country: str | None = None
    city: str | None = None
    text: str = ""


class Intent(BaseModel):
    kind: Annotated[IntentKind, BeforeValidator(_kind)] = "research"
    query: str
    category: str | None = None
    budget_max: float | None = None
    budget_min: float | None = None  # "over 500": a minimum, see app/core/budget.py
    currency: str = "EUR"
    must_have: list[str] = Field(default_factory=list)
    brands: list[str] = Field(default_factory=list)
    exclude_brands: list[str] = Field(default_factory=list)
    country: str | None = None
    language: str | None = None  # user's language ("en", "fr", "ar", ...): answers are written in it
    location: Location | None = None  # additive: where the product must be available (a constraint, not a product)
    stores: list[str] = Field(default_factory=list)  # stores the user named: only these are searched (store_names.py)
    shop_text: bool = False  # the search words come from a shop page or a photo: never sent to Hermes
    mode: QueryMode = "broad"  # additive: set by app/core/relevance.query_mode (see app/core/ranking)
    schedule: ScheduleDraft | None = None
    followup: FollowUp | None = Field(default=None, exclude=True)  # never stored with the intent


# ---------------------------------------------------------------- executor outputs
class DiscoverItem(BaseModel):
    title: str = Field(min_length=2)
    url: HttpStr = None
    price: Price = None
    currency: Currency = None
    # where `currency` comes from: 'page' | 'meta' | 'symbol' (a real page signal) | 'unknown' (nothing said it).
    # Smart browsing fills it; server executors leave it None (their currency is the store's / the request's).
    currency_source: str | None = None
    # smart browsing only: does the store ship this listing to the user's country, as the user's own phone saw it
    # (True / False / None = the page did not say) + the page's wording (EN / FR / ... "Does not ship to Morocco")
    ships_to_user: bool | None = None
    shipping_text: str | None = None
    merchant_url: str | None = None  # Google Shopping: the real merchant URL decoded from the redirect `url`
    image: HttpStr = None
    images: list[str] = Field(default_factory=list)
    gtin: str | None = None
    brand: str | None = None
    model: str | None = None
    rating: Rating = None
    review_count: Count = None
    # the shared reading rule that gave the price (page_cards.report_wrong_price); internal, never stored
    page_rule: str | None = Field(default=None, exclude=True)

    @field_validator("title", mode="before")
    @classmethod
    def _title(cls, v: Any) -> Any:
        return clean_title(v) if isinstance(v, str) else v

    @field_validator("images", mode="before")
    @classmethod
    def _imgs(cls, v: Any) -> Any:
        return clean_images(v) if v is not None else []

    @model_validator(mode="after")
    def _needs_url(self) -> "DiscoverItem":
        if not self.url:
            raise ValueError("item without a valid url")
        # every image the listing gave us, main image first
        self.images = clean_images(self.image, self.images)
        self.image = self.images[0] if self.images else None
        return self


class DiscoverResult(BaseModel):
    items: list[DiscoverItem] = Field(default_factory=list)

    @field_validator("items", mode="before")
    @classmethod
    def _drop_invalid(cls, v: Any) -> Any:
        if not isinstance(v, list):
            return v
        good = []
        for it in v:
            try:
                good.append(DiscoverItem.model_validate(it))
            except ValueError:
                continue
        return good


class PriceResult(BaseModel):
    price: Price = None
    original_price: Price = None
    currency: Currency = None
    shipping_cost: Price = None
    in_stock: Stock = None
    delivery_eta: str | None = None
    seller: str | None = None
    coupon: str | None = None


class ImagesResult(BaseModel):
    images: list[str] = Field(default_factory=list)

    @field_validator("images", mode="before")
    @classmethod
    def _clean(cls, v: Any) -> Any:
        if v is None:
            return []
        return clean_images(v)


class SpecsResult(BaseModel):
    brand: str | None = None
    model: str | None = None
    gtin: str | None = None
    specs: dict[str, str] = Field(default_factory=dict)
    description: str | None = None

    @field_validator("specs", mode="before")
    @classmethod
    def _stringify(cls, v: Any) -> Any:
        if isinstance(v, dict):
            return {str(k)[:80]: str(val)[:300] for k, val in v.items() if val not in (None, "")}
        return v


class ReviewsResult(BaseModel):
    rating: Rating = None
    review_count: Count = None
    pros: list[str] = Field(default_factory=list)
    cons: list[str] = Field(default_factory=list)


class FullProductResult(PriceResult, SpecsResult, ReviewsResult, ImagesResult):
    """One product-page read: price + stock + images + specs + rating (Hermes-only mode: 1 call, not 4)."""


def result_model(task_type: str, full: bool = False) -> type[BaseModel]:
    return FullProductResult if full and task_type == "price" else RESULT_MODELS[task_type]


RESULT_MODELS: dict[str, type[BaseModel]] = {
    "discover": DiscoverResult,
    "price": PriceResult,
    "images": ImagesResult,
    "specs": SpecsResult,
    "reviews": ReviewsResult,
}


# ---------------------------------------------------------------- API bodies
class ChatImage(BaseModel):
    data: str  # base64, no "data:" prefix
    mime: Literal["image/jpeg", "image/png", "image/webp"]


class ChatRequest(BaseModel):
    conversation_id: UUID | None = None
    message: str = Field(default="", max_length=2000)
    image: ChatImage | None = None


class ChatResponse(BaseModel):
    conversation_id: UUID
    user_message_id: UUID
    assistant_message_id: UUID


class Decision(BaseModel):
    accept: bool


class ResearchDecisionResponse(BaseModel):
    conversation_id: UUID
    assistant_message_id: UUID
    search_id: UUID | None = None


class ScheduleDecisionResponse(BaseModel):
    schedule_id: UUID | None = None


class ScheduleCreate(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    prompt: str = Field(min_length=3, max_length=2000)
    frequency: Frequency = "daily"
    time_of_day: time = time(9, 0)
    days_of_week: list[int] = Field(default_factory=list)
    cron_expression: str | None = None
    timezone: str = "UTC"
    product_id: UUID | None = None
    is_active: bool = True

    @model_validator(mode="after")
    def _check(self) -> "ScheduleCreate":
        from app.core.schedule_time import validate_schedule

        validate_schedule(self.frequency, self.days_of_week, self.cron_expression, self.timezone)
        return self


class ScheduleUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=120)
    prompt: str | None = Field(default=None, min_length=3, max_length=2000)
    frequency: Frequency | None = None
    time_of_day: time | None = None
    days_of_week: list[int] | None = None
    cron_expression: str | None = None
    timezone: str | None = None
    product_id: UUID | None = None
    is_active: bool | None = None
