"""Corrections use tenant-scoped decisions and the versioned grid writer."""

import uuid

import pytest

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.annotation_queues import AnnotationQueue, QueueItem
from model_hub.models.dataset_share import DatasetAccessRecord
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Cell, Dataset
from model_hub.models.row_activity import RowActivity
from model_hub.tests.test_dsx_l1_dataset_list_tenancy import _client, _tenant
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


@pytest.fixture
def actors():
    a, b = _tenant("correction-a"), _tenant("correction-b")
    reviewer = User.objects.create_user(
        email=f"reviewer-{uuid.uuid4().hex}@example.test",
        name="Reviewer",
        organization=a["org"],
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=reviewer,
        organization=a["org"],
        level=Level.VIEWER,
        role="Viewer",
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=reviewer,
        workspace=a["workspace"],
        organization_membership=membership,
        level=Level.VIEWER,
        role="Viewer",
        is_active=True,
    )
    clients = [_client(a), _client(b), _client({**a, "user": reviewer})]
    yield a, b, reviewer, clients
    for client in clients:
        client.stop_workspace_injection()
    clear_workspace_context()


def url(a, correction=None):
    base = f"/model-hub/datasets/{a['dataset'].id}/corrections/"
    return f"{base}{correction['id']}/" if correction else base


def body(a, **extra):
    return {
        "row_id": str(a["rows"][0].id),
        "column_id": str(a["column"].id),
        "value": "Correct answer",
        "reason": "Verified against the reference",
        **extra,
    }


def propose(client, a, **extra):
    response = client.post(url(a), body(a, **extra), format="json")
    assert response.status_code == 201, response.content
    return response.json()["result"]


def value(a):
    return Cell.no_workspace_objects.get(pk=a["cells"][0].pk).value


def test_reviewer_proposes_without_changing_the_cell(actors):
    a, _, reviewer, (owner, _, reader) = actors
    correction = propose(reader, a)
    assert correction["before"] == "correction-a-value-0"
    assert correction["after"] == "Correct answer"
    assert correction["reason"] == "Verified against the reference"
    assert correction["reviewer"] == {"id": str(reviewer.id), "name": "Reviewer"}
    assert correction["status"] == "suggested"
    assert value(a) == "correction-a-value-0"
    result = owner.get(url(a)).json()["result"]
    assert result["corrections"] == [correction]
    assert result["can_apply"] is True
    assert result["total"] == 1
    assert result["has_more"] is False
    assert reader.get(url(a)).json()["result"]["can_apply"] is False


@pytest.mark.parametrize(
    "exact", ["Correct answer", "  preserve whitespace\n", "", None]
)
def test_owner_accepts_exact_value_with_version_and_activity(actors, exact):
    a, _, _, (owner, _, reader) = actors
    correction = propose(reader, a, value=exact)
    before_events = RowActivity.objects.filter(row=a["rows"][0], subject="cell").count()
    response = owner.patch(url(a, correction), {"status": "applied"}, format="json")
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["status"] == "applied"
    assert result["applied_version"] == 1
    assert value(a) == exact
    version = DatasetVersion.no_workspace_objects.get(dataset=a["dataset"])
    snapshot = version.items.get(legacy_row=a["rows"][0])
    assert snapshot.input["values"][str(a["column"].id)] == exact
    events = RowActivity.objects.filter(row=a["rows"][0], subject="cell").order_by(
        "-id"
    )
    assert events.count() == before_events + 1
    event = events.first()
    assert event.before_value == "correction-a-value-0"
    assert event.after_value == exact
    assert event.actor_id == str(a["user"].id)
    # A retry cannot create another snapshot or activity event.
    assert (
        owner.patch(
            url(a, correction), {"status": "applied"}, format="json"
        ).status_code
        == 200
    )
    assert DatasetVersion.no_workspace_objects.filter(dataset=a["dataset"]).count() == 1
    assert events.count() == before_events + 1


def test_owner_dismisses_without_writing_and_decisions_are_terminal(actors):
    a, _, _, (owner, _, reader) = actors
    correction = propose(reader, a)
    response = owner.patch(url(a, correction), {"status": "dismissed"}, format="json")
    assert response.status_code == 200
    assert response.json()["result"]["status"] == "dismissed"
    assert value(a) == "correction-a-value-0"
    assert not DatasetVersion.no_workspace_objects.filter(dataset=a["dataset"]).exists()
    assert (
        owner.patch(
            url(a, correction), {"status": "applied"}, format="json"
        ).status_code
        == 409
    )


@pytest.mark.parametrize("decision", ["applied", "dismissed"])
def test_only_owner_can_decide(actors, decision):
    a, _, _, (owner, _, reader) = actors
    correction = propose(reader, a)
    assert (
        reader.patch(
            url(a, correction), {"status": decision}, format="json"
        ).status_code
        == 403
    )
    assert owner.get(url(a)).json()["result"]["corrections"][0]["status"] == "suggested"
    assert value(a) == "correction-a-value-0"


def test_other_tenant_cannot_read_propose_or_decide(actors):
    a, b, _, (owner, other, reader) = actors
    correction = propose(reader, a)
    assert other.get(url(b)).status_code == 200
    assert other.get(url(a)).status_code == 404
    assert other.post(url(a), body(a), format="json").status_code == 404
    assert (
        other.patch(
            url(a, correction), {"status": "applied"}, format="json"
        ).status_code
        == 404
    )
    assert (
        owner.patch(
            url(b, correction), {"status": "dismissed"}, format="json"
        ).status_code
        == 404
    )
    assert owner.post(url(a), body(b), format="json").status_code == 404
    assert value(a) == "correction-a-value-0"
    assert other.get(url(b)).json()["result"]["corrections"] == []


def test_other_workspace_is_not_visible(actors):
    a, _, _, (owner, _, reader) = actors
    correction = propose(reader, a)
    workspace = Workspace.objects.create(
        name="Private workspace",
        organization=a["org"],
        created_by=a["user"],
        is_default=False,
    )
    Dataset.no_workspace_objects.filter(pk=a["dataset"].pk).update(workspace=workspace)
    assert owner.get(url(a)).status_code == 404
    assert owner.post(url(a), body(a), format="json").status_code == 404
    assert (
        owner.patch(
            url(a, correction), {"status": "applied"}, format="json"
        ).status_code
        == 404
    )


@pytest.mark.parametrize(
    "extra",
    [
        {"unexpected": True},
        {"reason": " "},
        {"reason": 7},
        {"value": {"text": "no"}},
        {"source": {"reviewer": "forged"}},
    ],
)
def test_strict_proposal_fields(actors, extra):
    a, _, _, (_, _, reader) = actors
    assert reader.post(url(a), body(a, **extra), format="json").status_code == 400


@pytest.mark.parametrize(
    "patch",
    [
        {"status": "suggested"},
        {"status": "applied", "version_number": 99},
        {"status": "applied", "after": "forged"},
    ],
)
def test_strict_decision_fields(actors, patch):
    a, _, _, (owner, _, reader) = actors
    correction = propose(reader, a)
    assert owner.patch(url(a, correction), patch, format="json").status_code == 400
    assert value(a) == "correction-a-value-0"


def test_stale_suggestion_never_overwrites_a_later_edit(actors):
    a, _, _, (owner, _, reader) = actors
    correction = propose(reader, a)
    Cell.no_workspace_objects.filter(pk=a["cells"][0].pk).update(value="Later edit")
    assert owner.get(url(a)).json()["result"]["corrections"][0]["stale"] is True
    assert (
        owner.patch(
            url(a, correction), {"status": "applied"}, format="json"
        ).status_code
        == 409
    )
    assert value(a) == "Later edit"
    assert not DatasetVersion.no_workspace_objects.filter(dataset=a["dataset"]).exists()


def test_deleted_targets_are_not_applied(actors):
    a, _, _, (owner, _, reader) = actors
    correction = propose(reader, a)
    a["rows"][0].delete()
    assert (
        owner.patch(
            url(a, correction), {"status": "applied"}, format="json"
        ).status_code
        == 404
    )


@pytest.mark.parametrize("target", ["row", "column", "cell"])
def test_owner_can_dismiss_deleted_targets_without_cell_writes(actors, target):
    a, _, _, (owner, other, reader) = actors
    correction = propose(reader, a)
    {"row": a["rows"][0], "column": a["column"], "cell": a["cells"][0]}[target].delete()
    before_cells = list(Cell.all_objects.values_list("id", "value", "deleted"))
    before_events = RowActivity.objects.count()
    assert owner.get(url(a)).json()["result"]["corrections"][0]["stale"] is True
    assert (
        other.patch(
            url(a, correction), {"status": "dismissed"}, format="json"
        ).status_code
        == 404
    )
    assert (
        reader.patch(
            url(a, correction), {"status": "dismissed"}, format="json"
        ).status_code
        == 403
    )
    for _ in range(2):
        response = owner.patch(
            url(a, correction), {"status": "dismissed"}, format="json"
        )
        assert response.status_code == 200, response.content
        assert response.json()["result"]["status"] == "dismissed"
    assert list(Cell.all_objects.values_list("id", "value", "deleted")) == before_cells
    assert RowActivity.objects.count() == before_events
    assert not DatasetVersion.no_workspace_objects.filter(dataset=a["dataset"]).exists()


def test_list_is_bounded_and_filters_exact_status(actors):
    a, _, _, (owner, _, reader) = actors
    first = propose(reader, a, value="First")
    second = propose(reader, a, value="Second")
    page = owner.get(url(a), {"page": 0, "page_size": 1}).json()["result"]
    assert [c["id"] for c in page["corrections"]] == [second["id"]]
    assert page["total"] == 2 and page["has_more"] is True
    page = owner.get(url(a), {"page": 1, "page_size": 1}).json()["result"]
    assert [c["id"] for c in page["corrections"]] == [first["id"]]
    assert page["has_more"] is False
    owner.patch(url(a, first), {"status": "dismissed"}, format="json")
    page = owner.get(url(a), {"status": "dismissed"}).json()["result"]
    assert [c["id"] for c in page["corrections"]] == [first["id"]]
    for query in (
        {"page_size": 101},
        {"page": -1},
        {"unknown": 1},
        {"status": "other"},
    ):
        assert owner.get(url(a), query).status_code == 400


def test_writable_nonowner_still_cannot_decide(actors):
    a, _, reviewer, (owner, _, reader) = actors
    OrganizationMembership.no_workspace_objects.filter(user=reviewer).update(
        level=Level.MEMBER, role="Member"
    )
    WorkspaceMembership.no_workspace_objects.filter(user=reviewer).update(
        level=Level.MEMBER, role="Member"
    )
    correction = propose(reader, a)
    assert reader.get(url(a)).json()["result"]["can_apply"] is False
    for status in ("applied", "dismissed"):
        assert (
            reader.patch(
                url(a, correction), {"status": status}, format="json"
            ).status_code
            == 403
        )
    assert value(a) == "correction-a-value-0"


def test_dataset_acl_blocks_same_workspace_reader(actors):
    a, _, _, (owner, _, reader) = actors
    correction = propose(reader, a)
    DatasetAccessRecord.objects.create(dataset=a["dataset"], workspace_level="none")
    assert owner.get(url(a)).status_code == 200
    assert reader.get(url(a)).status_code == 403
    assert reader.post(url(a), body(a), format="json").status_code == 403
    assert (
        reader.patch(
            url(a, correction), {"status": "applied"}, format="json"
        ).status_code
        == 403
    )


def test_version_number_preserves_soft_deleted_history(actors):
    a, _, _, (owner, _, reader) = actors
    DatasetVersion.no_workspace_objects.create(dataset=a["dataset"], deleted=True)
    correction = propose(reader, a)
    response = owner.patch(url(a, correction), {"status": "applied"}, format="json")
    assert response.status_code == 200, response.content
    assert response.json()["result"]["applied_version"] == 2


def test_accepting_another_correction_preserves_prior_snapshot(actors):
    a, _, _, (owner, _, reader) = actors
    first = propose(reader, a, value="First correction")
    assert (
        owner.patch(url(a, first), {"status": "applied"}, format="json").status_code
        == 200
    )
    first_version = DatasetVersion.no_workspace_objects.get(dataset=a["dataset"])
    prior = first_version.items.get(legacy_row=a["rows"][0])
    snapshot = (prior.input, prior.metadata, prior.content_hash)
    second = propose(reader, a, value="Second correction")
    response = owner.patch(url(a, second), {"status": "applied"}, format="json")
    assert response.status_code == 200, response.content
    assert response.json()["result"]["applied_version"] == 2
    assert value(a) == "Second correction"
    prior.refresh_from_db()
    assert (prior.input, prior.metadata, prior.content_hash) == snapshot
    assert prior.input["values"][str(a["column"].id)] == "First correction"


@pytest.mark.parametrize("transformed", [False, True])
def test_writer_failure_rolls_back_decision_and_version(
    actors, monkeypatch, transformed
):
    from model_hub.services.dataset_version_save import SaveError
    from model_hub.views import dataset_collab_corrections as views

    a, _, _, (owner, _, reader) = actors
    correction = propose(reader, a)
    writer = views.save_version

    def fail_after_write(*args, **kwargs):
        result = writer(*args, **kwargs)
        if transformed:
            Cell.no_workspace_objects.filter(pk=a["cells"][0].pk).update(
                value="Transformed"
            )
            return result
        raise SaveError("Validation failed")

    monkeypatch.setattr(views, "save_version", fail_after_write)
    before_events = RowActivity.objects.filter(row=a["rows"][0]).count()
    response = owner.patch(url(a, correction), {"status": "applied"}, format="json")
    assert response.status_code == (409 if transformed else 400)
    assert value(a) == "correction-a-value-0"
    assert not DatasetVersion.no_workspace_objects.filter(dataset=a["dataset"]).exists()
    assert RowActivity.objects.filter(row=a["rows"][0]).count() == before_events
    assert owner.get(url(a)).json()["result"]["corrections"][0]["status"] == "suggested"


def test_source_is_tenant_and_row_bound_and_name_is_server_derived(actors):
    a, b, _, (_, _, reader) = actors
    queue = AnnotationQueue.no_workspace_objects.create(
        name="Real review",
        organization=a["org"],
        workspace=a["workspace"],
        dataset=a["dataset"],
    )
    item = QueueItem.no_workspace_objects.create(
        queue=queue,
        source_type="dataset_row",
        dataset_row=a["rows"][0],
        organization=a["org"],
        workspace=a["workspace"],
    )
    source = {
        "queue_id": str(queue.id),
        "item_id": str(item.id),
        "queue_name": "Forged name",
    }
    correction = propose(reader, a, source=source)
    assert correction["source"]["queue_name"] == "Real review"
    QueueItem.no_workspace_objects.filter(pk=item.pk).update(dataset_row=a["rows"][1])
    assert reader.post(url(a), body(a, source=source), format="json").status_code == 404
    for dataset in (b["dataset"], None):
        AnnotationQueue.no_workspace_objects.filter(pk=queue.pk).update(dataset=dataset)
        assert (
            reader.post(
                url(a), body(a, source={"queue_id": str(queue.id)}), format="json"
            ).status_code
            == 404
        )
    AnnotationQueue.no_workspace_objects.filter(pk=queue.pk).update(
        organization=b["org"], workspace=b["workspace"], dataset=b["dataset"]
    )
    assert reader.post(url(a), body(a, source=source), format="json").status_code == 404
