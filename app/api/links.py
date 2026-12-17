"""GET /v1/go: an offer link rewritten for the current user's country (see app/core/links.py)."""

from fastapi import APIRouter, Depends, HTTPException, Query

from app.core.links import localize_url
from app.core.regions import shopping_region
from app.db import repo
from app.deps import CurrentUser, current_user

router = APIRouter(prefix="/v1", tags=["links"])


@router.get("/go")
async def go(url: str = Query(..., min_length=8, max_length=2048),
             user: CurrentUser = Depends(current_user)) -> dict:
    """`{"url": <localized link>, "country": <ISO-2 used or null>}`. The country is the profile country; without
    one, the profile currency's region (EUR -> DE, USD -> US, MAD -> MA, ...). Unknown stores come back unchanged."""
    if not url.lower().startswith(("http://", "https://")):
        raise HTTPException(422, "url must be http(s)")
    profile = await repo.get_profile(user.id)
    country = shopping_region(profile.get("country"), profile.get("currency"))
    return {"url": localize_url(url, country), "country": country}
