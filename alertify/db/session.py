"""Async engine and session factory. Migrations do not use this module."""

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from alertify.config import settings

engine = create_async_engine(settings.async_database_url, pool_pre_ping=True)
session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
