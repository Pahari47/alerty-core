"""Signup, login, and Google sign-in."""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import case, delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.auth import codes as email_codes
from alertify.auth.errors import (
    EmailAlreadyExists,
    EmailUnverified,
    GoogleAccountConflict,
    GoogleEmailMismatch,
    GoogleEmailNotVerified,
    GooglePasswordRequired,
    GoogleSignInFailed,
    InvalidAccountToken,
    InvalidCredentials,
    InvalidEmailCode,
)
from alertify.auth.google import GoogleClaims
from alertify.auth.passwords import hash_password, password_matches
from alertify.config import settings
from alertify.db.models.enums import ApiKeyAccess, MemberRole
from alertify.db.models.identity import PasswordResetNonce, User, Workspace, WorkspaceMember
from alertify.db.models.plan import Plan
from alertify.workspaces import create_owner_workspace

_MIN_PASSWORD_LENGTH = 8
_MAX_PASSWORD_LENGTH = 128
_MAX_NAME_LENGTH = 200
_MAX_PICTURE_URL = 2048
_MAX_RESET_NONCE = 128
_RESET_NONCE_UNIQUE = "uq_password_reset_nonces_nonce"
_OTP_TTL = timedelta(minutes=15)
_OTP_ATTEMPT_LIMIT = 5


@dataclass(frozen=True)
class AuthContext:
    user: User
    workspace: Workspace
    role: str
    plan_name: str
    # A session cookie is always write. An API key is read or write.
    access: str = ApiKeyAccess.WRITE.value

    @property
    def is_write(self) -> bool:
        return self.access == ApiKeyAccess.WRITE.value


class SignupResult:
    """A new password account and the one-time code to email.

    ``code`` is not stored and is not part of the repr. Attribute lookup
    other than ``code`` is forwarded to the auth context.
    """

    def __init__(self, context: AuthContext, code: str) -> None:
        self._context = context
        self.code = code

    def __getattr__(self, name: str) -> object:
        return getattr(self._context, name)

    def __repr__(self) -> str:
        return f"SignupResult(user_id={self._context.user.id})"


@dataclass(frozen=True)
class IssuedEmailCode:
    """A code that should be mailed. The repr omits the code."""

    recipient: str
    code: str

    def __repr__(self) -> str:
        return "IssuedEmailCode()"


def normalize_email(email: str) -> str:
    return email.strip().lower()


def google_picture_url(value: str | None) -> str | None:
    """Keep a Google profile image only when it is a short https URL."""
    if value is None:
        return None
    cleaned = value.strip()
    if (
        not cleaned.startswith("https://")
        or len(cleaned) > _MAX_PICTURE_URL
        or any(character.isspace() for character in cleaned)
    ):
        return None
    return cleaned


def _remember_picture(user: User, claims: GoogleClaims) -> None:
    picture = google_picture_url(claims.picture)
    if picture is not None:
        user.picture_url = picture


async def signup(
    session: AsyncSession,
    name: str,
    email: str,
    password: str,
) -> SignupResult:
    """Create a user, hash the password, and create their owner workspace.

    The returned code is the only copy of the raw value. The row stores
    its HMAC. This function does not log the code and does not commit.
    """
    cleaned_name = _require_name(name)
    cleaned_email = normalize_email(email)
    _require_password(password)
    if await _user_by_email(session, cleaned_email) is not None:
        raise EmailAlreadyExists

    user = User(
        email=cleaned_email,
        name=cleaned_name,
        password_hash=hash_password(password),
    )
    session.add(user)
    try:
        await session.flush()
    except IntegrityError as exc:
        if _constraint_name(exc) == "uq_users_email":
            raise EmailAlreadyExists from exc
        raise

    workspace, membership = await create_owner_workspace(session, user)
    code = _assign_email_code(user)
    await session.flush()
    context = await _require_context(session, user, workspace, membership.role)
    return SignupResult(context, code)


async def login(session: AsyncSession, email: str, password: str) -> AuthContext:
    """Return the user's context, or fail without saying which check missed.

    A right password on an unverified password account issues a new code
    and raises ``EmailUnverified``. A wrong password does not issue a code.
    """
    user = await _user_by_email(session, normalize_email(email))
    stored_hash = user.password_hash if user is not None else None
    # Always run the check. A missing user and a null hash both fail it.
    matches = password_matches(password, stored_hash)
    if user is None or not matches:
        raise InvalidCredentials
    if user.email_verified_at is None:
        locked = await session.get(User, user.id, with_for_update=True)
        if locked is None:
            raise InvalidCredentials
        if locked.email_verified_at is not None:
            return await _existing_context(session, locked)
        code = _assign_email_code(locked)
        await session.flush()
        raise EmailUnverified(code=code, recipient=locked.email)
    return await _existing_context(session, user)


async def sign_in_with_google(session: AsyncSession, claims: GoogleClaims) -> AuthContext:
    """Sign in from verified Google claims, linking or creating the user."""
    sub = (claims.sub or "").strip()
    raw_email = (claims.email or "").strip()
    if not sub or not raw_email:
        raise GoogleSignInFailed
    if claims.email_verified is not True:
        raise GoogleEmailNotVerified

    email = raw_email.lower()
    now = datetime.now(timezone.utc)
    by_sub = await session.scalar(select(User).where(User.google_sub == sub))
    if by_sub is not None:
        if by_sub.email_verified_at is None:
            by_sub.email_verified_at = now
            _clear_email_code(by_sub)
        _remember_picture(by_sub, claims)
        await session.flush()
        return await _existing_context(session, by_sub)

    by_email = await session.scalar(
        select(User).where(User.email == email).with_for_update()
    )
    if by_email is not None:
        if by_email.google_sub is not None and by_email.google_sub != sub:
            raise GoogleAccountConflict
        if by_email.google_sub is None:
            if by_email.email_verified_at is not None:
                raise GooglePasswordRequired
            by_email.google_sub = sub
            by_email.email_verified_at = now
            by_email.password_hash = None
            by_email.session_version = by_email.session_version + 1
            _clear_email_code(by_email)
            try:
                await session.flush()
            except IntegrityError as exc:
                if _constraint_name(exc) == "uq_users_google_sub":
                    raise GoogleAccountConflict from exc
                raise
        _remember_picture(by_email, claims)
        await session.flush()
        return await _existing_context(session, by_email)

    user = User(
        email=email,
        name=_google_person_name(claims.name, email),
        password_hash=None,
        google_sub=sub,
        picture_url=google_picture_url(claims.picture),
        email_verified_at=now,
    )
    session.add(user)
    try:
        await session.flush()
    except IntegrityError as exc:
        if _constraint_name(exc) in {"uq_users_email", "uq_users_google_sub"}:
            raise GoogleAccountConflict from exc
        raise
    workspace, membership = await create_owner_workspace(session, user)
    return await _require_context(session, user, workspace, membership.role)


async def verify_email(session: AsyncSession, user_id: uuid.UUID) -> None:
    """Set ``email_verified_at`` when it is still null.

    An unknown user is an invalid token. An account that is already
    verified stays verified and is still a success.
    """
    user = await session.get(User, user_id)
    if user is None:
        raise InvalidAccountToken
    if user.email_verified_at is None:
        user.email_verified_at = datetime.now(timezone.utc)
        _clear_email_code(user)
        await session.flush()


async def confirm_email_code(
    session: AsyncSession,
    email: str,
    code: str,
) -> AuthContext:
    """Verify the address when the code matches, and clear it.

    An unknown address, a wrong code, an expired code, and a cleared code
    all raise ``InvalidEmailCode``. A wrong code on an open code increments
    the count. The fifth wrong code clears the hash. This function does not
    log the code and does not commit.
    """
    now = datetime.now(timezone.utc)
    user = await session.scalar(
        select(User).where(User.email == normalize_email(email)).with_for_update()
    )
    stored = user.email_otp_hash if user is not None else None
    matched = email_codes.email_code_matches(stored, code, secret=settings.auth_secret)
    if user is not None and _code_is_open(user, now) and matched:
        user.email_verified_at = now
        _clear_email_code(user)
        await session.flush()
        return await _existing_context(session, user)
    if user is not None and _code_is_open(user, now):
        user.email_otp_attempts = int(user.email_otp_attempts) + 1
        if user.email_otp_attempts >= _OTP_ATTEMPT_LIMIT:
            _clear_email_code(user)
        await session.flush()
    raise InvalidEmailCode


async def resend_email_code(
    session: AsyncSession,
    email: str,
) -> IssuedEmailCode | None:
    """Replace the code on an unverified password account.

    A verified account, an unknown address, and an account with no password
    return None. The raw code is not logged. This function does not commit.
    """
    user = await session.scalar(
        select(User).where(User.email == normalize_email(email)).with_for_update()
    )
    if user is None or user.password_hash is None or user.email_verified_at is not None:
        return None
    code = _assign_email_code(user)
    await session.flush()
    return IssuedEmailCode(recipient=user.email, code=code)


async def user_by_email(session: AsyncSession, email: str) -> User | None:
    """The account for this address, or None. The address is normalized."""
    return await _user_by_email(session, normalize_email(email))


async def reset_password(
    session: AsyncSession,
    user_id: uuid.UUID,
    password: str,
    *,
    nonce: str,
    expires_at: datetime,
) -> AuthContext:
    """Store a new password hash, spend the reset nonce, and revoke cookies.

    The nonce row is flushed in this transaction. The caller commits. A
    failure before that commit leaves the nonce unspent. The nonce is not
    logged.
    """
    _require_password(password)
    user = await session.get(User, user_id, with_for_update=True)
    if user is None:
        raise InvalidAccountToken
    await _spend_reset_nonce(session, user.id, nonce, expires_at)
    user.password_hash = hash_password(password)
    if user.email_verified_at is None:
        user.email_verified_at = datetime.now(timezone.utc)
    _clear_email_code(user)
    user.session_version = user.session_version + 1
    await session.flush()
    return await _existing_context(session, user)


async def link_google(
    session: AsyncSession,
    user_id: uuid.UUID,
    claims: GoogleClaims,
) -> AuthContext:
    """Attach a verified Google subject to the signed-in user.

    The Google email must match this user. A different subject already
    stored on this user, or this subject on another user, is a conflict.
    The session version is not changed, so the current cookie stays valid.
    The password hash is left as it is.
    """
    sub = (claims.sub or "").strip()
    raw_email = (claims.email or "").strip()
    if not sub or not raw_email:
        raise GoogleSignInFailed
    if claims.email_verified is not True:
        raise GoogleEmailNotVerified

    email = raw_email.lower()
    user = await session.get(User, user_id, with_for_update=True)
    if user is None:
        raise InvalidCredentials
    if user.email != email:
        raise GoogleEmailMismatch
    if user.google_sub is not None and user.google_sub != sub:
        raise GoogleAccountConflict
    other = await session.scalar(select(User).where(User.google_sub == sub))
    if other is not None and other.id != user.id:
        raise GoogleAccountConflict
    if user.google_sub is None:
        user.google_sub = sub
    if user.email_verified_at is None:
        user.email_verified_at = datetime.now(timezone.utc)
        _clear_email_code(user)
    _remember_picture(user, claims)
    try:
        await session.flush()
    except IntegrityError as exc:
        if _constraint_name(exc) == "uq_users_google_sub":
            raise GoogleAccountConflict from exc
        raise
    return await _existing_context(session, user)


async def revoke_session(
    session: AsyncSession,
    user_id: uuid.UUID,
    session_version: int,
) -> None:
    """Increment the session version when the cookie still matches.

    A missing user or a version that is already newer is left unchanged.
    """
    user = await session.get(User, user_id, with_for_update=True)
    if user is None or user.session_version != session_version:
        return
    user.session_version = user.session_version + 1
    await session.flush()


async def load_user_context(
    session: AsyncSession,
    user_id: uuid.UUID,
) -> AuthContext | None:
    """Load the user and one membership.

    Owner memberships win. Otherwise the oldest membership wins.
    """
    owner_first = case(
        (WorkspaceMember.role == MemberRole.OWNER.value, 0),
        else_=1,
    )
    row = (
        await session.execute(
            select(User, Workspace, WorkspaceMember)
            .join(WorkspaceMember, WorkspaceMember.user_id == User.id)
            .join(Workspace, Workspace.id == WorkspaceMember.workspace_id)
            .where(User.id == user_id)
            .order_by(owner_first, WorkspaceMember.created_at, WorkspaceMember.id)
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    user, workspace, membership = row
    return await _context(session, user, workspace, membership.role)


async def _existing_context(session: AsyncSession, user: User) -> AuthContext:
    context = await load_user_context(session, user.id)
    if context is None:
        raise InvalidCredentials
    return context


async def _context(
    session: AsyncSession,
    user: User,
    workspace: Workspace,
    role: str,
    access: str = ApiKeyAccess.WRITE.value,
) -> AuthContext | None:
    """Context for this workspace, or None when its plan row is missing.

    A missing plan is the same failure as a workspace that cannot be loaded:
    the caller gets no context, and does not get an empty plan name.
    ``access`` stays write for a session. API key auth passes the key's access.
    """
    plan_name = await session.scalar(select(Plan.name).where(Plan.id == workspace.plan_id))
    if plan_name is None:
        return None
    return AuthContext(
        user=user,
        workspace=workspace,
        role=role,
        plan_name=plan_name,
        access=access,
    )


async def _require_context(
    session: AsyncSession,
    user: User,
    workspace: Workspace,
    role: str,
) -> AuthContext:
    context = await _context(session, user, workspace, role)
    if context is None:
        raise InvalidCredentials
    return context


async def _user_by_email(session: AsyncSession, email: str) -> User | None:
    return await session.scalar(select(User).where(User.email == email))


async def _spend_reset_nonce(
    session: AsyncSession,
    user_id: uuid.UUID,
    nonce: str,
    expires_at: datetime,
) -> None:
    """Insert the nonce. A duplicate or an expired value is an invalid token.

    Expired rows may be deleted here. That delete is part of this transaction,
    so a later rollback puts them back. The nonce is not logged.
    """
    if (
        not isinstance(nonce, str)
        or not nonce
        or len(nonce) > _MAX_RESET_NONCE
        or nonce != nonce.strip()
    ):
        raise InvalidAccountToken
    if expires_at.tzinfo is None or expires_at.utcoffset() is None:
        raise InvalidAccountToken
    now = datetime.now(timezone.utc)
    if expires_at <= now:
        raise InvalidAccountToken
    await session.execute(
        delete(PasswordResetNonce).where(PasswordResetNonce.expires_at <= now)
    )
    session.add(
        PasswordResetNonce(
            user_id=user_id,
            nonce=nonce,
            expires_at=expires_at,
        )
    )
    try:
        await session.flush()
    except IntegrityError as exc:
        if _constraint_name(exc) == _RESET_NONCE_UNIQUE:
            raise InvalidAccountToken from None
        raise


def _assign_email_code(user: User) -> str:
    """Store a new HMAC, expiry, and a zeroed attempt count. Return the code."""
    code = email_codes.generate_email_code()
    user.email_otp_hash = email_codes.email_code_hmac(code, secret=settings.auth_secret)
    user.email_otp_expires_at = datetime.now(timezone.utc) + _OTP_TTL
    user.email_otp_attempts = 0
    return code


def _clear_email_code(user: User) -> None:
    user.email_otp_hash = None
    user.email_otp_expires_at = None
    user.email_otp_attempts = 0


def _code_is_open(user: User, now: datetime) -> bool:
    """True when a stored code can still be tried."""
    expires = user.email_otp_expires_at
    if user.email_otp_hash is None or expires is None:
        return False
    if expires.tzinfo is None or expires.utcoffset() is None:
        return False
    if expires <= now:
        return False
    return int(user.email_otp_attempts) < _OTP_ATTEMPT_LIMIT


def _require_name(name: str) -> str:
    trimmed = name.strip()
    if not trimmed:
        raise ValueError("name must not be blank")
    if len(trimmed) > _MAX_NAME_LENGTH:
        raise ValueError("name must be at most 200 characters")
    return trimmed


def _require_password(password: str) -> None:
    if len(password) < _MIN_PASSWORD_LENGTH or len(password) > _MAX_PASSWORD_LENGTH:
        raise ValueError("password must be between 8 and 128 characters")


def _google_person_name(google_name: str | None, email: str) -> str:
    candidate = (google_name or "").strip()
    if not candidate:
        candidate = email.split("@", 1)[0].strip()
    if not candidate:
        candidate = "user"
    candidate = candidate[:_MAX_NAME_LENGTH].strip()
    return candidate or "user"


def _constraint_name(exc: IntegrityError) -> str | None:
    orig = getattr(exc, "orig", None)
    seen: set[int] = set()
    while orig is not None and id(orig) not in seen:
        seen.add(id(orig))
        name = getattr(orig, "constraint_name", None)
        if name:
            return str(name)
        orig = getattr(orig, "orig", None) or getattr(orig, "__cause__", None)
    text = str(exc.orig) if exc.orig is not None else str(exc)
    for name in ("uq_users_email", "uq_users_google_sub", _RESET_NONCE_UNIQUE):
        if name in text:
            return name
    return None
