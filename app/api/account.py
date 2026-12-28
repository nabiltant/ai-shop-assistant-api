"""The signed-in user's own account."""

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from app.core import apple
from app.db import repo
from app.deps import CurrentUser, current_user

router = APIRouter(prefix="/v1/account", tags=["account"])


class DeleteAccount(BaseModel):
    # sent by iOS for a "Sign in with Apple" account
    apple_code: str | None = Field(default=None, max_length=2000)


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
async def delete_account(body: DeleteAccount | None = None, user: CurrentUser = Depends(current_user)) -> None:
    """Deletes the login account; every table holding this user's data deletes with it (on delete cascade)."""
    if body and body.apple_code:
        await apple.revoke(body.apple_code)  # a failure here must not keep the account alive
    if not await repo.delete_account(user.id):
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "We could not delete the account. Please try again.")
