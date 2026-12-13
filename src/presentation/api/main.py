"""
Transform - File Conversion API

A production-ready file conversion backend service with
real-time progress updates, subscription-based billing,
and secure file storage.
"""

import asyncio
import contextlib
import logging
import random
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from sqlalchemy import text

from src.infrastructure.auth.identity import configure_identity
from src.presentation.api.identity_edge import (
    IdentityEdgeMiddleware,
    close_identity_edge,
    configure_identity_edge,
)
from src.infrastructure.config.settings import get_settings
from src.infrastructure.database.initializer import initialize_database
from src.infrastructure.database.session import get_engine
from src.infrastructure.adapters.storage.cors import apply_bucket_cors
from src.application.ports.llm_port import LlmUnavailableError
from src.infrastructure.adapters.ai import LlmRequestError
from src.presentation.api.error_responses import (
    assistant_busy_response,
    assistant_provider_error_response,
    internal_error_response,
)
from src.infrastructure.telemetry.ingestion import get_telemetry_ingestion
from src.presentation.api.middleware.api_telemetry import api_telemetry_middleware
from src.presentation.api.middleware.rate_limit import build_rate_limit_middleware
from src.presentation.api.middleware.security_headers import SecurityHeadersMiddleware
from src.presentation.api.middleware.mcp_upload_cors import MCPUploadCORSMiddleware
from src.presentation.api.middleware.body_limit import RequestBodyLimitMiddleware
from src.presentation.api.validation_errors import validation_error_detail
from src.presentation.api.routers.v1 import (
    assistant,
    conversions,
    credits,
    dashboard,
    developer,
    events,
    files,
    guest,
    internal,
    internal_mcp,
    subscriptions,
    upload,
    webhooks,
    workflows,
    workspaces,
)
from src.presentation.api.routers.v1 import mcp as mcp_routes
from src.presentation.api.routers.v1 import mcp_download, mcp_upload
from src.presentation.mcp.server import (
    MCP_MOUNT_PATH,
    LazyMCPMount,
)

logger = logging.getLogger(__name__)

# Fail fast on insecure production configuration (wildcard CORS with
# credentials, plaintext object storage, incomplete identity wiring).
settings = get_settings()

# ---------------------------------------------------------------------------
# MCP (AI agent access)
# ---------------------------------------------------------------------------
# A lazy mount rather than an import-time server: the Streamable HTTP session
# manager can only be started once per instance, so the server is built inside
# the lifespan (see ``LazyMCPMount``). Mounting an ASGI sub-application does NOT
# propagate lifespan events, which is why the parent starts the session manager
# itself — without it every MCP request fails with
# "Task group is not initialized".
_mcp_mount = LazyMCPMount() if settings.MCP_ENABLED else None

# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------
HTTP_REQUESTS = Counter(
    "http_requests_total",
    "Total HTTP requests",
    ["method", "path", "status"],
)
HTTP_REQUEST_DURATION = Histogram(
    "http_request_duration_seconds",
    "HTTP request duration in seconds",
    ["method", "path"],
)

# Telemetry write-path health. Exposed as gauges so a queue that is filling up
# (or a writer that has started dropping) is alertable rather than silent — the
# whole point of counting drops is that somebody can act on the count.
TELEMETRY_QUEUE_DEPTH = Gauge(
    "telemetry_ingest_queue_depth",
    "Items waiting in the telemetry ingestion queue",
)
TELEMETRY_DROPPED = Gauge(
    "telemetry_ingest_dropped_total",
    "Telemetry items dropped because the ingestion queue was full",
)
TELEMETRY_WRITE_FAILURES = Gauge(
    "telemetry_ingest_write_failures_total",
    "Telemetry batches that failed to persist",
)
TELEMETRY_WRITTEN = Gauge(
    "telemetry_ingest_written_total",
    "Telemetry items successfully persisted",
)


async def _mcp_housekeeping_loop() -> None:
    """Periodically purge expired MCP upload intents.

    Jittered so a fleet of instances does not sweep on the same second. Every
    failure is logged and retried on the next tick: housekeeping is never
    allowed to take the API down.

    The OAuth tables this loop used to purge (codes, tokens) are identity's now
    and identity sweeps them. Upload intents remain transform-owned: an unused
    or abandoned link would otherwise keep a row — and a capability still inside
    its freshness window — forever. Completed intents are kept, because they are
    the record connecting an upload to its Drive file and conversion job.
    """
    from src.infrastructure.adapters.repository.sql_mcp_upload_intent_repo import (
        SQLMCPUploadIntentRepository,
    )
    from src.infrastructure.database.session import get_session_factory

    interval = max(60, settings.MCP_HOUSEKEEPING_INTERVAL_SECONDS)
    while True:
        await asyncio.sleep(interval * (0.9 + random.random() * 0.2))
        try:
            async with get_session_factory()() as session:
                await SQLMCPUploadIntentRepository(session).delete_expired(datetime.now(UTC))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — housekeeping must never crash the app
            logger.warning("MCP housekeeping sweep failed", exc_info=True)


@asynccontextmanager
async def lifespan(_: FastAPI):
    if settings.RUN_MIGRATIONS:
        await initialize_database()
        logger.info("Database migrations applied")
    else:
        logger.info("Skipping database migrations (RUN_MIGRATIONS=false)")

    # Identity is now the only issuer of credentials. Build the process-wide
    # verifier (and, when credentials are configured, the introspection client)
    # after settings validation and before the first request.
    identity_config = configure_identity(settings)
    logger.info(
        "Identity issuer: %s (audiences=%s)",
        identity_config.issuer,
        ", ".join(identity_config.audiences),
    )

    # Single-origin routing: the browser reaches identity-owned paths through
    # this origin, so the SPA needs no second host and no extra CORS entry.
    # Logged explicitly because a deployment that also runs a perimeter gateway
    # must know the API is forwarding as well (harmless, but masking a
    # misconfigured gateway would not be).
    edge = configure_identity_edge(
        identity_config.issuer,
        settings.IDENTITY_EDGE_PREFIXES,
        timeout_seconds=settings.IDENTITY_EDGE_TIMEOUT_SECONDS,
        enabled=settings.IDENTITY_EDGE_ENABLED,
        # The edge sits outside the API's CORSMiddleware, so it applies the
        # same allow-list itself; otherwise identity would judge the SPA by its
        # own (different) list and refuse every sign-in.
        cors_origins=settings.ALLOWED_ORIGINS,
    )
    # Logged at WARNING like the resolved AI transport above: the app's own
    # loggers default to WARNING, and an operator must be able to tell from the
    # boot log alone whether identity-owned paths are served from this origin.
    if edge is None:
        logger.warning(
            "Identity edge: DISABLED; a gateway must route identity-owned paths "
            "or the SPA cannot sign in."
        )
    else:
        logger.warning(
            "Identity edge: forwarding %s to %s",
            ", ".join(edge.config.prefixes),
            edge.config.issuer,
        )

    # The assistant backend. ``echo`` is not an error — it is a working
    # offline backend — but an operator who expected real model answers needs to
    # see from the boot log alone that no key is configured.
    ai_backend = settings._resolve_ai_backend()
    logger.warning(
        "Ai transport: %s%s",
        ai_backend,
        " (offline demo backend; set AI_API_KEY for real answers)"
        if ai_backend == "echo"
        else f" (model {settings.AI_MODEL})",
    )

    # Ensure the object-storage bucket allows browser uploads from the SPA
    # origin(s). Failures are non-fatal (logged) but configured origins are
    # honoured so direct uploads are not blocked by bucket CORS.
    try:
        await asyncio.to_thread(apply_bucket_cors)
    except Exception as e:  # noqa: BLE001 — startup must proceed
        logger.warning("Bucket CORS setup failed: %s", e)

    # Start the telemetry write path. It is a no-op when TELEMETRY_ENABLED is
    # false, and it must be started before any request is served so the first
    # request's event is not lost.
    ingestion = get_telemetry_ingestion()
    ingestion.start()

    housekeeping = (
        asyncio.create_task(_mcp_housekeeping_loop()) if settings.MCP_ENABLED else None
    )

    if _mcp_mount is None:
        try:
            yield
        finally:
            if housekeeping is not None:
                housekeeping.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await housekeeping
            await ingestion.stop()
            await close_identity_edge()
        return

    logger.warning("MCP transport: enabled at %s", settings.mcp_resource_url())
    try:
        async with _mcp_mount.run():
            yield
    finally:
        if housekeeping is not None:
            housekeeping.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await housekeeping
        # Drain the queue on shutdown so a clean deploy does not lose the final
        # seconds of activity.
        await ingestion.stop()
        await close_identity_edge()


app = FastAPI(
    title="Transform - File Converter API",
    description="Convert files between formats with real-time progress tracking",
    version="1.0.0",
    lifespan=lifespan,
)

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Rate limiting (Redis-backed with in-memory fallback)
app.add_middleware(build_rate_limit_middleware)

# Refuse an oversized request body before it is read. Added AFTER the rate
# limiter so a flood of huge bodies is still counted/limited first, and BEFORE
# the routes so no dependency (not even authentication) runs on a body we are
# going to refuse.
app.add_middleware(RequestBodyLimitMiddleware)

# Security hardening headers
app.add_middleware(SecurityHeadersMiddleware)

# Open exactly one path (the MCP attachment upload) to any origin, with no
# credentials. Added LAST so it runs OUTERMOST: it must be able to replace the
# app-wide CORS middleware's origin header (a second Allow-Origin value is
# rejected by browsers) and to answer its own preflights.
app.add_middleware(MCPUploadCORSMiddleware)

# Single-origin routing for identity-owned paths (sign-in, profile, API keys,
# MCP consent). Added LAST so it is OUTERMOST: those requests are streamed to
# identity before the API's body-size cap, rate limiter and authentication
# dependencies run, none of which apply to an identity request.
app.add_middleware(IdentityEdgeMiddleware)


@app.exception_handler(RequestValidationError)
async def handle_request_validation_error(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Answer a bad request body with messages addressed to the user.

    FastAPI's default handler serialises pydantic's error records verbatim, and
    those messages describe the *type* rather than the field — so a two-character
    username reached the SPA as the sentence "String should have at least 3
    characters". `validation_error_detail` rewrites them to name the field and
    drops the two keys that echo the submitted value back (see that module).

    Status stays 422 and the body keeps FastAPI's documented
    `{"detail": [{loc, type, msg}]}` shape, so nothing downstream changes
    except that `msg` is now English a person can act on.
    """
    return JSONResponse(
        status_code=422,
        content={"detail": validation_error_detail(exc)},
    )


# --- Assistant provider failures -------------------------------------------
#
# Registered on the APPLICATION rather than repeated in each assistant endpoint.
# They used to be handled only inside `/chat`, which is why the identical
# provider failure produced a clean "busy, try again" there and a bare 500 from
# `/summarize` and `/recommend`.
#
# These two are handled by Starlette's `ExceptionMiddleware`, which sits INSIDE
# `CORSMiddleware`, so the response keeps its CORS headers and the SPA can show
# the message. (Compare `handle_unhandled_exception` below, which cannot be.)


@app.exception_handler(LlmUnavailableError)
async def handle_assistant_busy(
    _request: Request, exc: LlmUnavailableError
) -> JSONResponse:
    """The provider is throttling us or briefly failing. Retrying will help.

    Logged as a warning, not an error: nothing is broken, and the provider's raw
    body (which names the upstream org and an upsell URL) must not reach the
    user either way.
    """
    logger.warning("Assistant provider temporarily unavailable: %s", exc)
    return assistant_busy_response()


@app.exception_handler(LlmRequestError)
async def handle_assistant_provider_error(
    _request: Request, exc: LlmRequestError
) -> JSONResponse:
    """The provider refused the request outright, so a retry will fail the same way.

    This is the ADAPTER's hard-failure type — raised for a non-retryable status
    such as a retired model name or a rejected key. It is a configuration fault,
    which is why the answer is 502 (a bad upstream) rather than 503: telling the
    user to try again would be advice that cannot work.

    Logged as an error WITH the provider body, because an operator has to see
    which model or key was rejected. The body is deliberately not returned to
    the caller.
    """
    logger.error("Assistant provider rejected the request: %s", exc)
    return assistant_provider_error_response()


@app.exception_handler(Exception)
async def handle_unhandled_exception(request: Request, exc: Exception) -> JSONResponse:
    """Last resort for a bug: a JSON 500 that the browser can actually read.

    Starlette runs this handler in `ServerErrorMiddleware`, which is OUTSIDE
    `CORSMiddleware` — so unlike the two handlers above, nothing downstream can
    add the CORS headers, and without them the browser discards the response and
    reports a network failure. That is what turned a reported 500 in the request
    log into "failed to fetch" on the Files page. `internal_error_response` adds
    the headers itself; see its docstring.

    The traceback is logged here because supplying a handler replaces Starlette's
    own logging for this path.
    """
    logger.exception("Unhandled error handling %s %s", request.method, request.url.path)
    return internal_error_response(request, get_settings().ALLOWED_ORIGINS)


def _metric_path(request: Request) -> str:
    """Prometheus ``path`` label for a request.

    Uses the matched route *template* (e.g. ``/api/v1/files/{file_id}``) rather
    than the raw path. Using the raw path made every scanner/404 path a new
    time series (unbounded memory and ``/metrics`` growth) and leaked
    job/file ids into the metrics. Requests that matched no route share the
    single ``"unmatched"`` label.
    """
    route = request.scope.get("route")
    return getattr(route, "path", None) or "unmatched"


@app.middleware("http")
async def metrics_middleware(request: Request, call_next):
    start = time.perf_counter()
    response = await call_next(request)
    duration = time.perf_counter() - start
    path = _metric_path(request)
    HTTP_REQUESTS.labels(request.method, path, response.status_code).inc()
    HTTP_REQUEST_DURATION.labels(request.method, path).observe(duration)
    return response


# Record every attributable API request for the Developer > API Logs dashboard.
#
# The position in the stack is not load-bearing: the middleware reads the owner
# from state written by the route's own authentication dependency, and it
# excludes the streaming endpoints whose duration would otherwise be measured as
# a connection lifetime. It writes to a bounded queue and never awaits storage,
# so it cannot fail — or slow down — the request it describes.
app.middleware("http")(api_telemetry_middleware)


@app.get("/health", tags=["health"])
async def health_check() -> dict:
    """Liveness check — the process is up and serving traffic."""
    return {"status": "ok"}


@app.get("/ready", tags=["health"], response_model=None)
async def readiness_check() -> JSONResponse:
    """Readiness check — verifies the database is reachable."""
    try:
        async with get_engine().connect() as conn:
            await conn.execute(text("SELECT 1"))
        return JSONResponse(content={"status": "ready", "database": "ok"})
    except Exception as e:
        logger.error("Readiness check failed: %s", e)
        return JSONResponse(
            content={"status": "not_ready", "database": "unavailable"},
            status_code=503,
        )


@app.get("/metrics", tags=["health"], include_in_schema=False)
async def metrics_endpoint() -> Response:
    """Prometheus metrics endpoint."""
    stats = get_telemetry_ingestion().stats()
    TELEMETRY_QUEUE_DEPTH.set(stats.get("queue_depth", 0))
    TELEMETRY_DROPPED.set(stats.get("dropped_events", 0) + stats.get("dropped_invocations", 0))
    TELEMETRY_WRITE_FAILURES.set(stats.get("write_failures", 0))
    TELEMETRY_WRITTEN.set(stats.get("written_events", 0) + stats.get("written_invocations", 0))
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


# Include all routers v1 routers
app.include_router(upload.router)
app.include_router(conversions.router)
app.include_router(guest.router)
app.include_router(files.router)
app.include_router(credits.router)
app.include_router(subscriptions.router)
app.include_router(webhooks.router)
app.include_router(dashboard.router)
app.include_router(events.router)
app.include_router(assistant.router)
app.include_router(workflows.router)
app.include_router(workspaces.router)
# Developer observability: API logs + MCP activity. Excluded from request
# telemetry capture (see the middleware) so the instrument does not measure
# itself.
app.include_router(developer.router)
# MCP: the OAuth discovery documents live at the origin root (RFC 9728/8414),
# and the user-facing consent + management endpoints under the versioned prefix.
app.include_router(mcp_routes.well_known_router)
app.include_router(mcp_routes.router)
# Transform-local capability tokens: the redemption endpoint for short-lived
# browser download links, and the endpoint that receives one attached file.
# Both are bearer-capability routes, not OAuth endpoints.
app.include_router(mcp_download.router)
app.include_router(mcp_upload.router)
# Internal callbacks from transform-identity (purge). Token-protected and
# excluded from the schema; never routed publicly.
app.include_router(internal.router)
app.include_router(internal_mcp.router)

# ---------------------------------------------------------------------------
# MCP transport
# ---------------------------------------------------------------------------
# Mounted after every API router so it can never shadow a product endpoint.
if _mcp_mount is not None:
    app.mount(MCP_MOUNT_PATH, _mcp_mount)


# ---------------------------------------------------------------------------
# Frontend: served separately
# ---------------------------------------------------------------------------
# The React SPA is *not* served by the API. It is built and hosted as a
# standalone static site (Render static site `transform-web`) which talks to
# this API cross-origin. Keeping the API free of SPA/static-file concerns means
# the API image no longer needs a Node toolchain, and any unknown path correctly
# returns a JSON 404 instead of an HTML application shell.
#
# The browser is expected to reach this API cross-origin, so `ALLOWED_ORIGINS`
# (and the object-storage bucket CORS origin list) must include the SPA origin.


if __name__ == "__main__":
    uvicorn.run("src.presentation.api.main:app", host="0.0.0.0", port=8000, reload=True)
    