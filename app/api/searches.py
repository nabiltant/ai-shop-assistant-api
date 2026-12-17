from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Response, status

from app.db import repo
from app.db.postgrest import db, eq, in_
from app.deps import CurrentUser, current_user
from app.workers.queue import enqueue

router = APIRouter(prefix="/v1", tags=["research"])


@router.post("/searches/{search_id}/cancel", status_code=status.HTTP_204_NO_CONTENT)
async def cancel_search(search_id: str, user: CurrentUser = Depends(current_user)) -> Response:
    rows = await db.update("searches", {"status": "cancelled", "completed_at": repo.now_iso()},
                           {"id": eq(search_id), "user_id": eq(user.id),
                            "status": in_(["queued", "running", "partial"])}, returning=True)
    if not rows:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no running search with that id")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/products/{product_id}/refresh", status_code=status.HTTP_202_ACCEPTED)
async def refresh_product(product_id: str, user: CurrentUser = Depends(current_user)) -> dict:
    """Pull-to-refresh on the product page. Skipped when every offer was checked in the last 5 minutes;
    updated offers arrive through Realtime on `offers` (filter product_id)."""
    offers = await db.select("offers", columns="last_checked_at", filters={"product_id": eq(product_id)})
    if not offers:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "product has no offers")
    cutoff = datetime.now(UTC) - timedelta(minutes=5)
    if all(datetime.fromisoformat(o["last_checked_at"]) > cutoff for o in offers):
        return {"queued": False, "reason": "fresh"}
    await enqueue("refresh_product", product_id=product_id, ttl_s=300)
    return {"queued": True}
