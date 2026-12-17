"""Pydantic contracts: API bodies, parsed intent, and the normalized JSON every executor must return."""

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


_SYMBOLS = {"€": "EUR", "$": "USD", "£": "GBP", "¥": "JPY", "₹": "INR", "CHF": "CHF"}


def parse_currency(v: Any) -> str | None:
    """'EUR (from € symbol)' -> 'EUR', '€' -> 'EUR', garbled/unknown -> None (caller falls back)."""
    if not v:
        return None
    t = str(v)
    m = re.search(r"\b([A-Z]{3})\b", t)
    if m:
        return m.group(1)
    for sym, code in _SYMBOLS.items():
        if sym in t:
            return code
    return None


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


class Intent(BaseModel):
    kind: Literal["search", "chat", "schedule"] = "search"
    query: str
    category: str | None = None
    budget_max: float | None = None
    currency: str = "EUR"
    must_have: list[str] = Field(default_factory=list)
    brands: list[str] = Field(default_factory=list)
    country: str | None = None
    schedule: ScheduleDraft | None = None


# ---------------------------------------------------------------- executor outputs
class DiscoverItem(BaseModel):
    title: str = Field(min_length=2)
    url: HttpStr = None
    price: Price = None
    currency: Currency = None
    image: HttpStr = None
    gtin: str | None = None
    brand: str | None = None
    model: str | None = None
    rating: Rating = None
    review_count: Count = None

    @model_validator(mode="after")
    def _needs_url(self) -> "DiscoverItem":
        if not self.url:
            raise ValueError("item without a valid url")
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
        if isinstance(v, list):
            out = [u for u in (_is_http(x) for x in v if isinstance(x, str)) if u]
            return list(dict.fromkeys(out))[:12]
        return v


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
class ChatRequest(BaseModel):
    conversation_id: UUID | None = None
    message: str = Field(min_length=1, max_length=2000)


class ChatResponse(BaseModel):
    conversation_id: UUID
    user_message_id: UUID
    assistant_message_id: UUID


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
