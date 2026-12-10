"""Internal, token-protected callbacks from the identity service.

These endpoints are called by ``transform-identity`` on a private network and
are **never** routed by the perimeter gateway. They are authenticated with a
shared ``X-Internal-Token`` compared in constant time, are excluded from the
OpenAPI schema, and deny every request when ``INTERNAL_TOKEN`` is unset — an
empty/unconfigured token must never mean "open".
"""

from __future__ import annotations

import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Path, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.application.services.accounts.purge_service import purge_account_rows
from src.infrastructure.config.settings import Settings, get_settings
from src.infrastructure.database.session import get_db_session
from src.infrastructure.logging.audit import log_data_access

router = APIRouter(
    prefix="/internal",
    tags=["internal"],
    include_in_schema=False,
)


def _expected_token(settings: Settings) -> str | None:
    if settings.INTERNAL_TOKEN is None:
        return None
    value = settings.INTERNAL_TOKEN.get_secret_value().strip()
    return value or None


def require_internal_token(
    x_internal_token: Annotated[str | None, Header(alias="X-Internal-Token")] = None,
) -> None:
    """Reject a caller that does not present the configured internal token.

    Denies when the token is unset rather than treating "no expected token" as
    "no check": these endpoints delete data. ``hmac.compare_digest`` keeps the
    comparison constant-time so response timing cannot leak the token.
    """
    expected = _expected_token(get_settings())
    if expected is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Internal endpoints are disabled (INTERNAL_TOKEN is not configured).",
        )

    provided = x_internal_token or ""
    if not provided or not hmac.compare_digest(
        provided.encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid internal token",
        )


@router.post(
    "/accounts/{user_id}/purge",
    dependencies=[Depends(require_internal_token)],
)
async def purge_account(
    user_id: Annotated[int, Path(ge=1)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, object]:
    """Remove all transform-owned rows for an identity user, idempotently.

    Identity deletes the ``users``/``api_keys`` rows itself after this succeeds.
    A retry is safe: every delete is scoped and a missing row is not an error.
    """
    await purge_account_rows(db, user_id)
    log_data_access(
        user_id=str(user_id),
        action="delete",
        resource="user_account_purge",
        source="identity_internal",
    )
    return {"purged": True, "user_id": user_id}
