"""HTTP bodies for /v1/auth. These models never include secrets."""

import uuid

from pydantic import BaseModel, EmailStr, Field, field_validator

from alertify.auth.service import AuthContext


class SignupRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)

    @field_validator("name", mode="before")
    @classmethod
    def strip_name(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("Name must not be blank")
        return trimmed

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower()
        return value


class LoginRequest(BaseModel):
    email: str
    password: str

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower()
        return value


class GoogleSignInRequest(BaseModel):
    credential: str = Field(min_length=1)


class VerifyEmailRequest(BaseModel):
    token: str = Field(min_length=1, max_length=4000)


class OtpConfirmRequest(BaseModel):
    email: str = Field(max_length=320)
    code: str

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("code", mode="before")
    @classmethod
    def six_digits(cls, value: object) -> object:
        if isinstance(value, str) and len(value) == 6 and value.isdigit():
            return value
        raise ValueError("Code must be 6 digits")


class OtpResendRequest(BaseModel):
    email: str = Field(max_length=320)

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower()
        return value


class SignupAccepted(BaseModel):
    email: str


class ForgotRequest(BaseModel):
    email: str = Field(max_length=320)


class ResetPasswordRequest(BaseModel):
    token: str = Field(min_length=1, max_length=4000)
    password: str = Field(min_length=8, max_length=128)


class UserResponse(BaseModel):
    id: uuid.UUID
    email: str
    name: str
    picture_url: str | None = None


class WorkspaceResponse(BaseModel):
    id: uuid.UUID
    name: str
    role: str
    plan_name: str


class AuthResponse(BaseModel):
    user: UserResponse
    workspace: WorkspaceResponse


def to_auth_response(context: AuthContext) -> AuthResponse:
    return AuthResponse(
        user=UserResponse(
            id=context.user.id,
            email=context.user.email,
            name=context.user.name,
            picture_url=context.user.picture_url,
        ),
        workspace=WorkspaceResponse(
            id=context.workspace.id,
            name=context.workspace.name,
            role=context.role,
            plan_name=context.plan_name,
        ),
    )
