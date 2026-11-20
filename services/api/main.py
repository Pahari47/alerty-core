"""Client-facing HTTP. Run with ``uvicorn services.api.main:app``."""

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from alertify.config import settings
from services.api.routers import (
    api_keys,
    auth,
    badges,
    channel_groups,
    channels,
    discord,
    health,
    monitors,
    projects,
    slack,
    workspace,
)

app = FastAPI(title=settings.app_name)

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
app.include_router(channel_groups.router)
app.include_router(api_keys.router)
app.include_router(workspace.router)
