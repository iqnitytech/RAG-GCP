"""Multi-tenant request context.

A *tenant* is the top-level isolation boundary (a customer / business unit). Each tenant owns
its own applications (``CPQ``, ``CustomerExperience`` ...), documents, jobs, links, vector
chunks, stored image assets and shared folders.

``X-Tenant-ID`` is **caller-asserted**: it must be set by a trusted API gateway or derived from
an authenticated identity (JWT claim) before this service. A shared API key alone does not
prove which tenant a caller belongs to (per-tenant authN/RBAC is a Phase 3 item).
"""

from __future__ import annotations

import re

from fastapi import Header
from sdk.errors import BadRequestError

from app.core.config import get_settings

DEFAULT_TENANT_ID = "default"
_SAFE_TENANT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def validate_tenant_id(tenant_id: str | None) -> str:
    """Validate and normalise a tenant id (defaults to ``default`` when empty)."""
    candidate = (tenant_id or DEFAULT_TENANT_ID).strip()
    if not candidate:
        candidate = DEFAULT_TENANT_ID
    if not _SAFE_TENANT_ID.match(candidate):
        raise BadRequestError(
            f"Invalid tenant_id {tenant_id!r}",
            public_message="Invalid tenant id (use letters, digits, '_', '-', or '.')",
        )
    return candidate


def get_tenant_id(x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID")) -> str:
    """FastAPI dependency resolving the active tenant from ``X-Tenant-ID``.

    In production (or when ``REQUIRE_TENANT_HEADER=true``) the header is mandatory.
    """
    settings = get_settings()
    if x_tenant_id is None or not x_tenant_id.strip():
        if settings.require_tenant_header or settings.is_production:
            raise BadRequestError(
                "Missing X-Tenant-ID header",
                public_message="X-Tenant-ID header is required",
            )
        return validate_tenant_id(settings.default_tenant_id)
    return validate_tenant_id(x_tenant_id)
