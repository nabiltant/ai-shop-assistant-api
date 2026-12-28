"""The signed-in user's own account."""

from fastapi import APIRouter, Depends, HTTPException, status

from app.db import repo
from app.deps import CurrentUser, current_user

router = APIRouter(prefix="/v1/account", tags=["account"])


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
async def delete_account(user: CurrentUser = Depends(current_user)) -> None:
    """Deletes the login account; every table holding this user's data deletes with it (on delete cascade)."""
    if not await repo.delete_account(user.id):
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "We could not delete the account. Please try again.")
