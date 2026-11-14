"""Thin auth routes. Hashing, Google verification, and workspace creation live in alertify."""

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.auth.errors import (
    EmailAlreadyExists,
    GoogleAccountConflict,
    GoogleEmailNotVerified,
    GoogleSignInFailed,
    GoogleTokenError,
    InvalidCredentials,
)
from alertify.auth.service import AuthContext, login, sign_in_with_google, signup
from alertify.auth.tokens import issue_token
from alertify.config import settings
from services.api.cookies import clear_session_cookie, set_session_cookie
from services.api.deps import (
    GoogleVerifier,
    get_current_context,
    get_google_verifier,
    get_session,
)
from services.api.schemas import (
    AuthResponse,
    GoogleSignInRequest,
    LoginRequest,
    SignupRequest,
    to_auth_response,
)

router = APIRouter(prefix="/v1/auth", tags=["auth"])


@router.post("/signup", status_code=201, response_model=AuthResponse)
async def signup_route(
    body: SignupRequest,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> AuthResponse:
    try:
        result = await signup(session, body.name, body.email, body.password)
    except EmailAlreadyExists as exc:
        raise HTTPException(
            status_code=409,
            detail="An account with this email already exists",
        ) from exc
    return await _commit_session(session, response, result)


@router.post("/login", response_model=AuthResponse)
async def login_route(
    body: LoginRequest,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> AuthResponse:
    try:
        result = await login(session, body.email, body.password)
    except InvalidCredentials as exc:
        raise HTTPException(status_code=401, detail="Invalid email or password") from exc
    return await _commit_session(session, response, result)


@router.post("/google", response_model=AuthResponse)
async def google_route(
    body: GoogleSignInRequest,
    response: Response,
    session: AsyncSession = Depends(get_session),
    verifier: GoogleVerifier = Depends(get_google_verifier),
) -> AuthResponse:
    if not settings.google_client_id.strip():
        raise HTTPException(status_code=503, detail="Google sign-in is not configured")
    try:
        claims = await asyncio.to_thread(verifier, body.credential, settings.google_client_id)
    except GoogleTokenError as exc:
        raise HTTPException(status_code=401, detail="Google sign-in failed") from exc
    try:
        result = await sign_in_with_google(session, claims)
    except GoogleEmailNotVerified as exc:
        raise HTTPException(
            status_code=400,
            detail="Google account email is not verified",
        ) from exc
    except GoogleAccountConflict as exc:
        raise HTTPException(
            status_code=409,
            detail="This email is already linked to a different Google account",
        ) from exc
    except (GoogleSignInFailed, InvalidCredentials) as exc:
        raise HTTPException(status_code=401, detail="Google sign-in failed") from exc
    return await _commit_session(session, response, result)


@router.get("/me", response_model=AuthResponse)
async def me_route(
    context: AuthContext = Depends(get_current_context),
) -> AuthResponse:
    return to_auth_response(context)


@router.post("/logout", status_code=204)
async def logout_route() -> Response:
    response = Response(status_code=204)
    clear_session_cookie(response)
    return response


async def _commit_session(
    session: AsyncSession,
    response: Response,
    result: AuthContext,
) -> AuthResponse:
    body = to_auth_response(result)
    user_id = result.user.id
    await session.commit()
    set_session_cookie(
        response,
        issue_token(
            user_id=user_id,
            secret=settings.auth_secret,
            ttl_seconds=settings.auth_token_ttl_seconds,
        ),
    )
    return body
