"""
JWT authentication and password hashing.

Provides:
  - Password hashing (passlib bcrypt)
  - JWT access token creation / verification (HS256, 7-day expiry); a password
    change invalidates the tokens issued before it, disabling an account all of
    its tokens
  - FastAPI dependencies: get_current_user (JWT), get_api_or_jwt_user (combined)
"""

import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, Optional, Set, Tuple

import jwt
from fastapi import HTTPException, Security
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from passlib.context import CryptContext

from core.config import config

# JWT secret — use env var or generate a random one (note: random secret invalidates
# all tokens on restart, so set JWT_SECRET in .env for production use).
# An empty JWT_SECRET (key present but blank) is treated as unset: signing with an
# empty key would let anyone forge tokens, so fall back to a random secret instead.
JWT_SECRET = os.environ.get("JWT_SECRET") or uuid.uuid4().hex
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_DAYS = 7

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

# user_id -> epoch second of the last password change: earlier tokens are dead.
# In memory because this check runs on every request; the DB holds the durable
# copy (load_token_floors at boot). One worker process, like run_registry.
_token_floors: Dict[str, int] = {}


def load_token_floors(changed_at: Dict[str, str]) -> None:
    """Boot: restore the floors from users.password_changed_at."""
    _token_floors.clear()
    for user_id, stamp in changed_at.items():
        _token_floors[user_id] = int(datetime.fromisoformat(stamp).timestamp())


def invalidate_tokens_before(user_id: str, stamp: str) -> None:
    _token_floors[user_id] = int(datetime.fromisoformat(stamp).timestamp())


# Disabled accounts: their tokens stop verifying at once. Same reasoning as the
# floors: every request checks this, and users.disabled_at is the durable copy.
_disabled_users: Set[str] = set()


def load_disabled_users(user_ids: Iterable[str]) -> None:
    """Boot: restore the set from users.disabled_at."""
    _disabled_users.clear()
    _disabled_users.update(user_ids)


def set_user_disabled(user_id: str, disabled: bool) -> None:
    (_disabled_users.add if disabled else _disabled_users.discard)(user_id)


def is_user_disabled(user_id: Optional[str]) -> bool:
    return user_id in _disabled_users

# Security schemes
api_key_header = APIKeyHeader(name=config.API_KEY_NAME, auto_error=False)
bearer_scheme = HTTPBearer(auto_error=False)


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return pwd_context.verify(plain_password, hashed_password)


def create_access_token(user_id: str, username: str) -> str:
    expire = datetime.now(timezone.utc) + timedelta(days=JWT_EXPIRE_DAYS)
    payload = {
        "sub": user_id,
        "username": username,
        "exp": expire,
        "iat": datetime.now(timezone.utc),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def decode_access_token(token: str) -> Optional[dict]:
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except jwt.ExpiredSignatureError:
        return None
    except jwt.InvalidTokenError:
        return None
    if payload.get("iat", 0) < _token_floors.get(payload.get("sub"), 0):
        return None
    if payload.get("sub") in _disabled_users:
        return None
    return payload


async def get_current_user(
    bearer: Optional[HTTPAuthorizationCredentials] = Security(bearer_scheme),
) -> Tuple[str, str]:
    """Validate JWT and return (user_id, username). Raises 401 on failure."""
    if not bearer or not bearer.credentials:
        raise HTTPException(status_code=401, detail="Missing authorization token")

    payload = decode_access_token(bearer.credentials)
    if payload is None:
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    return payload["sub"], payload["username"]


async def get_api_or_jwt_user(
    api_key: Optional[str] = Security(api_key_header),
    bearer: Optional[HTTPAuthorizationCredentials] = Security(bearer_scheme),
) -> Tuple[str, str]:
    """
    Combined auth: accepts either a valid API key OR a valid JWT Bearer token.
    Returns (user_id, username). For API key auth, user_id is 'api' and username is 'api':
    it reaches only owner-less rows (routers.common._owns) and is never an admin.
    Raises 401 if neither is valid.
    """
    # Try JWT first
    if bearer and bearer.credentials:
        payload = decode_access_token(bearer.credentials)
        if payload is not None:
            return payload["sub"], payload["username"]

    # Fall back to API key (off unless DRA_API_KEYS is set). It is for scripts:
    # it must never reach a browser — the web app signs in with the JWT alone.
    if api_key and api_key in config.API_KEYS:
        return "api", "api"

    raise HTTPException(status_code=401, detail="Invalid authentication credentials")
