"""Service tokens, end to end: a real MCP client talks to the real server over HTTP.

What is a service token? People use this server by signing in with GitHub.
A program (Bajabot) cannot sign in, so it sends a long random secret, the
"service token", with every request. The server is configured with, for each
token: its name, the workspaces it may touch, and the tools it may use.

What these tests prove, in order:
  1. a server can run with service tokens alone (no GitHub settings at all);
  2. a correct token gets in, a wrong or missing one does not;
  3. the token sees only its tools, and cannot call any other;
  4. the token cannot reach another workspace, whether it names the workspace
     or passes the id of something that lives there;
  5. each call leaves one log line that never contains the token.

Every test uses the pretend Plane in two_workspace_plane.py: workspace "baja"
is the token's own, workspace "home" belongs to someone else.
"""

import logging

import httpx
import pytest

from two_workspace_plane import (
    PAGE_IN_BAJA,
    PAGE_IN_HOME,
    UNKNOWN_ID,
    WORK_ITEM_IN_BAJA,
    WORK_ITEM_IN_HOME,
    build_server,
    call_tool,
    call_tools,
    list_tool_names,
    load_config,
    refusal_text,
    service_token_setting,
)

# The secret the pretend Bajabot sends. Real ones come from
# `plane-pages-mcp token new`; any text works for a test.
BAJABOT_TOKEN = "ppm_test-token-for-bajabot"


def tokens_only_server(monkeypatch, *, tools="read-only", default_workspace=None):
    """A server whose only way in is Bajabot's token, limited to workspace "baja"."""
    settings = {
        "SERVICE_TOKEN_BAJABOT": service_token_setting(
            BAJABOT_TOKEN, workspaces="baja", tools=tools
        ),
    }
    if default_workspace:
        settings["WORKSPACE_SLUG"] = default_workspace
    cfg = load_config(monkeypatch, settings)
    return build_server(cfg)


# --- 1. starting with service tokens only ------------------------------------


def test_server_starts_with_service_tokens_only_and_no_github_or_redis_settings(monkeypatch):
    # Checks: with one SERVICE_TOKEN_ variable and not a single GitHub or
    # Redis setting, the configuration loads, reports "service-tokens" as the
    # only auth mode, and the server answers a request made with the token.
    # Why: the copy of this server that sits beside the Baja Plane may be used
    # by Bajabot alone. It must not need a GitHub OAuth app to start.
    server, _database, _rest = tokens_only_server(monkeypatch)

    result = call_tool(server, BAJABOT_TOKEN, "list_projects", {"workspace": "baja"})

    assert result.is_error is False
    assert result.structured_content["projects"][0]["identifier"] == "RACE"


# --- 2. token accepted and refused --------------------------------------------


def test_request_with_the_right_token_is_accepted(monkeypatch):
    # Checks: reading a page in the token's own workspace works and returns
    # the page.
    server, _database, _rest = tokens_only_server(monkeypatch)

    result = call_tool(server, BAJABOT_TOKEN, "read_page", {"page_id": PAGE_IN_BAJA})

    assert result.is_error is False
    assert result.structured_content["workspace"] == "baja"
    assert result.structured_content["content"] == "Start at nine."


@pytest.mark.parametrize("wrong_token", ["ppm_not-the-right-token", BAJABOT_TOKEN + "x"])
def test_request_with_a_wrong_token_is_rejected_with_http_401(monkeypatch, wrong_token):
    # Checks: a token that is not configured (a different one, or the right
    # one with an extra character) never reaches a tool. The
    # server answers HTTP 401 "Unauthorized" before MCP even starts, and the
    # pretend Plane sees no call.
    # Why: this is the front door. Everything else assumes it holds.
    server, database, rest = tokens_only_server(monkeypatch)

    with pytest.raises(httpx.HTTPStatusError) as error:
        call_tool(server, wrong_token, "list_projects", {"workspace": "baja"})

    assert error.value.response.status_code == 401
    assert database.calls == [] and rest.calls == []


def test_request_with_no_token_is_rejected_with_http_401(monkeypatch):
    # Checks: sending no credentials at all is also HTTP 401.
    server, _database, rest = tokens_only_server(monkeypatch)

    with pytest.raises(httpx.HTTPStatusError) as error:
        call_tool(server, None, "list_projects", {"workspace": "baja"})

    assert error.value.response.status_code == 401
    assert rest.calls == []


# --- 3. only the token's tools ------------------------------------------------


def test_tool_list_shows_only_the_tools_the_token_allows(monkeypatch):
    # Checks: a token configured with exactly two tools is shown exactly those
    # two when it asks the server what tools exist.
    # Why: Bajabot shows this list to a language model. A tool that is not on
    # the list cannot be picked by mistake.
    server, _database, _rest = tokens_only_server(monkeypatch, tools="read_page,list_projects")

    assert list_tool_names(server, BAJABOT_TOKEN) == ["list_projects", "read_page"]


def test_read_only_token_is_shown_no_tool_that_changes_plane(monkeypatch):
    # Checks: "tools=read-only" lists reading tools (read_page, list_projects,
    # get_work_item ...) and none of the writing ones.
    server, _database, _rest = tokens_only_server(monkeypatch, tools="read-only")

    names = list_tool_names(server, BAJABOT_TOKEN)

    assert {"read_page", "list_pages", "list_projects", "get_work_item"} <= set(names)
    for writing_tool in ["update_page", "create_page", "create_work_item", "add_comment",
                         "delete_comment", "create_project", "invite_workspace_member"]:
        assert writing_tool not in names


def test_calling_a_tool_the_token_does_not_allow_is_refused(monkeypatch):
    # Checks: hiding a tool from the list is not the protection. Calling it
    # directly by name is refused too, and the tool does not run.
    # Why: a client can send any tool name it likes.
    server, database, _rest = tokens_only_server(monkeypatch, tools="list_projects")

    result = call_tool(server, BAJABOT_TOKEN, "read_page", {"page_id": PAGE_IN_BAJA})

    assert result.is_error is True
    assert "may not use tool 'read_page'" in refusal_text(result)
    assert database.calls == []  # the page was never read


# --- 4. only the token's workspaces -------------------------------------------


def test_naming_another_workspace_is_refused(monkeypatch):
    # Checks: the token is limited to "baja". Asking for the projects of
    # "home" is refused before Plane is asked anything.
    server, _database, rest = tokens_only_server(monkeypatch)

    result = call_tool(server, BAJABOT_TOKEN, "list_projects", {"workspace": "home"})

    assert result.is_error is True
    assert "may not touch workspace 'home'" in refusal_text(result)
    assert rest.calls == []


def test_leaving_the_workspace_out_is_checked_against_the_server_default(monkeypatch):
    # Background: many tools let the caller leave `workspace` out, and then
    # use the server's default workspace (the WORKSPACE_SLUG setting).
    # Checks: when that default is "home", a call without `workspace` is
    # refused, because it would land in "home".
    # Why: otherwise leaving an argument out would be a way round the limit.
    server, _database, rest = tokens_only_server(monkeypatch, default_workspace="home")

    result = call_tool(server, BAJABOT_TOKEN, "list_projects", {})

    assert result.is_error is True
    assert rest.calls == []


def test_leaving_the_workspace_out_works_when_the_default_is_the_tokens_own(monkeypatch):
    # Checks: the mirror image of the test above. Default "baja", no
    # `workspace` argument: allowed.
    server, _database, _rest = tokens_only_server(monkeypatch, default_workspace="baja")

    result = call_tool(server, BAJABOT_TOKEN, "list_projects", {})

    assert result.is_error is False
    assert result.structured_content["workspace"] == "baja"


@pytest.mark.parametrize("tool_name, arguments", [
    ("read_page", {"page_id": PAGE_IN_HOME}),
    ("update_page", {"page_id": PAGE_IN_HOME, "content": "overwritten"}),
])
def test_page_id_from_another_workspace_is_refused(monkeypatch, tool_name, arguments):
    # Background: read_page and update_page take only a page id. Ids are
    # unique across the whole Plane, so there is no workspace argument to
    # check. The server looks up which workspace owns the page first.
    # Checks: a page that lives in "home" can be neither read nor changed.
    # Why: without this lookup, knowing (or guessing) an id would be enough
    # to read anyone's pages.
    server, database, _rest = tokens_only_server(monkeypatch, tools="read_page,update_page")

    result = call_tool(server, BAJABOT_TOKEN, tool_name, arguments)

    assert result.is_error is True
    assert database.calls == []  # neither tool touched the page


def test_refusal_for_a_foreign_page_reads_the_same_as_for_a_page_that_does_not_exist(monkeypatch):
    # Checks: the message for "this page is in another workspace" is exactly
    # the message for "there is no such page", and neither names "home".
    # Why: if the two differed, a token could be used to test which ids exist
    # in other people's workspaces.
    server, _database, _rest = tokens_only_server(monkeypatch)

    foreign_result, missing_result = call_tools(server, BAJABOT_TOKEN, [
        ("read_page", {"page_id": PAGE_IN_HOME}),
        ("read_page", {"page_id": UNKNOWN_ID}),
    ])
    foreign, missing = refusal_text(foreign_result), refusal_text(missing_result)

    assert foreign == missing != ""
    assert "home" not in foreign


def test_work_item_id_from_another_workspace_is_refused_even_with_an_allowed_workspace(monkeypatch):
    # Background: get_work_item takes a workspace AND an item. The item may be
    # written "RACE-7" or as a globally unique id.
    # Checks: saying workspace="baja" (allowed) while passing the id of a work
    # item that lives in "home" is refused, and Plane is never asked for it.
    # Why: the workspace argument alone proves nothing about where the id
    # points.
    server, _database, rest = tokens_only_server(monkeypatch)

    result = call_tool(server, BAJABOT_TOKEN, "get_work_item",
                       {"workspace": "baja", "project": "RACE", "item": WORK_ITEM_IN_HOME})

    assert result.is_error is True
    assert rest.calls == []


def test_work_item_id_from_the_tokens_own_workspace_is_allowed(monkeypatch):
    # Checks: the same call with an id that does live in "baja" goes through.
    server, _database, _rest = tokens_only_server(monkeypatch)

    result = call_tool(server, BAJABOT_TOKEN, "get_work_item",
                       {"workspace": "baja", "project": "RACE", "item": WORK_ITEM_IN_BAJA})

    assert result.is_error is False
    assert result.structured_content["sequence_id"] == "RACE-7"


# --- 5. the log line ------------------------------------------------------------


def test_each_service_call_writes_one_log_line_without_the_token(monkeypatch, caplog):
    # `caplog` is pytest's tool for capturing what the program logs.
    # Checks: one allowed call and one refused call each leave exactly one
    # line saying which token (by NAME), which tool, which workspace, and
    # whether it was allowed. The secret token appears in no log line at all.
    # Why: the operator needs to see what Bajabot did; a secret in a log file
    # is a leaked secret.
    server, _database, _rest = tokens_only_server(monkeypatch)

    with caplog.at_level(logging.DEBUG):
        call_tools(server, BAJABOT_TOKEN, [
            ("list_projects", {"workspace": "baja"}),
            ("list_projects", {"workspace": "home"}),
        ])

    lines = [record.getMessage() for record in caplog.records
             if record.name == "plane_pages_mcp.authorization"]
    assert lines == [
        "service call: token=bajabot tool=list_projects workspace=baja decision=allowed reason=ok",
        "service call: token=bajabot tool=list_projects workspace=home decision=refused "
        "reason=workspace not granted to this token",
    ]
    assert BAJABOT_TOKEN not in caplog.text
