"""Thin API key routes. Rules live in alertify.api_keys."""

from datetime import datetime, timezone
from typing import NoReturn
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from alertify.api_keys import (
    ApiKeyAlreadyRevoked,
    ApiKeyNotFound,
    InvalidApiKey,
    create_api_key,
    list_api_keys,
    revoke_api_key,
)
from alertify.auth.service import AuthContext
from services.api.api_key_schemas import (
    ApiKeyCreatedResponse,
    ApiKeyNameRequest,
    ApiKeyResponse,
    to_api_key_response,
    to_created_api_key_response,
)
from services.api.deps import get_session, get_workspace_context

router = APIRouter(prefix="/v1/api-keys", tags=["api-keys"])

_DOMAIN_ERRORS = (InvalidApiKey, ApiKeyNotFound, ApiKeyAlreadyRevoked)


@router.post("", status_code=201, response_model=ApiKeyCreatedResponse)
async def create_api_key_route(
    body: ApiKeyNameRequest,
    context: AuthContext = Depends(get_workspace_context),
    session: AsyncSession = Depends(get_session),
) -> ApiKeyCreatedResponse:
    try:
        created = await create_api_key(
            session,
            context.workspace.id,
            context.user.id,
            body.name,
        )
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    await session.commit()
    return to_created_api_key_response(created.row, created.raw_key)


@router.get("", response_model=list[ApiKeyResponse])
async def list_api_keys_route(
    context: AuthContext = Depends(get_workspace_context),
    session: AsyncSession = Depends(get_session),
) -> list[ApiKeyResponse]:
    rows = await list_api_keys(session, context.workspace.id)
    return [to_api_key_response(row) for row in rows]


@router.post("/{key_id}/revoke", response_model=ApiKeyResponse)
async def revoke_api_key_route(
    key_id: UUID,
    context: AuthContext = Depends(get_workspace_context),
    session: AsyncSession = Depends(get_session),
) -> ApiKeyResponse:
    try:
        row = await revoke_api_key(
            session,
            context.workspace.id,
            key_id,
            datetime.now(timezone.utc),
        )
    except _DOMAIN_ERRORS as exc:
        _raise_domain(exc)
    await session.commit()
    return to_api_key_response(row)


def _raise_domain(exc: Exception) -> NoReturn:
    if isinstance(exc, InvalidApiKey):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if isinstance(exc, ApiKeyNotFound):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if isinstance(exc, ApiKeyAlreadyRevoked):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    raise exc
