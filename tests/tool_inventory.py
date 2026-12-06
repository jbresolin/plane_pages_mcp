"""Helper for tests: the full set of tools the server registers.

Which tools exist depends on configuration (pages need the database, work
items need the REST API). This builds a server with both parts present,
using stand-ins so that nothing is contacted, and returns its tools.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from plane_pages_mcp.server import build_mcp


def all_registered_tools() -> list:
    """Every tool object, as registered when both subsystems are enabled."""
    # build_mcp only needs "is there a database / a REST client?" to decide
    # what to register; the tools are not called here, so empty stand-ins do.
    state = SimpleNamespace(db=object(), rest=object(), live=None, presence=None, cfg=None)
    server = build_mcp(state)  # no auth provider: not needed to list tools
    return sorted(asyncio.run(server.list_tools()), key=lambda tool: tool.name)
