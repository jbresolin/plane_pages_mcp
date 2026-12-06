"""Who may do what: one gate in front of every tool list and every tool call.

Two kinds of caller reach the http transport:

  * a person, signed in through GitHub OAuth. The rule is unchanged from
    before service tokens existed: the GitHub login must be on the allowlist
    (auth.AllowlistMiddleware), and then every tool is available;
  * a program holding a service token (service_tokens.py). It sees and may
    call only the tools its token lists, and only inside the workspaces its
    token lists.

Everything fails closed. A caller of an unknown kind, a token name that is no
longer configured, a tool without a policy entry, a workspace that cannot be
determined, a failed database lookup: each of these is a refusal.

``decide_service_call`` holds the whole decision for service callers and has
no side effects of its own (its only outside contact is the ``lookup`` object
it is handed), so tests can drive it directly. ``CallerAuthorizationMiddleware``
is the single place that calls it.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any, Protocol

import anyio
from fastmcp.exceptions import AuthorizationError
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware, MiddlewareContext

from .auth import AllowlistMiddleware
from .db import Database
from .service_tokens import (
    CALLER_KIND_SERVICE,
    CLAIM_CALLER_KIND,
    CLAIM_TOKEN_NAME,
    ServiceToken,
    ServiceTokenRegistry,
)
from .tool_policy import TOOL_POLICIES, ToolPolicy, WorkspaceSource

log = logging.getLogger("plane_pages_mcp.authorization")

# Told to the caller when an id points outside its workspaces. It is the same
# text whether the thing does not exist or belongs to another workspace, so a
# token cannot be used to find out what exists elsewhere.
_NOT_FOUND_OR_OUTSIDE = "not found, or outside the workspaces this service token may touch"


class WorkspaceLookupError(RuntimeError):
    """The owning workspace of an id could not be determined."""


class WorkspaceLookup(Protocol):
    """Finds the workspace that owns a globally unique id. May raise."""

    def workspace_of_page(self, page_id: str) -> str | None: ...

    def workspace_of_work_item(self, work_item_id: str) -> str | None: ...


class DatabaseWorkspaceLookup:
    """Workspace lookups answered by Plane's database (the pages subsystem)."""

    def __init__(self, db: Database | None) -> None:
        self._db = db

    def _require_db(self) -> Database:
        if self._db is None:
            raise WorkspaceLookupError(
                "no database configured (DATABASE_URL), so the owning workspace "
                "of an id cannot be checked"
            )
        return self._db

    def workspace_of_page(self, page_id: str) -> str | None:
        return self._require_db().workspace_slug_of_page(page_id)

    def workspace_of_work_item(self, work_item_id: str) -> str | None:
        return self._require_db().workspace_slug_of_issue(work_item_id)


@dataclass(frozen=True)
class Decision:
    allowed: bool
    # The workspace the call targets, when it could be determined (for the log).
    workspace: str | None
    # Full detail for the server log. May name another workspace.
    log_reason: str
    # What the caller is told on a refusal. Never names another workspace.
    client_message: str = ""


def _refuse(workspace: str | None, log_reason: str, client_message: str) -> Decision:
    return Decision(False, workspace, log_reason, client_message)


def _is_uuid(value: Any) -> bool:
    try:
        uuid.UUID(str(value))
        return isinstance(value, str)
    except (ValueError, AttributeError, TypeError):
        return False


def _safe_for_log(value: Any) -> str:
    """A caller-supplied value, made safe to put on a log line.

    Tool and workspace names come from the request. An ordinary name is logged
    as it is; anything else (spaces, line breaks, very long text) is quoted and
    cut short so it cannot forge or flood log lines.
    """
    if value is None:
        return "-"
    text = str(value)
    if text and len(text) <= 80 and all(ch.isalnum() or ch in "_-" for ch in text):
        return text
    return repr(text[:80])


def tool_is_available_to(token: ServiceToken, tool_name: str) -> bool:
    """True when a service token may see and call a tool at all.

    Used both to filter the tool list and as the first step of every call,
    so a tool that is hidden from the list is always also refused.
    """
    return tool_name in TOOL_POLICIES and token.may_use_tool(tool_name)


def decide_service_call(
    token: ServiceToken,
    tool_name: str,
    arguments: Any,
    *,
    default_workspace: str | None,
    lookup: WorkspaceLookup,
) -> Decision:
    """Decide whether a service token may make this tool call."""
    policy = TOOL_POLICIES.get(tool_name)
    if policy is None:
        return _refuse(None, "tool has no policy entry",
                       f"tool {tool_name!r} is not available to service tokens")
    if not token.may_use_tool(tool_name):
        return _refuse(None, "tool not granted to this token",
                       f"service token {token.name!r} may not use tool {tool_name!r}")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return _refuse(None, "arguments are not an object", "tool arguments must be an object")

    workspace, problem = _target_workspace(policy, arguments, default_workspace, lookup)
    if workspace is None:
        return _refuse(None, problem, _client_text_for_unknown_workspace(policy))
    if not token.may_touch_workspace(workspace):
        if policy.workspace_source is WorkspaceSource.PAGE_ID:
            message = f"page {_NOT_FOUND_OR_OUTSIDE}"
        else:
            message = f"service token {token.name!r} may not touch workspace {workspace!r}"
        return _refuse(workspace, "workspace not granted to this token", message)

    problem = _check_work_item_ids(policy, arguments, workspace, lookup)
    if problem is None:
        problem = _check_uuid_arguments(policy, arguments)
    if problem is not None:
        log_reason, client_message = problem
        return _refuse(workspace, log_reason, client_message)
    return Decision(True, workspace, "ok")


def _client_text_for_unknown_workspace(policy: ToolPolicy) -> str:
    if policy.workspace_source is WorkspaceSource.PAGE_ID:
        return f"page {_NOT_FOUND_OR_OUTSIDE}"
    return ("no workspace given: pass the `workspace` argument (a text value); "
            "the server has no default workspace")


def _target_workspace(
    policy: ToolPolicy,
    arguments: dict,
    default_workspace: str | None,
    lookup: WorkspaceLookup,
) -> tuple[str | None, str]:
    """The workspace slug a call targets, or (None, why it is unknown)."""
    if policy.workspace_source is WorkspaceSource.ARGUMENT:
        given = arguments.get("workspace")
        if given is not None and not isinstance(given, str):
            return None, "workspace argument is not text"
        # Same rule as the tools themselves: an omitted or empty argument
        # falls back to the server's WORKSPACE_SLUG default.
        workspace = given or default_workspace
        if not workspace:
            return None, "no workspace argument and no server default"
        return workspace, ""

    page_id = arguments.get("page_id")
    if not _is_uuid(page_id):
        return None, "page_id is not a UUID"
    try:
        workspace = lookup.workspace_of_page(page_id)
    except Exception as exc:  # any lookup failure is a refusal
        return None, f"page workspace lookup failed: {type(exc).__name__}: {exc}"
    if not workspace:
        return None, "page not found"
    return workspace, ""


def _looks_like_a_work_item_reference(value: Any) -> bool:
    """True for text made only of letters, digits, "-" and "_".

    That covers both accepted forms: "TEST-42" and a UUID. Everything else
    is refused rather than passed on, so that an id can never reach a tool
    wrapped in something this check does not understand (a nested list, an
    object, or text such as '["<uuid>"]').
    """
    return (
        isinstance(value, str)
        and bool(value)
        and all(ch.isalnum() or ch in "-_" for ch in value)
    )


def _check_work_item_ids(
    policy: ToolPolicy, arguments: dict, workspace: str, lookup: WorkspaceLookup
) -> tuple[str, str] | None:
    """Refuse a work-item UUID that is not in the call's workspace.

    A reference such as "TEST-42" needs no check: the tool resolves it inside
    the workspace and project of the call. A UUID is globally unique and is
    handed to Plane as it is, so its owner is checked here first.
    """
    for argument in policy.work_item_arguments:
        value = arguments.get(argument)
        if value is None:
            continue  # an optional argument that was left out
        references = value if isinstance(value, list) else [value]
        for reference in references:
            if not _looks_like_a_work_item_reference(reference):
                return (
                    f"`{argument}` holds something that is neither a reference nor a UUID",
                    f"`{argument}` must be a work item reference such as \"TEST-42\", or a UUID",
                )
            if not _is_uuid(reference):
                continue
            try:
                owner = lookup.workspace_of_work_item(reference)
            except Exception as exc:  # any lookup failure is a refusal
                return (
                    f"work item workspace lookup failed for `{argument}`: "
                    f"{type(exc).__name__}: {exc}",
                    f"the work item id in `{argument}` could not be checked against this "
                    "token's workspaces; use a reference such as \"TEST-42\" instead of a UUID",
                )
            if owner != workspace:
                return (
                    f"work item in `{argument}` belongs to workspace {owner!r}",
                    f"work item in `{argument}` {_NOT_FOUND_OR_OUTSIDE}",
                )
    return None


def _check_uuid_arguments(policy: ToolPolicy, arguments: dict) -> tuple[str, str] | None:
    for argument in policy.uuid_arguments:
        value = arguments.get(argument)
        if value is not None and not _is_uuid(value):
            return (f"`{argument}` is not a UUID", f"`{argument}` must be a UUID")
    return None


class CallerAuthorizationMiddleware(Middleware):
    """The gate applied to every tool list and tool call on the http transport."""

    def __init__(
        self,
        *,
        github_allowlist: AllowlistMiddleware | None,
        service_tokens: ServiceTokenRegistry | None,
        default_workspace: str | None,
        lookup: WorkspaceLookup,
    ) -> None:
        # Either may be None: that kind of caller is then always refused.
        self._github_allowlist = github_allowlist
        self._service_tokens = service_tokens
        self._default_workspace = default_workspace
        self._lookup = lookup

    def _service_token_of_caller(self) -> ServiceToken | None:
        """The caller's service token, or None for a GitHub caller that passed
        the allowlist. Anything else raises ``AuthorizationError``."""
        access_token = get_access_token()
        claims = getattr(access_token, "claims", None) if access_token else None
        caller_kind = claims.get(CLAIM_CALLER_KIND) if isinstance(claims, dict) else None

        if caller_kind is None:
            # No caller-kind claim: a GitHub access token (or no token at all).
            if self._github_allowlist is None:
                raise AuthorizationError("GitHub sign-in is not enabled on this server")
            self._github_allowlist.require_allowed_login()
            return None

        if caller_kind != CALLER_KIND_SERVICE or self._service_tokens is None:
            log.warning("refused caller of unknown kind %r", caller_kind)
            raise AuthorizationError("caller kind is not recognised by this server")
        token_name = claims.get(CLAIM_TOKEN_NAME)
        token = self._service_tokens.by_name(token_name) if isinstance(token_name, str) else None
        if token is None:
            log.warning("refused service caller: token name %r is not configured", token_name)
            raise AuthorizationError("service token is not recognised by this server")
        return token

    async def on_list_tools(self, context: MiddlewareContext, call_next):
        token = self._service_token_of_caller()
        tools = await call_next(context)
        if token is None:
            return tools
        return [tool for tool in tools if tool_is_available_to(token, tool.name)]

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        token = self._service_token_of_caller()
        if token is None:
            return await call_next(context)

        tool_name = context.message.name
        arguments = context.message.arguments

        def decide() -> Decision:
            return decide_service_call(
                token, tool_name, arguments,
                default_workspace=self._default_workspace, lookup=self._lookup,
            )

        # The decision may query the database, so it runs in a worker thread
        # and does not hold up other requests.
        decision = await anyio.to_thread.run_sync(decide)
        # The one log line per service call. The token itself is never in
        # scope here: only its configured name is known.
        log.info(
            "service call: token=%s tool=%s workspace=%s decision=%s reason=%s",
            token.name, _safe_for_log(tool_name), _safe_for_log(decision.workspace),
            "allowed" if decision.allowed else "refused", decision.log_reason,
        )
        if not decision.allowed:
            raise AuthorizationError(decision.client_message)
        return await call_next(context)
