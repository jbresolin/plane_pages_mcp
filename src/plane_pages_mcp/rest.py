"""Client for Plane's public REST API (work items / issues).

Unlike pages, work items are fully served by the CE public API, so there is no
DB access and no Yjs converter here: we send ``description_html`` and Plane
populates the other representations itself.

Auth: header ``x-api-key: <PAT>``. Base URL is the instance site root; the
client appends ``/api/v1``. Rate limiting (API_KEY_RATE_LIMIT, default
60/minute): on HTTP 429, requests that are safe to repeat are retried a few
times within a bounded wait, honouring Retry-After (ratelimit.py), and every
retry is logged. Creates and partial updates are never retried. When the
budget runs out, a clear RateLimitError is raised.
"""

from __future__ import annotations

import logging
import random
import time
import uuid
from collections.abc import Callable
from typing import Any

import httpx

from . import ratelimit

log = logging.getLogger("plane_pages_mcp")


class RestError(RuntimeError):
    """A REST call failed (non-2xx that isn't a rate limit)."""


class RateLimitError(RestError):
    """HTTP 429 — the instance's API_KEY_RATE_LIMIT was hit."""


class RestNotFound(RestError):
    """A named/looked-up resource does not exist (surfaced with valid options)."""


class RestForbidden(RestError):
    """HTTP 403 — usually the service user isn't a member of the target project."""


class RestConflict(RestError):
    """HTTP 409 — something with that name/identifier already exists."""


# Methods that only read: repeating one can never change anything.
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# Seconds to wait before each repeat of a read whose connection failed.
NETWORK_RETRY_WAITS = (0.5, 1.5)

PRIORITIES = ("urgent", "high", "medium", "low", "none")

# Appended to 403 errors: workspace-level calls can succeed while every
# project-scoped call 403s when the PAT's user isn't a project member.
FORBIDDEN_HINT = (
    "service user may not be a member of this project "
    "(workspace-level endpoints can still return 200)"
)


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except (ValueError, AttributeError, TypeError):
        return False


class PlaneREST:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        timeout: float = 30.0,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        rand: Callable[[], float] = random.random,
    ) -> None:
        """``transport``, ``sleep`` and ``rand`` exist for tests: a fake HTTP
        layer, and a clock/random source that don't really wait."""
        self._base = base_url.rstrip("/") + "/api/v1"
        self._client = httpx.Client(
            headers={"x-api-key": api_key, "Content-Type": "application/json"},
            timeout=timeout,
            transport=transport,
            # A new connection for every request. Plane's API closes an idle
            # connection after a couple of seconds; reusing one at that very
            # moment fails with "Connection reset by peer". Opening one costs
            # next to nothing inside the same Docker network, and unlike a
            # retry it also protects writes.
            limits=httpx.Limits(max_keepalive_connections=0),
        )
        self._sleep = sleep
        self._rand = rand

    def close(self) -> None:
        self._client.close()

    # --- low-level -----------------------------------------------------

    def _request(self, method: str, path: str, **kwargs) -> Any:
        url = f"{self._base}/{path.lstrip('/')}"
        resp = self._send_with_rate_limit_retry(method, path, url, **kwargs)
        if resp.status_code == 404:
            raise RestNotFound(f"{method} {url} -> 404 Not Found")
        if resp.status_code == 403:
            raise RestForbidden(f"{method} {url} -> 403 Forbidden. {FORBIDDEN_HINT}.")
        if resp.status_code == 409:
            raise RestConflict(f"{method} {url} -> 409: {resp.text[:400]}")
        if not (200 <= resp.status_code < 300):
            raise RestError(
                f"{method} {url} -> {resp.status_code}: {resp.text[:400]}"
            )
        if resp.status_code == 204 or not resp.content:
            return None
        return resp.json()

    def _send_with_rate_limit_retry(self, method: str, path: str, url: str, **kwargs):
        """Send; on 429, wait and resend while ratelimit.next_wait allows it."""
        retries, waited = 0, 0.0
        while True:
            resp = self._send_with_network_retry(method, path, url, **kwargs)
            if resp.status_code != 429:
                return resp

            retry_after = ratelimit.retry_after_seconds(
                resp.headers.get("Retry-After"), now=time.time()
            )
            wait, reason = ratelimit.next_wait(method, retries, waited, retry_after, self._rand)
            if wait is None:
                raise RateLimitError(
                    "Plane REST rate limit hit (HTTP 429; instance API_KEY_RATE_LIMIT, "
                    f"default 60/minute). Slow down and retry: {reason}."
                )
            retries += 1
            waited += wait
            log.warning(
                "Plane REST 429 on %s %s: retry %d/%d in %.1f s (%s)",
                method, path, retries, ratelimit.MAX_RETRIES, wait,
                "Retry-After" if retry_after is not None else "backoff with jitter",
            )
            self._sleep(wait)

    def _send_with_network_retry(self, method: str, path: str, url: str, **kwargs):
        """Send; repeat a *read* a couple of times when the connection fails.

        Only methods that change nothing are repeated. When a write's
        connection drops, nobody knows whether Plane already did it, so the
        caller gets the error.
        """
        attempts = 1 + (len(NETWORK_RETRY_WAITS) if method.upper() in READ_METHODS else 0)
        for attempt in range(1, attempts + 1):
            try:
                return self._client.request(method, url, **kwargs)
            except httpx.TimeoutException as exc:
                # Already waited the whole timeout; waiting again helps nobody.
                raise RestError(f"{method} {url} failed: {exc}") from exc
            except httpx.HTTPError as exc:
                if attempt == attempts:
                    raise RestError(f"{method} {url} failed: {exc}") from exc
                wait = NETWORK_RETRY_WAITS[attempt - 1]
                log.warning(
                    "Plane REST connection failed on %s %s (%s): retry %d/%d in %.1f s",
                    method, path, type(exc).__name__, attempt, attempts - 1, wait,
                )
                self._sleep(wait)
        raise AssertionError("unreachable: the loop returns or raises")

    def get(self, path: str, **kwargs) -> Any:
        return self._request("GET", path, **kwargs)

    def _paginated(self, path: str, **kwargs) -> list[dict]:
        """Return a flat list whether the endpoint paginates or returns a bare list."""
        data = self.get(path, **kwargs)
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and "results" in data:
            return list(data["results"])
        return [data] if data else []

    def status_of(self, method: str, path: str, **kwargs) -> int:
        """For verify: return the raw status code without raising."""
        url = f"{self._base}/{path.lstrip('/')}"
        try:
            return self._client.request(method, url, **kwargs).status_code
        except httpx.HTTPError:
            return 0

    # --- workspace/project level --------------------------------------

    def list_projects(self, slug: str) -> list[dict]:
        return self._paginated(f"workspaces/{slug}/projects/")

    def create_project(self, slug: str, payload: dict) -> dict:
        return self._request("POST", f"workspaces/{slug}/projects/", json=payload)

    def get_me(self) -> dict:
        """The user this API key belongs to (the MCP's service user)."""
        return self.get("users/me/")

    def list_workspace_members(self, slug: str) -> list[dict]:
        """id, email, display_name, role (20 Admin / 15 Member / 5 Guest)."""
        return self._paginated(f"workspaces/{slug}/members/")

    def add_project_member(self, slug: str, project_id: str, member_id: str, role: int) -> dict:
        return self._request(
            "POST", f"workspaces/{slug}/projects/{project_id}/members/",
            json={"member": member_id, "role": role},
        )

    def create_workspace_invitation(self, slug: str, email: str, role: int) -> dict:
        """Invite an email address to a workspace (the key's user must be workspace Admin)."""
        return self._request(
            "POST", f"workspaces/{slug}/invitations/", json={"email": email, "role": role},
        )

    def resolve_project(self, slug: str, project_ref: str) -> dict:
        for p in self.list_projects(slug):
            if _is_uuid(project_ref) and str(p.get("id")) == project_ref:
                return p
            if str(p.get("identifier", "")).upper() == project_ref.upper():
                return p
        idents = [p.get("identifier") for p in self.list_projects(slug)]
        raise RestNotFound(
            f"project {project_ref!r} not found in workspace {slug!r}; "
            f"available: {idents}"
        )

    # --- issues --------------------------------------------------------

    def list_issues(self, slug: str, project_id: str) -> list[dict]:
        return self._paginated(f"workspaces/{slug}/projects/{project_id}/issues/")

    def list_all_issues(
        self, slug: str, project_id: str, *, max_pages: int = 5
    ) -> tuple[list[dict], bool]:
        """Every work item of a project, following Plane's pages.

        Returns (work items, truncated). ``truncated`` is True when Plane
        still had more after ``max_pages`` requests, so the list is partial.
        Used where a missing item would be a wrong answer (date filters);
        ``list_issues`` reads the first page only (up to 1000 by default).
        """
        path = f"workspaces/{slug}/projects/{project_id}/issues/"
        issues: list[dict] = []
        cursor: str | None = None
        for _page in range(max_pages):
            data = self.get(path, params={"cursor": cursor} if cursor else None)
            if isinstance(data, list):  # an endpoint that does not paginate
                return data, False
            issues.extend((data or {}).get("results") or [])
            if not (data or {}).get("next_page_results"):
                return issues, False
            cursor = str(data.get("next_cursor") or "")
            if not cursor:
                return issues, True  # more was announced but no way to ask for it
        return issues, True

    def get_issue(self, slug: str, project_id: str, issue_id: str) -> dict:
        return self.get(f"workspaces/{slug}/projects/{project_id}/issues/{issue_id}/")

    def resolve_issue_id(self, slug: str, project_id: str, item_ref: str) -> str:
        """Accept a UUID or a sequence ref like TEST-42 and return the issue UUID."""
        if _is_uuid(item_ref):
            return item_ref
        seq = _parse_sequence(item_ref)
        for issue in self.list_issues(slug, project_id):
            if issue.get("sequence_id") == seq:
                return str(issue["id"])
        raise RestNotFound(f"work item {item_ref!r} not found in project")

    def create_issue(self, slug: str, project_id: str, payload: dict) -> dict:
        return self._request(
            "POST", f"workspaces/{slug}/projects/{project_id}/issues/", json=payload
        )

    def update_issue(self, slug: str, project_id: str, issue_id: str, payload: dict) -> dict:
        return self._request(
            "PATCH",
            f"workspaces/{slug}/projects/{project_id}/issues/{issue_id}/",
            json=payload,
        )

    # --- issue comments -------------------------------------------------
    #
    # Content is `comment_html`; Plane populates the other representations
    # itself (same as issue descriptions). Comments are identified by UUID.

    def _comments_base(self, slug: str, project_id: str, issue_id: str) -> str:
        return f"workspaces/{slug}/projects/{project_id}/issues/{issue_id}/comments"

    def list_comments(self, slug: str, project_id: str, issue_id: str) -> list[dict]:
        return self._paginated(f"{self._comments_base(slug, project_id, issue_id)}/")

    def create_comment(self, slug: str, project_id: str, issue_id: str, payload: dict) -> dict:
        return self._request(
            "POST", f"{self._comments_base(slug, project_id, issue_id)}/", json=payload
        )

    def update_comment(
        self, slug: str, project_id: str, issue_id: str, comment_id: str, payload: dict
    ) -> dict:
        return self._request(
            "PATCH",
            f"{self._comments_base(slug, project_id, issue_id)}/{comment_id}/",
            json=payload,
        )

    def delete_comment(
        self, slug: str, project_id: str, issue_id: str, comment_id: str
    ) -> None:
        return self._request(
            "DELETE", f"{self._comments_base(slug, project_id, issue_id)}/{comment_id}/"
        )

    # --- lookups (states / labels / members) ---------------------------

    def list_states(self, slug: str, project_id: str) -> list[dict]:
        return self._paginated(f"workspaces/{slug}/projects/{project_id}/states/")

    def list_labels(self, slug: str, project_id: str) -> list[dict]:
        return self._paginated(f"workspaces/{slug}/projects/{project_id}/labels/")

    def list_members(self, slug: str, project_id: str) -> list[dict]:
        return self._paginated(f"workspaces/{slug}/projects/{project_id}/members/")

    # --- containers: cycles & modules (structurally identical) ----------
    #
    # kind is "cycles" or "modules". Issue membership is a separate sub-resource
    # ("cycle-issues" / "module-issues"), not a field on the issue payload.

    def list_cycles(self, slug: str, project_id: str) -> list[dict]:
        return self.list_containers(slug, project_id, "cycles")

    def list_modules(self, slug: str, project_id: str) -> list[dict]:
        return self.list_containers(slug, project_id, "modules")

    def list_containers(self, slug: str, project_id: str, kind: str) -> list[dict]:
        return self._paginated(f"workspaces/{slug}/projects/{project_id}/{kind}/")

    def resolve_container(self, slug: str, project_id: str, kind: str, ref: str) -> dict:
        """Resolve a cycle/module by UUID or (case-insensitive) name."""
        items = self.list_containers(slug, project_id, kind)
        for it in items:
            if _is_uuid(ref) and str(it.get("id")) == ref:
                return it
            if str(it.get("name", "")).strip().lower() == ref.strip().lower():
                return it
        singular = kind[:-1]
        raise RestNotFound(
            f"{singular} {ref!r} not found in project; "
            f"available: {[it.get('name') for it in items]}"
        )

    def create_container(self, slug: str, project_id: str, kind: str, payload: dict) -> dict:
        return self._request(
            "POST", f"workspaces/{slug}/projects/{project_id}/{kind}/", json=payload
        )

    def delete_container(self, slug: str, project_id: str, kind: str, container_id: str) -> None:
        return self._request(
            "DELETE", f"workspaces/{slug}/projects/{project_id}/{kind}/{container_id}/"
        )

    def add_issues_to_container(
        self, slug: str, project_id: str, kind: str, container_id: str, issue_ids: list[str]
    ) -> dict:
        member = f"{kind[:-1]}-issues"  # cycles->cycle-issues, modules->module-issues
        return self._request(
            "POST",
            f"workspaces/{slug}/projects/{project_id}/{kind}/{container_id}/{member}/",
            json={"issues": issue_ids},
        )

    def remove_issue_from_container(
        self, slug: str, project_id: str, kind: str, container_id: str, issue_id: str
    ) -> None:
        member = f"{kind[:-1]}-issues"
        return self._request(
            "DELETE",
            f"workspaces/{slug}/projects/{project_id}/{kind}/{container_id}/{member}/{issue_id}/",
        )


def _parse_sequence(item_ref: str) -> int:
    tail = item_ref.rsplit("-", 1)[-1]
    try:
        return int(tail)
    except ValueError as exc:
        raise RestNotFound(
            f"{item_ref!r} is neither a UUID nor a SEQ ref like TEST-42"
        ) from exc


# --- name -> UUID resolution helpers (raise with valid options) --------


def resolve_named(items: list[dict], name: str, *, key: str = "name", what: str) -> str:
    """Case-insensitive lookup of ``name`` in ``items``; return the item's id."""
    for it in items:
        if str(it.get(key, "")).strip().lower() == name.strip().lower():
            return str(it["id"])
    valid = [it.get(key) for it in items]
    raise RestNotFound(f"unknown {what} {name!r}; valid options: {valid}")


def member_display_map(members: list[dict]) -> dict[str, str]:
    """member id -> a human display name, tolerant of the member payload shape."""
    out: dict[str, str] = {}
    for m in members:
        mid = m.get("member") or m.get("id") or m.get("member_id")
        if mid is None:
            continue
        name = (
            m.get("display_name")
            or m.get("member__display_name")
            or m.get("email")
            or m.get("member__email")
            or str(mid)
        )
        out[str(mid)] = name
    return out


def resolve_member(members: list[dict], name: str) -> str:
    """Resolve an assignee by display name or email -> member id."""
    wanted = name.strip().lower()
    for m in members:
        mid = m.get("member") or m.get("id") or m.get("member_id")
        for field in ("display_name", "member__display_name", "email", "member__email"):
            if str(m.get(field, "")).strip().lower() == wanted and mid is not None:
                return str(mid)
    valid = [
        m.get("display_name") or m.get("member__display_name") or m.get("email")
        for m in members
    ]
    raise RestNotFound(f"unknown assignee {name!r}; valid options: {valid}")
