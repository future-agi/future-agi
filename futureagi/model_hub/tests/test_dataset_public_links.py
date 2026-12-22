"""Public read-only dataset links: create, list, open, revoke and reissue.

Proves that a link opens only the rows it was made for, only while the
workspace policy allows it, never for another workspace or organization, and
that the public token can read but never change anything.
"""

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models.audit_log import AuditAction, AuditLog
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.choices import (
    AnnotationTypeChoices,
    DataTypeChoices,
    SourceChoices,
)
from model_hub.models.dataset_share import DatasetPublicLink, WorkspaceSharingPolicy
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.score import Score
from model_hub.services import dataset_public_links
from model_hub.tests.dataset_collab_tenants import make_client, make_tenant
from tfc.constants.levels import Level
from tracer.models.shared_link import SharedLink, SharedLinkAccess
from tracer.views.shared_link import SUPPORTED_SHARED_RESOURCE_TYPES

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]

LINKS = "/tracer/shared-links/"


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


def save_version(dataset, user, text):
    version = DatasetVersion.no_workspace_objects.create(
        dataset=dataset,
        organization=dataset.organization,
        workspace=dataset.workspace,
        created_by=user,
    )
    DatasetVersionItem.no_workspace_objects.create(
        dataset_version=version,
        input={"question": text},
        expected="Answer",
    )
    return str(version.pk)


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


def save_from_the_app(client, dataset, base, *operations):
    """Save a version the way the product does, through the versions endpoint."""
    response = client.post(
        f"/model-hub/datasets/{dataset.pk}/versions/",
        {
            "base_version_id": base,
            "description": "Saved in the app",
            "operations": operations,
        },
        format="json",
    )
    assert response.status_code == 201, response.content
    return response.json()["result"]["version"]["id"]


def allow_public_links(workspace, on=True, max_days=30):
    WorkspaceSharingPolicy.objects.update_or_create(
        workspace=workspace,
        defaults={"public_links": on, "max_days": max_days},
    )


def create_link(client, dataset, mode="frozen", **options):
    return client.post(
        LINKS,
        {
            "resource_type": "dataset",
            "resource_id": str(dataset.pk),
            "access_type": "public",
            "expires_in_days": 7,
            "version": mode,
            "include": {"rows": True, "experiments": False, "feedback": False},
            **options,
        },
        format="json",
    )


def snapshot_of_state(dataset):
    return (
        list(SharedLink.no_workspace_objects.order_by("pk").values()),
        list(DatasetPublicLink.objects.order_by("pk").values()),
        list(SharedLinkAccess.no_workspace_objects.order_by("pk").values()),
        list(
            DatasetVersionItem.no_workspace_objects.filter(
                dataset_version__dataset=dataset
            )
            .order_by("pk")
            .values()
        ),
        list(Dataset.no_workspace_objects.filter(pk=dataset.pk).values()),
    )


def test_dataset_is_a_supported_shared_resource():
    assert "dataset" in SUPPORTED_SHARED_RESOURCE_TYPES


@pytest.mark.parametrize(
    "mode, expected", [("frozen", "Original"), ("latest", "Revised")]
)
def test_link_opens_its_version_read_only_and_revokes(
    auth_client, api_client, dataset, workspace, user, mode, expected
):
    first = save_version(dataset, user, "Original")
    assert create_link(auth_client, dataset).status_code == 403  # policy off
    allow_public_links(workspace)
    created = create_link(auth_client, dataset, mode)
    assert created.status_code == 201, created.content
    link = created.json()["result"]
    assert link["resource_type"] == "dataset"
    assert link["version"] == mode
    assert link["version_id"] == first
    assert link["version_number"] == 1
    assert link["state"] == "active"
    assert link["opens"] is True
    assert link["url_path"] == f"/shared/{link['token']}"
    assert link["created_by"] == {"id": str(user.pk), "name": user.name}
    stored = SharedLink.no_workspace_objects.get(pk=link["id"])
    assert stored.workspace_id == workspace.pk
    assert stored.organization_id == workspace.organization_id
    assert stored.access_type == "public"
    assert DatasetPublicLink.objects.filter(link_id=stored.pk, dataset=dataset).exists()
    assert AuditLog.no_workspace_objects.filter(
        action=AuditAction.DATASET_SHARE_LINK_CREATED, target_id=dataset.pk
    ).exists()

    second = save_version(dataset, user, "Revised")
    public_url = f"/tracer/shared/{link['token']}/"
    response = api_client.get(public_url)
    assert response.status_code == 200, response.content
    assert response["Cache-Control"] == "no-store"
    body = response.json()
    assert body["resource_type"] == "dataset"
    assert body["resource_id"] == str(dataset.pk)
    assert body["access_type"] == "public"
    data = body["data"]
    assert data["version"]["id"] == (first if mode == "frozen" else second)
    assert data["rows"]["items"][0]["values"] == {
        "question": expected,
        "expected": "Answer",
    }
    assert data["rows"]["total"] == 1
    assert data["shared_by"] == {"id": str(user.pk), "name": user.name}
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
    assert revoked.json()["result"]["state"] == "revoked"
    assert api_client.get(public_url).status_code == 404
    assert "snapshot" not in DatasetPublicLink.objects.get(link_id=link["id"]).payload


def test_public_token_can_read_but_never_change_anything(
    auth_client, api_client, dataset, workspace, user
):
    save_version(dataset, user, "Original")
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
    auth_client, api_client, dataset, workspace, user, member
):
    save_version(dataset, user, "Original")
    allow_public_links(workspace)
    link = create_link(auth_client, dataset).json()["result"]
    auth_client.force_authenticate(user=member)
    listing = auth_client.get(
        LINKS, {"resource_type": "dataset", "resource_id": str(dataset.pk)}
    )
    assert listing.status_code == 200
    rows = listing.json()["result"]
    assert [row["id"] for row in rows] == [link["id"]]
    assert "token" not in rows[0]
    assert "url_path" not in rows[0]
    # The generic list and detail never carry a dataset link to a member.
    generic = auth_client.get(LINKS).json()["result"]
    assert link["id"] not in {row["id"] for row in generic}
    assert link["token"] not in str(generic)
    assert auth_client.get(f"{LINKS}{link['id']}/").status_code == 404
    assert create_link(auth_client, dataset).status_code == 403
    assert auth_client.delete(f"{LINKS}{link['id']}/").status_code == 404
    assert SharedLink.no_workspace_objects.get(pk=link["id"]).is_active is True
    assert api_client.get(f"/tracer/shared/{link['token']}/").status_code == 200


def test_open_follows_the_live_policy_and_its_lifetime(
    auth_client, api_client, dataset, workspace, user
):
    save_version(dataset, user, "Original")
    allow_public_links(workspace)
    link = create_link(auth_client, dataset).json()["result"]
    url = f"/tracer/shared/{link['token']}/"
    allow_public_links(workspace, on=False)
    assert api_client.get(url).status_code == 403
    allow_public_links(workspace, on=True, max_days=1)
    assert api_client.get(url).status_code == 200
    SharedLink.no_workspace_objects.filter(pk=link["id"]).update(
        created_at=timezone.now() - timedelta(days=2)
    )
    expired = api_client.get(url)
    assert expired.status_code == 410
    assert expired.json()["error"] == "This link has expired."
    allow_public_links(workspace, on=True, max_days=1)
    assert create_link(auth_client, dataset, expires_in_days=7).status_code == 400


def test_other_workspace_and_other_organization_are_refused(
    auth_client, api_client, dataset, workspace, user
):
    save_version(dataset, user, "Original")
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
    assert (
        auth_client.get(
            LINKS, {"resource_type": "dataset", "resource_id": str(dataset.pk)}
        ).status_code
        == 404
    )

    # An owner of another organization cannot share, list or revoke it.
    foreign = make_tenant("foreign")
    allow_public_links(foreign["workspace"])
    client = make_client(foreign)
    assert create_link(client, dataset).status_code == 404
    assert (
        client.get(
            LINKS, {"resource_type": "dataset", "resource_id": str(dataset.pk)}
        ).status_code
        == 404
    )
    assert client.delete(f"{LINKS}{link['id']}/").status_code == 404
    assert SharedLink.no_workspace_objects.filter(resource_type="dataset").count() == 1
    assert SharedLink.no_workspace_objects.get(pk=link["id"]).is_active is True


def test_a_link_never_opens_a_dataset_outside_its_tenant(
    auth_client, api_client, dataset, workspace, user
):
    save_version(dataset, user, "Original")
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
    # A deleted dataset or a deleted saved version is never served.
    DatasetVersion.no_workspace_objects.filter(dataset=dataset).update(deleted=True)
    assert api_client.get(url).status_code == 404
    DatasetVersion.no_workspace_objects.filter(dataset=dataset).update(deleted=False)
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(deleted=True)
    assert api_client.get(url).status_code == 404


@pytest.mark.parametrize(
    "method, action",
    [("patch", "options"), ("put", "options"), ("post", "add"), ("delete", "remove")],
)
def test_dataset_link_changes_are_refused_without_side_effects(
    auth_client, dataset, workspace, user, member, method, action
):
    save_version(dataset, user, "Original")
    allow_public_links(workspace)
    link_id = create_link(auth_client, dataset).json()["result"]["id"]
    access = SharedLinkAccess.no_workspace_objects.create(
        shared_link_id=link_id, email=member.email, user=member, granted_by=user
    )
    before = snapshot_of_state(dataset)
    url = f"{LINKS}{link_id}/"
    body = {"is_active": False, "access_type": "restricted"}
    message = "Create a new dataset link to change its options."
    if action == "add":
        url += "access/"
        body = {"emails": ["another@example.test"]}
    elif action == "remove":
        url += f"access/{access.pk}/"
        body = {}
    if action != "options":
        message = "Dataset links use the workspace sharing policy."
    refused = getattr(auth_client, method)(url, body, format="json")
    assert refused.status_code == 400
    assert refused.json() == {"status": False, "error": message, "result": message}
    assert snapshot_of_state(dataset) == before


@pytest.mark.parametrize(
    "options",
    [
        {"version": "moving"},
        {"expires_in_days": 0},
        {"expires_in_days": 31},
        {"include": {"rows": False}},
        {"include": {"rows": True, "experiments": True}},
        {"access_type": "restricted"},
        {"expires_at": None},
        {"resource_id": "not-a-uuid"},
    ],
)
def test_invalid_link_requests_create_nothing(
    auth_client, dataset, workspace, user, options
):
    save_version(dataset, user, "Original")
    allow_public_links(workspace)
    response = create_link(auth_client, dataset, **options)
    assert response.status_code == 400
    assert response.json()["status"] is False
    assert SharedLink.no_workspace_objects.count() == 0
    assert DatasetPublicLink.objects.count() == 0


def test_a_dataset_needs_a_saved_version_to_be_shared(auth_client, dataset, workspace):
    allow_public_links(workspace)
    response = create_link(auth_client, dataset)
    assert response.status_code == 400
    assert response.json()["error"] == "Save a version before sharing this dataset."
    assert SharedLink.no_workspace_objects.count() == 0


def test_a_capture_version_is_never_shared(
    auth_client, api_client, dataset, workspace, user
):
    saved = save_version(dataset, user, "Saved")
    capture = DatasetVersion.no_workspace_objects.create(
        dataset=dataset,
        organization=dataset.organization,
        workspace=dataset.workspace,
        created_by=user,
        metadata={"capture": {"run": "x"}},
    )
    DatasetVersionItem.no_workspace_objects.create(
        dataset_version=capture, input={"question": "Live"}, expected="Answer"
    )
    allow_public_links(workspace)
    link = create_link(auth_client, dataset, "latest").json()["result"]
    assert link["version_id"] == saved
    data = api_client.get(f"/tracer/shared/{link['token']}/").json()["data"]
    assert data["version"]["id"] == saved
    assert data["rows"]["items"][0]["values"]["question"] == "Saved"


def test_legacy_public_link_is_listed_and_reissued_once(
    auth_client, api_client, dataset, workspace, user
):
    save_version(dataset, user, "Original")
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
    assert [(row["id"], row.get("legacy")) for row in listed] == [
        (str(legacy.pk), True)
    ]
    reissued = auth_client.post(f"{LINKS}{legacy.pk}/reissue/", {}, format="json")
    assert reissued.status_code == 201, reissued.content
    new = reissued.json()["result"]
    assert new["version"] == "frozen"
    legacy.refresh_from_db()
    assert legacy.is_active is False
    assert api_client.get(f"/tracer/shared/{new['token']}/").status_code == 200
    again = auth_client.post(f"{LINKS}{legacy.pk}/reissue/", {}, format="json")
    assert again.status_code == 409
    not_dataset = auth_client.post(f"{LINKS}{new['id']}/reissue/", {}, format="json")
    assert not_dataset.status_code == 400


def test_a_concurrent_reissue_is_refused_under_the_link_lock(
    auth_client, dataset, workspace, user, monkeypatch
):
    save_version(dataset, user, "Original")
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
    auth_client, api_client, dataset, workspace, user
):
    save_version(dataset, user, "Original")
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


@pytest.mark.parametrize("mode", ["frozen", "latest"])
def test_a_version_saved_in_the_app_opens_with_its_real_columns_and_values(
    auth_client, api_client, dataset, workspace, mode
):
    question, answer, rows = add_table(dataset, "Alpha", "Beta")
    version = save_from_the_app(
        auth_client,
        dataset,
        None,
        {
            "op": "update_cell",
            "row_id": str(rows[0].pk),
            "column_id": str(question.pk),
            "value": "Alpha edited",
        },
    )
    allow_public_links(workspace)
    created = create_link(auth_client, dataset, mode)
    assert created.status_code == 201, created.content
    # A later rename is not part of the saved version.
    Column.objects.filter(pk=question.pk).update(name="renamed")
    url = f"/tracer/shared/{created.json()['result']['token']}/"
    data = api_client.get(url).json()["data"]
    assert data["version"]["id"] == version
    assert data["columns"] == [
        {"id": str(question.pk), "name": "question", "data_type": "text"},
        {"id": str(answer.pk), "name": "answer", "data_type": "json"},
    ]
    assert [(row["n"], row["values"]) for row in data["rows"]["items"]] == [
        (
            1,
            {
                str(question.pk): "Alpha edited",
                str(answer.pk): '{"say": "Alpha!"}',
            },
        ),
        (2, {str(question.pk): "Beta", str(answer.pk): '{"say": "Beta!"}'}),
    ]
    assert data["rows"]["total"] == 2

    # Search reads the cells, never the column ids that key them.
    def found(text):
        return api_client.get(url, {"search": text}).json()["data"]["rows"]["total"]

    assert found("alpha EDITED") == 1
    assert found("beta") == 1
    assert found(str(question.pk)) == 0


@pytest.mark.parametrize("mode", ["frozen", "latest"])
def test_archived_rows_and_their_feedback_are_never_published(
    auth_client, api_client, dataset, workspace, organization, user, mode
):
    question, _, rows = add_table(dataset, "First", "Customer data", "Third")
    save_from_the_app(
        auth_client,
        dataset,
        None,
        {
            "op": "set_status",
            "row_ids": [str(rows[1].pk)],
            "status": "archived",
            "reason": "Holds customer data",
        },
    )
    label = AnnotationsLabels.objects.create(
        name="Quality",
        type=AnnotationTypeChoices.TEXT.value,
        organization=organization,
        workspace=workspace,
    )
    for row, note in ((rows[0], "Good"), (rows[1], "Private note")):
        Score.no_workspace_objects.create(
            source_type="dataset_row",
            dataset_row=row,
            label=label,
            annotator=user,
            value={"text": note},
            notes=note,
            score_source="human",
            organization=organization,
            workspace=workspace,
        )
    allow_public_links(workspace)
    created = create_link(
        auth_client,
        dataset,
        mode,
        include={"rows": True, "experiments": False, "feedback": True},
    )
    assert created.status_code == 201, created.content
    link = created.json()["result"]
    response = api_client.get(f"/tracer/shared/{link['token']}/")
    data = response.json()["data"]
    assert [
        (row["n"], row["values"][str(question.pk)]) for row in data["rows"]["items"]
    ] == [(1, "First"), (2, "Third")]
    assert data["rows"]["total"] == 2
    shown = data["rows"]["items"][0]["row_id"]
    assert {
        row_id: [entry["notes"] for entry in entries]
        for row_id, entries in data["feedback"]["by_row"].items()
    } == {shown: ["Good"]}
    assert b"Customer data" not in response.content
    assert b"Private note" not in response.content
    # Nor does the stored copy of a frozen link keep them.
    stored = str(DatasetPublicLink.objects.get(link_id=link["id"]).payload)
    assert "Customer data" not in stored
    assert "Private note" not in stored


def test_an_archived_row_of_an_item_list_version_is_not_published(
    auth_client, api_client, dataset, workspace, user
):
    """A promoted preview copies its rows without their status."""
    from model_hub.services.dataset_preview_promote import (
        _resolve_or_snapshot_dataset_version,
    )

    _, _, rows = add_table(dataset, "First", "Customer data")
    Row.objects.filter(pk=rows[1].pk).update(metadata={"status": "archived"})
    version, items = _resolve_or_snapshot_dataset_version(dataset, user=user)
    assert len(items) == 2
    allow_public_links(workspace)
    link = create_link(auth_client, dataset).json()["result"]
    assert link["version_id"] == str(version.pk)
    response = api_client.get(f"/tracer/shared/{link['token']}/")
    data = response.json()["data"]
    assert [row["values"]["question"] for row in data["rows"]["items"]] == ["First"]
    assert data["rows"]["total"] == 1
    assert b"Customer data" not in response.content


def test_an_unreadable_saved_table_publishes_nothing_from_its_rows(
    auth_client, api_client, dataset, workspace, user
):
    version = DatasetVersion.no_workspace_objects.create(
        dataset=dataset,
        organization=dataset.organization,
        workspace=dataset.workspace,
        created_by=user,
        metadata={"snapshot_format": "dataset-rows-v1", "columns": "broken"},
    )
    DatasetVersionItem.no_workspace_objects.create(
        dataset_version=version, input={"values": {"x": "Hidden"}}, metadata={}
    )
    DatasetVersionItem.no_workspace_objects.create(
        dataset_version=version, input="Hidden", metadata={"metadata": "broken"}
    )
    allow_public_links(workspace)
    link = create_link(auth_client, dataset).json()["result"]
    response = api_client.get(f"/tracer/shared/{link['token']}/")
    assert response.status_code == 200, response.content
    data = response.json()["data"]
    assert data["columns"] == []
    assert [row["values"] for row in data["rows"]["items"]] == [{}]
    assert b"Hidden" not in response.content
