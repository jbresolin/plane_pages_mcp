"""Workspace members: find one by email or display name, and add one to a project.

Plane roles (v1.3.1, ``plane.app.permissions.ROLE``): Admin 20, Member 15,
Guest 5. The same numbers are used for workspace and project membership.

Rules (agreed with the operator, see docs/decisions.md 2026-10-15):
  * a person is matched exactly: email ignoring letter case (addresses
    aren't case-sensitive), or display name as written. No partial or
    "closest" matches, because a wrong guess hands someone project rights;
  * only workspace Admins and Members may join a project through this MCP.
    Guests are refused, because Plane itself would let a Guest become a
    project Admin;
  * a project member added here is an Admin or a Member, never a Guest.

Inviting someone new (docs/decisions.md 2026-12-06): Plane's REST API has
``POST /workspaces/<slug>/invitations/``. It records the invitation but sends
no email, so the result tells the caller what the invited person must do.
"""

from __future__ import annotations

from typing import Any

from .rest import PlaneREST, RestError, RestForbidden

ROLE_ADMIN = 20
ROLE_MEMBER = 15
ROLE_GUEST = 5
PROJECT_ROLES = {"admin": ROLE_ADMIN, "member": ROLE_MEMBER}
# A workspace invitation may be for any of the three roles.
WORKSPACE_INVITE_ROLES = {"admin": ROLE_ADMIN, "member": ROLE_MEMBER, "guest": ROLE_GUEST}

_LIST_LIMIT = 20  # how many members an error message lists at most


class MemberError(RuntimeError):
    """A member couldn't be found, isn't allowed, or couldn't be added."""


def describe(member: dict) -> str:
    return f"{member.get('display_name')} <{member.get('email')}>"


def find_workspace_member(workspace_members: list[dict], ref: str) -> dict:
    """The one member whose email or display name is exactly ``ref``."""
    wanted = (ref or "").strip()
    if not wanted:
        raise MemberError("a member (email or display name) is required")
    matches = [
        m for m in workspace_members
        if str(m.get("email", "")).lower() == wanted.lower()
        or str(m.get("display_name", "")) == wanted
    ]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        known = ", ".join(describe(m) for m in workspace_members[:_LIST_LIMIT])
        raise MemberError(
            f"no workspace member matches {wanted!r} exactly (by email or display "
            f"name); members: {known}"
        )
    raise MemberError(
        f"{wanted!r} matches {len(matches)} workspace members "
        f"({', '.join(describe(m) for m in matches)}); use the email address instead"
    )


def require_admin_or_member(member: dict) -> None:
    """Refuse workspace Guests (and anything that isn't Admin or Member)."""
    if member.get("role") == ROLE_GUEST:
        raise MemberError(
            f"{describe(member)} is a workspace Guest; only workspace Admins and "
            "Members can be added to a project (or be its lead)"
        )
    if member.get("role") not in (ROLE_ADMIN, ROLE_MEMBER):
        raise MemberError(f"{describe(member)} has an unknown workspace role {member.get('role')!r}")


def project_role_code(role: str) -> int:
    code = PROJECT_ROLES.get((role or "").strip().lower())
    if code is None:
        raise MemberError(f"role must be 'admin' or 'member', got {role!r}")
    return code


def add_project_member(
    rest: PlaneREST, slug: str, project: str, member: str, role: str
) -> dict[str, Any]:
    """Add a workspace Admin/Member to a project as Admin or Member."""
    role_code = project_role_code(role)
    person = find_workspace_member(rest.list_workspace_members(slug), member)
    require_admin_or_member(person)
    proj = rest.resolve_project(slug, project)
    try:
        rest.add_project_member(slug, str(proj["id"]), str(person["id"]), role_code)
    except RestError as exc:
        raise MemberError(
            f"could not add {person.get('email')} to project {proj['identifier']}: {exc}"
        ) from exc
    return {
        "project": proj["identifier"],
        "member": person.get("email"),
        "role": role.strip().lower(),
        "workspace": slug,
    }


def normalise_invite_email(email: str) -> str:
    """Trim and lowercase an address, and refuse text that is plainly not one.

    Lowercase matters: Plane shows a person the invitations whose address is
    *exactly* their account's (lowercase) address, and its REST endpoint
    stores what it is sent without changing the case.
    """
    cleaned = (email or "").strip().lower()
    local_part, at_sign, domain = cleaned.partition("@")
    looks_like_an_address = (
        at_sign and local_part and "." in domain.strip(".")
        and "@" not in domain and not any(ch.isspace() for ch in cleaned)
    )
    if not looks_like_an_address:
        raise MemberError(f"{email!r} is not an email address")
    return cleaned


def invite_workspace_member(
    rest: PlaneREST, slug: str, email: str, role: str, *, web_url: str
) -> dict[str, Any]:
    """Invite a person who is not yet in the workspace, by email."""
    role_name = (role or "").strip().lower()
    role_code = WORKSPACE_INVITE_ROLES.get(role_name)
    if role_code is None:
        raise MemberError(f"role must be 'admin', 'member' or 'guest', got {role!r}")
    address = normalise_invite_email(email)

    # Plane's endpoint would happily invite someone who is already a member,
    # leaving a stray invitation behind, so check first.
    for member in rest.list_workspace_members(slug):
        if str(member.get("email", "")).lower() == address:
            raise MemberError(
                f"{describe(member)} is already a member of workspace {slug!r}; "
                "use add_project_member to add them to a project"
            )

    try:
        invitation = rest.create_workspace_invitation(slug, address, role_code)
    except RestForbidden as exc:
        raise MemberError(
            f"could not invite {address}: Plane only lets a workspace Admin invite people, "
            f"and this server's API key belongs to a user who is not an Admin of {slug!r}"
        ) from exc
    except RestError as exc:
        if "already invited" in str(exc).lower():
            raise MemberError(
                f"{address} already has an invitation to workspace {slug!r}"
            ) from exc
        raise MemberError(f"could not invite {address} to workspace {slug!r}: {exc}") from exc

    return {
        "workspace": slug,
        "email": address,
        "role": role_name,
        "invitation_id": str((invitation or {}).get("id") or ""),
        "notes": [
            "Plane sent NO email for this invitation: its REST API only records it.",
            f"Ask {address} to sign in (or sign up) at {web_url} with exactly this "
            "address. Plane then shows the invitation for them to accept.",
            "They are not a workspace member until they accept, so add_project_member "
            "will not find them before that.",
        ],
    }
