"""Public read-only dataset links: create, list, open, revoke and reissue.

Proves that a link opens only the chosen columns and live rows it was made for,
only while the workspace policy allows it, never for another workspace or
organization, that legacy links stay unresolvable and reissuable once, and that
the public token can read but never change anything.
"""

import uuid
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone

from accounts.models.audit_log import AuditAction, AuditLog
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.dataset_share import DatasetPublicLink, WorkspaceSharingPolicy
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.services import dataset_public_links
from model_hub.tests.dataset_collab_tenants import make_client, make_tenant
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.shared_link import SharedLink, SharedLinkAccess
from tracer.views.shared_link import SUPPORTED_SHARED_RESOURCE_TYPES

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]

LINKS = "/tracer/shared-links/"


@pytest.fixture(autouse=True)
def _fresh_cache():
    cache.clear()
    yield
    clear_workspace_context()


@pytest.fixture
def dataset(organization, workspace, user):
    return Dataset.no_workspace_objects.create(
        name="Shared examples",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )


@pytest.fixture
def member(organization, workspace):
    person = User.objects.create_user(
        email=f"member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="member-test-password",
        name="Workspace member",
        organization=organization,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=person,
        organization=organization,
        defaults={"level": Level.MEMBER, "role": "Member", "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=person,
        workspace=workspace,
        defaults={
            "level": Level.WORKSPACE_MEMBER,
            "role": "workspace_member",
            "organization_membership": membership,
            "is_active": True,
        },
    )
    return person


def add_table(dataset, *texts):
    """Live columns (question, then answer) and one row per text."""
    # Created in the other order, so the order must come from the dataset.
    answer, question = (
        Column.objects.create(
            name=name,
            dataset=dataset,
            data_type=data_type,
            source=SourceChoices.OTHERS.value,
        )
        for name, data_type in (
            ("answer", DataTypeChoices.JSON.value),
            ("question", DataTypeChoices.TEXT.value),
        )
    )
    dataset.column_order = [str(question.pk), str(answer.pk)]
    dataset.save(update_fields=["column_order"])
    rows = Row.objects.bulk_create(
        [Row(dataset=dataset, order=i) for i in range(len(texts))]
    )
    for row, text in zip(rows, texts, strict=True):
        for column, value in ((question, text), (answer, f'{{"say": "{text}!"}}')):
            Cell.objects.create(dataset=dataset, row=row, column=column, value=value)
    return question, answer, rows


def allow_public_links(workspace, on=True, max_days=30):
    WorkspaceSharingPolicy.objects.update_or_create(
        workspace=workspace,
        defaults={"public_links": on, "max_days": max_days},
    )


def _column_ids(dataset):
    if dataset.column_order:
        return [str(pk) for pk in dataset.column_order]
    return [
        str(pk)
        for pk in Column.no_workspace_objects.filter(
            dataset=dataset, deleted=False
        ).values_list("pk", flat=True)
    ]


def create_link(client, dataset, **options):
    body = {
        "resource_type": "dataset",
        "resource_id": str(dataset.pk),
        "access_type": "public",
        "expires_in_days": 7,
        "column_ids": _column_ids(dataset),
        "version": "latest",
        "include": {"rows": True, "experiments": False, "feedback": False},
        **options,
    }
    return client.post(LINKS, body, format="json")


def snapshot_of_state(dataset):
    return (
        list(SharedLink.no_workspace_objects.order_by("pk").values()),
        list(DatasetPublicLink.objects.order_by("pk").values()),
        list(SharedLinkAccess.no_workspace_objects.order_by("pk").values()),
        list(
            Row.no_workspace_objects.filter(dataset=dataset).order_by("pk").values()
        ),
        list(
            Cell.no_workspace_objects.filter(dataset=dataset).order_by("pk").values()
        ),
        list(Dataset.no_workspace_objects.filter(pk=dataset.pk).values()),
    )


def test_dataset_is_a_supported_shared_resource():
    assert "dataset" in SUPPORTED_SHARED_RESOURCE_TYPES


def test_link_opens_latest_rows_read_only_and_revokes(
    auth_client, api_client, dataset, workspace, user
):
    question, answer, rows = add_table(dataset, "Original")
    assert create_link(auth_client, dataset).status_code == 403  # policy off
    allow_public_links(workspace)
    created = create_link(auth_client, dataset)
    assert created.status_code == 201, created.content
    link = created.json()["result"]
    assert link["resource_type"] == "dataset"
    assert link["version"] == "latest"
    assert link["state"] == "active"
    assert link["opens"] is True
    assert link["url_path"] == f"/shared/{link['token']}"
    assert link["column_names"] == ["question", "answer"]
    stored = SharedLink.no_workspace_objects.get(pk=link["id"])
    assert stored.workspace_id == workspace.pk
    assert stored.organization_id == workspace.organization_id
    assert stored.access_type == "public"
    assert DatasetPublicLink.objects.filter(link_id=stored.pk, dataset=dataset).exists()
    assert AuditLog.no_workspace_objects.filter(
        action=AuditAction.DATASET_PUBLIC_LINK_CREATED, target_id=dataset.pk
    ).exists()

    Cell.objects.filter(row=rows[0], column=question).update(value="Revised")
    public_url = f"/tracer/shared/{link['token']}/"
    response = api_client.get(public_url)
    assert response.status_code == 200, response.content
    assert response["Cache-Control"] == "private, no-store"
    body = response.json()
    assert body["resource_type"] == "dataset"
    assert body["access_type"] == "public"
    data = body["data"]
    assert data["columns"] == [
        {"id": str(question.pk), "name": "question", "data_type": "text"},
        {"id": str(answer.pk), "name": "answer", "data_type": "json"},
    ]
    assert data["rows"]["items"][0]["values"] == {
        str(question.pk): "Revised",
        str(answer.pk): '{"say": "Original!"}',
    }
    assert data["rows"]["total"] == 1
    assert data["shared_by"] == {"name": user.name}
    assert "experiments" not in data
    assert "feedback" not in data

    listed = auth_client.get(
        LINKS, {"resource_type": "dataset", "resource_id": str(dataset.pk)}
    )
    assert listed.status_code == 200
    assert [row["id"] for row in listed.json()["result"]] == [link["id"]]
    assert listed.json()["result"][0]["views"] == 1

    revoked = auth_client.delete(f"{LINKS}{link['id']}/")
    assert revoked.status_code == 200, revoked.content
    assert api_client.get(public_url).status_code == 404
    listed_after = auth_client.get(
        LINKS, {"resource_type": "dataset", "resource_id": str(dataset.pk)}
    ).json()["result"]
    assert listed_after[0]["state"] == "revoked"
    assert listed_after[0]["opens"] is False
    assert listed_after[0]["revoked_at"] is not None


def test_public_token_can_read_but_never_change_anything(
    auth_client, api_client, dataset, workspace
):
    add_table(dataset, "Original")
    allow_public_links(workspace)
    link = create_link(auth_client, dataset).json()["result"]
    public_url = f"/tracer/shared/{link['token']}/"
    assert api_client.get(public_url).status_code == 200
    before = snapshot_of_state(dataset)
    # The resolver only answers GET.
    for method in ("post", "put", "patch", "delete"):
        assert (
            getattr(api_client, method)(
                public_url, {"name": "changed"}, format="json"
            ).status_code
            == 405
        )
    # Without an account the token gives no way into the management API,
    # whether the token is sent as a path, a parameter or a header.
    for call in (
        lambda: api_client.get(LINKS),
        lambda: api_client.get(LINKS, {"token": link["token"]}),
        lambda: api_client.get(f"{LINKS}{link['id']}/"),
        lambda: api_client.delete(f"{LINKS}{link['id']}/"),
        lambda: api_client.patch(
            f"{LINKS}{link['id']}/", {"is_active": True}, format="json"
        ),
        lambda: api_client.post(
            f"{LINKS}{link['id']}/access/",
            {"emails": ["x@example.test"]},
            format="json",
        ),
        lambda: create_link(api_client, dataset),
        lambda: api_client.get(
            f"/model-hub/datasets/{dataset.pk}/access/",
            HTTP_AUTHORIZATION=f"Bearer {link['token']}",
        ),
    ):
        assert call().status_code in (401, 403)
    after = snapshot_of_state(dataset)
    assert after == before


def test_members_cannot_create_revoke_or_read_dataset_tokens(
    auth_client, api_client, dataset, workspace, member
):
    add_table(dataset, "Original")
    allow_public_links(workspace)
    link = create_link(auth_client, dataset).json()["result"]
    auth_client.force_authenticate(user=member)
    listing = auth_client.get(
        LINKS, {"resource_type": "dataset", "resource_id": str(dataset.pk)}
    )
    assert listing.status_code == 200
    assert listing.json()["result"] == []
    # The generic list and detail never carry another user's dataset link to a member.
    generic = auth_client.get(LINKS).json()["result"]
    assert link["id"] not in {row["id"] for row in generic}
    assert link["token"] not in str(generic)
    assert auth_client.get(f"{LINKS}{link['id']}/").status_code == 404
    assert create_link(auth_client, dataset).status_code == 403
    assert auth_client.delete(f"{LINKS}{link['id']}/").status_code == 404
    assert SharedLink.no_workspace_objects.get(pk=link["id"]).is_active is True
    assert api_client.get(f"/tracer/shared/{link['token']}/").status_code == 200


def test_creator_demoted_from_workspace_admin_can_still_list_and_revoke_own_link(
    auth_client, api_client, dataset, organization, workspace
):
    add_table(dataset, "Original")
    allow_public_links(workspace)
    creator = User.objects.create_user(
        email=f"creator-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="creator-test-password",
        name="Former Admin",
        organization=organization,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=creator,
        organization=organization,
        defaults={"level": Level.MEMBER, "role": "Member", "is_active": True},
    )
    ws_membership, _ = WorkspaceMembership.no_workspace_objects.update_or_create(
        user=creator,
        workspace=workspace,
        defaults={
            "level": Level.WORKSPACE_ADMIN,
            "role": "workspace_admin",
            "organization_membership": org_membership,
            "is_active": True,
        },
    )
    auth_client.force_authenticate(user=creator)
    created = create_link(auth_client, dataset)
    assert created.status_code == 201, created.content
    link = created.json()["result"]

    # Demote creator to a regular workspace member.
    ws_membership.level = Level.WORKSPACE_MEMBER
    ws_membership.role = "workspace_member"
    ws_membership.save(update_fields=["level", "role"])

    # Creator can still inspect and revoke their own link, though they can no
    # longer create a new public link.
    listed = auth_client.get(
        LINKS, {"resource_type": "dataset", "resource_id": str(dataset.pk)}
    )
    assert listed.status_code == 200
    assert [row["id"] for row in listed.json()["result"]] == [link["id"]]
    assert auth_client.get(f"{LINKS}{link['id']}/").status_code == 200
    assert create_link(auth_client, dataset).status_code == 403

    revoked = auth_client.delete(f"{LINKS}{link['id']}/")
    assert revoked.status_code == 200, revoked.content
    assert SharedLink.no_workspace_objects.get(pk=link["id"]).is_active is False
    assert api_client.get(f"/tracer/shared/{link['token']}/").status_code == 404


def test_open_follows_the_live_policy_and_its_lifetime(
    auth_client, api_client, dataset, workspace
):
    add_table(dataset, "Original")
    allow_public_links(workspace)
    link = create_link(auth_client, dataset).json()["result"]
    url = f"/tracer/shared/{link['token']}/"
    allow_public_links(workspace, on=False)
    assert api_client.get(url).status_code == 404
    allow_public_links(workspace, on=True, max_days=1)
    assert api_client.get(url).status_code == 200
    SharedLink.no_workspace_objects.filter(pk=link["id"]).update(
        created_at=timezone.now() - timedelta(days=2)
    )
    expired = api_client.get(url)
    assert expired.status_code == 410
    assert "expired" in expired.content.decode().lower()
    allow_public_links(workspace, on=True, max_days=1)
    assert create_link(auth_client, dataset, expires_in_days=7).status_code == 400


def test_other_workspace_and_other_organization_are_refused(
    auth_client, dataset, workspace, user
):
    add_table(dataset, "Original")
    allow_public_links(workspace)
    link = create_link(auth_client, dataset).json()["result"]

    # Another workspace of the same organization does not hold the dataset.
    other = Workspace.no_workspace_objects.create(
        name="Unrelated", organization=workspace.organization, created_by=user
    )
    allow_public_links(other)
    auth_client.set_workspace(other)
    assert create_link(auth_client, dataset).status_code == 404
    assert auth_client.delete(f"{LINKS}{link['id']}/").status_code == 404
    other_ws_list = auth_client.get(
        LINKS, {"resource_type": "dataset", "resource_id": str(dataset.pk)}
    )
    assert other_ws_list.status_code == 200
    assert other_ws_list.json()["result"] == []

    # An owner of another organization cannot share, list or revoke it.
    foreign = make_tenant("foreign")
    allow_public_links(foreign["workspace"])
    client = make_client(foreign)
    assert create_link(client, dataset).status_code == 404
    foreign_list = client.get(
        LINKS, {"resource_type": "dataset", "resource_id": str(dataset.pk)}
    )
    assert foreign_list.status_code == 200
    assert foreign_list.json()["result"] == []
    assert client.delete(f"{LINKS}{link['id']}/").status_code == 404
    assert SharedLink.no_workspace_objects.filter(resource_type="dataset").count() == 1
    assert SharedLink.no_workspace_objects.get(pk=link["id"]).is_active is True


def test_a_link_never_opens_a_dataset_outside_its_tenant(
    auth_client, api_client, dataset, workspace, user
):
    add_table(dataset, "Original")
    allow_public_links(workspace)
    link = create_link(auth_client, dataset).json()["result"]
    url = f"/tracer/shared/{link['token']}/"
    foreign = make_tenant("moved")
    # A link row pointed at another organization's dataset opens nothing.
    DatasetPublicLink.objects.filter(link_id=link["id"]).update(
        dataset=foreign["dataset"]
    )
    SharedLink.no_workspace_objects.filter(pk=link["id"]).update(
        resource_id=str(foreign["dataset"].pk)
    )
    assert api_client.get(url).status_code == 404
    DatasetPublicLink.objects.filter(link_id=link["id"]).update(dataset=dataset)
    SharedLink.no_workspace_objects.filter(pk=link["id"]).update(
        resource_id=str(dataset.pk)
    )
    assert api_client.get(url).status_code == 200
    # A dataset moved to another workspace is no longer served by this link.
    other = Workspace.no_workspace_objects.create(
        name="Elsewhere", organization=workspace.organization, created_by=user
    )
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(workspace=other)
    assert api_client.get(url).status_code == 404
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(workspace=workspace)
    assert api_client.get(url).status_code == 200
    # A deleted dataset is never served.
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(deleted=True)
    assert api_client.get(url).status_code == 404


@pytest.mark.parametrize(
    "method, action",
    [("patch", "options"), ("put", "options"), ("post", "add"), ("delete", "remove")],
)
def test_dataset_link_changes_are_refused_without_side_effects(
    auth_client, dataset, workspace, user, member, method, action
):
    add_table(dataset, "Original")
    allow_public_links(workspace)
    link_id = create_link(auth_client, dataset).json()["result"]["id"]
    access = SharedLinkAccess.no_workspace_objects.create(
        shared_link_id=link_id, email=member.email, user=member, granted_by=user
    )
    before = snapshot_of_state(dataset)
    url = f"{LINKS}{link_id}/"
    body = {"is_active": False, "access_type": "restricted"}
    if action == "add":
        url += "access/"
        body = {"emails": ["another@example.test"]}
    elif action == "remove":
        url += f"access/{access.pk}/"
        body = {}
    refused = getattr(auth_client, method)(url, body, format="json")
    assert refused.status_code == 400
    assert refused.json()["status"] is False
    assert "can't be changed" in refused.content.decode()
    assert snapshot_of_state(dataset) == before


@pytest.mark.parametrize(
    "options",
    [
        {"version": "frozen"},
        {"version": "moving"},
        {"expires_in_days": 0},
        {"expires_in_days": 31},
        {"column_ids": []},
        {"include": {"rows": False}},
        {"include": {"rows": True, "experiments": True}},
        {"include": {"rows": True, "feedback": True}},
        {"access_type": "restricted"},
        {"expires_at": None},
        {"resource_id": "not-a-uuid"},
    ],
)
def test_invalid_link_requests_create_nothing(auth_client, dataset, workspace, options):
    add_table(dataset, "Original")
    allow_public_links(workspace)
    response = create_link(auth_client, dataset, **options)
    assert response.status_code == 400
    assert response.json()["status"] is False
    assert SharedLink.no_workspace_objects.count() == 0
    assert DatasetPublicLink.objects.count() == 0


def test_legacy_public_link_is_listed_and_reissued_once(
    auth_client, api_client, dataset, workspace, user
):
    add_table(dataset, "Original")
    allow_public_links(workspace)
    legacy = SharedLink.no_workspace_objects.create(
        resource_type="dataset",
        resource_id=str(dataset.pk),
        access_type="public",
        organization=workspace.organization,
        workspace=workspace,
        created_by=user,
    )
    assert api_client.get(f"/tracer/shared/{legacy.token}/").status_code == 404
    listed = auth_client.get(
        LINKS, {"resource_type": "dataset", "resource_id": str(dataset.pk)}
    ).json()["result"]
    assert len(listed) == 1
    assert listed[0]["id"] == str(legacy.pk)
    assert listed[0]["legacy"] is True
    assert listed[0]["reissuable"] is True
    assert listed[0]["opens"] is False
    assert listed[0]["url_path"] == ""

    reissued = auth_client.post(f"{LINKS}{legacy.pk}/reissue/", {}, format="json")
    assert reissued.status_code == 201, reissued.content
    new = reissued.json()["result"]
    assert new["version"] == "latest"
    assert new.get("legacy") is None
    assert new["opens"] is True
    legacy.refresh_from_db()
    assert legacy.is_active is False
    assert legacy.revoked_at is not None
    assert api_client.get(f"/tracer/shared/{new['token']}/").status_code == 200
    again = auth_client.post(f"{LINKS}{legacy.pk}/reissue/", {}, format="json")
    assert again.status_code == 409
    not_legacy = auth_client.post(f"{LINKS}{new['id']}/reissue/", {}, format="json")
    assert not_legacy.status_code == 400

    listed_after = {
        row["id"]: row
        for row in auth_client.get(
            LINKS, {"resource_type": "dataset", "resource_id": str(dataset.pk)}
        ).json()["result"]
    }
    assert listed_after[str(legacy.pk)]["legacy"] is True
    assert listed_after[str(legacy.pk)]["reissuable"] is False
    assert listed_after[str(legacy.pk)]["opens"] is False
    assert listed_after[str(legacy.pk)]["state"] == "revoked"


def test_legacy_link_does_not_block_creating_a_new_public_link(
    auth_client, api_client, dataset, workspace, user
):
    add_table(dataset, "Original")
    allow_public_links(workspace)
    legacy = SharedLink.no_workspace_objects.create(
        resource_type="dataset",
        resource_id=str(dataset.pk),
        access_type="public",
        organization=workspace.organization,
        workspace=workspace,
        created_by=user,
    )
    assert api_client.get(f"/tracer/shared/{legacy.token}/").status_code == 404

    created = create_link(auth_client, dataset)
    assert created.status_code == 201, created.content
    duplicate = create_link(auth_client, dataset)
    assert duplicate.status_code == 409


def test_a_concurrent_reissue_is_refused_under_the_link_lock(
    auth_client, dataset, workspace, user, monkeypatch
):
    add_table(dataset, "Original")
    allow_public_links(workspace)
    legacy = SharedLink.no_workspace_objects.create(
        resource_type="dataset",
        resource_id=str(dataset.pk),
        access_type="public",
        organization=workspace.organization,
        workspace=workspace,
        created_by=user,
    )
    real_policy_view = dataset_public_links.sharing.policy_view

    def policy_view_after_another_reissue(request, ws):
        # Another request turns the legacy link off after this one checked it.
        SharedLink.no_workspace_objects.filter(pk=legacy.pk).update(is_active=False)
        return real_policy_view(request, ws)

    monkeypatch.setattr(
        dataset_public_links.sharing, "policy_view", policy_view_after_another_reissue
    )
    links_before = SharedLink.no_workspace_objects.count()
    response = auth_client.post(f"{LINKS}{legacy.pk}/reissue/", {}, format="json")
    assert response.status_code == 409, response.content
    assert SharedLink.no_workspace_objects.count() == links_before
    assert not DatasetPublicLink.objects.filter(dataset=dataset).exists()


def test_a_dataset_link_that_is_not_public_never_opens(
    auth_client, api_client, dataset, workspace
):
    add_table(dataset, "Original")
    allow_public_links(workspace)
    link = create_link(auth_client, dataset).json()["result"]
    url = f"/tracer/shared/{link['token']}/"
    assert api_client.get(url).status_code == 200
    SharedLink.no_workspace_objects.filter(pk=link["id"]).update(
        access_type="restricted"
    )
    assert api_client.get(url).status_code == 404


def test_stored_feedback_authors_are_relabelled_without_renumbering():
    data = {
        "feedback": {
            "by_row": {
                "a": [{"by": "Reviewer 2"}, {"by": "Alice Example"}],
                "b": [{"by": "Alice Example"}, {"by": None}],
            }
        }
    }
    result = dataset_public_links._pseudonymize(data)
    labels = [e["by"] for rows in result["feedback"]["by_row"].values() for e in rows]
    assert labels == ["Reviewer 2", "Reviewer 1", "Reviewer 1", None]


def test_live_table_opens_chosen_columns_in_order_and_skips_archived_rows(
    auth_client, api_client, dataset, workspace
):
    question, answer, rows = add_table(dataset, "Alpha", "Customer data", "Beta")
    Row.objects.filter(pk=rows[1].pk).update(metadata={"status": "archived"})
    allow_public_links(workspace)
    created = create_link(auth_client, dataset)
    assert created.status_code == 201, created.content
    url = f"/tracer/shared/{created.json()['result']['token']}/"
    response = api_client.get(url)
    assert response.status_code == 200, response.content
    data = response.json()["data"]
    assert data["columns"] == [
        {"id": str(question.pk), "name": "question", "data_type": "text"},
        {"id": str(answer.pk), "name": "answer", "data_type": "json"},
    ]
    assert [(row["n"], row["values"]) for row in data["rows"]["items"]] == [
        (
            1,
            {
                str(question.pk): "Alpha",
                str(answer.pk): '{"say": "Alpha!"}',
            },
        ),
        (3, {str(question.pk): "Beta", str(answer.pk): '{"say": "Beta!"}'}),
    ]
    assert data["rows"]["total"] == 2
    assert b"Customer data" not in response.content

    # Search reads the shown cell values only, never column ids or archived rows.
    def found(text):
        return api_client.get(url, {"search": text}).json()["data"]["rows"]["total"]

    assert found("alpha") == 1
    assert found("beta") == 1
    assert found("Customer data") == 0
    assert found(str(question.pk)) == 0


def test_dev_record_without_column_ids_counts_as_legacy_and_reissue_refuses_duplicate(
    auth_client, api_client, dataset, workspace, user
):
    add_table(dataset, "Original")
    allow_public_links(workspace)
    dev_legacy = SharedLink.no_workspace_objects.create(
        resource_type="dataset",
        resource_id=str(dataset.pk),
        access_type="public",
        organization=workspace.organization,
        workspace=workspace,
        created_by=user,
    )
    DatasetPublicLink.objects.create(
        link_id=dev_legacy.pk,
        dataset=dataset,
        payload={
            "version": "latest",
            "include": {"rows": True, "experiments": False, "feedback": False},
            "expires_in_days": 7,
        },
    )
    # Dev-style record without column_ids never opens and shows as legacy/reissuable.
    assert api_client.get(f"/tracer/shared/{dev_legacy.token}/").status_code == 404
    listed = auth_client.get(
        LINKS, {"resource_type": "dataset", "resource_id": str(dataset.pk)}
    ).json()["result"]
    row = next(item for item in listed if item["id"] == str(dev_legacy.pk))
    assert row["legacy"] is True
    assert row["opens"] is False
    assert row["reissuable"] is True

    # Does not block creating a current link, and once a current link exists,
    # reissuing the legacy link is refused with 409 (preventing two open links).
    created = create_link(auth_client, dataset)
    assert created.status_code == 201, created.content
    conflict = auth_client.post(f"{LINKS}{dev_legacy.pk}/reissue/", {}, format="json")
    assert conflict.status_code == 409, conflict.content

    # After turning off the current link, reissuing the dev-style legacy link succeeds.
    current_id = created.json()["result"]["id"]
    SharedLink.no_workspace_objects.filter(pk=current_id).update(is_active=False)
    reissued = auth_client.post(f"{LINKS}{dev_legacy.pk}/reissue/", {}, format="json")
    assert reissued.status_code == 201, reissued.content
    assert reissued.json()["result"]["opens"] is True
