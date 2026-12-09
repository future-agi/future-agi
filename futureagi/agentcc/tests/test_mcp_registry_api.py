"""The organization-scoped MCP registry management API."""

import uuid
from unittest.mock import patch

import pytest
from django.db import IntegrityError
from django.urls import reverse
from rest_framework.renderers import JSONRenderer
from rest_framework.test import APIClient

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from agentcc.models.mcp_registry import AgentccMCPRegistryEntry
from agentcc.permissions import GATEWAY_ADMIN_MESSAGE
from agentcc.views.mcp_registry import _validation_error
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = [pytest.mark.integration, pytest.mark.api, pytest.mark.django_db]

LIST = "/agentcc/mcp-registry/"
KEY = {"name": "io.example/documents", "version": "1.0.0"}
REMOTE = "https://docs.example.test/mcp"
MARKER = "synthetic-value-not-to-echo"


def _detail(entry_id):
    return f"{LIST}{entry_id}/"


@pytest.fixture
def role_client(organization, workspace):
    def make(role, level):
        actor = User.objects.create_user(
            email=f"registry-{uuid.uuid4().hex}@futureagi.com",
            name="Registry User",
            organization=organization,
            organization_role=role,
        )
        membership = OrganizationMembership.no_workspace_objects.create(
            user=actor,
            organization=organization,
            role=role,
            level=level,
            is_active=True,
        )
        WorkspaceMembership.no_workspace_objects.create(
            user=actor,
            workspace=workspace,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            organization_membership=membership,
            is_active=True,
        )
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=actor)
        client.set_workspace(workspace)
        return client, actor

    return make


def _body(response, status):
    assert response.status_code == status, response.content[:500]
    return response.json()


def _error(response, status, error_type, code=None):
    body = _body(response, status)
    assert body["status"] is False
    assert body["type"] == error_type
    assert body["result"] == body["message"] == body["detail"] == body["error"]
    if code:
        assert body["code"] == code
    return body


def _not_found(response):
    return _error(response, 404, "not_found", "not_found")


def _create(client, **updates):
    body = _body(client.post(LIST, {**KEY, **updates}, format="json"), 201)
    assert body["status"] is True
    return body["result"]


def _seed(organization, name, status="approved", **fields):
    return AgentccMCPRegistryEntry.objects.create(
        organization=organization,
        name=name,
        version=fields.pop("version", KEY["version"]),
        review_status=status,
        source="official" if organization is None else "org",
        **fields,
    )


def test_routes():
    assert reverse("agentcc-mcp-registry") == LIST
    assert reverse("agentcc-mcp-registry-entry", kwargs={"entry_id": 42}) == _detail(42)


@pytest.mark.parametrize("role", ["owner", "admin"])
def test_org_admin_crud(role, auth_client, user, role_client):
    client, actor = (
        (auth_client, user)
        if role == "owner"
        else role_client(OrganizationRoles.ADMIN, Level.ADMIN)
    )
    created = _create(
        client, description="Document tools", remote_url=REMOTE, transport="sse"
    )
    entry_id = created["id"]
    server_json = {
        **KEY,
        "description": "Document tools",
        "remotes": [{"type": "sse", "url": REMOTE}],
    }
    assert created == {
        "id": entry_id,
        **KEY,
        "description": "Document tools",
        "remote_url": REMOTE,
        "transport": "sse",
        "source": "org",
        "review_status": "approved",
        "mirror": False,
        "editable": True,
        "server_json": server_json,
        "probe": None,
        "reviewed_at": created["reviewed_at"],
        "created_at": created["created_at"],
        "updated_at": created["updated_at"],
    }
    assert created["reviewed_at"] and created["created_at"] and created["updated_at"]
    row = AgentccMCPRegistryEntry.objects.get(pk=entry_id)
    assert row.server_json == server_json
    assert row.organization_id == user.organization_id
    assert row.reviewed_by_id == actor.pk

    url = _detail(entry_id)
    assert _body(client.get(url), 200) == {"status": True, "result": created}
    assert _body(client.get(LIST), 200) == {
        "count": 1,
        "next": None,
        "previous": None,
        "total_pages": 1,
        "current_page": 1,
        "results": [created],
    }
    patched = _body(
        client.patch(
            url, {"version": "2.0.0", "transport": "streamable-http"}, format="json"
        ),
        200,
    )["result"]
    assert patched["server_json"] == {
        **server_json,
        "version": "2.0.0",
        "remotes": [{"type": "streamable-http", "url": REMOTE}],
    }
    stripped = _body(
        client.patch(url, {"description": "", "remote_url": ""}, format="json"), 200
    )["result"]
    assert stripped["server_json"] == {**KEY, "version": "2.0.0"}
    assert stripped["description"] == stripped["remote_url"] == ""
    assert _body(client.delete(url), 200) == {
        "status": True,
        "result": {"deleted": True, "id": entry_id},
    }
    row.refresh_from_db()
    assert row.deleted is True
    assert row.server_json == stripped["server_json"]
    _not_found(client.get(url))
    _not_found(client.patch(url, {"version": "3"}, format="json"))
    _not_found(client.delete(url))
    assert _body(client.get(LIST), 200)["results"] == []


def test_member_reads_only_approved_and_cannot_write(
    auth_client, organization, role_client
):
    member, _ = role_client(OrganizationRoles.MEMBER, Level.MEMBER)
    approved = _seed(organization, "io.example/approved")
    pending = _seed(organization, "io.example/pending", "pending")
    rejected = _seed(organization, "io.example/rejected", "rejected")
    mirror = _seed(None, "io.example/mirror")
    assert {item["id"] for item in _body(auth_client.get(LIST), 200)["results"]} == {
        approved.pk,
        pending.pk,
        rejected.pk,
        mirror.pk,
    }
    rows = _body(member.get(LIST), 200)["results"]
    assert {row["id"] for row in rows} == {approved.pk, mirror.pk}
    assert all(row["editable"] is False for row in rows)
    for entry in rows:
        assert _body(member.get(_detail(entry["id"])), 200)["result"] == entry
    for row in (pending, rejected):
        _not_found(member.get(_detail(row.pk)))
    for response in (
        member.post(LIST, KEY, format="json"),
        member.patch(_detail(approved.pk), {"version": "2"}, format="json"),
        member.delete(_detail(approved.pk)),
    ):
        assert _body(response, 403)["detail"] == GATEWAY_ADMIN_MESSAGE
    approved.refresh_from_db()
    assert approved.version == KEY["version"] and not approved.deleted


def test_foreign_org_entries_are_not_disclosed_or_counted_as_duplicates(
    auth_client, organization
):
    other = Organization.objects.create(name="Other Registry Org")
    foreign = _seed(other, KEY["name"], "approved")
    assert _body(auth_client.get(LIST), 200)["results"] == []
    url = _detail(foreign.pk)
    missing = _not_found(auth_client.get(url))
    assert (
        _not_found(auth_client.patch(url, {"description": "Private"}, format="json"))
        == missing
    )
    assert _not_found(auth_client.delete(url)) == missing
    assert _create(auth_client)["id"] != foreign.pk
    assert (
        AgentccMCPRegistryEntry.objects.filter(organization=organization).count() == 1
    )


def test_mirror_visibility_and_immutability(auth_client):
    manifest = {
        "description": "Mirror tools",
        "remotes": [{"type": "sse", "url": REMOTE}],
    }
    approved = _seed(
        None, "io.example/mirror", server_json=manifest, probe={"ok": True}
    )
    hidden = (
        _seed(None, "io.example/mirror-pending", "pending"),
        _seed(None, "io.example/mirror-rejected", "rejected"),
        _seed(None, "io.example/mirror-deleted", deleted=True),
    )
    [entry] = _body(auth_client.get(LIST), 200)["results"]
    assert entry["id"] == approved.pk
    assert entry["mirror"] is True and entry["editable"] is False
    assert (
        entry["source"],
        entry["description"],
        entry["remote_url"],
        entry["transport"],
    ) == ("official", "Mirror tools", REMOTE, "sse")
    assert entry["server_json"] == manifest and entry["probe"] == {"ok": True}
    assert _body(auth_client.get(_detail(approved.pk)), 200)["result"] == entry
    for row in hidden:
        url = _detail(row.pk)
        _not_found(auth_client.get(url))
        _not_found(auth_client.patch(url, {"description": "Edit"}, format="json"))
        _not_found(auth_client.delete(url))
    url = _detail(approved.pk)
    for response in (
        auth_client.patch(url, {"description": "Edit"}, format="json"),
        auth_client.delete(url),
    ):
        _error(response, 403, "permission_error", "mcp_registry_entry_read_only")
    approved.refresh_from_db()
    assert approved.organization_id is None
    assert not approved.deleted and approved.server_json == manifest


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", "not-a-registry-name"),
        ("version", "1.0 space"),
        ("remote_url", "/mcp"),
        ("remote_url", f"https://user:{MARKER}@docs.example.test/mcp"),
        ("remote_url", "ftp://docs.example.test/mcp"),
        ("transport", MARKER),
        ("review_status", MARKER),
        ("server_json", {"description": MARKER}),
    ],
    ids=[
        "name",
        "version",
        "relative-url",
        "userinfo",
        "scheme",
        "transport",
        "status",
        "unknown",
    ],
)
def test_validation_names_fields_without_values_on_create_and_patch(
    auth_client, organization, field, value
):
    row = _seed(organization, "io.example/patch")
    for response in (
        auth_client.post(LIST, {**KEY, field: value}, format="json"),
        auth_client.patch(_detail(row.pk), {field: value}, format="json"),
    ):
        body = _error(response, 400, "validation_error")
        assert field in body["details"]
        assert MARKER not in response.content.decode()
    row.refresh_from_db()
    assert row.server_json == {}
    assert (
        AgentccMCPRegistryEntry.objects.filter(organization=organization).count() == 1
    )


def test_required_create_fields_and_nonempty_patch(auth_client, organization):
    row = _seed(organization, KEY["name"])
    missing = _error(auth_client.post(LIST, {}, format="json"), 400, "validation_error")
    assert set(missing["details"]) == {"name", "version"}
    _error(
        auth_client.patch(_detail(row.pk), {}, format="json"), 400, "validation_error"
    )


def _conflict(response):
    body = _error(response, 409, "conflict", "mcp_registry_entry_exists")
    assert f"{KEY['name']}@{KEY['version']}" in body["message"]
    assert MARKER not in response.content.decode()


def test_duplicate_key_and_revival(auth_client, user):
    first = _create(
        auth_client,
        description=MARKER,
        remote_url=REMOTE,
        transport="sse",
        review_status="rejected",
    )
    second = _create(auth_client, version="2")
    patch_url = _detail(second["id"])
    _conflict(auth_client.post(LIST, KEY, format="json"))
    _conflict(auth_client.patch(patch_url, {"version": KEY["version"]}, format="json"))
    _body(auth_client.delete(_detail(first["id"])), 200)
    _conflict(auth_client.patch(patch_url, {"version": KEY["version"]}, format="json"))
    assert _body(auth_client.get(patch_url), 200)["result"]["version"] == "2"
    revived = _create(auth_client)
    assert revived["id"] == first["id"]
    assert revived["created_at"] == first["created_at"]
    assert revived["description"] == revived["remote_url"] == ""
    assert (
        revived["transport"] == "streamable-http"
        and revived["review_status"] == "approved"
    )
    assert revived["server_json"] == KEY
    row = AgentccMCPRegistryEntry.objects.get(pk=revived["id"])
    assert (
        not row.deleted
        and row.reviewed_by_id == user.pk
        and row.reviewed_at is not None
    )


@pytest.mark.parametrize("method", ["POST", "PATCH"])
def test_integrity_error_is_a_conflict(auth_client, organization, method):
    row = _seed(organization, KEY["name"], version="2") if method == "PATCH" else None
    with patch.object(
        AgentccMCPRegistryEntry, "save", side_effect=IntegrityError(MARKER)
    ) as save:
        response = (
            auth_client.post(LIST, KEY, format="json")
            if row is None
            else auth_client.patch(
                _detail(row.pk), {"version": KEY["version"]}, format="json"
            )
        )
    _conflict(response)
    save.assert_called_once()
    assert AgentccMCPRegistryEntry.objects.filter(
        organization=organization
    ).count() == int(row is not None)
    if row is not None:
        row.refresh_from_db()
        assert row.version == "2"


def test_review_metadata_tracks_transitions(auth_client, user, role_client):
    created = _create(auth_client, review_status="pending")
    row = AgentccMCPRegistryEntry.objects.get(pk=created["id"])
    assert created["reviewed_at"] is row.reviewed_at is row.reviewed_by_id is None
    url = _detail(row.pk)
    admin, actor = role_client(OrganizationRoles.ADMIN, Level.ADMIN)
    for client, reviewer, status in (
        (admin, actor, "approved"),
        (auth_client, user, "rejected"),
    ):
        result = _body(
            client.patch(url, {"review_status": status}, format="json"), 200
        )["result"]
        row.refresh_from_db()
        assert result["review_status"] == status
        assert (
            result["reviewed_at"]
            and row.reviewed_at
            and row.reviewed_by_id == reviewer.pk
        )
    before = row.reviewed_at
    _body(admin.patch(url, {"description": "Metadata edit"}, format="json"), 200)
    row.refresh_from_db()
    assert row.reviewed_by_id == user.pk and row.reviewed_at == before
    reset = _body(admin.patch(url, {"review_status": "pending"}, format="json"), 200)[
        "result"
    ]
    row.refresh_from_db()
    assert reset["reviewed_at"] is row.reviewed_at is row.reviewed_by_id is None


def test_no_organization_context():
    actor = User.objects.create_user(
        email="registry-orgless@futureagi.com", name="Orgless"
    )
    client = APIClient()
    client.force_authenticate(user=actor)
    for response in (
        client.get(LIST),
        client.post(LIST, KEY, format="json"),
        client.get(_detail(1)),
        client.patch(_detail(1), {"version": "2"}, format="json"),
        client.delete(_detail(1)),
    ):
        assert (
            _error(response, 400, "validation_error")["message"]
            == "Organization context is required"
        )


def test_unauthenticated_is_denied(api_client):
    assert api_client.get(LIST).status_code in {401, 403}
    assert api_client.post(LIST, KEY, format="json").status_code in {401, 403}


@pytest.mark.parametrize("mirror", [False, True], ids=["org", "mirror"])
def test_member_reads_only_public_manifest_and_probe(organization, role_client, mirror):
    member, _ = role_client(OrganizationRoles.MEMBER, Level.MEMBER)
    registered = {
        **KEY,
        "description": "Public description",
        "remotes": [
            {
                "type": "sse",
                "url": f"{REMOTE}?api_key={MARKER}",
                "headers": [
                    {"name": "Authorization", "isSecret": True, "value": MARKER}
                ],
            },
            {
                "type": "streamable-http",
                "url": f"https://user:{MARKER}@docs.example.test/alternate#{MARKER}",
            },
        ],
        "packages": [{"environmentVariables": [{"value": MARKER}]}],
        "_meta": {"internal": MARKER},
    }
    probe = {"ok": False, "tool_count": 2, "error": f"Probe failed: {MARKER}"}
    row = _seed(
        None if mirror else organization,
        KEY["name"],
        server_json=registered,
        probe=probe,
    )
    listing = member.get(LIST)
    detail = member.get(_detail(row.pk))
    [result] = _body(listing, 200)["results"]
    assert _body(detail, 200)["result"] == result
    assert MARKER.encode() not in listing.content
    assert MARKER.encode() not in detail.content
    assert result["remote_url"] == REMOTE
    assert result["server_json"] == {
        **KEY,
        "description": "Public description",
        "remotes": [
            {"type": "sse", "url": REMOTE},
            {"type": "streamable-http", "url": "https://docs.example.test/alternate"},
        ],
    }
    assert result["probe"] == {"ok": False, "tool_count": 2}
    row.refresh_from_db()
    assert row.server_json == registered and row.probe == probe


@pytest.mark.parametrize("suffix", [f"?api_key={MARKER}", f"#{MARKER}"])
def test_urls_cannot_store_query_parameters_or_fragments(
    auth_client, organization, suffix
):
    row = _seed(organization, "io.example/patch")
    payload = {"remote_url": REMOTE + suffix}
    for response in (
        auth_client.post(LIST, {**KEY, **payload}, format="json"),
        auth_client.patch(_detail(row.pk), payload, format="json"),
    ):
        assert "remote_url" in _error(response, 400, "validation_error")["details"]
        assert MARKER.encode() not in response.content
    row.refresh_from_db()
    assert row.server_json == {}
    assert (
        AgentccMCPRegistryEntry.objects.filter(organization=organization).count() == 1
    )


def test_patch_preserves_unsubmitted_manifest_fields(auth_client, organization):
    first = {"type": "streamable-http", "url": REMOTE, "headers": [{"name": "Accept"}]}
    second = {"type": "sse", "url": f"{REMOTE}/alternate"}
    manifest = {
        **KEY,
        "description": "Documents",
        "remotes": [first, second],
        "packages": [{"registryType": "npm", "identifier": "documents"}],
        "_meta": {"custom": {"value": 42}},
    }
    row = _seed(organization, KEY["name"], server_json=manifest)
    url = _detail(row.pk)
    _body(auth_client.patch(url, {"review_status": "pending"}, format="json"), 200)
    row.refresh_from_db()
    assert row.server_json == manifest

    update = {"description": "", "version": "2", "remote_url": f"{REMOTE}/new"}
    _body(auth_client.patch(url, update, format="json"), 200)
    row.refresh_from_db()
    expected = {
        **manifest,
        "version": "2",
        "remotes": [{**first, "url": update["remote_url"]}, second],
    }
    del expected["description"]
    assert row.server_json == expected

    result = _body(auth_client.patch(url, {"transport": "sse"}, format="json"), 200)
    row.refresh_from_db()
    expected["remotes"][0]["type"] = "sse"
    assert row.server_json == expected
    assert result["result"]["remote_url"] == update["remote_url"]


@pytest.mark.parametrize(
    ("field", "detail_key"),
    [("error_code", "error_code"), ("invalid field name", "unknown_fields")],
)
@pytest.mark.parametrize("method", ["post", "patch"])
def test_validation_keeps_request_keys_out_of_the_error_envelope(
    auth_client, organization, field, detail_key, method
):
    row = _seed(organization, "io.example/patch")
    if method == "post":
        response = auth_client.post(LIST, {**KEY, field: MARKER}, format="json")
    else:
        response = auth_client.patch(
            _detail(row.pk), {"description": "Documents", field: MARKER}, format="json"
        )
    error = _error(response, 400, "validation_error", "invalid")
    assert error["result"] == "Invalid MCP registry request."
    assert error["details"] == {detail_key: ["Unknown field."]}
    assert MARKER.encode() not in response.content


def test_validation_error_renders_unrepresentable_field_names():
    response = _validation_error({chr(0xD800): ["Unknown field."]})
    assert JSONRenderer().render(response.data).decode("utf-8")
    assert response.data["details"] == {"unknown_fields": ["Unknown field."]}


def test_sse_transport_round_trips_without_a_remote_url(auth_client):
    created = _create(auth_client, transport="sse")
    url = _detail(created["id"])
    assert created["transport"] == "sse" and created["remote_url"] == ""
    assert _body(auth_client.get(url), 200)["result"] == created
    for transport in ("streamable-http", "sse"):
        patched = _body(
            auth_client.patch(url, {"transport": transport}, format="json"), 200
        )["result"]
        assert patched["transport"] == transport and patched["remote_url"] == ""
        assert _body(auth_client.get(url), 200)["result"] == patched
    for remote_url in (REMOTE, ""):
        patched = _body(
            auth_client.patch(url, {"remote_url": remote_url}, format="json"), 200
        )["result"]
        assert patched["transport"] == "sse" and patched["remote_url"] == remote_url


@pytest.mark.parametrize("query", ["page=1.0&limit=1", "page=1&limit=1.0"])
def test_list_uses_the_validated_pagination_values(auth_client, organization, query):
    first = _seed(organization, "io.example/first")
    second = _seed(organization, "io.example/second")
    page = _body(auth_client.get(f"{LIST}?{query}"), 200)
    assert page["count"] == page["total_pages"] == 2
    assert page["current_page"] == 1
    assert [item["id"] for item in page["results"]] == [first.pk]
    next_page = _body(auth_client.get(page["next"]), 200)
    assert next_page["current_page"] == 2
    assert [item["id"] for item in next_page["results"]] == [second.pk]
