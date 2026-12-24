"""Tiny async PostgREST client for Supabase, authenticated with the service_role key (bypasses RLS).

Filters use PostgREST syntax, e.g. {"id": eq(uid), "status": in_(["queued", "running"])}.
"""

from collections.abc import Iterable
from typing import Any

import httpx

from app.config import get_settings
from app.core.http import client


class DBError(RuntimeError):
    def __init__(self, status: int, body: str, op: str):
        super().__init__(f"{op} failed [{status}]: {body[:500]}")
        self.status = status
        self.body = body


def eq(v: Any) -> str:
    return f"eq.{_fmt(v)}"


def lt(v: Any) -> str:
    return f"lt.{_fmt(v)}"


def gte(v: Any) -> str:
    return f"gte.{_fmt(v)}"


def is_(v: str) -> str:  # null | true | false
    return f"is.{v}"


def in_(values: Iterable[Any]) -> str:
    quoted = ",".join('"' + str(v).replace('"', '\\"') + '"' for v in values)
    return f"in.({quoted})"


def _fmt(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


class PostgREST:
    def _http(self) -> httpx.AsyncClient:
        s = get_settings()
        return client(
            "supabase",
            base_url=f"{s.supabase_url.rstrip('/')}/rest/v1",
            headers={
                "apikey": s.supabase_service_role_key,
                "Authorization": f"Bearer {s.supabase_service_role_key}",
                "Content-Type": "application/json",
            },
        )

    @staticmethod
    def _check(r: httpx.Response, op: str) -> None:
        if r.status_code >= 400:
            raise DBError(r.status_code, r.text, op)

    async def select(
        self,
        table: str,
        *,
        columns: str = "*",
        filters: dict[str, str] | None = None,
        order: str | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> list[dict]:
        params: dict[str, Any] = {"select": columns, **(filters or {})}
        if order:
            params["order"] = order
        if limit is not None:
            params["limit"] = limit
        if offset:
            params["offset"] = offset
        r = await self._http().get(f"/{table}", params=params)
        self._check(r, f"select {table}")
        return r.json()

    async def select_one(self, table: str, **kw) -> dict | None:
        rows = await self.select(table, limit=1, **kw)
        return rows[0] if rows else None

    async def insert(
        self,
        table: str,
        rows: dict | list[dict],
        *,
        upsert: bool = False,
        on_conflict: str | None = None,
        ignore_duplicates: bool = False,
        returning: bool = True,
    ) -> list[dict]:
        prefer = ["return=representation" if returning else "return=minimal"]
        params: dict[str, str] = {}
        if upsert:
            prefer.append("resolution=ignore-duplicates" if ignore_duplicates else "resolution=merge-duplicates")
            if on_conflict:
                params["on_conflict"] = on_conflict
        if isinstance(rows, list):
            # PostgREST bulk insert needs every row to have the same keys
            prefer.append("missing=default")
        r = await self._http().post(f"/{table}", json=rows, params=params, headers={"Prefer": ",".join(prefer)})
        self._check(r, f"insert {table}")
        return r.json() if returning and r.content else []

    async def update(
        self, table: str, values: dict, filters: dict[str, str], *, returning: bool = False
    ) -> list[dict]:
        prefer = "return=representation" if returning else "return=minimal"
        r = await self._http().patch(f"/{table}", json=values, params=filters, headers={"Prefer": prefer})
        self._check(r, f"update {table}")
        return r.json() if returning and r.content else []

    async def delete(self, table: str, filters: dict[str, str]) -> None:
        r = await self._http().delete(f"/{table}", params=filters)
        self._check(r, f"delete {table}")

    async def rpc(self, fn: str, args: dict | None = None) -> Any:
        r = await self._http().post(f"/rpc/{fn}", json=args or {})
        self._check(r, f"rpc {fn}")
        return r.json() if r.content else None


db = PostgREST()
