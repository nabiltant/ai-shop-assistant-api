"""Sign in with Apple: cancel the user's Apple login when the account is deleted (an App Store rule)."""

import logging
import time

import jwt

from app.config import get_settings
from app.core.http import client

log = logging.getLogger(__name__)

APPLE = "https://appleid.apple.com"


def _client_secret() -> str:
    s = get_settings()
    now = int(time.time())
    # the .p8 key may be stored on one line with "\n" in place of line breaks
    key = s.apple_private_key.replace("\\n", "\n")
    return jwt.encode({"iss": s.apple_team_id, "iat": now, "exp": now + 300, "aud": APPLE, "sub": s.apple_client_id},
                      key, algorithm="ES256", headers={"kid": s.apple_key_id})


async def revoke(code: str) -> bool:
    """`code` is the fresh authorization code from the app. True = Apple cancelled the login. Never raises."""
    s = get_settings()
    if not (s.apple_team_id and s.apple_key_id and s.apple_private_key):
        log.warning("Apple login not cancelled: APPLE_TEAM_ID, APPLE_KEY_ID or APPLE_PRIVATE_KEY is not set")
        return False
    try:
        auth = {"client_id": s.apple_client_id, "client_secret": _client_secret()}
        r = await client("apple").post(f"{APPLE}/auth/token", timeout=10,
                                       data={**auth, "grant_type": "authorization_code", "code": code})
        r.raise_for_status()
        r = await client("apple").post(f"{APPLE}/auth/revoke", timeout=10,
                                       data={**auth, "token": r.json()["refresh_token"],
                                             "token_type_hint": "refresh_token"})
        r.raise_for_status()
    except Exception as e:  # noqa: BLE001
        log.warning("Apple login not cancelled: %s", type(e).__name__)
        return False
    return True
