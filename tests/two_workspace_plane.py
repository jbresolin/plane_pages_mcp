"""A pretend Plane with two workspaces, and helpers to talk to a real server over HTTP.

Used by the service-token tests. Nothing here needs a real Plane, a real
database or GitHub.

The pretend Plane
-----------------
Two workspaces exist:

  * "baja": the one our test service token is allowed to touch;
  * "home": somebody else's workspace, which the token must never reach.

Each has one page and one work item, with fixed ids (the constants below).
``FakeDatabase`` and ``FakeRest`` stand in for the two ways the server talks
to Plane (its Postgres database, and its REST API). They also write down
every call that reaches them in ``calls``, so a test can prove that a refused
request never got as far as Plane.

Talking to the server
---------------------
``ask_server`` starts the real MCP server on a free local port, connects a
real MCP client to it with the bearer token you give, runs your function with
that client, and shuts everything down again. This is the same path Bajabot
will use, so these tests cover the whole chain: HTTP, authentication,
authorisation, tool.
"""

from __future__ import annotations

import asyncio
import datetime

from fastmcp import Client, FastMCP
from fastmcp.client.auth import BearerAuth
from fastmcp.server.auth import AccessToken, MultiAuth, TokenVerifier
from fastmcp.utilities.tests import run_server_async

from plane_pages_mcp import service_tokens
from plane_pages_mcp.config import Config
from plane_pages_mcp.rest import PlaneREST
from plane_pages_mcp.server import AppState, build_mcp

# --- the pretend Plane's contents -------------------------------------------

PAGE_IN_BAJA = "11111111-1111-4111-8111-111111111111"
PAGE_IN_HOME = "22222222-2222-4222-8222-222222222222"
WORK_ITEM_IN_BAJA = "33333333-3333-4333-8333-333333333333"
WORK_ITEM_IN_HOME = "44444444-4444-4444-8444-444444444444"
UNKNOWN_ID = "99999999-9999-4999-8999-999999999999"

_PAGE_OWNER = {PAGE_IN_BAJA: "baja", PAGE_IN_HOME: "home"}
_WORK_ITEM_OWNER = {WORK_ITEM_IN_BAJA: "baja", WORK_ITEM_IN_HOME: "home"}
_A_DATE = datetime.datetime(2026, 12, 6, 12, 0, tzinfo=datetime.timezone.utc)


class FakeDatabase:
    """Stands in for db.Database: answers from the fixed data above."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []  # every tool-level read that reached "Plane"

    # Used by the authorisation layer, before a tool runs.
    def workspace_slug_of_page(self, page_id):
        return _PAGE_OWNER.get(page_id)

    def workspace_slug_of_issue(self, issue_id):
        return _WORK_ITEM_OWNER.get(issue_id)

    # Used by the tools themselves.
    def resolve_workspace(self, slug):
        return f"id-of-{slug}"

    def list_pages(self, workspace_id, project_id, include_archived, limit):
        self.calls.append(("list_pages", workspace_id))
        return [{"id": PAGE_IN_BAJA, "name": "Race plan"}]

    def read_page(self, page_id):
        self.calls.append(("read_page", page_id))
        if page_id not in _PAGE_OWNER:
            return None
        return {
            "id": page_id, "name": "Race plan", "workspace_slug": _PAGE_OWNER[page_id],
            "project_identifiers": ["RACE"], "access": 0, "is_locked": False,
            "archived_at": None, "created_at": _A_DATE, "updated_at": _A_DATE,
            "description_html": "<p>Start at nine.</p>",
        }

    def read_issue_relations(self, issue_id):
        return []

    def close(self):
        pass


class FakeRest(PlaneREST):
    """Stands in for rest.PlaneREST: no HTTP, fixed answers, calls written down."""

    def __init__(self) -> None:  # deliberately no super().__init__(): no HTTP client
        self.calls: list[tuple] = []

    def list_projects(self, slug):
        self.calls.append(("list_projects", slug))
        return [{"id": f"project-of-{slug}", "identifier": "RACE", "name": "Race"}]

    def list_states(self, slug, project_id):
        return [{"id": "state-todo", "name": "Todo"}]

    def list_labels(self, slug, project_id):
        return []

    def list_members(self, slug, project_id):
        return []

    def get_issue(self, slug, project_id, issue_id):
        self.calls.append(("get_issue", slug, issue_id))
        return {"id": issue_id, "sequence_id": 7, "name": "Buy tyres", "state": "state-todo"}

    def close(self):
        pass


# --- configuration helpers ---------------------------------------------------

# A complete set of GitHub OAuth settings. Nothing connects to GitHub or
# Redis in these tests; the values only have to be present and well-formed.
GITHUB_OAUTH_SETTINGS = {
    "GITHUB_CLIENT_ID": "client-id",
    "GITHUB_CLIENT_SECRET": "client-secret",
    "PUBLIC_BASE_URL": "https://planemcp.example.com",
    "ALLOWED_GITHUB_LOGINS": "alice",
    "JWT_SIGNING_KEY": "a-long-enough-signing-key",
    "STORAGE_ENCRYPTION_KEY": "a-long-storage-encryption-key",
    "REDIS_URL": "redis://127.0.0.1:1/0",  # port 1: nothing listens there
}

_EVERY_SETTING_THE_TESTS_TOUCH = [
    "DATABASE_URL", "SERVICE_USER_ID", "PLANE_BASE_URL", "PLANE_API_KEY",
    "WORKSPACE_SLUG", "MCP_TRANSPORT", "PLANE_LIVE_REDIS_URL", "DEFAULT_PROJECT_LEAD",
    *GITHUB_OAUTH_SETTINGS,
]


def service_token_setting(token: str, *, workspaces: str, tools: str) -> str:
    """The value of a SERVICE_TOKEN_<NAME> variable for ``token`` (its hash, not itself)."""
    line = service_tokens.configuration_line(
        "x", token, workspaces.split(","), tools.split(",")
    )
    return line.partition("=")[2]


def load_config(monkeypatch, settings: dict[str, str]) -> Config:
    """Build the server's Config from exactly ``settings`` (plus a REST subsystem).

    ``monkeypatch`` is pytest's tool for changing environment variables for
    one test only; it puts everything back afterwards.
    """
    import os

    for name in list(os.environ):
        if name.startswith(service_tokens.ENV_PREFIX) or name in _EVERY_SETTING_THE_TESTS_TOUCH:
            monkeypatch.delenv(name, raising=False)
    # The server refuses to start with nothing to serve, so give it a REST
    # subsystem. The fakes replace it before any request is made.
    monkeypatch.setenv("PLANE_BASE_URL", "http://plane.invalid")
    monkeypatch.setenv("PLANE_API_KEY", "not-a-real-key")
    monkeypatch.setenv("MCP_TRANSPORT", "http")
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    return Config.from_env()


class FakeGitHubSignIn(TokenVerifier):
    """Pretends to be GitHub sign-in: knows a few bearer tokens and whose they are.

    The real GitHubProvider needs github.com. What reaches our code from it
    is an access token whose claims contain the person's GitHub ``login``;
    this fake produces exactly that for the tokens it is given.
    """

    def __init__(self, login_by_token: dict[str, str]) -> None:
        super().__init__()
        self._login_by_token = login_by_token

    async def verify_token(self, token: str) -> AccessToken | None:
        login = self._login_by_token.get(token)
        if login is None:
            return None
        return AccessToken(token=token, client_id="github-user", scopes=[],
                           claims={"sub": "1", "login": login})


def build_server(cfg: Config, *, github_sign_in: FakeGitHubSignIn | None = None):
    """The real server (all tools, real authorisation) on top of the pretend Plane.

    Returns (server, fake_database, fake_rest).
    """
    state = AppState(cfg)
    state.close()  # drop the real (never used) REST client before swapping in the fakes
    fake_database, fake_rest = FakeDatabase(), FakeRest()
    state.db, state.rest = fake_database, fake_rest

    verifiers = []
    if github_sign_in is not None:
        verifiers.append(github_sign_in)
    if cfg.service_tokens:
        verifiers.append(
            service_tokens.ServiceTokenVerifier(service_tokens.ServiceTokenRegistry(cfg.service_tokens))
        )
    server = build_mcp(state, auth_provider=MultiAuth(verifiers=verifiers))
    return server, fake_database, fake_rest


def ask_server(server: FastMCP, bearer_token: str | None, conversation):
    """Run ``conversation(client)`` against ``server`` over real HTTP; return its result.

    ``conversation`` is an ``async def`` taking the connected MCP client.
    ``bearer_token`` is sent as ``Authorization: Bearer ...``; None sends no
    credentials at all.
    """

    async def run():
        async with run_server_async(server) as url:
            auth = BearerAuth(bearer_token) if bearer_token is not None else None
            async with Client(url, auth=auth) as client:
                return await conversation(client)

    return asyncio.run(run())


def list_tool_names(server: FastMCP, bearer_token: str | None) -> list[str]:
    async def conversation(client):
        return sorted(tool.name for tool in await client.list_tools())

    return ask_server(server, bearer_token, conversation)


def call_tools(server: FastMCP, bearer_token: str | None, calls: list[tuple[str, dict]]) -> list:
    """Call several tools one after another in one connection; returns their MCP results.

    Each result has ``.is_error`` (True when the server refused or failed the
    call), ``.structured_content`` (the tool's answer as a dictionary) and
    ``.content`` (the same answer as text, or the refusal message).

    One server object can only be started once, so a test that needs two
    calls uses this instead of calling ``call_tool`` twice.
    """

    async def conversation(client):
        return [
            await client.call_tool(tool_name, arguments, raise_on_error=False)
            for tool_name, arguments in calls
        ]

    return ask_server(server, bearer_token, conversation)


def call_tool(server: FastMCP, bearer_token: str | None, tool_name: str, arguments: dict):
    """Call one tool; returns its MCP result (see ``call_tools``)."""
    return call_tools(server, bearer_token, [(tool_name, arguments)])[0]


def refusal_text(result) -> str:
    """The message of a refused call (empty text if the call was not refused)."""
    return result.content[0].text if result.is_error and result.content else ""
