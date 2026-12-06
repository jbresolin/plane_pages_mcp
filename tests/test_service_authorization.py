"""Tests for authorization.decide_service_call: may this token make this call?

This is the one function that decides what a service token (a program's
credential, see test_service_tokens.py) may do. It is given:
  * the token (its name, its workspaces, its tools);
  * the tool name and arguments of the call;
  * the server's default workspace, if any;
  * a "lookup" that can say which workspace owns a page or a work item.
It answers with a Decision: allowed or not, and why.

These tests call the function directly with a pretend lookup, so they are
fast and need no server. test_service_token_http.py repeats the important
cases through a real server.

The rule behind every test: when in doubt, refuse ("fail closed").
"""

import pytest

from plane_pages_mcp.authorization import (
    DatabaseWorkspaceLookup,
    decide_service_call,
    tool_is_available_to,
)
from plane_pages_mcp.service_tokens import ServiceToken

PAGE_IN_BAJA = "11111111-1111-4111-8111-111111111111"
PAGE_IN_HOME = "22222222-2222-4222-8222-222222222222"
ITEM_IN_BAJA = "33333333-3333-4333-8333-333333333333"
ITEM_IN_HOME = "44444444-4444-4444-8444-444444444444"
A_COMMENT_ID = "55555555-5555-4555-8555-555555555555"


class FakeLookup:
    """Says which workspace owns an id, from a fixed table. Counts how often it is asked."""

    def __init__(self):
        self.asked = []

    def workspace_of_page(self, page_id):
        self.asked.append(page_id)
        return {PAGE_IN_BAJA: "baja", PAGE_IN_HOME: "home"}.get(page_id)

    def workspace_of_work_item(self, work_item_id):
        self.asked.append(work_item_id)
        return {ITEM_IN_BAJA: "baja", ITEM_IN_HOME: "home"}.get(work_item_id)


class BrokenLookup:
    """A lookup whose database is down: every question raises an error."""

    def workspace_of_page(self, page_id):
        raise ConnectionError("database is unreachable")

    def workspace_of_work_item(self, work_item_id):
        raise ConnectionError("database is unreachable")


def token(tools, workspaces=("baja",)) -> ServiceToken:
    """A service token named "bajabot" with the given tools and workspaces."""
    return ServiceToken(
        name="bajabot", token_hash="0" * 64,
        workspaces=frozenset(workspaces), tools=frozenset(tools),
    )


def decide(the_token, tool_name, arguments, *, default_workspace=None, lookup=None):
    return decide_service_call(
        the_token, tool_name, arguments,
        default_workspace=default_workspace, lookup=lookup or FakeLookup(),
    )


# --- which tools ------------------------------------------------------------------


def test_call_to_a_granted_tool_in_a_granted_workspace_is_allowed():
    # Checks: the plain happy case, and that the decision records the
    # workspace (it goes into the log line).
    decision = decide(token({"list_projects"}), "list_projects", {"workspace": "baja"})

    assert decision.allowed is True
    assert decision.workspace == "baja"


def test_call_to_a_tool_the_token_was_not_granted_is_refused():
    decision = decide(token({"list_projects"}), "create_project",
                      {"workspace": "baja", "name": "X", "identifier": "X"})

    assert decision.allowed is False
    assert "may not use tool 'create_project'" in decision.client_message


def test_call_to_a_tool_the_server_has_no_rules_for_is_refused_even_if_the_token_lists_it():
    # Background: tool_policy.py has one entry per tool, saying where its
    # workspace comes from. A tool without an entry cannot be checked.
    # Checks: such a tool is refused even for a token that (somehow) names it.
    # Why: "we don't know how to check this" must mean no, never yes.
    decision = decide(token({"brand_new_tool"}), "brand_new_tool", {"workspace": "baja"})

    assert decision.allowed is False
    assert tool_is_available_to(token({"brand_new_tool"}), "brand_new_tool") is False


def test_tool_list_filter_and_call_check_agree():
    # Checks: the function that filters the tool list says yes for a granted
    # tool and no for another one, matching what a call would get.
    the_token = token({"read_page"})

    assert tool_is_available_to(the_token, "read_page") is True
    assert tool_is_available_to(the_token, "update_page") is False


# --- which workspace: tools with a `workspace` argument -----------------------------


def test_workspace_argument_outside_the_tokens_workspaces_is_refused():
    decision = decide(token({"list_projects"}), "list_projects", {"workspace": "home"})

    assert decision.allowed is False
    assert decision.workspace == "home"  # recorded for the log


def test_omitted_workspace_falls_back_to_the_server_default_and_that_is_what_gets_checked():
    # Background: tools use the server's default workspace when the caller
    # leaves `workspace` out. So the default is what must be checked.
    the_token = token({"list_projects"})

    allowed = decide(the_token, "list_projects", {}, default_workspace="baja")
    refused = decide(the_token, "list_projects", {}, default_workspace="home")

    assert allowed.allowed is True and allowed.workspace == "baja"
    assert refused.allowed is False


@pytest.mark.parametrize("arguments", [{}, {"workspace": None}, {"workspace": ""}])
def test_no_workspace_argument_and_no_server_default_is_refused(arguments):
    # Checks: with nothing to say which workspace is meant, the answer is no.
    decision = decide(token({"list_projects"}), "list_projects", arguments, default_workspace=None)

    assert decision.allowed is False


@pytest.mark.parametrize("odd_workspace", [["baja"], {"slug": "baja"}, 7, True])
def test_workspace_argument_that_is_not_text_is_refused(odd_workspace):
    # Checks: a list, an object or a number where the workspace name belongs
    # is refused instead of being interpreted somehow.
    decision = decide(token({"list_projects"}), "list_projects", {"workspace": odd_workspace},
                      default_workspace="baja")

    assert decision.allowed is False


def test_workspace_names_must_match_exactly():
    # Checks: "Baja" and "baja " are not "baja".
    # Why: guessing what the caller "probably meant" is how limits get bypassed.
    the_token = token({"list_projects"})

    assert decide(the_token, "list_projects", {"workspace": "Baja"}).allowed is False
    assert decide(the_token, "list_projects", {"workspace": "baja "}).allowed is False


@pytest.mark.parametrize("not_an_object", ["workspace=baja", ["baja"], 5])
def test_arguments_that_are_not_an_object_are_refused(not_an_object):
    decision = decide(token({"list_projects"}), "list_projects", not_an_object,
                      default_workspace="baja")

    assert decision.allowed is False


# --- which workspace: tools that take only a page id ---------------------------------


@pytest.mark.parametrize("tool_name", ["read_page", "update_page"])
def test_page_tools_are_allowed_when_the_page_lives_in_a_granted_workspace(tool_name):
    # Background: read_page and update_page have no workspace argument; a page
    # id is unique across all workspaces. The page's workspace is looked up.
    decision = decide(token({tool_name}), tool_name, {"page_id": PAGE_IN_BAJA})

    assert decision.allowed is True
    assert decision.workspace == "baja"


@pytest.mark.parametrize("tool_name", ["read_page", "update_page"])
def test_page_tools_are_refused_when_the_page_lives_in_another_workspace(tool_name):
    decision = decide(token({tool_name}), tool_name, {"page_id": PAGE_IN_HOME})

    assert decision.allowed is False
    assert decision.workspace == "home"          # the log may say where it was
    assert "home" not in decision.client_message  # the caller is not told


def test_server_default_workspace_does_not_stand_in_for_a_pages_real_workspace():
    # Checks: even with default workspace "baja", a page in "home" is refused.
    # The default applies to tools with a workspace argument, never to ids.
    decision = decide(token({"read_page"}), "read_page", {"page_id": PAGE_IN_HOME},
                      default_workspace="baja")

    assert decision.allowed is False


@pytest.mark.parametrize("page_id", [
    "99999999-9999-4999-8999-999999999999",   # well-formed, but no such page
    "not-an-id", "", None, 12, ["x"],
])
def test_page_that_cannot_be_found_or_an_id_that_is_not_an_id_is_refused(page_id):
    decision = decide(token({"read_page"}), "read_page", {"page_id": page_id})

    assert decision.allowed is False


def test_page_tools_are_refused_when_the_lookup_fails():
    # Checks: if the database cannot be asked (it is down), the call is
    # refused. It is not let through "just this once".
    decision = decide(token({"read_page"}), "read_page", {"page_id": PAGE_IN_BAJA},
                      lookup=BrokenLookup())

    assert decision.allowed is False


def test_page_tools_are_refused_when_the_server_has_no_database_at_all():
    # Background: the server can run without Plane's database (work items
    # only). DatabaseWorkspaceLookup(None) is the lookup it then uses.
    decision = decide(token({"read_page"}), "read_page", {"page_id": PAGE_IN_BAJA},
                      lookup=DatabaseWorkspaceLookup(None))

    assert decision.allowed is False


# --- work items referred to by a globally unique id ----------------------------------


def test_work_item_written_as_a_reference_like_TEST_42_needs_no_lookup():
    # Background: "RACE-7" means item 7 of project RACE *inside the workspace
    # of the call*; the tool can only find it there. So no lookup is needed.
    lookup = FakeLookup()

    decision = decide(token({"get_work_item"}), "get_work_item",
                      {"workspace": "baja", "project": "RACE", "item": "RACE-7"}, lookup=lookup)

    assert decision.allowed is True
    assert lookup.asked == []


def test_work_item_id_is_allowed_when_it_lives_in_the_workspace_of_the_call():
    decision = decide(token({"get_work_item"}), "get_work_item",
                      {"workspace": "baja", "project": "RACE", "item": ITEM_IN_BAJA})

    assert decision.allowed is True


@pytest.mark.parametrize("tool_name, arguments", [
    ("get_work_item", {"item": ITEM_IN_HOME}),
    ("update_work_item", {"item": ITEM_IN_HOME, "title": "changed"}),
    ("update_work_item", {"item": "RACE-7", "parent": ITEM_IN_HOME}),
    ("create_work_item", {"title": "new", "parent": ITEM_IN_HOME}),
    ("list_comments", {"item": ITEM_IN_HOME}),
    ("add_comment", {"item": ITEM_IN_HOME, "body": "hello"}),
    ("update_comment", {"item": ITEM_IN_HOME, "comment_id": A_COMMENT_ID, "body": "x"}),
    ("delete_comment", {"item": ITEM_IN_HOME, "comment_id": A_COMMENT_ID}),
    ("link_work_items", {"item": "RACE-7", "related_item": ITEM_IN_HOME, "relation_type": "blocks"}),
    ("unlink_work_items", {"item": ITEM_IN_HOME, "related_item": "RACE-7", "relation_type": "blocks"}),
    ("assign_to_cycle", {"cycle": "Sprint 1", "items": ["RACE-7", ITEM_IN_HOME]}),
    ("unassign_from_cycle", {"cycle": "Sprint 1", "items": [ITEM_IN_HOME]}),
    ("assign_to_module", {"module": "Engine", "items": [ITEM_IN_BAJA, ITEM_IN_HOME]}),
    ("unassign_from_module", {"module": "Engine", "items": [ITEM_IN_HOME]}),
])
def test_every_tool_that_accepts_a_work_item_id_refuses_one_from_another_workspace(
    tool_name, arguments
):
    # Checks: for each tool that can be handed a work-item id (alone, as a
    # parent, as the other end of a relation, or inside a list), an id that
    # lives in "home" is refused although the call says workspace="baja".
    # Why: the `workspace` argument is what the caller claims; the id is where
    # the call would really act.
    decision = decide(token({tool_name}), tool_name,
                      {"workspace": "baja", "project": "RACE", **arguments})

    assert decision.allowed is False
    assert "home" not in decision.client_message


def test_work_item_id_is_refused_when_its_workspace_cannot_be_looked_up():
    # Checks: without a database the owner of an id cannot be checked, so the
    # call is refused, and the message tells the caller the way that works
    # (a reference such as "TEST-42").
    decision = decide(token({"get_work_item"}), "get_work_item",
                      {"workspace": "baja", "project": "RACE", "item": ITEM_IN_BAJA},
                      lookup=DatabaseWorkspaceLookup(None))

    assert decision.allowed is False
    assert "TEST-42" in decision.client_message


@pytest.mark.parametrize("disguised", [
    '["44444444-4444-4444-8444-444444444444"]',   # a list written out as text
    "{44444444-4444-4444-8444-444444444444}",     # the id in curly brackets
    " 44444444-4444-4444-8444-444444444444",      # a leading space
    ["RACE-7", ["44444444-4444-4444-8444-444444444444"]],  # a list inside a list
    {"id": "44444444-4444-4444-8444-444444444444"},
    "",
])
def test_work_item_argument_that_is_neither_a_plain_reference_nor_a_plain_id_is_refused(disguised):
    # Background: the check above recognises an id only when the argument is
    # exactly an id. So the worry is an id from another workspace that is
    # dressed up (inside text, brackets, a nested list) so that the check
    # does not recognise it but some later step still might.
    # Checks: anything that is not plain letters, digits, "-" and "_" (which
    # covers "RACE-7" and ids) is refused outright.
    # Why: refusing what we do not understand is safer than hoping every
    # later step also fails to understand it.
    decision = decide(token({"assign_to_cycle"}), "assign_to_cycle",
                      {"workspace": "baja", "project": "RACE", "cycle": "Sprint 1",
                       "items": disguised})

    assert decision.allowed is False


def test_optional_work_item_argument_that_is_left_out_is_fine():
    # Checks: create_work_item has an optional `parent`. Not giving one (or
    # giving an explicit "none") is allowed.
    the_token = token({"create_work_item"})
    arguments = {"workspace": "baja", "project": "RACE", "title": "New"}

    assert decide(the_token, "create_work_item", arguments).allowed is True
    assert decide(the_token, "create_work_item", {**arguments, "parent": None}).allowed is True


# --- ids that are placed in a web address ----------------------------------------------


@pytest.mark.parametrize("sneaky_comment_id", [
    "../../../../home/projects/p/issues/i/comments/c",
    "abc", "",
])
def test_comment_id_that_is_not_a_real_id_is_refused(sneaky_comment_id):
    # Background: update_comment and delete_comment put the comment id into
    # the web address they call on Plane. Text such as "../.." in a web
    # address means "go up a folder", which could point the call at another
    # workspace.
    # Checks: anything that is not a proper id is refused.
    decision = decide(token({"delete_comment"}), "delete_comment",
                      {"workspace": "baja", "project": "RACE", "item": "RACE-7",
                       "comment_id": sneaky_comment_id})

    assert decision.allowed is False


def test_comment_id_that_is_a_real_id_is_allowed():
    decision = decide(token({"delete_comment"}), "delete_comment",
                      {"workspace": "baja", "project": "RACE", "item": "RACE-7",
                       "comment_id": A_COMMENT_ID})

    assert decision.allowed is True
