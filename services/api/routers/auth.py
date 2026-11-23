"""Thin auth routes. Hashing, Google verification, and workspace creation live in alertify."""

import asyncio

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.auth.errors import (
    EmailAlreadyExists,
    EmailUnverified,
    GoogleAccountConflict,
    GoogleEmailMismatch,
    GoogleEmailNotVerified,
    GooglePasswordRequired,
    GoogleSignInFailed,
    GoogleTokenError,
    InvalidAccountToken,
    InvalidCredentials,
    InvalidEmailCode,
    InvalidToken,
)
from alertify.auth.mail import send_password_reset_email, send_signup_code_email
from alertify.auth.service import (
    AuthContext,
    confirm_email_code,
    link_google,
    login,
    resend_email_code,
    reset_password,
    revoke_session,
    sign_in_with_google,
    signup,
    user_by_email,
    verify_email,
)
from alertify.auth.tokens import (
    issue_token,
    read_email_verify_token,
    read_password_reset_token,
    read_session,
)
from alertify.config import settings
from services.api.cookies import clear_session_cookie, set_session_cookie
from services.api.deps import (
    GoogleVerifier,
    get_google_verifier,
    get_session,
)
from services.api.limits import (
    limit_forgot,
    limit_google,
    limit_google_link,
    limit_login,
    limit_logout,
    limit_otp_resend,
    limit_reset,
    limit_session_read,
    limit_signup,
    limit_verify,
)
from services.api.schemas import (
    AuthResponse,
    ForgotRequest,
    GoogleSignInRequest,
    LoginRequest,
    OtpConfirmRequest,
    OtpResendRequest,
    ResetPasswordRequest,
    SignupAccepted,
    SignupRequest,
    VerifyEmailRequest,
    to_auth_response,
)

router = APIRouter(prefix="/v1/auth", tags=["auth"])

_LINK_EXPIRED = "This link is invalid or has expired"
_CODE_REJECTED = "That code is wrong or has expired"
_CODE_REQUIRED = "Enter the code sent to your email"
_GOOGLE_EMAIL = "This Google account uses a different email"
_GOOGLE_LINKED = "This email is already linked to a different Google account"
_GOOGLE_PASSWORD = "Sign in with your password to use this email"


@router.post("/signup", status_code=201, response_model=SignupAccepted)
async def signup_route(
    body: SignupRequest,
    background_tasks: BackgroundTasks,
    _: None = Depends(limit_signup),
    session: AsyncSession = Depends(get_session),
) -> SignupAccepted:
    try:
        result = await signup(session, body.name, body.email, body.password)
    except EmailAlreadyExists as exc:
        raise HTTPException(
            status_code=409,
            detail="Log in with that email, or reset the password.",
        ) from exc
    email = result.user.email
    code = result.code
    await session.commit()
    _schedule_code_mail(background_tasks, recipient=email, code=code)
    return SignupAccepted(email=email)


@router.post("/otp", response_model=AuthResponse)
async def otp_route(
    body: OtpConfirmRequest,
    response: Response,
    _: None = Depends(limit_verify),
    session: AsyncSession = Depends(get_session),
) -> AuthResponse:
    try:
        result = await confirm_email_code(session, body.email, body.code)
    except InvalidEmailCode as exc:
        await session.commit()
        raise HTTPException(status_code=400, detail=_CODE_REJECTED) from exc
    return await _commit_session(session, response, result)


@router.post("/otp/resend", status_code=204)
async def otp_resend_route(
    body: OtpResendRequest,
    background_tasks: BackgroundTasks,
    _: None = Depends(limit_otp_resend),
    session: AsyncSession = Depends(get_session),
) -> Response:
    issued = await resend_email_code(session, body.email)
    await session.commit()
    if issued is not None:
        _schedule_code_mail(
            background_tasks,
            recipient=issued.recipient,
            code=issued.code,
        )
    return Response(status_code=204)


@router.post("/login", response_model=AuthResponse)
async def login_route(
    body: LoginRequest,
    response: Response,
    background_tasks: BackgroundTasks,
    _: None = Depends(limit_login),
    session: AsyncSession = Depends(get_session),
) -> AuthResponse | JSONResponse:
    try:
        result = await login(session, body.email, body.password)
    except InvalidCredentials as exc:
        raise HTTPException(status_code=401, detail="Invalid email or password") from exc
    except EmailUnverified as exc:
        # Returned, not raised. An HTTPException response drops background tasks,
        # so the new code would be committed and never mailed.
        recipient = exc.recipient
        code = exc.code
        await session.commit()
        _schedule_code_mail(background_tasks, recipient=recipient, code=code)
        return JSONResponse(status_code=403, content={"detail": _CODE_REQUIRED})
    return await _commit_session(session, response, result)


@router.post("/google", response_model=AuthResponse)
async def google_route(
    body: GoogleSignInRequest,
    response: Response,
    _: None = Depends(limit_google),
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
    except GooglePasswordRequired as exc:
        raise HTTPException(status_code=409, detail=_GOOGLE_PASSWORD) from exc
    except GoogleAccountConflict as exc:
        raise HTTPException(status_code=409, detail=_GOOGLE_LINKED) from exc
    except (GoogleSignInFailed, InvalidCredentials) as exc:
        raise HTTPException(status_code=401, detail="Google sign-in failed") from exc
    return await _commit_session(session, response, result)


@router.post("/verify", status_code=204)
async def verify_route(
    body: VerifyEmailRequest,
    _: None = Depends(limit_verify),
    session: AsyncSession = Depends(get_session),
) -> Response:
    user_id = read_email_verify_token(body.token, secret=settings.auth_secret)
    if user_id is None:
        raise HTTPException(status_code=400, detail=_LINK_EXPIRED)
    try:
        await verify_email(session, user_id)
    except InvalidAccountToken as exc:
        raise HTTPException(status_code=400, detail=_LINK_EXPIRED) from exc
    await session.commit()
    return Response(status_code=204)


@router.post("/forgot", status_code=204)
async def forgot_route(
    body: ForgotRequest,
    _: None = Depends(limit_forgot),
    session: AsyncSession = Depends(get_session),
) -> Response:
    user = await user_by_email(session, body.email)
    if user is not None:
        await _send_quietly(send_password_reset_email(user_id=user.id, recipient=user.email))
    return Response(status_code=204)


@router.post("/reset", response_model=AuthResponse)
async def reset_route(
    body: ResetPasswordRequest,
    response: Response,
    _: None = Depends(limit_reset),
    session: AsyncSession = Depends(get_session),
) -> AuthResponse:
    grant = read_password_reset_token(body.token, secret=settings.auth_secret)
    if grant is None:
        raise HTTPException(status_code=400, detail=_LINK_EXPIRED)
    try:
        result = await reset_password(
            session,
            grant.user_id,
            body.password,
            nonce=grant.nonce,
            expires_at=grant.expires_at,
        )
    except (InvalidAccountToken, InvalidCredentials) as exc:
        raise HTTPException(status_code=400, detail=_LINK_EXPIRED) from exc
    return await _commit_session(session, response, result)


@router.post("/google/link", response_model=AuthResponse)
async def google_link_route(
    body: GoogleSignInRequest,
    context: AuthContext = Depends(limit_google_link),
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
        result = await link_google(session, context.user.id, claims)
    except GoogleEmailNotVerified as exc:
        raise HTTPException(
            status_code=400,
            detail="Google account email is not verified",
        ) from exc
    except GoogleEmailMismatch as exc:
        raise HTTPException(status_code=409, detail=_GOOGLE_EMAIL) from exc
    except GoogleAccountConflict as exc:
        raise HTTPException(status_code=409, detail=_GOOGLE_LINKED) from exc
    except (GoogleSignInFailed, InvalidCredentials) as exc:
        raise HTTPException(status_code=401, detail="Google sign-in failed") from exc
    body_out = to_auth_response(result)
    await session.commit()
    return body_out


@router.get("/me", response_model=AuthResponse)
async def me_route(
    context: AuthContext = Depends(limit_session_read),
) -> AuthResponse:
    return to_auth_response(context)


@router.post("/logout", status_code=204)
async def logout_route(
    request: Request,
    _: None = Depends(limit_logout),
    session: AsyncSession = Depends(get_session),
) -> Response:
    token = request.cookies.get(settings.auth_cookie_name)
    if token:
        try:
            user_id, version = read_session(token, secret=settings.auth_secret)
        except InvalidToken:
            user_id = None
        if user_id is not None:
            await revoke_session(session, user_id, version)
            await session.commit()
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
    version = result.user.session_version
    await session.commit()
    set_session_cookie(
        response,
        issue_token(
            user_id=user_id,
            session_version=version,
            secret=settings.auth_secret,
            ttl_seconds=settings.auth_token_ttl_seconds,
        ),
    )
    return body


def _schedule_code_mail(
    background_tasks: BackgroundTasks,
    *,
    recipient: str,
    code: str,
) -> None:
    """Queue the code mail to run after the response is sent.

    The caller commits the stored code first. A missing SMTP setup or a
    failed send does not change that response and is not logged.
    """
    background_tasks.add_task(_send_code_quietly, recipient, code)


async def _send_code_quietly(recipient: str, code: str) -> None:
    try:
        await send_signup_code_email(recipient=recipient, code=code)
    except Exception:
        return


async def _send_quietly(send) -> None:
    """Mail is optional. A failure still leaves the HTTP call successful."""
    try:
        await send
    except Exception:
        return
