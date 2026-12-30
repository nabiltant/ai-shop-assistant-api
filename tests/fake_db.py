"""In-memory stand-in for the PostgREST client, enough to run the whole pipeline in tests."""

import uuid
from datetime import UTC, datetime, timedelta

from app.db.postgrest import DBError

UNIQUE = {
    "push_tokens": ("token",),
    "products": ("fingerprint",),
    "offers": ("product_id", "provider_id", "url"),
    "search_results": ("search_id", "product_id"),
    "user_daily_usage": ("user_id", "day"),
    "provider_operations": ("provider_id", "task_type", "operation"),
    "provider_markets": ("provider_id", "country"),
    "country_onboarding": ("country",),
}
UNIQUE_WHERE = {  # partial unique indexes: name, columns, condition
    "support_messages": ("support_messages_one_report", ("user_id", "message_id"), {"kind": "eq.report"}),
}
DEFAULTS = {
    "products": lambda: {"images": [], "specs": {}, "pros": [], "cons": [], "rating": None, "review_count": None,
                         "brand": None, "model": None, "gtin": None, "description": None, "lowest_price": None},
    "offers": lambda: {"price": None, "original_price": None, "currency": "EUR", "shipping_cost": None,
                       "in_stock": None, "delivery_eta": None, "seller": None, "coupon": None},
    "searches": lambda: {"status": "queued", "progress": 0, "from_cache": False, "providers": [], "intent": {},
                         "normalized_query": None, "completed_at": None},
    "messages": lambda: {"status": "complete", "content": "", "metadata": {}, "search_id": None},
    "agent_tasks": lambda: {"status": "queued", "tokens_used": 0, "executor": None, "duration_ms": None},
    "agent_setup_runs": lambda: {"started_at": _now(), "tokens_used": 0},
    "user_daily_usage": lambda: {"searches": 0, "schedule_runs": 0, "tokens_used": 0},
}


_last = [datetime.now(UTC)]


def _now() -> str:
    """Strictly increasing (the Windows clock is coarse: rows created back to back must not tie)."""
    t = datetime.now(UTC)
    if t <= _last[0]:
        t = _last[0] + timedelta(microseconds=1)
    _last[0] = t
    return t.isoformat()


def _match(row: dict, filters: dict[str, str]) -> bool:
    for col, expr in (filters or {}).items():
        if col == "or":  # "(a.is.null,a.lt."x")"
            parts = [p.split(".", 1) for p in expr.strip("()").split(",")]
            if not any(_match(row, {c: e.replace('"', "")}) for c, e in parts):
                return False
            continue
        op, _, val = expr.partition(".")
        cur = row.get(col)
        if "->>" in col:  # a key of a jsonb column
            col, _, key = col.partition("->>")
            cur = (row.get(col) or {}).get(key)
        if op == "eq" and str(cur).lower() != val.lower() and not (isinstance(cur, bool) and str(cur).lower() == val):
            return False
        if op == "neq" and str(cur) == val:
            return False
        if op == "is" and not ((val == "null" and cur is None) or str(cur).lower() == val):
            return False
        if op == "in":
            vals = [v.strip('"') for v in val.strip("()").split(",")]
            if str(cur) not in vals:
                return False
        if op in ("gte", "lt"):
            if cur is None:
                return False
            if op == "gte" and not str(cur) >= val:
                return False
            if op == "lt" and not str(cur) < val:
                return False
    return True


class FakeDB:
    def __init__(self):
        self.tables: dict[str, list[dict]] = {}
        self.updates: list[tuple[str, dict]] = []

    def t(self, name: str) -> list[dict]:
        return self.tables.setdefault(name, [])

    async def select(self, table, *, columns="*", filters=None, order=None, limit=None, offset=None):
        rows = [dict(r) for r in self.t(table) if _match(r, filters)]
        if "product:products!inner(" in columns:  # embedded parent row
            parents = {p["id"]: p for p in self.t("products")}
            rows = [{**r, "product": dict(parents[r["product_id"]])} for r in rows if r["product_id"] in parents]
        if order:
            col, _, direction = order.split(",")[0].partition(".")
            rows.sort(key=lambda r: (r.get(col) is None, r.get(col)), reverse=direction == "desc")
        rows = rows[offset or 0:]
        return rows[:limit] if limit is not None else rows

    async def select_one(self, table, **kw):
        rows = await self.select(table, limit=1, **kw)
        return rows[0] if rows else None

    async def insert(self, table, rows, *, upsert=False, on_conflict=None, ignore_duplicates=False, returning=True):
        out = []
        for row in rows if isinstance(rows, list) else [rows]:
            row = dict(row)
            if table in UNIQUE_WHERE:
                index, cols, where = UNIQUE_WHERE[table]
                if _match(row, where) and any(_match(r, where) and all(r.get(c) == row.get(c) for c in cols)
                                              for r in self.t(table)):
                    raise DBError(409, f'{{"code":"23505","message":"violates unique constraint \\"{index}\\""}}',
                                  f"insert {table}")
            keys = UNIQUE.get(table)
            existing = None
            if keys:
                existing = next((r for r in self.t(table) if all(str(r.get(k)) == str(row.get(k)) for k in keys)),
                                None)
            if existing is not None:
                if not upsert:
                    raise RuntimeError(f"duplicate key in {table}")
                if ignore_duplicates:
                    continue
                existing.update(row)
                existing["updated_at"] = _now()
                out.append(dict(existing))
                continue
            full = {**DEFAULTS.get(table, dict)(), "id": str(uuid.uuid4()), "created_at": _now(),
                    "updated_at": _now(), **row}
            if table == "offers":
                full.setdefault("last_checked_at", _now())
            self.t(table).append(full)
            out.append(dict(full))
        return out if returning else []

    async def update(self, table, values, filters, *, returning=False):
        hit = []
        for r in self.t(table):
            if _match(r, filters):
                r.update(values)
                r["updated_at"] = _now()
                hit.append(dict(r))
        self.updates.append((table, values))
        return hit if returning else []

    async def delete(self, table, filters):
        self.tables[table] = [r for r in self.t(table) if not _match(r, filters)]

    async def rpc(self, fn, args=None):
        if fn == "claim_schedule_run":
            key = {"user_id": args["p_user_id"], "day": datetime.now(UTC).date().isoformat()}
            row = next((r for r in self.t("user_daily_usage") if all(r[k] == v for k, v in key.items())), None)
            if row is None:
                row = (await self.insert("user_daily_usage", key)) and self.t("user_daily_usage")[-1]
            if row["schedule_runs"] >= args["p_limit"]:
                return False
            row["schedule_runs"] += 1
            return True
        return []
