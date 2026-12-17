"""Auth: verify the Supabase access token the Expo app sends as `Authorization: Bearer <jwt>`."""

import asyncio
import hmac
from functools import lru_cache

import jwt
from fastapi import Depends, Header, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from app.config import get_settings

_bearer = HTTPBearer(auto_error=False)
_ALLOWED_ALGS = {"HS256", "RS256", "ES256"}


class CurrentUser(BaseModel):
    id: str
    email: str | None = None


@lru_cache
def _jwks_client() -> jwt.PyJWKClient:
    url = get_settings().supabase_url.rstrip("/") + "/auth/v1/.well-known/jwks.json"
    return jwt.PyJWKClient(url, cache_keys=True, lifespan=3600)


async def decode_token(token: str) -> dict:
    s = get_settings()
    try:
        alg = jwt.get_unverified_header(token).get("alg")
    except jwt.PyJWTError as e:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid token") from e
    if alg not in _ALLOWED_ALGS:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "unsupported token algorithm")
    if alg == "HS256" and not s.supabase_jwt_secret:
        return await _verify_with_gotrue(token)
    try:
        if alg == "HS256":
            key = s.supabase_jwt_secret
        else:
            key = (await asyncio.to_thread(_jwks_client().get_signing_key_from_jwt, token)).key
        return jwt.decode(token, key, algorithms=[alg], audience=s.supabase_jwt_audience,
                          options={"require": ["exp", "sub"]})
    except jwt.ExpiredSignatureError as e:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "token expired") from e
    except jwt.PyJWTError as e:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid token") from e


_gotrue_cache: dict[str, tuple[float, dict]] = {}


async def _verify_with_gotrue(token: str) -> dict:
    """No JWT secret configured: ask Supabase Auth itself (GET /auth/v1/user). Cached 60 s per token."""
    import time

    from app.core.http import client

    hit = _gotrue_cache.get(token)
    if hit and time.monotonic() - hit[0] < 60:
        return hit[1]
    s = get_settings()
    r = await client("gotrue").get(f"{s.supabase_url.rstrip('/')}/auth/v1/user", timeout=10,
                                   headers={"apikey": s.supabase_service_role_key, "Authorization": f"Bearer {token}"})
    if r.status_code != 200:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid token")
    user = r.json()
    claims = {"sub": user["id"], "email": user.get("email"), "role": user.get("role") or "authenticated"}
    if len(_gotrue_cache) > 5000:
        _gotrue_cache.clear()
    _gotrue_cache[token] = (time.monotonic(), claims)
    return claims


async def current_user(creds: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> CurrentUser:
    if creds is None or creds.scheme.lower() != "bearer":
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing bearer token",
                            headers={"WWW-Authenticate": "Bearer"})
    claims = await decode_token(creds.credentials)
    if claims.get("role") != "authenticated":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "user session required")
    return CurrentUser(id=claims["sub"], email=claims.get("email"))


async def require_admin(x_admin_key: str = Header(default="")) -> None:
    key = get_settings().admin_api_key
    if not key or not hmac.compare_digest(x_admin_key, key):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "admin key required")
