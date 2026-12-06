"""Tests that tool_policy.py stays in step with the tools the server really has.

Background: tool_policy.py is a table with one line per tool. It tells the
authorisation layer two things about each tool: whether it only reads, and
where its workspace comes from. The tools themselves are defined in
server.py. Two lists that must match are a classic source of mistakes, so
these tests compare them.
"""

import inspect

from plane_pages_mcp.tool_policy import READ_ONLY_TOOL_NAMES, TOOL_POLICIES, WorkspaceSource

from tool_inventory import all_registered_tools


def parameter_names(tool) -> set[str]:
    return set(inspect.signature(tool.fn).parameters)


def test_every_tool_the_server_registers_has_a_policy_entry_and_no_entry_is_left_over():
    # Checks: the set of tool names in server.py equals the set of names in
    # the policy table.
    # Why: a tool missing from the table is refused for every service token
    # (safe, but broken); a stale entry would let a token be configured with
    # a tool that does not exist. If this fails after adding a tool, add its
    # line to TOOL_POLICIES in src/plane_pages_mcp/tool_policy.py.
    registered = {tool.name for tool in all_registered_tools()}

    assert registered == set(TOOL_POLICIES)


def test_every_tool_checked_by_workspace_argument_really_has_that_argument():
    # Checks: if the table says "this tool's workspace comes from its
    # `workspace` argument", the tool has an argument with that name.
    for tool in all_registered_tools():
        if TOOL_POLICIES[tool.name].workspace_source is WorkspaceSource.ARGUMENT:
            assert "workspace" in parameter_names(tool), tool.name


def test_every_tool_without_a_workspace_argument_is_checked_by_page_id():
    # Checks: the reverse. A tool with no `workspace` argument must be one
    # the table resolves through its `page_id` (and must have that argument).
    # Why: this is the test that catches a future tool taking only a
    # globally unique id, which would otherwise slip past the workspace check.
    for tool in all_registered_tools():
        if "workspace" not in parameter_names(tool):
            assert TOOL_POLICIES[tool.name].workspace_source is WorkspaceSource.PAGE_ID, tool.name
            assert "page_id" in parameter_names(tool), tool.name


def test_every_argument_named_in_the_table_exists_on_its_tool():
    # Checks: a typo in the table (say "itme" for "item") is caught, because
    # the named argument would not exist on the tool.
    for tool in all_registered_tools():
        policy = TOOL_POLICIES[tool.name]
        for argument in policy.work_item_arguments + policy.uuid_arguments:
            assert argument in parameter_names(tool), f"{tool.name}.{argument}"


def test_every_argument_that_can_hold_a_work_item_or_comment_id_is_named_in_the_table():
    # Checks: any tool argument called item, items, related_item or parent is
    # listed as a work-item argument, and comment_id as an id argument.
    # Why: these are the arguments through which a globally unique id can
    # arrive. Forgetting one would leave it unchecked.
    for tool in all_registered_tools():
        policy = TOOL_POLICIES[tool.name]
        for argument in parameter_names(tool) & {"item", "items", "related_item", "parent"}:
            assert argument in policy.work_item_arguments, f"{tool.name}.{argument}"
        if "comment_id" in parameter_names(tool):
            assert "comment_id" in policy.uuid_arguments, tool.name


def test_read_only_tools_are_exactly_the_ones_whose_names_say_they_only_read():
    # Checks: the "read-only" group is the list_*, search_*, read_* and get_*
    # tools and nothing else.
    # Why: "tools=read-only" in a token's configuration promises that the
    # token cannot change Plane. A writing tool marked read-only by mistake
    # would break that promise silently.
    reading_prefixes = ("list_", "search_", "read_", "get_")
    expected = {name for name in TOOL_POLICIES if name.startswith(reading_prefixes)}

    assert READ_ONLY_TOOL_NAMES == expected
