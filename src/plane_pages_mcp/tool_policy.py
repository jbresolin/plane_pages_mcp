"""What the authorisation layer needs to know about each tool.

One entry per tool the server can register. A service token (service_tokens.py)
is limited to some tools and some workspaces; to enforce the workspace limit
*before* a tool runs, the authorisation layer (authorization.py) has to know
where each tool's workspace comes from. That knowledge lives here, in one
table, instead of being spread over thirty tool functions.

A tool that is missing from this table is refused for service callers
(fail closed), and tests/test_tool_policy.py fails until it is added, so a
new tool cannot be forgotten.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class WorkspaceSource(Enum):
    """Where a tool's workspace comes from."""

    # The tool has a ``workspace`` argument. When it is omitted the server's
    # WORKSPACE_SLUG default applies, so the default is checked too.
    ARGUMENT = "workspace argument (or the server default)"
    # The tool takes a globally unique page id and no workspace. The page's
    # owning workspace is looked up in the database before the tool runs.
    PAGE_ID = "owning workspace of the page_id argument"


@dataclass(frozen=True)
class ToolPolicy:
    # True when the tool never changes anything in Plane. The ``read-only``
    # convenience value in a token's configuration means "every such tool".
    read_only: bool
    workspace_source: WorkspaceSource = WorkspaceSource.ARGUMENT
    # Arguments that name a work item, as "TEST-42" or as a UUID (one value or
    # a list). A UUID is globally unique and Plane is trusted less than our
    # own check, so its owning workspace is looked up before the tool runs.
    work_item_arguments: tuple[str, ...] = ()
    # Arguments that are placed in a REST URL as they are and must therefore
    # be real UUIDs (anything else could be a path such as "../..").
    uuid_arguments: tuple[str, ...] = ()


def _read(**details) -> ToolPolicy:
    return ToolPolicy(read_only=True, **details)


def _write(**details) -> ToolPolicy:
    return ToolPolicy(read_only=False, **details)


TOOL_POLICIES: dict[str, ToolPolicy] = {
    # --- pages (database) ---
    "list_pages": _read(),
    "search_pages": _read(),
    "read_page": _read(workspace_source=WorkspaceSource.PAGE_ID),
    "create_page": _write(),
    "update_page": _write(workspace_source=WorkspaceSource.PAGE_ID),
    # --- projects and people (REST) ---
    "list_projects": _read(),
    "create_project": _write(),
    "add_project_member": _write(),
    "invite_workspace_member": _write(),
    # --- work items (REST) ---
    "list_work_items": _read(),
    "get_work_item": _read(work_item_arguments=("item",)),
    "create_work_item": _write(work_item_arguments=("parent",)),
    "update_work_item": _write(work_item_arguments=("item", "parent")),
    "list_states": _read(),
    "list_labels": _read(),
    # --- comments (REST) ---
    "list_comments": _read(work_item_arguments=("item",)),
    "add_comment": _write(work_item_arguments=("item",)),
    "update_comment": _write(work_item_arguments=("item",), uuid_arguments=("comment_id",)),
    "delete_comment": _write(work_item_arguments=("item",), uuid_arguments=("comment_id",)),
    # --- work-item relations (database) ---
    "link_work_items": _write(work_item_arguments=("item", "related_item")),
    "unlink_work_items": _write(work_item_arguments=("item", "related_item")),
    # --- cycles and modules (REST) ---
    "list_cycles": _read(),
    "create_cycle": _write(),
    "delete_cycle": _write(),
    "assign_to_cycle": _write(work_item_arguments=("items",)),
    "unassign_from_cycle": _write(work_item_arguments=("items",)),
    "list_modules": _read(),
    "create_module": _write(),
    "delete_module": _write(),
    "assign_to_module": _write(work_item_arguments=("items",)),
    "unassign_from_module": _write(work_item_arguments=("items",)),
}

READ_ONLY_TOOL_NAMES: frozenset[str] = frozenset(
    name for name, policy in TOOL_POLICIES.items() if policy.read_only
)
