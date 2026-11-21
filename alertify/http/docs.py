"""OpenAPI routes. They stay on in development and off everywhere else."""


def docs_kwargs(environment: str) -> dict[str, None]:
    """Keyword arguments for ``FastAPI``. Development keeps the defaults."""
    if environment == "development":
        return {}
    return {"docs_url": None, "redoc_url": None, "openapi_url": None}
