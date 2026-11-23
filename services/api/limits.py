"""Per-route rate limits. Each budget is its own in-process bucket.

A login burst does not spend a monitor-read token. Tests replace
``app.state.limiters`` with :func:`open_limiters`.
"""

from collections.abc import Callable
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request

from alertify.auth.service import AuthContext, normalize_email
from alertify.http.client_ip import client_ip
from alertify.pings.rate_limit import PingRateLimiter
from services.api.deps import (
    get_billing_session,
    get_current_context,
    get_workspace_context,
    require_write,
)
from services.api.schemas import ForgotRequest, LoginRequest, OtpResendRequest, SignupRequest

_DETAIL = "Too many requests"


@dataclass
class ApiLimiters:
    """One limiter instance per budget. Keys are chosen by the dependency."""

    signup_ip: PingRateLimiter
    signup_email: PingRateLimiter
    login_ip: PingRateLimiter
    login_email: PingRateLimiter
    google_ip: PingRateLimiter
    logout_ip: PingRateLimiter
    verify_ip: PingRateLimiter
    forgot_ip: PingRateLimiter
    forgot_email: PingRateLimiter
    otp_resend_ip: PingRateLimiter
    otp_resend_email: PingRateLimiter
    reset_ip: PingRateLimiter
    google_link_user: PingRateLimiter
    reads: PingRateLimiter
    writes: PingRateLimiter
    tests: PingRateLimiter
    api_key_create: PingRateLimiter
    api_key_revoke: PingRateLimiter
    ping_key: PingRateLimiter
    billing: PingRateLimiter
    plans_ip: PingRateLimiter
    badge_token: PingRateLimiter
    badge_ip: PingRateLimiter
    billing_webhook_ip: PingRateLimiter
    telegram_webhook_ip: PingRateLimiter
    slack_connect_user: PingRateLimiter
    discord_connect_user: PingRateLimiter
    telegram_connect_user: PingRateLimiter
    slack_callback_ip: PingRateLimiter
    discord_callback_ip: PingRateLimiter
    feedback_user: PingRateLimiter
    feedback_ip: PingRateLimiter


def _per_minute(count: int, burst: int | None = None) -> PingRateLimiter:
    return PingRateLimiter(per_minute=count, burst=count if burst is None else burst)


def _per_hour(count: int) -> PingRateLimiter:
    """``count`` tokens per hour, with room for all of them at once."""
    return PingRateLimiter(per_second=count / 3600, burst=count)


def production_limiters() -> ApiLimiters:
    """The budgets served outside tests."""
    return ApiLimiters(
        signup_ip=_per_hour(5),
        signup_email=_per_hour(3),
        login_ip=_per_minute(10),
        login_email=_per_minute(10),
        google_ip=_per_minute(20),
        logout_ip=_per_minute(30),
        verify_ip=_per_minute(30),
        forgot_ip=_per_hour(5),
        forgot_email=_per_hour(3),
        otp_resend_ip=_per_hour(5),
        otp_resend_email=_per_hour(3),
        reset_ip=_per_minute(10),
        google_link_user=_per_minute(10),
        reads=_per_minute(120, burst=300),
        writes=_per_minute(60, burst=20),
        tests=_per_minute(6),
        api_key_create=_per_hour(10),
        api_key_revoke=_per_hour(30),
        ping_key=_per_hour(5),
        billing=_per_minute(10),
        plans_ip=_per_minute(60),
        badge_token=_per_minute(300),
        badge_ip=_per_minute(2000),
        billing_webhook_ip=_per_minute(300),
        telegram_webhook_ip=_per_minute(2000),
        slack_connect_user=_per_minute(20),
        discord_connect_user=_per_minute(20),
        telegram_connect_user=_per_minute(20),
        slack_callback_ip=_per_minute(30),
        discord_callback_ip=_per_minute(30),
        feedback_user=_per_hour(5),
        feedback_ip=_per_hour(20),
    )


def open_limiters() -> ApiLimiters:
    """Budgets high enough that the suite does not trip them."""
    return ApiLimiters(
        **{name: _per_minute(1_000_000) for name in ApiLimiters.__dataclass_fields__}
    )


def _limiters(request: Request) -> ApiLimiters:
    return request.app.state.limiters


def _enforce(checks: list[tuple[PingRateLimiter, str]]) -> None:
    """Take one token from each bucket. The first denial sets Retry-After."""
    denied: tuple[PingRateLimiter, str] | None = None
    for limiter, key in checks:
        if not limiter.allow(key) and denied is None:
            denied = (limiter, key)
    if denied is None:
        return
    limiter, key = denied
    raise HTTPException(
        status_code=429,
        detail=_DETAIL,
        headers={"Retry-After": str(limiter.retry_after(key))},
    )


def _ip_limit(bucket: str) -> Callable[..., object]:
    async def dependency(request: Request) -> None:
        limiter = getattr(_limiters(request), bucket)
        _enforce([(limiter, client_ip(request))])

    return dependency


def _user_limit(bucket: str, auth: Callable[..., object]) -> Callable[..., object]:
    async def dependency(
        request: Request,
        context: AuthContext = Depends(auth),
    ) -> AuthContext:
        limiter = getattr(_limiters(request), bucket)
        _enforce([(limiter, str(context.user.id))])
        return context

    return dependency


def limit_signup(request: Request, body: SignupRequest) -> None:
    limiters = _limiters(request)
    _enforce(
        [
            (limiters.signup_ip, client_ip(request)),
            (limiters.signup_email, normalize_email(body.email)),
        ]
    )


def limit_login(request: Request, body: LoginRequest) -> None:
    limiters = _limiters(request)
    _enforce(
        [
            (limiters.login_ip, client_ip(request)),
            (limiters.login_email, normalize_email(body.email)),
        ]
    )


def limit_otp_resend(request: Request, body: OtpResendRequest) -> None:
    limiters = _limiters(request)
    _enforce(
        [
            (limiters.otp_resend_ip, client_ip(request)),
            (limiters.otp_resend_email, normalize_email(body.email)),
        ]
    )


def limit_forgot(request: Request, body: ForgotRequest) -> None:
    limiters = _limiters(request)
    _enforce(
        [
            (limiters.forgot_ip, client_ip(request)),
            (limiters.forgot_email, normalize_email(body.email)),
        ]
    )


def limit_badge(request: Request, token: str) -> None:
    limiters = _limiters(request)
    _enforce(
        [
            (limiters.badge_token, token),
            (limiters.badge_ip, client_ip(request)),
        ]
    )


def limit_feedback(
    request: Request,
    context: AuthContext = Depends(require_write),
) -> AuthContext:
    """Five per hour for this user, and twenty per hour for this address.

    Both buckets are checked before the route inserts. A denial spends no
    write-bucket token. The first denial sets Retry-After.
    """
    limiters = _limiters(request)
    _enforce(
        [
            (limiters.feedback_user, str(context.user.id)),
            (limiters.feedback_ip, client_ip(request)),
        ]
    )
    return context


limit_google = _ip_limit("google_ip")
limit_logout = _ip_limit("logout_ip")
limit_verify = _ip_limit("verify_ip")
limit_reset = _ip_limit("reset_ip")
limit_plans = _ip_limit("plans_ip")
limit_billing_webhook = _ip_limit("billing_webhook_ip")
limit_telegram_webhook = _ip_limit("telegram_webhook_ip")
limit_slack_callback = _ip_limit("slack_callback_ip")
limit_discord_callback = _ip_limit("discord_callback_ip")

limit_read = _user_limit("reads", get_workspace_context)
limit_session_read = _user_limit("reads", get_current_context)
limit_write = _user_limit("writes", require_write)
limit_test = _user_limit("tests", require_write)
limit_api_key_list = _user_limit("reads", require_write)
limit_api_key_create = _user_limit("api_key_create", require_write)
limit_api_key_revoke = _user_limit("api_key_revoke", require_write)
limit_ping_key = _user_limit("ping_key", require_write)
limit_billing_read = _user_limit("reads", get_billing_session)
limit_billing = _user_limit("billing", get_billing_session)
limit_google_link = _user_limit("google_link_user", get_current_context)
limit_slack_connect = _user_limit("slack_connect_user", require_write)
limit_discord_connect = _user_limit("discord_connect_user", require_write)
limit_telegram_connect = _user_limit("telegram_connect_user", require_write)
