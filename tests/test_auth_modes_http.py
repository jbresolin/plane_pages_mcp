"""GitHub sign-in and service tokens on the same server, over real HTTP.

Background: the server has two ways in.
  * People sign in with GitHub. Whoever is on the ALLOWED_GITHUB_LOGINS list
    gets every tool; anyone else is refused. This is how it always worked.
  * Programs send a service token and get only what the token allows.

Real GitHub sign-in needs github.com, so these tests use FakeGitHubSignIn
(see two_workspace_plane.py). It hands our code the same thing the real one
does: "this bearer token belongs to GitHub login X". Everything after that
point (the allowlist, the tool filtering, the tools) is the real code.
"""

import httpx
import pytest

from plane_pages_mcp import auth
from plane_pages_mcp.tool_policy import TOOL_POLICIES

from two_workspace_plane import (
    GITHUB_OAUTH_SETTINGS,
    PAGE_IN_HOME,
    FakeGitHubSignIn,
    build_server,
    call_tool,
    list_tool_names,
    load_config,
    refusal_text,
    service_token_setting,
)

BAJABOT_TOKEN = "ppm_test-token-for-bajabot"
# Bearer tokens the fake GitHub recognises, and whose they are. "alice" is on
# the allowlist in GITHUB_OAUTH_SETTINGS; "mallory" is not.
ALICE_SESSION = "github-session-of-alice"
MALLORY_SESSION = "github-session-of-mallory"
GITHUB_SESSIONS = {ALICE_SESSION: "alice", MALLORY_SESSION: "mallory"}


def server_with_both_modes(monkeypatch):
    """GitHub sign-in for people, plus Bajabot's read-only token for workspace "baja"."""
    cfg = load_config(monkeypatch, {
        **GITHUB_OAUTH_SETTINGS,
        "SERVICE_TOKEN_BAJABOT": service_token_setting(
            BAJABOT_TOKEN, workspaces="baja", tools="read-only"
        ),
    })
    assert cfg.auth_modes == ("github-oauth", "service-tokens")
    return build_server(cfg, github_sign_in=FakeGitHubSignIn(GITHUB_SESSIONS))


def server_with_github_only(monkeypatch):
    """The server as it was before service tokens existed."""
    cfg = load_config(monkeypatch, dict(GITHUB_OAUTH_SETTINGS))
    assert cfg.auth_modes == ("github-oauth",)
    return build_server(cfg, github_sign_in=FakeGitHubSignIn(GITHUB_SESSIONS))


# --- both modes together --------------------------------------------------------


def test_with_both_modes_on_a_person_and_a_program_can_use_the_same_server(monkeypatch):
    # Checks: on one server, Alice (GitHub) and Bajabot (service token) both
    # get an answer to the same request.
    server, _database, _rest = server_with_both_modes(monkeypatch)
    as_alice = call_tool(server, ALICE_SESSION, "list_projects", {"workspace": "baja"})

    server, _database, _rest = server_with_both_modes(monkeypatch)
    as_bajabot = call_tool(server, BAJABOT_TOKEN, "list_projects", {"workspace": "baja"})

    assert as_alice.is_error is False and as_bajabot.is_error is False
    assert as_alice.structured_content == as_bajabot.structured_content


def test_with_both_modes_on_the_person_sees_every_tool_and_the_program_only_its_own(monkeypatch):
    # Checks: Alice is shown every tool the server has; Bajabot's read-only
    # token is shown fewer, and no writing tool.
    # Why: turning service tokens on must not shrink what people can do, and
    # being on the same server must not widen what a token can do.
    server, _database, _rest = server_with_both_modes(monkeypatch)
    alice_sees = list_tool_names(server, ALICE_SESSION)

    server, _database, _rest = server_with_both_modes(monkeypatch)
    bajabot_sees = list_tool_names(server, BAJABOT_TOKEN)

    assert alice_sees == sorted(TOOL_POLICIES)  # all of them
    assert set(bajabot_sees) < set(alice_sees)
    assert "update_page" in alice_sees and "update_page" not in bajabot_sees


def test_with_both_modes_on_a_token_is_still_held_to_its_workspace(monkeypatch):
    # Checks: on the shared server, Bajabot still cannot read a page that
    # lives in workspace "home", while Alice (a person, not limited by
    # workspace) can.
    server, _database, _rest = server_with_both_modes(monkeypatch)
    as_bajabot = call_tool(server, BAJABOT_TOKEN, "read_page", {"page_id": PAGE_IN_HOME})

    server, _database, _rest = server_with_both_modes(monkeypatch)
    as_alice = call_tool(server, ALICE_SESSION, "read_page", {"page_id": PAGE_IN_HOME})

    assert as_bajabot.is_error is True
    assert as_alice.is_error is False and as_alice.structured_content["workspace"] == "home"


def test_with_both_modes_on_an_unknown_bearer_token_is_rejected_with_http_401(monkeypatch):
    # Checks: a token that is neither a known GitHub session nor a configured
    # service token gets HTTP 401.
    server, _database, rest = server_with_both_modes(monkeypatch)

    with pytest.raises(httpx.HTTPStatusError) as error:
        call_tool(server, "neither-kind-of-token", "list_projects", {"workspace": "baja"})

    assert error.value.response.status_code == 401
    assert rest.calls == []


# --- the GitHub path is unchanged -------------------------------------------------


def test_github_login_on_the_allowlist_gets_every_tool_and_any_workspace(monkeypatch):
    # Checks: with service tokens not configured at all, Alice sees every tool
    # and can use any workspace. This is the behaviour from before this
    # feature, and it must stay.
    server, _database, _rest = server_with_github_only(monkeypatch)
    names = list_tool_names(server, ALICE_SESSION)

    server, _database, _rest = server_with_github_only(monkeypatch)
    result = call_tool(server, ALICE_SESSION, "list_projects", {"workspace": "home"})

    assert names == sorted(TOOL_POLICIES)
    assert result.is_error is False and result.structured_content["workspace"] == "home"


def test_github_login_not_on_the_allowlist_is_refused_for_calls_and_for_the_tool_list(monkeypatch):
    # Checks: Mallory really is who she says (GitHub confirmed it), but she is
    # not on the allowlist, so both listing tools and calling one are refused
    # with the same "not authorized" message as before.
    # Why: signing in proves identity, not permission.
    server, _database, rest = server_with_github_only(monkeypatch)
    result = call_tool(server, MALLORY_SESSION, "list_projects", {"workspace": "baja"})

    assert result.is_error is True
    assert "GitHub account 'mallory' is not authorized" in refusal_text(result)
    assert rest.calls == []

    server, _database, _rest = server_with_github_only(monkeypatch)
    with pytest.raises(Exception, match="not authorized"):
        list_tool_names(server, MALLORY_SESSION)


def test_service_token_is_rejected_by_a_server_that_only_has_github_sign_in(monkeypatch):
    # Checks: a server with no SERVICE_TOKEN_ setting does not accept
    # something that merely looks like a service token.
    server, _database, rest = server_with_github_only(monkeypatch)

    with pytest.raises(httpx.HTTPStatusError) as error:
        call_tool(server, BAJABOT_TOKEN, "list_projects", {"workspace": "baja"})

    assert error.value.response.status_code == 401
    assert rest.calls == []


# --- what build_auth constructs for each mode -------------------------------------


def test_github_only_configuration_builds_the_plain_github_provider_as_before(monkeypatch):
    # Checks: without service tokens, the server's auth object is the very
    # same kind as before this feature (FastMCP's GitHubProvider), with
    # nothing wrapped around it.
    from fastmcp.server.auth.providers.github import GitHubProvider

    cfg = load_config(monkeypatch, dict(GITHUB_OAUTH_SETTINGS))

    assert type(auth.build_auth(cfg)) is GitHubProvider


def test_tokens_only_configuration_builds_auth_without_any_github_part(monkeypatch):
    # Checks: with only a service token configured, the auth object has no
    # OAuth server inside it and publishes no OAuth web routes (no /authorize,
    # no /token). There is simply no sign-in page on such a server.
    cfg = load_config(monkeypatch, {
        "SERVICE_TOKEN_BAJABOT": service_token_setting(
            BAJABOT_TOKEN, workspaces="baja", tools="read-only"
        ),
    })

    provider = auth.build_auth(cfg)

    assert provider.server is None
    assert provider.get_routes("/mcp") == []


def test_both_modes_configuration_keeps_the_github_sign_in_routes(monkeypatch):
    # Checks: with both configured, the real GitHubProvider sits inside the
    # combined auth object and still publishes its sign-in routes, and a
    # service token offered to the combined object is recognised.
    # (Nothing here contacts GitHub or Redis: a service token is not a GitHub
    # session, so the GitHub part turns it down without asking anyone.)
    import asyncio

    cfg = load_config(monkeypatch, {
        **GITHUB_OAUTH_SETTINGS,
        "SERVICE_TOKEN_BAJABOT": service_token_setting(
            BAJABOT_TOKEN, workspaces="baja", tools="read-only"
        ),
    })

    provider = auth.build_auth(cfg)
    route_paths = [route.path for route in provider.get_routes("/mcp")]
    recognised = asyncio.run(provider.verify_token(BAJABOT_TOKEN))
    not_recognised = asyncio.run(provider.verify_token("ppm_some-other-token"))

    assert "/authorize" in route_paths and "/token" in route_paths
    assert recognised.claims["service_token_name"] == "bajabot"
    assert not_recognised is None
