"""
Accounts: register (open, or invite-gated) / login / me / change password, and
the admin's invite management and account disabling.
"""

import asyncio
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from core import login_limit, run_registry, setup_code, user_events
from core.auth import (
    create_access_token,
    get_current_user,
    hash_password,
    invalidate_tokens_before,
    set_user_disabled as block_user_tokens,
    verify_password,
)
from core.config import config
from core.db import (
    InviteRequiredError,
    SetupCodeRequiredError,
    create_invite,
    get_user_by_id,
    get_user_by_username,
    has_users,
    list_invites,
    register_user,
    registration_needs_invite,
    revoke_invite,
    set_user_disabled,
    update_password,
)
from routers.common import _is_admin, _owner_id_of, require_admin

router = APIRouter()

PASSWORD_MIN_CHARS = 8
INVITE_TTL_DAYS = 7
INVITE_NOTE_MAX_CHARS = 60


async def _user_view(user: dict) -> dict:
    return {
        "id": user["id"],
        "username": user["username"],
        "created_at": user["created_at"],
        "is_admin": await _is_admin(user),
    }


def _check_new_password(password: str) -> None:
    if len(password) < PASSWORD_MIN_CHARS:
        raise HTTPException(status_code=400, detail=f"密码长度不能少于 {PASSWORD_MIN_CHARS} 位")


def _client_host(request: Request) -> Optional[str]:
    return request.client.host if request.client else None


def _throttle(keys) -> None:
    """Count a password attempt; 429 when there were too many (login_limit)."""
    wait = login_limit.begin(keys)
    if wait:
        raise HTTPException(status_code=429, headers={"Retry-After": str(wait)},
                            detail=f"密码错误次数过多，请 {(wait + 59) // 60} 分钟后再试")


# ── Auth Endpoints ────────────────────────────────────────────────────────


class RegisterRequest(BaseModel):
    username: str
    password: str
    invite_code: Optional[str] = None


class LoginRequest(BaseModel):
    username: str
    password: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


@router.get("/auth/registration")
async def auth_registration():
    """Whether the register page should ask for an invite code, or for the
    setup code (the deployment has no account yet: setup_code.py)."""
    return {"invite_required": await registration_needs_invite(config.registration_open),
            "setup_required": not await has_users()}


@router.post("/auth/register")
async def auth_register(request: RegisterRequest):
    """Register a new user. Returns user + JWT token."""
    username = request.username.strip()
    if not username or len(username) < 1 or len(username) > 30:
        raise HTTPException(status_code=400, detail="Username must be 1-30 characters")
    _check_new_password(request.password)

    # bcrypt is deliberately slow (~250 ms) — off the event loop, or every
    # login stalls all live SSE streams on the single worker.
    password_hash = await asyncio.to_thread(hash_password, request.password)
    expected = await asyncio.to_thread(setup_code.read)
    try:
        user = await register_user(
            username, password_hash,
            invite_code=(request.invite_code or "").strip(),
            open_registration=config.registration_open,
            bootstrap_usernames=config.admin_usernames,
            setup_code=expected,
        )
    except SetupCodeRequiredError:
        if expected is None:
            await setup_code.prepare()   # the file went missing: a new one, logged
        raise HTTPException(status_code=403, detail=f"初始化码不对。它在启动 Javis 的终端和后端日志里，"
                                                    f"也在服务器上数据库旁的 {setup_code.FILE_NAME} 文件里")
    except InviteRequiredError:
        raise HTTPException(status_code=403, detail="邀请码无效或已失效，请向管理员索取")
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    if expected is not None:
        # Used by this first account, or stale (accounts exist): gone either way.
        await asyncio.to_thread(setup_code.remove)

    token = create_access_token(user["id"], user["username"])
    return {"user": await _user_view(user), "token": token}


@router.post("/auth/login")
async def auth_login(request: LoginRequest, host: Optional[str] = Depends(_client_host)):
    """Login with username + password. Returns user + JWT token."""
    username = request.username.strip()
    keys = login_limit.login_keys(username, host)
    _throttle(keys)
    user = await get_user_by_username(username)
    if not user or not await asyncio.to_thread(verify_password, request.password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid username or password")
    login_limit.succeeded(keys)

    # After the password check, so only the account's owner learns it is disabled.
    if user["disabled_at"]:
        raise HTTPException(status_code=403, detail="账号已被停用，请联系管理员")

    token = create_access_token(user["id"], user["username"])
    return {"user": await _user_view(user), "token": token}


@router.get("/auth/me")
async def auth_me(current: tuple = Depends(get_current_user)):
    """Return current user info from JWT."""
    user_id, username = current
    user = await get_user_by_id(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return {"user": await _user_view(user)}


@router.post("/auth/password")
async def auth_change_password(request: ChangePasswordRequest, current: tuple = Depends(get_current_user)):
    """Change the caller's password. Every token issued before this stops
    working (other devices, a leaked token); the response carries a fresh one
    for this session."""
    user = await get_user_by_id(current[0])
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    # A stolen token must not be a way to guess the password either.
    keys = login_limit.password_change_keys(user["id"])
    _throttle(keys)
    # 400, not 401: the frontend treats a 401 as an expired session and logs out.
    if not await asyncio.to_thread(verify_password, request.current_password, user["password_hash"]):
        raise HTTPException(status_code=400, detail="当前密码不正确")
    login_limit.succeeded(keys)
    _check_new_password(request.new_password)

    password_hash = await asyncio.to_thread(hash_password, request.new_password)
    changed_at = await update_password(user["id"], password_hash)
    invalidate_tokens_before(user["id"], changed_at)
    # A changed password cuts other devices off: their Javis push
    # subscriptions too (javis.md §P3.23). This browser re-subscribes.
    from javis import javis_db
    await javis_db.delete_push_subscriptions_of(user["id"])
    return {"token": create_access_token(user["id"], user["username"])}


# ── Invites (admin) ───────────────────────────────────────────────────────


class CreateInviteRequest(BaseModel):
    note: str = ""


def _invite_status(invite: dict, now: str) -> str:
    if invite["used_at"]:
        return "used"
    if invite["revoked_at"]:
        return "revoked"
    return "active" if invite["expires_at"] > now else "expired"


@router.get("/admin/invites")
async def admin_list_invites(_admin: tuple = Depends(require_admin)):
    now = datetime.now(timezone.utc).isoformat()
    invites = await list_invites()
    return {"invites": [{**i, "status": _invite_status(i, now)} for i in invites]}


@router.post("/admin/invites")
async def admin_create_invite(request: CreateInviteRequest, admin: tuple = Depends(require_admin)):
    """A single-use code, valid for INVITE_TTL_DAYS."""
    code = secrets.token_urlsafe(12)
    expires_at = (datetime.now(timezone.utc) + timedelta(days=INVITE_TTL_DAYS)).isoformat()
    await create_invite(code, _owner_id_of(admin), request.note.strip()[:INVITE_NOTE_MAX_CHARS], expires_at)
    return {"code": code, "expires_at": expires_at}


@router.delete("/admin/invites/{code}")
async def admin_revoke_invite(code: str, _admin: tuple = Depends(require_admin)):
    if not await revoke_invite(code):
        raise HTTPException(status_code=404, detail="邀请码不存在或已被使用")
    return {"ok": True}


# ── Disabling accounts (admin) ────────────────────────────────────────────


@router.post("/admin/users/{user_id}/disable")
async def admin_disable_user(user_id: str, _admin: tuple = Depends(require_admin)):
    """Cut an account off now: its tokens stop verifying, its runs stop, its
    open tabs sign out and its scheduled tasks stop firing. Its data stays.
    Admins can't be disabled (which covers disabling yourself): remove the name
    from DRA_ADMIN_USERNAMES first."""
    user = await get_user_by_id(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if await _is_admin(user):
        raise HTTPException(status_code=400, detail="不能停用管理员账号")
    await set_user_disabled(user_id, True)
    # No await from here on: a request past auth can't slip between these. The
    # run endpoints re-check is_user_disabled right before start_run.
    block_user_tokens(user_id, True)
    cancelled = run_registry.cancel_runs_of(user_id)
    user_events.disconnect(user_id)
    # Its browsers stop getting Javis notices (javis.md §P3.23).
    from javis import javis_db
    await javis_db.delete_push_subscriptions_of(user_id)
    return {"ok": True, "cancelled_runs": cancelled}


@router.post("/admin/users/{user_id}/enable")
async def admin_enable_user(user_id: str, _admin: tuple = Depends(require_admin)):
    """Restore an account. Tokens that haven't expired work again."""
    if not await get_user_by_id(user_id):
        raise HTTPException(status_code=404, detail="User not found")
    await set_user_disabled(user_id, False)
    block_user_tokens(user_id, False)
    return {"ok": True}
