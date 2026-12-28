"""Public web pages: privacy and support (App Store Connect needs their addresses) and the Supabase Auth emails."""

from pathlib import Path
from typing import Literal

from fastapi import APIRouter
from fastapi.responses import FileResponse

router = APIRouter(tags=["pages"])
PAGES = Path(__file__).resolve().parent.parent / "pages"


def _page(name: str) -> FileResponse:
    return FileResponse(PAGES / name, media_type="text/html; charset=utf-8")


@router.get("/privacy")
async def privacy() -> FileResponse:
    return _page("privacy.html")


@router.get("/support")
async def support() -> FileResponse:
    return _page("support.html")


@router.get("/email/{name}.html")
async def email_template(name: Literal["confirmation", "recovery"]) -> FileResponse:
    """Read by Supabase Auth, which puts the code in place of `{{ .Token }}`."""
    return _page(f"email-{name}.html")
