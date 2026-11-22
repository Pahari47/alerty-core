"""Client-facing HTTP. Run with ``uvicorn services.api.main:app``."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from alertify.config import settings
from alertify.http import docs_kwargs
from alertify.telegram import default_telegram_client, start_telegram_bot
from services.api.access_log import install_access_log_filter
from services.api.limits import production_limiters
from services.api.routers import (
    api_keys,
    auth,
    badges,
    billing,
    channel_groups,
    channels,
    discord,
    feedback,
    health,
    monitors,
    projects,
    slack,
    telegram,
    workspace,
)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Register the Telegram webhook, or poll, for this process only."""
    poller = await start_telegram_bot(default_telegram_client)
    try:
        yield
    finally:
        if poller is not None:
            await poller.stop()


install_access_log_filter()

app = FastAPI(title=settings.app_name, lifespan=lifespan, **docs_kwargs(settings.environment))
app.state.limiters = production_limiters()

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(settings.cors_origins),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health.router)
app.include_router(badges.router)
app.include_router(auth.router)
app.include_router(monitors.router)
app.include_router(projects.router)
app.include_router(channels.router)
app.include_router(discord.router)
app.include_router(slack.router)
app.include_router(telegram.router)
app.include_router(channel_groups.router)
app.include_router(api_keys.router)
app.include_router(workspace.router)
app.include_router(feedback.router)
app.include_router(billing.plans_router)
app.include_router(billing.router)
