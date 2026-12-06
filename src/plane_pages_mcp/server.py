"""FastMCP server: pages tools (DB) + work-item tools (REST) + /healthz.

Two subsystems register independently based on configuration:
  * pages  — needs DATABASE_URL; multi-workspace, DB + live converter.
  * items  — needs PLANE_BASE_URL + PLANE_API_KEY; public REST API.
A missing PAT never breaks pages and a missing DB never breaks work items;
degraded capability is logged at startup and reported by ``verify``.

Transport:
  * http  — streamable HTTP on 0.0.0.0:8300/mcp. People sign in with GitHub
            OAuth (FastMCP GitHubProvider) + a GitHub-login allowlist; programs
            present a service token limited to some tools and workspaces.
            Either mode or both may be configured (auth.py, authorization.py).
            Unauthenticated requests get a spec-shaped 401.
  * stdio — for on-box use (docker exec, Claude Code); no network auth.
"""

from __future__ import annotations

import logging

import uvicorn
from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from . import (
    auth,
    comments,
    containers,
    convert,
    members,
    pipeline,
    projects,
    relations,
    work_item_modules,
    workitems,
)
from .authorization import CallerAuthorizationMiddleware, DatabaseWorkspaceLookup
from .config import Config
from .containers import ContainerError
from .db import Database, NotFoundError
from .live import ConvertError, LiveConverter
from .pipeline import WriteError
from .presence import LivePresence
from .members import MemberError
from .projects import ProjectError
from .relations import RelationError
from .rest import PlaneREST, RestError
from .service_tokens import ServiceTokenRegistry
from .workitems import WorkItemError

log = logging.getLogger("plane_pages_mcp")


class WorkspaceUnset(ValueError):
    """Neither an explicit workspace argument nor WORKSPACE_SLUG was provided."""


class AppState:
    """Shared handles created once at startup (only for enabled subsystems)."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.db: Database | None = None
        self.live: LiveConverter | None = None
        self.presence: LivePresence | None = None
        self.rest: PlaneREST | None = None
        if cfg.pages_enabled:
            self.db = Database(cfg.database_url)
            self.live = LiveConverter(cfg.live_convert_url)
            self.presence = _build_presence(cfg)
        if cfg.rest_enabled:
            self.rest = PlaneREST(cfg.plane_base_url, cfg.plane_api_key)

    def workspace_slug(self, explicit: str | None) -> str:
        """Resolution order: explicit argument -> WORKSPACE_SLUG env -> error."""
        slug = explicit or self.cfg.workspace_slug
        if not slug:
            raise WorkspaceUnset(
                "no workspace given: pass the `workspace` argument or set the "
                "WORKSPACE_SLUG default"
            )
        return slug

    def page_url(self, slug: str, page_id: str, project_id: str | None) -> str:
        base = f"{self.cfg.web_url}/{slug}"
        if project_id:
            return f"{base}/projects/{project_id}/pages/{page_id}"
        return f"{base}/pages/{page_id}"

    def close(self) -> None:
        if self.db:
            self.db.close()
        if self.rest:
            self.rest.close()


def _build_presence(cfg: Config) -> LivePresence | None:
    """The "is this page open?" check for update_page, if Redis is configured."""
    if not cfg.live_redis_url:
        log.warning(
            "no REDIS_URL / PLANE_LIVE_REDIS_URL: update_page cannot tell whether a "
            "page is open in the editor, and an update to an open page will be lost"
        )
        return None
    import redis  # local import: only needed when pages + Redis are configured

    # Short timeouts: this runs inside a tool call. A slow or dead Redis must
    # fail the update quickly with a clear message, not hang it.
    client = redis.Redis.from_url(
        cfg.live_redis_url, socket_connect_timeout=3, socket_timeout=3
    )
    return LivePresence(client)


def build_mcp(state: AppState, auth_provider=None) -> FastMCP:
    mcp = FastMCP("plane_pages_mcp", auth=auth_provider)
    if state.db is not None:
        _register_page_tools(mcp, state)
    if state.rest is not None:
        _register_work_item_tools(mcp, state)
        _register_cycle_module_tools(mcp, state)
    # Work-item relations live in the DB (absent from the REST API), so they are
    # gated on the DB subsystem, not REST.
    if state.db is not None:
        _register_relation_tools(mcp, state)

    # The gate in front of every tool list and call (http only; stdio has no
    # auth). The auth provider proves *who* the caller is; this decides *what*
    # they may do: the GitHub-login allowlist for people, the token's tools
    # and workspaces for programs.
    if auth_provider is not None:
        cfg = state.cfg
        mcp.add_middleware(CallerAuthorizationMiddleware(
            github_allowlist=(
                auth.AllowlistMiddleware(cfg.allowed_github_logins)
                if cfg.github_auth_enabled else None
            ),
            service_tokens=(
                ServiceTokenRegistry(cfg.service_tokens)
                if cfg.service_token_auth_enabled else None
            ),
            default_workspace=cfg.workspace_slug,
            lookup=DatabaseWorkspaceLookup(state.db),
        ))

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_request: Request) -> PlainTextResponse:
        return PlainTextResponse("ok")

    return mcp


# --- pages (DB) --------------------------------------------------------


def _register_page_tools(mcp: FastMCP, state: AppState) -> None:
    db = state.db

    @mcp.tool
    def list_pages(
        workspace: str | None = None,
        project: str | None = None,
        include_archived: bool = False,
        limit: int = 50,
    ) -> dict:
        """List Plane pages in a workspace, newest first.

        Args:
            workspace: workspace slug to read from (accepts a slug like "eng").
                Defaults to the server's configured WORKSPACE_SLUG when omitted;
                results are scoped to this workspace only.
            project: project identifier (e.g. "ENG") or UUID; omit for the whole
                workspace.
            include_archived: include archived pages when True.
            limit: max pages to return (default 50).
        """
        try:
            ws_id = db.resolve_workspace(state.workspace_slug(workspace))
            project_id = db.resolve_project(ws_id, project)["id"] if project else None
        except (NotFoundError, WorkspaceUnset) as exc:
            return _error(str(exc))
        rows = db.list_pages(ws_id, project_id, include_archived, _clamp(limit, 200))
        return {"pages": rows, "count": len(rows)}

    @mcp.tool
    def search_pages(query: str, workspace: str | None = None, limit: int = 20) -> dict:
        """Search page name + body text within one workspace (case-insensitive).

        Args:
            query: text to match on page name or body.
            workspace: workspace slug to search (defaults to the server's
                configured WORKSPACE_SLUG). Results are scoped to this workspace
                only — a search never returns another workspace's pages.
            limit: max hits (default 20).

        Each hit includes a ±120-char snippet around the first match.
        """
        if not query.strip():
            return _error("query must not be empty")
        try:
            ws_id = db.resolve_workspace(state.workspace_slug(workspace))
        except (NotFoundError, WorkspaceUnset) as exc:
            return _error(str(exc))
        rows = db.search_pages(ws_id, query, _clamp(limit, 100))
        return {"pages": rows, "count": len(rows)}

    @mcp.tool
    def read_page(page_id: str, format: str = "markdown") -> dict:
        """Read one page's metadata and content.

        The page id is globally unique, so no workspace is needed; the owning
        workspace slug is returned so you can tell where it came from.

        Args:
            page_id: the page UUID.
            format: "markdown" (default) or "html".
        """
        if format not in ("markdown", "html"):
            return _error("format must be 'markdown' or 'html'")
        row = db.read_page(page_id)
        if row is None:
            return _error(f"page {page_id} not found")
        html = row["description_html"] or ""
        content = html if format == "html" else convert.html_to_markdown(html)
        return {
            "id": str(row["id"]),
            "name": row["name"],
            "workspace": row["workspace_slug"],
            "project_identifiers": list(row.get("project_identifiers") or []),
            "access": "private" if row["access"] == 1 else "public",
            "is_locked": row["is_locked"],
            "archived": row["archived_at"] is not None,
            "created_at": row["created_at"].isoformat() if row["created_at"] else None,
            "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
            "format": format,
            "content": content,
        }

    @mcp.tool
    def create_page(
        title: str,
        content: str,
        project: str,
        workspace: str,
        format: str = "markdown",
        access: str = "public",
    ) -> dict:
        """Create a new page in a project.

        Args:
            title: page title.
            content: markdown (default) or HTML body — see ``format``.
            project: project identifier or UUID the page belongs to.
            workspace: workspace slug — REQUIRED (no default, to avoid a page
                silently landing in the wrong workspace).
            format: "markdown" or "html".
            access: "public" or "private".
        """
        if not workspace:
            return _error("workspace is required for create_page (no default is applied)")
        try:
            ws_id = db.resolve_workspace(workspace)
            result = pipeline.create_page(
                db,
                state.live,
                workspace_id=ws_id,
                title=title,
                content=content,
                project=project,
                fmt=format,
                access=access,
                service_user_id=state.cfg.service_user_id,
            )
            project_id = db.resolve_project(ws_id, project)["id"]
        except (WriteError, ConvertError, convert.ContentError, NotFoundError) as exc:
            return _error(str(exc))
        result["workspace"] = workspace
        result["url"] = state.page_url(workspace, result["id"], project_id)
        log.info("created page %s in %s/%s", result["id"], workspace, result["project"])
        return result

    @mcp.tool
    def update_page(
        page_id: str,
        content: str,
        format: str = "markdown",
        title: str | None = None,
        mode: str = "replace",
    ) -> dict:
        """Update a page's content (and optionally its title).

        Targets a globally-unique page id and inherits that page's workspace, so
        no workspace argument is needed.

        Args:
            page_id: the page UUID.
            content: markdown (default) or HTML — see ``format``.
            format: "markdown" or "html".
            title: new title, or omit to keep the current one.
            mode: "replace" (default) overwrites the body; "append" adds to it.

        Refused while the page is open in the Plane editor (the editor's copy
        would overwrite this change). Ask the person to close it, then retry.
        """
        try:
            result = pipeline.update_page(
                db,
                state.live,
                page_id=page_id,
                content=content,
                fmt=format,
                title=title,
                mode=mode,
                service_user_id=state.cfg.service_user_id,
                presence=state.presence,
            )
        except (WriteError, ConvertError, convert.ContentError) as exc:
            return _error(str(exc))
        log.info("updated page %s (mode=%s)", page_id, mode)
        return result


# --- work items (REST) -------------------------------------------------


def _register_work_item_tools(mcp: FastMCP, state: AppState) -> None:
    rest = state.rest

    def _slug(workspace: str | None) -> str:
        return state.workspace_slug(workspace)

    @mcp.tool
    def list_projects(workspace: str | None = None) -> dict:
        """List projects in a workspace (REST).

        Args:
            workspace: workspace slug (accepts a slug like "eng"); defaults to
                the server's configured WORKSPACE_SLUG when omitted.

        Returns id, name, identifier, description.
        """
        try:
            return workitems.list_projects(rest, _slug(workspace))
        except (RestError, WorkspaceUnset) as exc:
            return _error(str(exc))

    @mcp.tool
    def create_project(
        workspace: str,
        name: str,
        identifier: str,
        description: str | None = None,
        lead: str | None = None,
        visibility: str = "private",
    ) -> dict:
        """Create a project (REST). Returns id, identifier, visibility, lead, notes.

        Args:
            workspace: workspace slug — REQUIRED (no default).
            name: project name; may not contain & + , : ; $ ^ } { * = ? @ # | ' < > . ( ) % ! -
            identifier: short key used in work-item ids (e.g. "HOME" -> HOME-12):
                1-10 letters/digits, stored uppercase.
            description: optional plain text.
            lead: email or exact display name of a workspace Admin/Member, added
                as project Admin so they can see the project. Defaults to the
                server's DEFAULT_PROJECT_LEAD. Workspace Guests are refused.
            visibility: "private" (default; only members see it) or "public".

        Always read ``notes``: they say if the lead couldn't be added or the
        project couldn't be made private, and how to fix it.
        """
        if not workspace:
            return _error("workspace is required for create_project (no default is applied)")
        try:
            result = projects.create_project(
                rest, workspace, name=name, identifier=identifier, description=description,
                lead=lead, default_lead=state.cfg.default_project_lead,
                visibility=visibility, db=state.db,
            )
        except (ProjectError, RestError) as exc:
            return _error(str(exc))
        log.info("created project %s in %s (%s)", result["identifier"], workspace,
                 result["visibility"])
        return result

    @mcp.tool
    def add_project_member(workspace: str, project: str, member: str, role: str) -> dict:
        """Add a workspace Admin/Member to a project (REST).

        Args:
            workspace: workspace slug — REQUIRED.
            project: project identifier or UUID.
            member: email or exact display name of a workspace member.
            role: "admin" or "member". Workspace Guests can't be added.
        """
        if not workspace:
            return _error("workspace is required for add_project_member")
        try:
            return members.add_project_member(rest, workspace, project, member, role)
        except (MemberError, RestError) as exc:
            return _error(str(exc))

    @mcp.tool
    def invite_workspace_member(workspace: str, email: str, role: str) -> dict:
        """Invite a person who is not yet in the workspace, by email (REST).

        Args:
            workspace: workspace slug — REQUIRED.
            email: the person's email address (stored lowercase).
            role: "admin", "member" or "guest": their workspace role once they accept.

        Plane sends NO email for this. Always read ``notes``: they say what the
        person must do to accept. Until then they are not a member, so
        add_project_member cannot find them. Needs an API key whose user is a
        workspace Admin.
        """
        if not workspace:
            return _error("workspace is required for invite_workspace_member")
        try:
            result = members.invite_workspace_member(
                rest, workspace, email, role, web_url=state.cfg.web_url
            )
        except (MemberError, RestError) as exc:
            return _error(str(exc))
        log.info("invited a new %s to workspace %s", result["role"], workspace)
        return result

    @mcp.tool
    def list_work_items(
        project: str,
        workspace: str | None = None,
        state_name: str | None = None,
        assignee: str | None = None,
        limit: int = 50,
        due_before: str | None = None,
        open_only: bool = False,
    ) -> dict:
        """List work items (issues) in a project (REST).

        Args:
            project: project identifier (e.g. "TEST") or UUID.
            workspace: workspace slug; defaults to the server's configured
                WORKSPACE_SLUG when omitted.
            state_name: optional state name filter (e.g. "In Progress").
            assignee: optional assignee display-name/email filter.
            limit: max items (default 50).
            due_before: optional date (YYYY-MM-DD): only items whose target
                date is earlier than this day. Items with no target date are
                left out.
            open_only: only items whose state is not completed or cancelled.

        Overdue items: due_before=<today's date> with open_only=true.
        States and assignees are returned as names, not UUIDs. Each item has
        start_date and target_date (YYYY-MM-DD or null). `modules` (id and
        name of each module the item is in) is present only when this server
        can read modules; if the key is absent, the modules are unknown.
        """
        try:
            result = workitems.list_work_items(
                rest, _slug(workspace), project,
                state=state_name, assignee=assignee, limit=_clamp(limit, 200),
                due_before=due_before, open_only=open_only,
            )
        except (RestError, WorkItemError, WorkspaceUnset) as exc:
            return _error(str(exc))
        modules = work_item_modules.modules_by_work_item(
            state.db, [work_item["id"] for work_item in result["work_items"]]
        )
        if modules is not None:
            for work_item in result["work_items"]:
                work_item["modules"] = modules[work_item["id"]]
        return result

    @mcp.tool
    def get_work_item(item: str, project: str, workspace: str | None = None) -> dict:
        """Get one work item's full detail (REST).

        Args:
            item: sequence id (e.g. "TEST-42") or issue UUID.
            project: project identifier or UUID.
            workspace: workspace slug; defaults to the server's configured
                WORKSPACE_SLUG when omitted.

        Description is returned as markdown; state/assignees/labels as names;
        start_date and target_date as YYYY-MM-DD or null.
        When the DB subsystem is enabled, a `relations` list is included
        (relations live outside the REST API — see link_work_items).
        `modules` (id and name of each module the item is in) is present only
        when this server can read modules; if the key is absent, the modules
        are unknown, which is not the same as "in no module".
        """
        try:
            result = workitems.get_work_item(rest, _slug(workspace), project, item)
        except (RestError, WorkItemError, WorkspaceUnset) as exc:
            return _error(str(exc))
        if state.db is not None:
            result["relations"] = relations.for_issue(state.db, result["id"])
        modules = work_item_modules.modules_by_work_item(state.db, [result["id"]])
        if modules is not None:
            result["modules"] = modules[result["id"]]
        return result

    @mcp.tool
    def create_work_item(
        project: str,
        title: str,
        workspace: str,
        description: str | None = None,
        state_name: str | None = None,
        priority: str | None = None,
        assignees: list[str] | None = None,
        labels: list[str] | None = None,
        parent: str | None = None,
        start_date: str | None = None,
        target_date: str | None = None,
    ) -> dict:
        """Create a work item (issue) via REST.

        Args:
            project: project identifier or UUID.
            title: work item title.
            workspace: workspace slug — REQUIRED (no default, to avoid creating
                in the wrong workspace).
            description: optional markdown body (Plane fills the rich/binary reps).
            state_name: optional state name (e.g. "Todo"); resolved to its id.
            priority: one of urgent/high/medium/low/none.
            assignees: optional list of member display names or emails.
            labels: optional list of label names.
            parent: optional parent work item (sequence ref like "TEST-42" or a
                UUID) — set it to create this item as a sub-work-item.
            start_date: optional start date, YYYY-MM-DD.
            target_date: optional due date, YYYY-MM-DD.

        Unknown state/priority/assignee/label/parent names return an error
        listing the valid options.
        """
        if not workspace:
            return _error("workspace is required for create_work_item (no default is applied)")
        try:
            return workitems.create_work_item(
                rest, workspace, project,
                title=title, description=description, state=state_name,
                priority=priority, assignees=assignees, labels=labels, parent=parent,
                start_date=start_date, target_date=target_date,
            )
        except (RestError, WorkItemError, convert.ContentError) as exc:
            return _error(str(exc))

    @mcp.tool
    def update_work_item(
        item: str,
        project: str,
        workspace: str | None = None,
        title: str | None = None,
        description: str | None = None,
        state_name: str | None = None,
        priority: str | None = None,
        assignees: list[str] | None = None,
        labels: list[str] | None = None,
        parent: str | None = None,
        start_date: str | None = workitems.UNCHANGED,
        target_date: str | None = workitems.UNCHANGED,
    ) -> dict:
        """Partially update a work item (REST).

        Only the fields you supply are sent; others are left untouched.

        Args:
            item: sequence id ("TEST-42") or issue UUID.
            project: project identifier or UUID.
            workspace: workspace slug; defaults to the server's configured
                WORKSPACE_SLUG when omitted.
            title / description / state_name / priority / assignees / labels:
                any subset to change. Unknown names error with valid options.
            parent: re-parent under this work item (sequence ref or UUID) to make
                it a sub-work-item.
            start_date / target_date: a date (YYYY-MM-DD) sets it; null clears
                it; leave the argument out to keep the current date.
        """
        try:
            return workitems.update_work_item(
                rest, _slug(workspace), project, item,
                title=title, description=description, state=state_name,
                priority=priority, assignees=assignees, labels=labels, parent=parent,
                start_date=start_date, target_date=target_date,
            )
        except (RestError, WorkItemError, WorkspaceUnset, convert.ContentError) as exc:
            return _error(str(exc))

    @mcp.tool
    def list_states(project: str, workspace: str | None = None) -> dict:
        """List a project's states so you can pick valid state names (REST).

        Args:
            project: project identifier or UUID.
            workspace: workspace slug; defaults to the server's configured
                WORKSPACE_SLUG when omitted.
        """
        try:
            return workitems.list_states(rest, _slug(workspace), project)
        except (RestError, WorkItemError, WorkspaceUnset) as exc:
            return _error(str(exc))

    @mcp.tool
    def list_labels(project: str, workspace: str | None = None) -> dict:
        """List a project's labels so you can pick valid label names (REST).

        Args:
            project: project identifier or UUID.
            workspace: workspace slug; defaults to the server's configured
                WORKSPACE_SLUG when omitted.
        """
        try:
            return workitems.list_labels(rest, _slug(workspace), project)
        except (RestError, WorkItemError, WorkspaceUnset) as exc:
            return _error(str(exc))

    # --- comments ---

    @mcp.tool
    def list_comments(item: str, project: str, workspace: str | None = None) -> dict:
        """List a work item's comments (REST), body as markdown, actor as a name.

        Args:
            item: sequence ref ("TEST-42") or issue UUID.
            project: project identifier or UUID.
            workspace: workspace slug (default WORKSPACE_SLUG).
        """
        try:
            return comments.list_comments(rest, _slug(workspace), project, item)
        except (RestError, WorkItemError, WorkspaceUnset) as exc:
            return _error(str(exc))

    @mcp.tool
    def add_comment(
        item: str,
        body: str,
        project: str,
        workspace: str | None = None,
        format: str = "markdown",
    ) -> dict:
        """Add a comment to a work item (REST).

        Args:
            item: sequence ref ("TEST-42") or issue UUID.
            body: comment text — markdown (default) or HTML (see `format`).
            project: project identifier or UUID.
            workspace: workspace slug (default WORKSPACE_SLUG).
            format: "markdown" or "html".
        """
        try:
            return comments.add_comment(rest, _slug(workspace), project, item, body=body, fmt=format)
        except (RestError, WorkItemError, WorkspaceUnset, convert.ContentError) as exc:
            return _error(str(exc))

    @mcp.tool
    def update_comment(
        item: str,
        comment_id: str,
        body: str,
        project: str,
        workspace: str | None = None,
        format: str = "markdown",
    ) -> dict:
        """Edit a comment (REST). `comment_id` is the UUID from list_comments.

        `body` replaces the comment; markdown (default) or HTML via `format`.
        """
        try:
            return comments.update_comment(
                rest, _slug(workspace), project, item, comment_id, body=body, fmt=format
            )
        except (RestError, WorkItemError, WorkspaceUnset, convert.ContentError) as exc:
            return _error(str(exc))

    @mcp.tool
    def delete_comment(
        item: str, comment_id: str, project: str, workspace: str | None = None
    ) -> dict:
        """Delete a comment (REST). `comment_id` is the UUID from list_comments."""
        try:
            return comments.delete_comment(rest, _slug(workspace), project, item, comment_id)
        except (RestError, WorkItemError, WorkspaceUnset) as exc:
            return _error(str(exc))


# --- work-item relations (DB) ------------------------------------------


def _register_relation_tools(mcp: FastMCP, state: AppState) -> None:
    db = state.db

    def _slug(workspace: str | None) -> str:
        return state.workspace_slug(workspace)

    @mcp.tool
    def link_work_items(
        item: str,
        related_item: str,
        relation_type: str,
        project: str,
        workspace: str | None = None,
    ) -> dict:
        """Create a relation between two work items: "item <relation_type> related_item".

        Relations are absent from Plane's public API, so this writes directly to
        the DB (requires the DB subsystem). Both items must be in `project`.

        Args:
            item: the subject work item (sequence ref like "TEST-42" or UUID).
            related_item: the object work item (sequence ref or UUID).
            relation_type: one of blocks, blocked_by, relates_to, duplicate,
                start_before, start_after, finish_before, finish_after,
                implements, implemented_by. (blocking = blocks.)
            project: project identifier or UUID both items belong to.
            workspace: workspace slug; defaults to the configured WORKSPACE_SLUG.

        An unknown type, a self-relation, or a duplicate returns a clear error.
        """
        try:
            return relations.link(
                db, workspace=_slug(workspace), project=project,
                item=item, related_item=related_item,
                relation_type=relation_type, service_user_id=state.cfg.service_user_id,
            )
        except (RelationError, WorkspaceUnset) as exc:
            return _error(str(exc))

    @mcp.tool
    def unlink_work_items(
        item: str,
        related_item: str,
        relation_type: str,
        project: str,
        workspace: str | None = None,
    ) -> dict:
        """Remove a relation between two work items (see link_work_items for types).

        Removes the "item <relation_type> related_item" relation; errors if no
        such relation exists.
        """
        try:
            return relations.unlink(
                db, workspace=_slug(workspace), project=project,
                item=item, related_item=related_item,
                relation_type=relation_type, service_user_id=state.cfg.service_user_id,
            )
        except (RelationError, WorkspaceUnset) as exc:
            return _error(str(exc))


# --- cycles & modules (REST) -------------------------------------------


def _register_cycle_module_tools(mcp: FastMCP, state: AppState) -> None:
    rest = state.rest

    def _slug(workspace: str | None) -> str:
        return state.workspace_slug(workspace)

    _ERRORS = (RestError, ContainerError, WorkItemError, WorkspaceUnset)

    # --- cycles ---

    @mcp.tool
    def list_cycles(project: str, workspace: str | None = None) -> dict:
        """List cycles in a project (REST): id, name, start/end dates, issue counts.

        `workspace` defaults to the configured WORKSPACE_SLUG when omitted.
        """
        try:
            return containers.list_containers(rest, _slug(workspace), project, "cycles")
        except _ERRORS as exc:
            return _error(str(exc))

    @mcp.tool
    def create_cycle(
        project: str,
        name: str,
        workspace: str,
        start_date: str | None = None,
        end_date: str | None = None,
        description: str | None = None,
    ) -> dict:
        """Create a cycle (REST).

        Args:
            project: project identifier or UUID.
            name: cycle name.
            workspace: workspace slug — REQUIRED (no default).
            start_date / end_date: optional ISO dates (YYYY-MM-DD).
            description: optional text.
        """
        if not workspace:
            return _error("workspace is required for create_cycle (no default is applied)")
        try:
            return containers.create_container(
                rest, workspace, project, "cycles",
                name=name, start_date=start_date, end_date=end_date, description=description,
            )
        except _ERRORS as exc:
            return _error(str(exc))

    @mcp.tool
    def delete_cycle(cycle: str, project: str, workspace: str | None = None) -> dict:
        """Delete a cycle by name or UUID (REST). Does not delete its issues."""
        try:
            return containers.delete_container(rest, _slug(workspace), project, "cycles", cycle)
        except _ERRORS as exc:
            return _error(str(exc))

    @mcp.tool
    def assign_to_cycle(
        cycle: str, items: list[str], project: str, workspace: str | None = None
    ) -> dict:
        """Add work items to a cycle (REST).

        Args:
            cycle: cycle name or UUID.
            items: list of work-item sequence refs ("TEST-42") or UUIDs.
            project: project identifier or UUID.
            workspace: workspace slug (default WORKSPACE_SLUG).
        """
        try:
            return containers.assign(rest, _slug(workspace), project, "cycles", cycle, items)
        except _ERRORS as exc:
            return _error(str(exc))

    @mcp.tool
    def unassign_from_cycle(
        cycle: str, items: list[str], project: str, workspace: str | None = None
    ) -> dict:
        """Remove work items from a cycle (REST). Items not in the cycle are ignored."""
        try:
            return containers.unassign(rest, _slug(workspace), project, "cycles", cycle, items)
        except _ERRORS as exc:
            return _error(str(exc))

    # --- modules ---

    @mcp.tool
    def list_modules(project: str, workspace: str | None = None) -> dict:
        """List modules in a project (REST): id, name, dates, status, issue counts.

        `workspace` defaults to the configured WORKSPACE_SLUG when omitted.
        """
        try:
            return containers.list_containers(rest, _slug(workspace), project, "modules")
        except _ERRORS as exc:
            return _error(str(exc))

    @mcp.tool
    def create_module(
        project: str,
        name: str,
        workspace: str,
        start_date: str | None = None,
        end_date: str | None = None,
        description: str | None = None,
    ) -> dict:
        """Create a module (REST).

        Args:
            project: project identifier or UUID.
            name: module name.
            workspace: workspace slug — REQUIRED (no default).
            start_date / end_date: optional ISO dates (YYYY-MM-DD); end_date maps
                to the module's target date.
            description: optional text.
        """
        if not workspace:
            return _error("workspace is required for create_module (no default is applied)")
        try:
            return containers.create_container(
                rest, workspace, project, "modules",
                name=name, start_date=start_date, end_date=end_date, description=description,
            )
        except _ERRORS as exc:
            return _error(str(exc))

    @mcp.tool
    def delete_module(module: str, project: str, workspace: str | None = None) -> dict:
        """Delete a module by name or UUID (REST). Does not delete its issues."""
        try:
            return containers.delete_container(rest, _slug(workspace), project, "modules", module)
        except _ERRORS as exc:
            return _error(str(exc))

    @mcp.tool
    def assign_to_module(
        module: str, items: list[str], project: str, workspace: str | None = None
    ) -> dict:
        """Add work items to a module (REST).

        Args:
            module: module name or UUID.
            items: list of work-item sequence refs ("TEST-42") or UUIDs.
            project: project identifier or UUID.
            workspace: workspace slug (default WORKSPACE_SLUG).
        """
        try:
            return containers.assign(rest, _slug(workspace), project, "modules", module, items)
        except _ERRORS as exc:
            return _error(str(exc))

    @mcp.tool
    def unassign_from_module(
        module: str, items: list[str], project: str, workspace: str | None = None
    ) -> dict:
        """Remove work items from a module (REST). Items not in the module are ignored."""
        try:
            return containers.unassign(rest, _slug(workspace), project, "modules", module, items)
        except _ERRORS as exc:
            return _error(str(exc))


def _clamp(limit: int, hard_max: int) -> int:
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        return 1
    return max(1, min(limit, hard_max))


def _error(message: str) -> dict:
    return {"error": message}


def _capability_line(cfg: Config) -> str:
    pages = "on" if cfg.pages_enabled else "OFF (no DATABASE_URL)"
    rest = "on" if cfg.rest_enabled else "OFF (no PLANE_BASE_URL/PLANE_API_KEY)"
    if not cfg.auth_enabled:
        auth_str = "none (stdio)"
    else:
        modes = []
        if cfg.github_auth_enabled:
            modes.append(f"github-oauth ({len(cfg.allowed_github_logins)} allowed logins)")
        if cfg.service_token_auth_enabled:
            names = ", ".join(token.name for token in cfg.service_tokens)
            modes.append(f"service-tokens ({names})")
        auth_str = " + ".join(modes)
    return f"capabilities: pages={pages}, work_items={rest}, auth={auth_str}"


def run(cfg: Config) -> None:
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    state = AppState(cfg)

    if cfg.transport == "stdio":
        # Auth-free on-box transport; FastMCP skips auth checks over stdio.
        mcp = build_mcp(state)
        log.info(_capability_line(cfg))
        log.info("starting plane_pages_mcp on stdio")
        try:
            mcp.run(transport="stdio")
        finally:
            state.close()
        return

    # http: GitHub OAuth and/or service tokens. FastMCP installs the auth ASGI
    # middleware (spec-shaped 401, and the OAuth discovery routes when GitHub
    # is on); CallerAuthorizationMiddleware gates every tool list and call.
    auth_provider = auth.build_auth(cfg)
    mcp = build_mcp(state, auth_provider=auth_provider)
    log.info(_capability_line(cfg))
    app = mcp.http_app(path=cfg.mcp_path)
    log.info("starting plane_pages_mcp on http://%s:%s%s (public: %s)",
             cfg.host, cfg.port, cfg.mcp_path, cfg.public_base_url or "not set")
    try:
        uvicorn.run(app, host=cfg.host, port=cfg.port, log_level=cfg.log_level.lower())
    finally:
        state.close()
