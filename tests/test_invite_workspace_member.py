"""Tests for inviting a new person to a workspace (members.invite_workspace_member).

Background: add_project_member can only add someone who is already a member
of the workspace. Someone completely new must first be invited to the
workspace. Plane's REST API has a call for that:
    POST /api/v1/workspaces/<slug>/invitations/   {"email": ..., "role": ...}
It records the invitation but, unlike the web app, sends no email. Roles are
numbers in Plane: Admin 20, Member 15, Guest 5.

FakeInviteRest stands in for Plane: it has a fixed member list, writes down
the invitation it is asked to create, and can be told to fail the way Plane
does. No real Plane is contacted.
"""

import pytest

from plane_pages_mcp import members
from plane_pages_mcp.members import MemberError
from plane_pages_mcp.rest import PlaneREST, RestError, RestForbidden

WEB_URL = "https://plane.example.com"


class FakeInviteRest(PlaneREST):
    def __init__(self, failure=None):  # deliberately no super().__init__(): no HTTP
        self.failure = failure  # an error to raise instead of creating the invitation
        self.invitations_created: list[tuple] = []

    def list_workspace_members(self, slug):
        return [{"id": "u-ana", "email": "ana@example.com", "display_name": "ana", "role": 20}]

    def create_workspace_invitation(self, slug, email, role):
        if self.failure:
            raise self.failure
        self.invitations_created.append((slug, email, role))
        return {"id": "invite-1", "email": email, "role": role, "accepted": False}


def invite(rest, email="new.person@example.com", role="member"):
    return members.invite_workspace_member(rest, "baja", email, role, web_url=WEB_URL)


@pytest.mark.parametrize("role_name, plane_role_number", [("admin", 20), ("member", 15), ("guest", 5)])
def test_invitation_is_created_with_planes_number_for_the_role(role_name, plane_role_number):
    # Checks: the role word is translated to Plane's number and the
    # invitation is created in the right workspace.
    rest = FakeInviteRest()

    result = invite(rest, role=role_name)

    assert rest.invitations_created == [("baja", "new.person@example.com", plane_role_number)]
    assert result["role"] == role_name
    assert result["invitation_id"] == "invite-1"


def test_email_is_trimmed_and_lowercased_before_it_is_sent():
    # Checks: " New.Person@Example.COM " is sent as "new.person@example.com".
    # Why: Plane shows a person only the invitations whose address is exactly
    # their account's address, and accounts are stored lowercase. An
    # invitation kept with capital letters would never be seen by its owner.
    rest = FakeInviteRest()

    result = invite(rest, email="  New.Person@Example.COM ")

    assert rest.invitations_created[0][1] == "new.person@example.com"
    assert result["email"] == "new.person@example.com"


def test_result_tells_the_caller_that_no_email_was_sent_and_what_the_person_must_do():
    # Checks: the result's notes say plainly that Plane sent no email, and
    # where the person has to sign in to accept.
    # Why: the caller is usually an assistant reporting back to a human. If it
    # said "invited!" and nothing else, everyone would wait for an email that
    # never comes.
    notes = " ".join(invite(FakeInviteRest())["notes"])

    assert "NO email" in notes
    assert WEB_URL in notes and "new.person@example.com" in notes


@pytest.mark.parametrize("not_an_email", ["", "   ", "ana", "ana@", "@example.com",
                                          "ana@example", "a b@example.com", "a@b@example.com"])
def test_text_that_is_not_an_email_address_is_refused_before_plane_is_called(not_an_email):
    rest = FakeInviteRest()

    with pytest.raises(MemberError, match="is not an email address"):
        invite(rest, email=not_an_email)

    assert rest.invitations_created == []


@pytest.mark.parametrize("bad_role", ["owner", "", "20", "Administrator"])
def test_unknown_role_is_refused_before_plane_is_called(bad_role):
    rest = FakeInviteRest()

    with pytest.raises(MemberError, match="role must be 'admin', 'member' or 'guest'"):
        invite(rest, role=bad_role)

    assert rest.invitations_created == []


def test_someone_who_is_already_a_member_is_not_invited_again():
    # Checks: inviting ana@example.com, who is in the member list (the check
    # ignores capital letters), is refused with a pointer to the right tool.
    # Why: Plane's own API would accept this and leave a pointless invitation
    # lying around.
    rest = FakeInviteRest()

    with pytest.raises(MemberError, match="already a member") as error:
        invite(rest, email="Ana@Example.com")

    assert "add_project_member" in str(error.value)
    assert rest.invitations_created == []


def test_second_invitation_for_the_same_address_gives_a_clear_message():
    # Checks: Plane answers a repeated invitation with HTTP 400 "Email already
    # invited". That is turned into a short, plain message.
    plane_answer = RestError('POST .../invitations/ -> 400: {"non_field_errors":["Email already invited"]}')

    with pytest.raises(MemberError, match="already has an invitation"):
        invite(FakeInviteRest(failure=plane_answer))


def test_api_key_without_workspace_admin_rights_gives_a_message_that_names_the_cause():
    # Checks: Plane only lets a workspace Admin invite people and answers
    # HTTP 403 otherwise. The message says exactly that, so the operator
    # knows to make the server's Plane user an Admin (or not use this tool).
    with pytest.raises(MemberError, match="only lets a workspace Admin invite"):
        invite(FakeInviteRest(failure=RestForbidden("POST .../invitations/ -> 403 Forbidden")))


def test_the_request_sent_to_plane_has_the_documented_address_and_body():
    # Checks: the real REST client (not the fake) sends
    #   POST <base>/api/v1/workspaces/baja/invitations/  {"email": ..., "role": 15}
    # `httpx.MockTransport` lets us see the request without any network.
    import json

    import httpx

    seen = {}

    def plane(request: httpx.Request) -> httpx.Response:
        seen["method"], seen["path"] = request.method, request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={"id": "invite-9"})

    rest = PlaneREST("http://plane.invalid", "key", transport=httpx.MockTransport(plane))

    created = rest.create_workspace_invitation("baja", "new.person@example.com", 15)

    assert seen == {
        "method": "POST",
        "path": "/api/v1/workspaces/baja/invitations/",
        "body": {"email": "new.person@example.com", "role": 15},
    }
    assert created == {"id": "invite-9"}
