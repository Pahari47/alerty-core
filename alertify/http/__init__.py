"""Small HTTP helpers shared by the API and ingest processes."""

from alertify.http.client_ip import client_ip
from alertify.http.docs import docs_kwargs

__all__ = ["client_ip", "docs_kwargs"]
