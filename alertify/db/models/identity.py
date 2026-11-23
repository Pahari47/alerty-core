"""Workspaces, users, membership, and API keys."""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from alertify.db.base import (
    Base,
    created_at_column,
    updated_at_column,
    uuid_pk,
    workspace_fk,
)
from alertify.db.models.enums import (
    ApiKeyAccess,
    MemberRole,
    ReminderCadence,
    ReportCadence,
    not_blank,
    null_or_not_blank,
    sql_string,
    values_in,
)


class Workspace(Base):
    __tablename__ = "workspaces"
    __table_args__ = (
        not_blank("name", "name_not_blank"),
        values_in("report", ReportCadence, "report"),
        values_in("reminder", ReminderCadence, "reminder"),
        CheckConstraint(
            "ping_key IS NULL OR ("
            "ping_key = btrim(ping_key) AND char_length(ping_key) >= 32)",
            name="ping_key_secret",
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    plan_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("plans.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    report: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=ReportCadence.OFF.value,
        server_default=sql_string(ReportCadence.OFF.value),
        comment="Email report cadence: off, weekly, or monthly.",
    )
    report_enabled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="Set when the report changes to weekly or monthly.",
    )
    report_sent_period: Mapped[str | None] = mapped_column(
        String(32),
        nullable=True,
        comment="Period key of the last report email that was sent.",
    )
    reminder: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=ReminderCadence.OFF.value,
        server_default=sql_string(ReminderCadence.OFF.value),
        comment="Down reminder cadence: off, hourly, or daily.",
    )
    reminder_enabled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="Set when the reminder changes to hourly or daily.",
    )
    reminder_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When the last down reminder email was sent.",
    )
    ping_key: Mapped[str | None] = mapped_column(
        String(128),
        nullable=True,
        unique=True,
        comment="Random secret for slug ping URLs. Null until the account generates one.",
    )
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class User(Base):
    """A person. Email is stored trimmed and lowercase.

    ``password_hash`` is a pwdlib hash. It is null for a Google-only account.
    ``google_sub`` is Google's subject identifier once that user has signed in
    with Google. The raw password is never stored.
    """

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            "email = lower(btrim(email)) AND char_length(email) > 0",
            name="email_normalized",
        ),
        not_blank("name", "name_not_blank"),
        null_or_not_blank("password_hash", "password_hash_not_blank"),
        null_or_not_blank("google_sub", "google_sub_not_blank"),
        CheckConstraint(
            "picture_url IS NULL OR ("
            "picture_url = btrim(picture_url) "
            "AND char_length(picture_url) > 0 "
            "AND picture_url LIKE 'https://%'"
            ")",
            name="picture_url_https",
        ),
        CheckConstraint(
            "email_otp_hash IS NULL OR email_otp_hash ~ '^[0-9a-f]{64}$'",
            name="email_otp_hash_hmac",
        ),
        CheckConstraint(
            "email_otp_attempts >= 0",
            name="email_otp_attempts_non_negative",
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    email: Mapped[str] = mapped_column(String(320), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    password_hash: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        comment="Password hash from pwdlib. The raw password is never stored.",
    )
    google_sub: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        unique=True,
        comment="Google subject (sub). Null until the user signs in with Google.",
    )
    picture_url: Mapped[str | None] = mapped_column(
        String(2048),
        nullable=True,
        comment="Google profile image URL. Null for a password account.",
    )
    email_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When the email address was verified. Null until then.",
    )
    email_otp_hash: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        comment="HMAC-SHA256 hex of the current email code. The raw code is never stored.",
    )
    email_otp_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When the current email code expires. Null when no code is active.",
    )
    email_otp_attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
        comment="Wrong tries for the current email code. The fifth clears it.",
    )
    session_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
        comment="Incremented to revoke session cookies.",
    )
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class PasswordResetNonce(Base):
    """A password-reset nonce that has been spent.

    The row is written in the same transaction as the new password. A second
    use of that nonce is rejected. Email verification tokens are not stored.
    The nonce is not logged.
    """

    __tablename__ = "password_reset_nonces"
    __table_args__ = (
        UniqueConstraint("nonce", name="uq_password_reset_nonces_nonce"),
        CheckConstraint(
            "nonce = btrim(nonce) AND char_length(nonce) BETWEEN 1 AND 128",
            name="nonce_trimmed",
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    nonce: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
        comment="Single-use password reset nonce. Never logged.",
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
        comment="The token's original expiry. An expired nonce is rejected.",
    )
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class WorkspaceMember(Base):
    __tablename__ = "workspace_members"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "user_id",
            name="uq_workspace_members_workspace_id_user_id",
        ),
        values_in("role", MemberRole, "role"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    # The unique pair above indexes workspace_id as its leading column.
    workspace_id: Mapped[uuid.UUID] = workspace_fk(index=False)
    user_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    role: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        server_default=sql_string(MemberRole.MEMBER.value),
    )
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class ApiKey(Base):
    """Workspace API key. Only a SHA-256 hex digest and a display prefix are stored."""

    __tablename__ = "api_keys"
    __table_args__ = (
        not_blank("name", "name_not_blank"),
        not_blank("key_prefix", "key_prefix_not_blank"),
        CheckConstraint("key_hash ~ '^[0-9a-f]{64}$'", name="key_hash_sha256"),
        values_in("access", ApiKeyAccess, "access"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = workspace_fk()
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    key_prefix: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        comment="Non-secret display prefix, for example afy_1a2b3c4d.",
    )
    key_hash: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        unique=True,
        comment="SHA-256 hex digest of the raw key. The raw key is never stored.",
    )
    access: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=ApiKeyAccess.WRITE.value,
        server_default=sql_string(ApiKeyAccess.WRITE.value),
        comment="read or write. Existing keys stay write.",
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()
