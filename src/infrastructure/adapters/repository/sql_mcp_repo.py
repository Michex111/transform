"""Backwards-compatible name for the transform-owned MCP folder repository.

This module used to hold the MCP OAuth server's persistence (clients, grants,
codes and tokens). Those tables are now owned by the identity service, so the
only MCP state transform persists is the per-grant folder/history binding in
``mcp_grant_folder_scope``.

The implementation lives in :mod:`sql_mcp_grant_scope_repo`. ``SQLMCPRepository``
is kept as an alias purely so existing dependency wiring that imports the old
name keeps importing; new code should use :class:`SQLMCPGrantScopeRepository`
directly.
"""

from src.infrastructure.adapters.repository.sql_mcp_grant_scope_repo import (
    SQLMCPGrantScopeRepository,
)

#: Deprecated alias retained for the request-scoped dependency wiring.
SQLMCPRepository = SQLMCPGrantScopeRepository

__all__ = ["SQLMCPGrantScopeRepository", "SQLMCPRepository"]
