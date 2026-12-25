"""What everybody may see without login: products (app/core/storefront.py, only product and offer fields leave this
file) and which optional features are on."""

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel

from app.config import get_settings
from app.core import storefront
from app.core.rate_limit import limit_public

router = APIRouter(prefix="/v1/public", tags=["public"], dependencies=[Depends(limit_public)])

Country = Annotated[str, Query(pattern=r"^[A-Za-z]{2}$")]
CACHE_CONTROL = "public, max-age=60"


class Card(BaseModel):
    id: str
    title: str
    image: str | None
    price: float
    currency: str
    original_price: float | None
    badge: Literal["deal", "top_rated", "best_price"] | None
    rating: float | None
    review_count: int | None
    local: bool
    url: str


class CardPage(BaseModel):
    items: list[Card]
    page: int
    page_size: int
    has_more: bool


class PublicOffer(BaseModel):
    store: str
    price: float
    currency: str
    original_price: float | None
    url: str
    local: bool
    checked_at: str


class PublicProduct(BaseModel):
    id: str
    title: str
    brand: str | None
    description: str | None
    images: list[str]
    rating: float | None
    review_count: int | None
    offers: list[PublicOffer]


class Features(BaseModel):
    image_search: bool


@router.get("/features")
async def features() -> Features:
    """What the app may show: optional parts that are turned on here."""
    return Features(image_search=get_settings().image_search_enabled)


@router.get("/products")
async def list_products(response: Response, country: Country, q: Annotated[str, Query(max_length=80)] = "",
                        page: Annotated[int, Query(ge=1, le=50)] = 1) -> CardPage:
    """Without `q`: special products only (badge set). With `q`: every product that has all its words."""
    items, has_more = await storefront.cards(country, q.strip(), page)
    response.headers["Cache-Control"] = CACHE_CONTROL
    return CardPage(items=items, page=page, page_size=storefront.PAGE_SIZE, has_more=has_more)


@router.get("/products/{product_id}")
async def get_product(response: Response, product_id: str, country: Country) -> PublicProduct:
    try:
        found = await storefront.product(str(uuid.UUID(product_id)), country)
    except ValueError:  # not an id
        found = None
    if not found:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "product not found")
    response.headers["Cache-Control"] = CACHE_CONTROL
    return PublicProduct(**found)
