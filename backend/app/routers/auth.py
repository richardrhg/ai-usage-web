from __future__ import annotations

import logging
import re
import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from ..crypto import (
    generate_session_token,
    hash_password,
    hash_session_token,
    verify_password,
)
from ..config import Settings
from ..database import Database
from ..deps import get_auth_limiter, get_db, get_optional_user
from ..rate_limit import AuthRateLimiter
from ..schemas import AuthCredentialsRequest, AuthSessionResponse, UserOut

router = APIRouter(prefix="/api/auth", tags=["auth"])
logger = logging.getLogger("ai_usage_web.auth")

USERNAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{2,64}$")
REGISTRATION_CLOSED_DETAIL = "目前伺服器已關閉公開註冊"

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
_warned_secure_cookie_over_http = False


def _registration_open(settings: Settings, db: Database) -> bool:
    """註冊是否開放：管理者明確開啟，或這是還沒有任何帳號的全新部署（建立第一個帳號）。"""
    return settings.allow_registration or db.count_users() == 0


def _client_ip(request: Request) -> str:
    # 掛在反向代理後面時，要設定 FORWARDED_ALLOW_IPS 讓 uvicorn 採信代理帶來的來源 IP，
    # 否則這裡看到的都是代理的 IP（限流仍然有效，只是所有人共用同一個 IP 額度）。
    return request.client.host if request.client else "unknown"


def _too_many_requests(retry_after: int, detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=detail,
        headers={"Retry-After": str(retry_after)},
    )


def _warn_if_secure_cookie_over_http(request: Request) -> None:
    """COOKIE_SECURE=1 卻用純 HTTP 連線時，瀏覽器會直接丟掉 Cookie，看起來像「登入成功又被登出」。

    這種設定錯誤很難從畫面看出來，所以在伺服器端留一次警告。
    """
    global _warned_secure_cookie_over_http
    if _warned_secure_cookie_over_http:
        return
    forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    scheme = forwarded or request.url.scheme
    host = (request.url.hostname or "").lower()
    if scheme == "https" or host in _LOOPBACK_HOSTS:
        return
    _warned_secure_cookie_over_http = True
    logger.warning(
        "COOKIE_SECURE=1 但這個登入請求看起來不是 HTTPS（host=%s）：瀏覽器不會保存登入 Cookie。"
        "請改用 HTTPS 反向代理並讓它帶上 X-Forwarded-Proto；"
        "若確定只在可信任的內網用 HTTP，才設 COOKIE_SECURE=0。",
        host,
    )


def _set_session_cookie(request: Request, response: Response, raw_token: str) -> None:
    settings = request.app.state.settings
    if settings.cookie_secure:
        _warn_if_secure_cookie_over_http(request)
    response.set_cookie(
        key=settings.cookie_name,
        value=raw_token,
        max_age=settings.session_ttl_seconds,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        path="/",
    )


@router.get("/me", response_model=AuthSessionResponse, operation_id="getAuthSession")
async def get_me(
    request: Request,
    user: dict[str, Any] | None = Depends(get_optional_user),
    db: Database = Depends(get_db),
) -> AuthSessionResponse:
    allow_reg = _registration_open(request.app.state.settings, db)
    if user is None:
        return AuthSessionResponse(authenticated=False, user=None, allow_registration=allow_reg)
    return AuthSessionResponse(
        authenticated=True,
        user=UserOut(**user),
        allow_registration=allow_reg,
    )


@router.post("/register", response_model=AuthSessionResponse, operation_id="registerUser")
async def register(
    payload: AuthCredentialsRequest,
    request: Request,
    response: Response,
    db: Database = Depends(get_db),
    limiter: AuthRateLimiter = Depends(get_auth_limiter),
) -> AuthSessionResponse:
    settings = request.app.state.settings
    # 註冊關閉時只放行「第一個帳號」，讓全新部署不必先開放公開註冊就能初始化。
    first_account_only = not settings.allow_registration
    if first_account_only and db.count_users() > 0:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=REGISTRATION_CLOSED_DETAIL,
        )
    username = payload.username.strip()
    if not USERNAME_RE.match(username):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="帳號僅允許英數字、底線、點與連字號 (2~64 字元)",
        )

    # 先限流再做密碼雜湊（PBKDF2 很吃 CPU），成功或失敗的嘗試都算一次。
    ip_key = _client_ip(request)
    retry_after = limiter.register_by_ip.retry_after(ip_key)
    if retry_after > 0:
        raise _too_many_requests(retry_after, "註冊嘗試次數過多，請稍後再試")
    limiter.register_by_ip.hit(ip_key)

    try:
        user = db.create_user(
            username,
            hash_password(payload.password),
            only_if_no_users=first_account_only,
        )
    except sqlite3.IntegrityError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="此帳號名稱已被註冊",
        ) from None
    if user is None:
        # 同時有人搶先建立了第一個帳號。
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=REGISTRATION_CLOSED_DETAIL,
        )

    raw_session = generate_session_token()
    db.create_session(hash_session_token(raw_session), user["id"], settings.session_ttl_seconds)
    _set_session_cookie(request, response, raw_session)
    return AuthSessionResponse(
        authenticated=True,
        user=UserOut(**user),
        allow_registration=_registration_open(settings, db),
    )


@router.post("/login", response_model=AuthSessionResponse, operation_id="loginUser")
async def login(
    payload: AuthCredentialsRequest,
    request: Request,
    response: Response,
    db: Database = Depends(get_db),
    limiter: AuthRateLimiter = Depends(get_auth_limiter),
) -> AuthSessionResponse:
    settings = request.app.state.settings
    username = payload.username.strip()
    # 帳號名稱在資料庫是不分大小寫的，限流的 key 也要一致。
    user_key = username.lower()
    ip_key = _client_ip(request)

    # 失敗次數超過門檻就先擋下，連正確密碼也要等（否則等於沒有限流），也不做密碼雜湊。
    retry_after = max(
        limiter.login_by_username.retry_after(user_key),
        limiter.login_by_ip.retry_after(ip_key),
    )
    if retry_after > 0:
        raise _too_many_requests(retry_after, "登入失敗次數過多，請稍後再試")

    row = db.get_user_by_username(username)
    if row is None or not verify_password(payload.password, str(row["password_hash"])):
        limiter.login_by_username.hit(user_key)
        limiter.login_by_ip.hit(ip_key)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="帳號或密碼錯誤",
        )
    # 登入成功只清掉這個帳號的失敗紀錄；IP 的紀錄不清，
    # 不然攻擊者可以穿插登入自己的帳號來歸零。
    limiter.login_by_username.reset(user_key)

    user = {
        "id": int(row["id"]),
        "username": str(row["username"]),
        "created_at": int(row["created_at"]),
    }
    raw_session = generate_session_token()
    db.create_session(hash_session_token(raw_session), user["id"], settings.session_ttl_seconds)
    _set_session_cookie(request, response, raw_session)
    return AuthSessionResponse(
        authenticated=True,
        user=UserOut(**user),
        allow_registration=_registration_open(settings, db),
    )


@router.post("/logout", response_model=AuthSessionResponse, operation_id="logoutUser")
async def logout(
    request: Request,
    response: Response,
    db: Database = Depends(get_db),
) -> AuthSessionResponse:
    settings = request.app.state.settings
    raw_token = request.cookies.get(settings.cookie_name)
    if raw_token:
        db.delete_session(hash_session_token(raw_token))
    response.delete_cookie(key=settings.cookie_name, path="/")
    return AuthSessionResponse(
        authenticated=False,
        user=None,
        allow_registration=_registration_open(settings, db),
    )
