"""Work items: start and due dates, finding overdue items, and which modules an item is in.

Background, for a reader new to Plane:
  * A "work item" is a task. It can have a start date and a target date (the
    due date). Both are plain calendar days, written YYYY-MM-DD.
  * Every work item is in a "state" (Todo, In Progress, Done ...). Each state
    belongs to one of five fixed "groups": backlog, unstarted, started,
    completed, cancelled. A task is "open" while its group is neither
    completed nor cancelled.
  * A "module" is a named bundle of work items inside a project. Baja uses
    one module per area (Engine, Safety ...), and Bajabot decides what an
    area lead may change from the modules a task is in.

Where the data comes from:
  * Dates come from Plane's REST API, which returns and accepts them.
  * Plane's REST API does NOT say which modules a work item is in. They are
    read from Plane's database, and only if the server's database user was
    given permission (a "grant") to read the two module tables.

The rule tested most carefully here: when modules cannot be read, the result
has NO `modules` key at all. It must not say `"modules": []`, because that
would claim "this task is in no module" when the truth is "we cannot tell".

FakeRest and FakeDatabase stand in for Plane; nothing real is contacted.
"""

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from fastmcp import Client

from plane_pages_mcp import workitems
from plane_pages_mcp.authorization import decide_service_call
from plane_pages_mcp.rest import PlaneREST
from plane_pages_mcp.server import build_mcp
from plane_pages_mcp.service_tokens import ServiceToken
from plane_pages_mcp.work_item_modules import modules_by_work_item
from plane_pages_mcp.workitems import WorkItemError

TODAY = "2026-12-06"  # the day the tests pretend it is, when asking "what is overdue?"

# Five work items of project RACE. Their ids are short words to keep the
# tests readable; real ids are long random UUIDs.
LATE_AND_OPEN = {"id": "late-open", "sequence_id": 1, "name": "Order brake pads",
                 "state": "s-doing", "start_date": "2026-11-01", "target_date": "2026-12-01"}
LATE_BUT_DONE = {"id": "late-done", "sequence_id": 2, "name": "Book the track",
                 "state": "s-done", "start_date": None, "target_date": "2026-11-20"}
LATE_BUT_CANCELLED = {"id": "late-cancelled", "sequence_id": 3, "name": "Old idea",
                      "state": "s-cancelled", "start_date": None, "target_date": "2026-11-25"}
DUE_TODAY = {"id": "due-today", "sequence_id": 4, "name": "Send the report",
             "state": "s-todo", "start_date": None, "target_date": TODAY}
NO_DUE_DATE = {"id": "no-date", "sequence_id": 5, "name": "Tidy the shed",
               "state": "s-todo", "start_date": None, "target_date": None}
ALL_WORK_ITEMS = [LATE_AND_OPEN, LATE_BUT_DONE, LATE_BUT_CANCELLED, DUE_TODAY, NO_DUE_DATE]


class FakeRest(PlaneREST):
    """A pretend Plane REST API holding the five work items above."""

    def __init__(self, more_items_than_could_be_read=False):  # no super().__init__(): no HTTP
        self.more_items_than_could_be_read = more_items_than_could_be_read
        self.created = None            # what create_work_item sent to Plane
        self.updated = None            # what update_work_item sent to Plane
        self.listing_calls = []        # which way of listing was used

    def list_projects(self, slug):
        return [{"id": "p-race", "identifier": "RACE", "name": "Race"}]

    def list_states(self, slug, project_id):
        return [
            {"id": "s-todo", "name": "Todo", "group": "unstarted"},
            {"id": "s-doing", "name": "In Progress", "group": "started"},
            {"id": "s-done", "name": "Done", "group": "completed"},
            {"id": "s-cancelled", "name": "Cancelled", "group": "cancelled"},
        ]

    def list_labels(self, slug, project_id):
        return []

    def list_members(self, slug, project_id):
        return []

    def list_issues(self, slug, project_id):
        self.listing_calls.append("first page only")
        return ALL_WORK_ITEMS

    def list_all_issues(self, slug, project_id, *, max_pages=5):
        self.listing_calls.append("every page")
        return ALL_WORK_ITEMS, self.more_items_than_could_be_read

    def get_issue(self, slug, project_id, issue_id):
        return next(item for item in ALL_WORK_ITEMS if item["id"] == issue_id)

    def resolve_issue_id(self, slug, project_id, item_ref):
        # "RACE-1" -> the id of work item number 1.
        number = int(str(item_ref).rsplit("-", 1)[-1])
        return next(item["id"] for item in ALL_WORK_ITEMS if item["sequence_id"] == number)

    def create_issue(self, slug, project_id, payload):
        self.created = payload
        return {"id": "new", "sequence_id": 9, "name": payload.get("name")}

    def update_issue(self, slug, project_id, issue_id, payload):
        self.updated = payload
        return {"id": issue_id, "sequence_id": 1}


def names(result) -> list[str]:
    return [item["name"] for item in result["work_items"]]


# --- dates are returned ----------------------------------------------------------


def test_listed_work_items_carry_their_start_and_target_dates():
    # Checks: every item in a listing has start_date and target_date, as
    # YYYY-MM-DD text, or None (JSON null) when the task has no such date.
    result = workitems.list_work_items(FakeRest(), "baja", "RACE")

    by_name = {item["name"]: item for item in result["work_items"]}
    assert by_name["Order brake pads"]["start_date"] == "2026-11-01"
    assert by_name["Order brake pads"]["target_date"] == "2026-12-01"
    assert by_name["Tidy the shed"]["start_date"] is None
    assert by_name["Tidy the shed"]["target_date"] is None


def test_single_work_item_carries_its_start_and_target_dates():
    result = workitems.get_work_item(FakeRest(), "baja", "RACE", "RACE-1")

    assert result["start_date"] == "2026-11-01"
    assert result["target_date"] == "2026-12-01"


# --- dates are accepted ----------------------------------------------------------


def test_creating_a_work_item_with_dates_sends_them_to_plane():
    rest = FakeRest()

    workitems.create_work_item(rest, "baja", "RACE", title="Paint the car",
                               start_date="2026-12-10", target_date="2026-12-20")

    assert rest.created["start_date"] == "2026-12-10"
    assert rest.created["target_date"] == "2026-12-20"


def test_creating_a_work_item_without_dates_sends_no_date_fields_at_all():
    # Checks: when no date is given, the request to Plane does not mention
    # dates. This is exactly what was sent before dates were supported.
    rest = FakeRest()

    workitems.create_work_item(rest, "baja", "RACE", title="Paint the car")

    assert rest.created == {"name": "Paint the car"}


def test_updating_with_a_date_sets_it_and_touches_nothing_else():
    rest = FakeRest()

    result = workitems.update_work_item(rest, "baja", "RACE", "RACE-1", target_date="2026-12-24")

    assert rest.updated == {"target_date": "2026-12-24"}
    assert result["updated_fields"] == ["target_date"]


def test_updating_with_none_clears_the_date():
    # Background: over MCP, the caller sends JSON `null`, which arrives in
    # Python as None.
    # Checks: None for a date is sent to Plane as an explicit "no date",
    # which removes the due date from the task.
    rest = FakeRest()

    workitems.update_work_item(rest, "baja", "RACE", "RACE-1", target_date=None)

    assert rest.updated == {"target_date": None}


def test_updating_another_field_leaves_the_dates_alone():
    # Checks: changing only the title sends only the title. The dates are
    # not mentioned, so Plane keeps them.
    # Why this needs a test: "leave it out" and "null" must mean different
    # things here (keep vs. clear). Mixing them up would wipe due dates
    # every time someone renamed a task.
    rest = FakeRest()

    workitems.update_work_item(rest, "baja", "RACE", "RACE-1", title="Order new brake pads")

    assert rest.updated == {"name": "Order new brake pads"}


@pytest.mark.parametrize("not_a_date", [
    "20/12/2026", "2026-12-32", "2026-1-5", "tomorrow", "", "2026-12-20T10:00:00", "20261220",
])
def test_date_not_written_as_year_month_day_is_refused_before_plane_is_called(not_a_date):
    # Checks: Brazilian-style dates, impossible days, short forms, words,
    # and dates with a time attached are all refused, and nothing is sent.
    # Why: "05/06/2026" means a different day in Brazil and in the USA. Only
    # one unambiguous format is accepted.
    rest = FakeRest()

    with pytest.raises(WorkItemError, match="must be a date written as YYYY-MM-DD"):
        workitems.update_work_item(rest, "baja", "RACE", "RACE-1", target_date=not_a_date)

    assert rest.updated is None


def test_start_date_after_target_date_is_refused_before_plane_is_called():
    rest = FakeRest()

    with pytest.raises(WorkItemError, match="is after target_date"):
        workitems.create_work_item(rest, "baja", "RACE", title="Paint the car",
                                   start_date="2026-12-20", target_date="2026-12-10")

    assert rest.created is None


# --- finding what is due or overdue ------------------------------------------------


def test_due_before_keeps_only_items_whose_target_date_is_earlier_than_that_day():
    # Checks: asking for "due before today" returns the three tasks whose
    # target date is in the past. The task due TODAY is not included
    # ("before" is strict), and the task with no due date is not included.
    result = workitems.list_work_items(FakeRest(), "baja", "RACE", due_before=TODAY)

    assert names(result) == ["Order brake pads", "Book the track", "Old idea"]


def test_open_only_leaves_out_completed_and_cancelled_items():
    result = workitems.list_work_items(FakeRest(), "baja", "RACE", open_only=True)

    assert names(result) == ["Order brake pads", "Send the report", "Tidy the shed"]


def test_overdue_items_are_those_due_before_today_that_are_still_open():
    # Checks: the combination Bajabot's reminder uses. Of the three late
    # tasks, one is done and one was cancelled; only the open one is overdue.
    result = workitems.list_work_items(FakeRest(), "baja", "RACE",
                                       due_before=TODAY, open_only=True)

    assert names(result) == ["Order brake pads"]


def test_due_before_that_is_not_a_date_is_refused():
    with pytest.raises(WorkItemError, match="due_before must be a date"):
        workitems.list_work_items(FakeRest(), "baja", "RACE", due_before="next week")


def test_date_filters_read_every_page_and_say_whether_that_was_everything():
    # Background: Plane hands out long listings in pages.
    # Checks: with a date or open filter, the server reads all pages, and the
    # result says `truncated: False` (it saw everything) or `truncated: True`
    # (the project has more items than it was willing to read).
    # Why: an overdue reminder that silently skips tasks is worse than one
    # that says "this list may be incomplete".
    complete = FakeRest()
    partial = FakeRest(more_items_than_could_be_read=True)

    complete_result = workitems.list_work_items(complete, "baja", "RACE", due_before=TODAY)
    partial_result = workitems.list_work_items(partial, "baja", "RACE", open_only=True)

    assert complete.listing_calls == ["every page"]
    assert complete_result["truncated"] is False
    assert partial_result["truncated"] is True


def test_listing_without_the_new_filters_works_exactly_as_before():
    # Checks: a plain listing reads Plane the old way and has no `truncated`
    # key. Existing callers see no difference except the two date fields.
    rest = FakeRest()

    result = workitems.list_work_items(rest, "baja", "RACE")

    assert rest.listing_calls == ["first page only"]
    assert "truncated" not in result
    assert result["count"] == 5


def plane_with_pages(pages: list[dict]):
    """A real REST client whose "Plane" answers with the given pages, in order.

    `httpx.MockTransport` lets a test play the server: each request the
    client sends is handed to `answer`, which also notes the `cursor`
    (Plane's "which page" marker) the client asked for.
    """
    cursors_requested = []

    def answer(request: httpx.Request) -> httpx.Response:
        cursors_requested.append(request.url.params.get("cursor"))
        return httpx.Response(200, json=pages[len(cursors_requested) - 1])

    rest = PlaneREST("http://plane.invalid", "key", transport=httpx.MockTransport(answer))
    return rest, cursors_requested


def test_reading_every_page_follows_planes_next_page_marker_until_there_is_none():
    # Checks: page one says "there is more, ask with cursor 2:1:0"; the
    # client asks with exactly that cursor, gets page two (which says "no
    # more"), and returns the items of both pages with truncated=False.
    rest, cursors_requested = plane_with_pages([
        {"results": [{"id": "a"}], "next_page_results": True, "next_cursor": "2:1:0"},
        {"results": [{"id": "b"}], "next_page_results": False, "next_cursor": "2:2:0"},
    ])

    items, truncated = rest.list_all_issues("baja", "p-race")

    assert [item["id"] for item in items] == ["a", "b"]
    assert truncated is False
    assert cursors_requested == [None, "2:1:0"]


def test_reading_every_page_stops_at_its_limit_and_reports_the_list_as_truncated():
    # Checks: if Plane keeps saying "there is more", the client stops after
    # the allowed number of requests (2 here) and says the list is partial.
    # Why a limit: each request counts against Plane's 60-per-minute allowance.
    endless = {"results": [{"id": "x"}], "next_page_results": True, "next_cursor": "1:9:0"}
    rest, cursors_requested = plane_with_pages([endless, endless, endless])

    items, truncated = rest.list_all_issues("baja", "p-race", max_pages=2)

    assert len(items) == 2 and len(cursors_requested) == 2
    assert truncated is True


# --- modules of a work item ----------------------------------------------------------


class FakeDatabase:
    """A pretend Plane database that knows which modules two tasks are in.

    `has_grant` plays the database permission: False means our database user
    was not allowed to read the module tables. `broken` makes every question
    fail, like a database that is down.
    """

    MODULES = {
        "late-open": [{"id": "m-brakes", "name": "Brakes"}, {"id": "m-safety", "name": "Safety"}],
        "late-done": [{"id": "m-events", "name": "Events"}],
    }

    def __init__(self, has_grant=True, broken=False):
        self.has_grant, self.broken = has_grant, broken
        self.module_queries = 0

    def can_read_work_item_modules(self):
        if self.broken:
            raise ConnectionError("database is unreachable")
        return self.has_grant

    def modules_of_issues(self, issue_ids):
        self.module_queries += 1
        return {i: self.MODULES[i] for i in issue_ids if i in self.MODULES}

    def read_issue_relations(self, issue_id):
        return []


def test_modules_are_reported_for_each_work_item_with_an_empty_list_for_none():
    # Checks: with the permission in place, a task in two modules gets both
    # (id and name), and a task in no module gets an empty list. Every task
    # asked about appears in the answer.
    found = modules_by_work_item(FakeDatabase(), ["late-open", "no-date"])

    assert found == {
        "late-open": [{"id": "m-brakes", "name": "Brakes"}, {"id": "m-safety", "name": "Safety"}],
        "no-date": [],
    }


@pytest.mark.parametrize("database", [
    None,                              # the server runs without Plane's database
    FakeDatabase(has_grant=False),     # the permission was never given
    FakeDatabase(broken=True),         # the database is down
])
def test_modules_are_unknown_not_empty_when_they_cannot_be_read(database):
    # Checks: in all three situations the answer is None ("unknown"), never
    # an empty list or dictionary.
    assert modules_by_work_item(database, ["late-open"]) is None


def test_without_the_permission_the_module_tables_are_never_queried():
    # Checks: when the permission is missing, the server does not even try
    # the query (which Postgres would reject with an error).
    database = FakeDatabase(has_grant=False)

    modules_by_work_item(database, ["late-open"])

    assert database.module_queries == 0


def call_tool(database, tool_name: str, arguments: dict) -> dict:
    """Call a tool through a real MCP client and return its structured result."""
    state = SimpleNamespace(
        db=database, rest=FakeRest(), live=None, presence=None, cfg=None,
        workspace_slug=lambda explicit: explicit,
    )

    async def run():
        async with Client(build_mcp(state)) as client:
            return (await client.call_tool(tool_name, arguments)).structured_content

    return asyncio.run(run())


RACE_1 = {"workspace": "baja", "project": "RACE", "item": "RACE-1"}


def test_get_work_item_includes_modules_when_the_server_can_read_them():
    result = call_tool(FakeDatabase(), "get_work_item", RACE_1)

    assert result["modules"] == [{"id": "m-brakes", "name": "Brakes"},
                                 {"id": "m-safety", "name": "Safety"}]


def test_get_work_item_for_an_item_in_no_module_says_so_with_an_empty_list():
    result = call_tool(FakeDatabase(), "get_work_item", {**RACE_1, "item": "RACE-5"})

    assert result["modules"] == []


@pytest.mark.parametrize("database", [None, FakeDatabase(has_grant=False), FakeDatabase(broken=True)])
def test_get_work_item_has_no_modules_key_when_the_server_cannot_read_them(database):
    # Checks: the result simply has no "modules" key, and the rest of the
    # work item is still returned normally.
    # Why: this is how a client tells "unknown" from "in no module". Bajabot
    # must refuse an area lead's change when it cannot tell, instead of
    # treating the task as belonging to no area.
    result = call_tool(database, "get_work_item", RACE_1)

    assert "modules" not in result
    assert result["name"] == "Order brake pads"


def test_list_work_items_includes_modules_on_every_item_when_readable():
    result = call_tool(FakeDatabase(), "list_work_items", {"workspace": "baja", "project": "RACE"})

    modules_by_name = {item["name"]: item["modules"] for item in result["work_items"]}
    assert modules_by_name["Book the track"] == [{"id": "m-events", "name": "Events"}]
    assert modules_by_name["Tidy the shed"] == []
    assert len(modules_by_name) == 5  # every item has the key


def test_list_work_items_has_the_modules_key_on_no_item_when_not_readable():
    result = call_tool(FakeDatabase(has_grant=False), "list_work_items",
                       {"workspace": "baja", "project": "RACE"})

    assert all("modules" not in item for item in result["work_items"])
    assert result["count"] == 5


def test_modules_of_a_whole_listing_are_read_with_one_database_query():
    # Checks: listing five tasks asks the database once, not five times.
    database = FakeDatabase()

    call_tool(database, "list_work_items", {"workspace": "baja", "project": "RACE"})

    assert database.module_queries == 1


def test_clearing_a_date_through_mcp_with_json_null_reaches_plane_as_a_clear():
    # Checks the whole path for "null clears": a real MCP client sends
    # target_date = null to update_work_item, and the tool reports
    # target_date as an updated field (it was sent to Plane as "no date").
    # A second call that leaves target_date out does not touch it.
    cleared = call_tool(FakeDatabase(), "update_work_item", {**RACE_1, "target_date": None})
    renamed = call_tool(FakeDatabase(), "update_work_item", {**RACE_1, "title": "New name"})

    assert cleared["updated_fields"] == ["target_date"]
    assert renamed["updated_fields"] == ["name"]


# --- service tokens: the new arguments open no new door -------------------------------


def test_service_token_is_still_held_to_its_workspace_when_using_the_new_arguments():
    # Background: a service token (see test_service_tokens.py) may only touch
    # its own workspaces. The new arguments (dates, due_before, open_only)
    # are plain values, not ids, so they need no extra check of their own.
    # Checks: calls that use them are allowed in the token's workspace and
    # refused in another one, exactly like calls without them.
    token = ServiceToken(name="bajabot", token_hash="0" * 64, workspaces=frozenset({"baja"}),
                         tools=frozenset({"list_work_items", "update_work_item"}))

    class NoLookupNeeded:
        def workspace_of_page(self, page_id):
            raise AssertionError("no page id is involved")

        def workspace_of_work_item(self, work_item_id):
            raise AssertionError("RACE-1 is a reference, not an id")

    def decide(tool_name, workspace, **arguments):
        return decide_service_call(
            token, tool_name, {"workspace": workspace, "project": "RACE", **arguments},
            default_workspace=None, lookup=NoLookupNeeded(),
        ).allowed

    assert decide("list_work_items", "baja", due_before=TODAY, open_only=True) is True
    assert decide("list_work_items", "home", due_before=TODAY, open_only=True) is False
    assert decide("update_work_item", "baja", item="RACE-1", target_date=None) is True
    assert decide("update_work_item", "home", item="RACE-1", target_date="2026-12-24") is False
