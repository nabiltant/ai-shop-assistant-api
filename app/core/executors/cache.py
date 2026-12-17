"""Step 1 of the ladder: reuse fresh data already in the catalog (0 tokens, ~10 ms)."""

from datetime import UTC, datetime, timedelta

from app.core.executors.base import ExecResult, TaskSpec, Unavailable
from app.db.postgrest import db, eq

TTL = {
    "price": timedelta(hours=3),
    "images": timedelta(days=30),
    "specs": timedelta(days=30),
    "reviews": timedelta(days=7),
}


MIN_IMAGES = 3  # fewer than this (e.g. only the search thumbnail) -> collect the product gallery


def _fresh(ts: str | None, ttl: timedelta) -> bool:
    if not ts:
        return False
    return datetime.now(UTC) - datetime.fromisoformat(ts) < ttl


async def run(spec: TaskSpec) -> ExecResult:
    ttl = timedelta(seconds=spec.context["ttl_s"]) if "ttl_s" in spec.context else TTL.get(spec.task_type)
    if ttl is None:
        raise Unavailable("not cacheable")

    if spec.task_type == "price" and spec.offer_id:
        o = await db.select_one("offers", filters={"id": eq(spec.offer_id)})
        if spec.context.get("full") and o:
            p = await db.select_one("products", filters={"id": eq(o["product_id"])})
            complete = p and p["specs"] and len(p["images"]) >= MIN_IMAGES and _fresh(p["updated_at"], TTL["specs"])
            if not complete or o["price"] is None or not _fresh(o["last_checked_at"], ttl):
                raise Unavailable("needs full product page")
            keys = ("price", "original_price", "currency", "shipping_cost", "in_stock", "delivery_eta", "seller",
                    "coupon")
            return ExecResult(data={**{k: o[k] for k in keys}, "images": p["images"], "specs": p["specs"],
                                    "description": p["description"], "rating": p["rating"],
                                    "review_count": p["review_count"]}, executor="cache")
        if o and o["price"] is not None and _fresh(o["last_checked_at"], ttl):
            keys = ("price", "original_price", "currency", "shipping_cost", "in_stock", "delivery_eta", "seller",
                    "coupon")
            return ExecResult(data={k: o[k] for k in keys}, executor="cache")
        raise Unavailable("stale price")

    if spec.product_id and spec.task_type in ("images", "specs", "reviews"):
        p = await db.select_one("products", filters={"id": eq(spec.product_id)})
        if not p or not _fresh(p["updated_at"], ttl):
            raise Unavailable("stale product")
        if spec.task_type == "images" and len(p["images"]) >= MIN_IMAGES:
            return ExecResult(data={"images": p["images"]}, executor="cache")
        if spec.task_type == "specs" and p["specs"]:
            return ExecResult(
                data={k: p[k] for k in ("brand", "model", "gtin", "specs", "description")}, executor="cache"
            )
        if spec.task_type == "reviews" and p["rating"] is not None:
            return ExecResult(
                data={"rating": float(p["rating"]), "review_count": p["review_count"], "pros": p["pros"],
                      "cons": p["cons"]},
                executor="cache",
            )
    raise Unavailable("no cached data")
