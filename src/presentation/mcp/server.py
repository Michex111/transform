"""Builds the Transform MCP server and its ASGI application.

Transform is an OAuth **resource server only**. Identity issues MCP tokens; this
service verifies them through introspection and enforces the resource-local
folder/history policy. That split removes the authorization server (the SDK's
``/authorize``, ``/token``, ``/register`` routes and the RFC 8414 document) from
this process entirely.

Configuration that is load-bearing rather than cosmetic:

* ``token_verifier`` is a remote verifier (:class:`IdentityTokenVerifier`). The
  SDK wraps the ``/mcp`` route in ``RequireAuthMiddleware`` only when a verifier
  is supplied; supplying none would leave the endpoint publicly callable.
* ``AuthSettings.issuer_url`` is the **identity** issuer, so the protected-resource
  metadata this sub-app can emit names identity as the authorization server.
* ``validate_token_resource=True`` enforces the RFC 8707 audience check. The
  verifier sets ``AccessToken.resource`` only after matching the token's audience
  against this resource, so a token minted for any other resource is rejected.
* ``required_scopes=[]`` — scope requirements are **per tool**, not per route. A
  route-level requirement would force every caller to hold every scope, which is
  exactly the over-granting the scope split exists to prevent. The advertised
  scope list lives in the protected-resource metadata instead.
* ``stateless_http=True``. The tools never use the server→client back-channel, so
  dropping the transport session costs nothing and removes the need for sticky
  sessions or a shared session store.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

from mcp.server import MCPServer
from mcp.server.auth.provider import TokenVerifier
from mcp.server.auth.routes import ProtectedResourceMetadata
from mcp.server.auth.settings import AuthSettings
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl

from src.domain.security.value_object.agent_scope import KNOWN_REQUEST_SCOPES
from src.infrastructure.adapters.security.identity_token_verifier import (
    build_identity_token_verifier,
    identity_issuer_url,
)
from src.infrastructure.config.settings import get_settings
from src.presentation.mcp.tools import INSTRUCTIONS, register_tools

#: Path the MCP transport is mounted at on the API. Clients are configured with
#: ``<api origin>/mcp``.
MCP_MOUNT_PATH = "/mcp"


def build_protected_resource_metadata() -> dict[str, Any]:
    """RFC 9728 protected-resource metadata for this MCP endpoint.

    Served at the canonical ``/.well-known/oauth-protected-resource/mcp`` by the
    API. Identity is advertised as the authorization server — a client that reads
    this document must go to identity for the consent flow, not to transform.
    """
    settings = get_settings()
    return ProtectedResourceMetadata(
        resource=AnyHttpUrl(settings.mcp_resource_url()),
        authorization_servers=[AnyHttpUrl(identity_issuer_url())],
        # Scope requirements are per tool, so this is the *advertised* set
        # rather than a route-level requirement (see the module docstring).
        #
        # It includes ``offline_access`` on purpose. It is a request marker,
        # not a capability, but clients decide whether to attempt a refresh by
        # looking for it here — absent, they conclude refresh is unavailable.
        scopes_supported=list(KNOWN_REQUEST_SCOPES),
        resource_name="Transform File Converter",
    ).model_dump(mode="json", exclude_none=True)


def create_mcp_server(token_verifier: TokenVerifier | None = None) -> MCPServer:
    """Build the MCP server with its tools and remote token verification.

    ``token_verifier`` is injectable so a test can bind the server to its own
    verifier instead of rebuilding (and drifting from) the production wiring.
    """
    settings = get_settings()
    verifier = token_verifier or build_identity_token_verifier()

    server = MCPServer(
        name="transform",
        title="Transform File Converter",
        version="1.0.0",
        instructions=INSTRUCTIONS,
        # Remote verification: the MCP endpoint and identity's token endpoint
        # cannot disagree, because identity is the only issuer.
        token_verifier=verifier,
        auth=AuthSettings(
            issuer_url=AnyHttpUrl(identity_issuer_url()),
            resource_server_url=AnyHttpUrl(settings.mcp_resource_url()),
            # Per-tool scopes; see the module docstring.
            required_scopes=[],
            validate_token_resource=True,
        ),
    )
    register_tools(server)
    return server


def build_mcp_asgi_app(server: MCPServer) -> Any:
    """The Starlette sub-application to mount on the API.

    ``streamable_http_path="/"`` places the transport at the mount point itself,
    so the public endpoint is ``/mcp`` rather than ``/mcp/mcp``.

    DNS-rebinding protection is disabled **explicitly**. The SDK switches it on
    by default with an allowlist of ``localhost``/``127.0.0.1`` origins, which
    would answer every internet request with ``421 Misdirected Request`` and buys
    nothing here: every MCP request must carry an OAuth bearer token bound to
    this exact audience, not ambient cookie credentials.
    """
    return server.streamable_http_app(
        streamable_http_path="/",
        stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )


class LazyMCPMount:
    """ASGI app that forwards to an MCP sub-app created for the current lifespan.

    WHY the server is not built at import time: the Streamable HTTP session
    manager may only be started **once per instance**, so an import-time server
    makes the whole application single-use — which breaks any test suite and is
    a latent trap for anything that starts the ASGI app twice. Building it inside
    the lifespan ties the session manager to the process it actually serves.
    """

    def __init__(self) -> None:
        self._app: Any | None = None

    @asynccontextmanager
    async def run(self) -> AsyncGenerator[None]:
        """Build the server, start its session manager, and clear it afterwards."""
        server = create_mcp_server()
        self._app = build_mcp_asgi_app(server)
        try:
            async with server.session_manager.run():
                yield
        finally:
            self._app = None

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if self._app is None:
            raise RuntimeError("The MCP transport is not running.")
        await self._app(scope, receive, send)
