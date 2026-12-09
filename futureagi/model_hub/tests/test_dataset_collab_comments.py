"""Persisted row comment contracts through registered, tenant-scoped routes."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from django.urls import reverse

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.models.experiments import ExperimentRun
from tfc.constants.levels import Level

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]
AT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
STAMP = "2026-01-02T03:04:05Z"
REACTIONS = ["\U0001f44d", "✅", "\U0001f440"]


@pytest.fixture
def row(organization, workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name="Comment dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    return Row.no_workspace_objects.create(dataset=dataset, order=1)


def url(row, comment=None, summary=False):
    kwargs = {"dataset_id": row.dataset_id}
    name = "dataset-comments"
    if not summary:
        kwargs["row_id"] = row.id
        name = "dataset-row-comments"
    if comment:
        kwargs["comment_id"] = comment["id"]
        name = "dataset-row-comment"
    return reverse(name, kwargs=kwargs)


def post(client, row, **payload):
    response = client.post(url(row), {"body": "Hello", **payload}, format="json")
    assert response.status_code == 201, response.content
    return response.json()["result"]


def change(client, row, comment, **payload):
    response = client.patch(url(row, comment), payload, format="json")
    assert response.status_code == 200, response.content
    return response.json()["result"]


def test_post_and_row_read_match_the_complete_wire_contract(
    auth_client,
    row,
    user,
    monkeypatch,
):
    monkeypatch.setattr("django.utils.timezone.now", lambda: AT)
    root = post(auth_client, row)
    assert root == {
        "id": root["id"],
        "dataset_id": str(row.dataset_id),
        "row_id": str(row.id),
        "run_id": None,
        "parent_id": None,
        "anchor": {"kind": "row"},
        "author": {"id": str(user.id), "name": user.name},
        "body": "Hello",
        "mentions": [],
        "reactions": {},
        "resolved": False,
        "resolved_by": None,
        "resolved_at": None,
        "created_at": STAMP,
        "edited_at": None,
        "deleted": False,
    }
    uuid.UUID(root["id"])
    response = auth_client.get(url(row))
    assert response.status_code == 200
    assert response.json() == {
        "status": True,
        "result": {
            "threads": [
                {
                    "root": root,
                    "replies": [],
                    "can_resolve": True,
                    "mention_ids": [],
                    "run_label": None,
                }
            ],
            "open": 1,
            "limits": {
                "body_max": 2000,
                "warn_from": 1800,
                "reactions": REACTIONS,
                "excerpt": 140,
            },
            "access": {str(user.id): True},
            "me": {
                "id": str(user.id),
                "name": user.name,
                "is_admin": True,
                "perms": {"view": True, "edit": True},
            },
            "run_id": None,
            "run_label": None,
        },
    }


def test_summary_counts_threads_rows_and_mentions_independently(
    auth_client,
    row,
    user,
    monkeypatch,
):
    monkeypatch.setattr("django.utils.timezone.now", lambda: AT)
    body = f"Hi @[Display name](user:{user.id})"
    root = post(auth_client, row, body=body)
    post(auth_client, row, parent_id=root["id"], body=body)
    second = post(auth_client, row)
    change(auth_client, row, second, resolved=True)
    response = auth_client.get(url(row, summary=True), {"mentions": "me"})
    assert response.status_code == 200
    assert response.json()["result"] == {
        "rows": [
            {
                "row_id": str(row.id),
                "n": 1,
                "open": 1,
                "resolved": 1,
                "total": 2,
                "latest_at": STAMP,
            }
        ],
        "row_ids": [str(row.id)],
        "total_open": 1,
        "open_rows": 1,
        "mentions_of_me": 2,
        "mention_row_ids": [str(row.id)],
    }
    assert root["mentions"] == [
        {"id": str(user.id), "name": user.name, "can_view": True}
    ]


def test_edit_resolve_reopen_and_reaction_toggle_persist(auth_client, row, user):
    root = post(auth_client, row)
    edited = change(auth_client, row, root, body="Revised")
    assert edited["body"] == "Revised"
    assert edited["edited_at"] is not None
    assert change(auth_client, row, root, react=REACTIONS[0])["reactions"] == {
        REACTIONS[0]: [str(user.id)]
    }
    assert change(auth_client, row, root, react=REACTIONS[0])["reactions"] == {}
    resolved = change(auth_client, row, root, resolved=True)
    assert resolved["resolved"] is True
    assert resolved["resolved_by"] == {"id": str(user.id), "name": user.name}
    assert resolved["resolved_at"] is not None
    reopened = change(auth_client, row, root, resolved=False)
    assert (reopened["resolved"], reopened["resolved_by"], reopened["resolved_at"]) == (
        False,
        None,
        None,
    )
    listed = auth_client.get(url(row)).json()["result"]
    assert listed["threads"][0]["root"] == reopened


def test_replies_inherit_run_and_anchor_and_filter_by_run(auth_client, row):
    version = DatasetVersion.no_workspace_objects.create(dataset=row.dataset)
    DatasetVersionItem.no_workspace_objects.create(
        dataset_version=version,
        legacy_row=row,
        input={"text": "member"},
    )
    run = ExperimentRun.no_workspace_objects.create(dataset_version=version, ordinal=1)
    anchor = {
        "kind": "step",
        "span_id": "step-1",
        "trace_id": "trace-1",
        "step_label": "1 lookup",
    }
    root = post(auth_client, row, run_id=str(run.id), anchor=anchor)
    reply = post(auth_client, row, parent_id=root["id"])
    assert (reply["parent_id"], reply["run_id"], reply["anchor"]) == (
        root["id"],
        str(run.id),
        anchor,
    )
    assert auth_client.get(url(row)).json()["result"]["threads"] == []
    listed = auth_client.get(url(row), {"run_id": str(run.id)}).json()["result"]
    assert listed["run_id"] == str(run.id) and listed["run_label"] == "#1"
    assert listed["threads"] == [
        {
            "root": root,
            "replies": [reply],
            "can_resolve": True,
            "mention_ids": [],
            "run_label": "#1",
        }
    ]
    assert auth_client.get(url(row), {"run_id": "all"}).json()["result"]["open"] == 1


def test_delete_preserves_thread_placeholder_until_last_reply_is_removed(
    auth_client,
    row,
    user,
):
    root = post(auth_client, row, body=f"@[Me](user:{user.id})")
    reply = post(auth_client, row, parent_id=root["id"])
    change(auth_client, row, root, react=REACTIONS[0])
    response = auth_client.delete(url(row, root))
    assert response.status_code == 200
    assert response.json() == {"status": True, "result": {"deleted": True}}
    result = auth_client.get(url(row)).json()["result"]
    stored = result["threads"][0]["root"]
    assert (
        stored["body"],
        stored["mentions"],
        stored["reactions"],
        stored["deleted"],
        result["open"],
    ) == ("", [], {}, True, 0)
    assert result["threads"][0]["replies"] == [reply]
    assert auth_client.delete(url(row, root)).status_code == 404
    assert auth_client.delete(url(row, reply)).status_code == 200
    assert auth_client.get(url(row)).json()["result"]["threads"] == []


@pytest.mark.parametrize(
    "method,detail,summary",
    [
        ("get", False, True),
        ("get", False, False),
        ("post", False, False),
        ("patch", True, False),
        ("delete", True, False),
    ],
)
@pytest.mark.parametrize("hidden_by", ["organization", "workspace", "deleted"])
def test_out_of_scope_dataset_is_not_found_for_every_operation(
    auth_client,
    row,
    user,
    organization,
    method,
    detail,
    summary,
    hidden_by,
):
    root = post(auth_client, row)
    if hidden_by == "organization":
        values = {"organization": Organization.objects.create(name="Other org")}
    elif hidden_by == "workspace":
        values = {
            "workspace": Workspace.no_workspace_objects.create(
                name="Other workspace",
                organization=organization,
                created_by=user,
                is_default=False,
            )
        }
    else:
        values = {"deleted": True}
    Dataset.no_workspace_objects.filter(id=row.dataset_id).update(**values)
    target = url(row, root if detail else None, summary=summary)
    payload = {"body": "Hidden"} if method in {"post", "patch"} else {}
    response = getattr(auth_client, method)(target, payload, format="json")
    assert response.status_code == 404
    assert response.json()["result"] == "Dataset not found"


@pytest.mark.parametrize("method", ["post", "patch", "delete"])
def test_viewer_can_read_but_cannot_write(auth_client, row, user, method):
    root = post(auth_client, row)
    OrganizationMembership.no_workspace_objects.filter(user=user).update(
        level=Level.VIEWER,
        role="Viewer",
    )
    WorkspaceMembership.no_workspace_objects.filter(user=user).update(
        level=Level.WORKSPACE_VIEWER,
        role="workspace_viewer",
    )
    target = url(row, None if method == "post" else root)
    response = getattr(auth_client, method)(target, {"body": "No"}, format="json")
    assert response.status_code == 403
    assert response.json()["result"] == "Workspace write access required"
    listed = auth_client.get(url(row))
    assert listed.status_code == 200
    assert listed.json()["result"]["me"]["perms"] == {"view": False, "edit": False}
    assert listed.json()["result"]["threads"][0]["root"] == root


@pytest.mark.parametrize(
    "payload,message,field",
    [
        ({"body": " \n "}, "Write something first.", "body"),
        ({"body": 4}, "Write something first.", "body"),
        ({"body": "a" * 2001}, "Comments can be up to 2,000 characters.", "body"),
        (
            {"body": "\U0001f600" * 1001},
            "Comments can be up to 2,000 characters.",
            "body",
        ),
        ({"anchor": {"kind": "field"}}, "Unknown anchor.", None),
        ({"anchor": {"kind": "unknown"}}, "Unknown anchor.", None),
        ({"anchor": {}}, "Unknown anchor.", None),
        ({"anchor": []}, "Unknown anchor.", None),
        ({"anchor": {"kind": []}}, "Unknown anchor.", None),
        ({"run_id": "missing"}, "That run doesn't exist.", "run_id"),
        (
            {"parent_id": "missing"},
            "That thread doesn't exist on this row.",
            "parent_id",
        ),
        ({"run_id": str(uuid.uuid4())}, "That run doesn't exist.", None),
        (
            {"parent_id": str(uuid.uuid4())},
            "That thread doesn't exist on this row.",
            None,
        ),
        ({"surprise": True}, "Unknown field.", "surprise"),
    ],
)
def test_post_validation_is_exact_and_does_not_persist(
    auth_client,
    row,
    payload,
    message,
    field,
):
    response = auth_client.post(url(row), {"body": "Valid", **payload}, format="json")
    assert response.status_code == 400
    expected = {"status": False, "result": message}
    if field:
        expected["details"] = {field: [message]}
    assert response.json() == expected
    assert auth_client.get(url(row)).json()["result"]["threads"] == []


@pytest.mark.parametrize(
    "payload,message,field",
    [
        ({}, "Nothing to change.", "non_field_errors"),
        ({"react": "unknown"}, "Unknown reaction.", "non_field_errors"),
        ({"body": ""}, "Write something first.", "body"),
        ({"body": "a" * 2001}, "Comments can be up to 2,000 characters.", "body"),
        (
            {"body": "New", "resolved": True},
            "Change one comment action at a time.",
            "non_field_errors",
        ),
        ({"resolved": "true"}, "Nothing to change.", "non_field_errors"),
    ],
)
def test_patch_validation_leaves_the_comment_unchanged(
    auth_client,
    row,
    payload,
    message,
    field,
):
    root = post(auth_client, row)
    response = auth_client.patch(url(row, root), payload, format="json")
    assert response.status_code == 400
    assert response.json() == {
        "status": False,
        "result": message,
        "details": {field: [message]},
    }
    assert auth_client.get(url(row)).json()["result"]["threads"][0]["root"] == root


@pytest.mark.parametrize("method", ["post", "patch"])
@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("with_body", [False, True])
def test_unknown_fields_are_named_before_dataset_lookup(
    auth_client,
    row,
    monkeypatch,
    method,
    existing,
    with_body,
):
    root = post(auth_client, row) if existing else None
    kwargs = {
        "dataset_id": row.dataset_id if existing else uuid.uuid4(),
        "row_id": row.id if existing else uuid.uuid4(),
    }
    name = "dataset-row-comments"
    if method == "patch":
        kwargs["comment_id"] = root["id"] if root else uuid.uuid4()
        name = "dataset-row-comment"
    target = reverse(name, kwargs=kwargs)

    def unexpected_lookup(*args, **kwargs):
        pytest.fail("Strict body validation must precede dataset lookup")

    payload = {"dsx_l2_probe_field": True}
    details = {"dsx_l2_probe_field": ["Unknown field."]}
    message = "Unknown field."
    if with_body:
        payload["body"] = "Valid"
    elif method == "post":
        message = "Write something first."
        details["body"] = [message]
    else:
        message = "Nothing to change."
        details["non_field_errors"] = [message]
    with monkeypatch.context() as scoped:
        scoped.setattr(
            "model_hub.views.dataset_collab_comments._datasets",
            unexpected_lookup,
        )
        response = getattr(auth_client, method)(target, payload, format="json")
    assert response.status_code == 400
    assert response.json() == {
        "status": False,
        "result": message,
        "details": details,
    }
    assert "dsx_l2_probe_field" in response.content.decode()
    assert "Unknown field." in response.content.decode()
    if existing:
        assert auth_client.get(url(row)).json()["result"]["threads"][0]["root"] == root


def test_parent_and_comment_ids_cannot_cross_rows(auth_client, row):
    root = post(auth_client, row)
    other = Row.no_workspace_objects.create(dataset=row.dataset, order=2)
    response = auth_client.post(
        url(other),
        {"body": "Reply", "parent_id": root["id"]},
        format="json",
    )
    assert response.status_code == 400
    assert response.json()["result"] == "That thread doesn't exist on this row."
    for method in ("patch", "delete"):
        response = getattr(auth_client, method)(
            url(other, root),
            {"body": "Changed"},
            format="json",
        )
        assert response.status_code == 404
        assert response.json()["result"] == "Comment not found"
    reply = post(auth_client, row, parent_id=root["id"])
    response = auth_client.patch(url(row, reply), {"resolved": True}, format="json")
    assert response.status_code == 400
    assert response.json()["result"] == "Resolve the thread from its first comment."
    response = auth_client.post(
        url(row),
        {"body": "Nested", "parent_id": reply["id"]},
        format="json",
    )
    assert response.status_code == 400
    assert response.json()["result"] == "That thread doesn't exist on this row."


def test_deleted_historical_row_is_read_only(auth_client, row):
    root = post(auth_client, row)
    version = DatasetVersion.no_workspace_objects.create(dataset=row.dataset)
    DatasetVersionItem.no_workspace_objects.create(
        dataset_version=version,
        legacy_row=row,
        input={"text": "before"},
    )
    Row.no_workspace_objects.filter(id=row.id).update(deleted=True)
    assert auth_client.get(url(row)).status_code == 404
    response = auth_client.get(url(row), {"version": 1})
    assert response.status_code == 200
    assert response.json()["result"]["read_only"] == (
        "Row 1 is not in the latest version. Restore it to comment."
    )
    assert response.json()["result"]["threads"][0]["root"] == root
    assert response.json()["result"]["me"]["perms"] == {"view": False, "edit": False}
    assert auth_client.get(url(row), {"version": 2}).status_code == 404
    assert auth_client.post(url(row), {"body": "New"}, format="json").status_code == 404
    assert (
        auth_client.patch(
            url(row, root),
            {"body": "Changed"},
            format="json",
        ).status_code
        == 404
    )
    assert auth_client.delete(url(row, root)).status_code == 404
    assert auth_client.get(url(row, summary=True)).json()["result"]["row_ids"] == []


def test_non_author_cannot_edit_and_only_admin_can_remove(auth_client, row, user):
    root = post(auth_client, row)
    from model_hub.models.dataset_collab_comments import DatasetRowComment

    stored = DatasetRowComment.objects.get(id=root["id"])
    stored.payload["author"] = {"id": str(uuid.uuid4()), "name": "Colleague"}
    stored.save(update_fields=["payload"])
    response = auth_client.patch(url(row, root), {"body": "No"}, format="json")
    assert response.status_code == 403
    assert response.json()["result"] == "Only the author can edit a comment."
    OrganizationMembership.no_workspace_objects.filter(user=user).update(
        level=Level.MEMBER,
        role="Member",
    )
    WorkspaceMembership.no_workspace_objects.filter(user=user).update(
        level=Level.WORKSPACE_MEMBER,
        role="workspace_member",
    )
    response = auth_client.delete(url(row, root))
    assert response.status_code == 403
    assert response.json()["result"] == (
        "Only the author or a workspace admin can delete a comment."
    )
    assert change(auth_client, row, root, resolved=True)["resolved"] is True
    WorkspaceMembership.no_workspace_objects.filter(user=user).update(
        level=Level.WORKSPACE_ADMIN,
        role="workspace_admin",
    )
    assert auth_client.delete(url(row, root)).status_code == 200


def test_a_run_on_another_dataset_cannot_receive_comments(auth_client, row, user):
    other = Dataset.no_workspace_objects.create(
        name="Other dataset",
        organization=row.dataset.organization,
        workspace=row.dataset.workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    version = DatasetVersion.no_workspace_objects.create(dataset=other)
    run = ExperimentRun.no_workspace_objects.create(dataset_version=version)
    response = auth_client.post(
        url(row),
        {"body": "No", "run_id": str(run.id)},
        format="json",
    )
    assert response.status_code == 400
    assert response.json()["result"] == "That run doesn't exist."
    assert auth_client.get(url(row)).json()["result"]["threads"] == []


def test_summary_filters_do_not_change_footer_totals(auth_client, row):
    root = post(auth_client, row)
    other = Row.no_workspace_objects.create(dataset=row.dataset, order=2)
    resolved = post(auth_client, other)
    change(auth_client, other, resolved, resolved=True)
    response = auth_client.get(url(row, summary=True), {"status": "resolved"})
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["row_ids"] == [str(other.id)]
    assert (result["total_open"], result["open_rows"], result["mentions_of_me"]) == (
        1,
        1,
        0,
    )
    assert result["rows"][0]["total"] == 1
    assert result["rows"][0]["resolved"] == 1
    assert result["rows"][0]["open"] == 0
    mentioned = auth_client.get(url(row, summary=True), {"mentions": "me"})
    assert mentioned.json()["result"]["rows"] == []
    assert mentioned.json()["result"]["total_open"] == 1
    assert auth_client.get(url(row)).json()["result"]["threads"][0]["root"] == root


@pytest.mark.parametrize("deleted", [False, True])
def test_complete_child_snapshot_does_not_inherit_omitted_row(
    auth_client,
    row,
    deleted,
):
    root = post(auth_client, row)
    before = DatasetVersion.no_workspace_objects.create(dataset=row.dataset)
    DatasetVersionItem.no_workspace_objects.create(
        dataset_version=before,
        legacy_row=row,
        input={"text": "before"},
    )
    DatasetVersion.no_workspace_objects.create(
        dataset=row.dataset,
        parent_version=before,
    )
    Row.no_workspace_objects.filter(id=row.id).update(deleted=deleted)
    response = auth_client.get(url(row), {"version": 1})
    assert response.status_code == 200
    assert response.json()["result"]["threads"][0]["root"] == root
    assert response.json()["result"]["me"]["perms"] == {
        "view": not deleted,
        "edit": not deleted,
    }
    response = auth_client.get(url(row), {"version": 2})
    assert response.status_code == 404
    assert response.json() == {"status": False, "result": "Row not found"}


@pytest.mark.parametrize("legacy", [True, False])
def test_result_member_identity_supports_the_complete_comment_workflow(
    auth_client,
    row,
    user,
    legacy,
):
    from model_hub.tests.test_results_launch_reads import read, record, result, run_for

    version = DatasetVersion.no_workspace_objects.create(dataset=row.dataset)
    member = DatasetVersionItem.no_workspace_objects.create(
        dataset_version=version,
        legacy_row=row if legacy else None,
        example_id=DatasetVersionItem.example_id_for_legacy_row(row.id),
        input={"text": "actual result member"},
    )
    run = run_for(version, [member])
    record(run, member)
    results = result(
        read(
            auth_client,
            row.dataset,
            runs=str(run.id),
            baseline="none",
        )
    )
    example_id = results["rows"][0]["example_id"]
    assert example_id == str(member.example_id)
    assert example_id != str(row.id)
    target = SimpleNamespace(id=example_id, dataset_id=row.dataset_id)
    query = {"run_id": str(run.id)}
    response = auth_client.get(url(target), query)
    assert response.status_code == 200
    assert response.json()["result"]["threads"] == []
    root = post(auth_client, target, run_id=str(run.id), body="Result discussion")
    assert (root["row_id"], root["dataset_id"], root["run_id"]) == (
        example_id,
        str(row.dataset_id),
        str(run.id),
    )
    from model_hub.models.dataset_collab_comments import DatasetRowComment

    stored = DatasetRowComment.objects.get(id=root["id"])
    assert stored.example_id == member.id
    assert stored.row_id == (row.id if legacy else None)
    summary = auth_client.get(url(row, summary=True)).json()["result"]
    assert summary["row_ids"] == ([str(row.id)] if legacy else [])
    assert summary["total_open"] == int(legacy)
    assert auth_client.get(url(target)).status_code == 404
    reply = post(auth_client, target, parent_id=root["id"])
    assert reply["run_id"] == str(run.id)
    edited = change(auth_client, target, root, body="Reviewed result")
    assert edited["body"] == "Reviewed result"
    reacted = change(auth_client, target, root, react=REACTIONS[0])
    assert reacted["reactions"] == {REACTIONS[0]: [str(user.id)]}
    resolved = change(auth_client, row if legacy else target, root, resolved=True)
    listed = auth_client.get(url(target), query).json()["result"]
    assert listed["threads"] == [
        {
            "root": resolved,
            "replies": [reply],
            "can_resolve": True,
            "mention_ids": [],
            "run_label": "#1",
        }
    ]
    if legacy:
        assert auth_client.get(url(row), query).json()["result"] == listed
        assert (
            auth_client.get(url(row), {"run_id": "all"}).json()["result"]["threads"]
            == listed["threads"]
        )
    # Same example in another run must not share a thread.
    other_run = run_for(version, [member], ordinal=2)
    record(other_run, member)
    assert (
        auth_client.get(url(target), {"run_id": str(other_run.id)}).json()["result"][
            "threads"
        ]
        == []
    )
    response = auth_client.post(
        url(target),
        {
            "body": "Wrong run",
            "run_id": str(other_run.id),
            "parent_id": root["id"],
        },
        format="json",
    )
    assert response.status_code == 400
    assert response.json()["result"] == "That thread doesn't exist on this row."
    assert auth_client.delete(url(target, reply)).json() == {
        "status": True,
        "result": {"deleted": True},
    }
    assert auth_client.delete(url(target, root)).status_code == 200
    assert auth_client.get(url(target), query).json()["result"]["threads"] == []
    assert auth_client.get(url(row, summary=True)).json()["result"]["row_ids"] == []


@pytest.mark.parametrize("operation", ["get", "post", "patch", "delete"])
def test_result_comment_targets_require_membership_in_the_selected_run(
    auth_client,
    row,
    operation,
):
    version = DatasetVersion.no_workspace_objects.create(dataset=row.dataset)
    member = DatasetVersionItem.no_workspace_objects.create(
        dataset_version=version,
        input={"text": "result"},
    )
    run = ExperimentRun.no_workspace_objects.create(dataset_version=version)
    target = SimpleNamespace(id=member.example_id, dataset_id=row.dataset_id)
    root = post(auth_client, target, run_id=str(run.id))
    DatasetVersionItem.no_workspace_objects.filter(id=member.id).update(deleted=True)
    if operation == "get":
        response = auth_client.get(url(target), {"run_id": str(run.id)})
    elif operation == "post":
        response = auth_client.post(
            url(target),
            {
                "body": "No",
                "run_id": str(run.id),
            },
            format="json",
        )
    else:
        response = getattr(auth_client, operation)(
            url(target, root),
            {"body": "No"},
            format="json",
        )
    assert response.status_code == 404
    assert response.json() == {"status": False, "result": "Row not found"}


@pytest.mark.parametrize("method", ["get", "post", "patch", "delete"])
@pytest.mark.parametrize("refusal", ["tenant", "viewer"])
def test_result_without_legacy_row_obeys_tenant_and_write_permissions(
    auth_client,
    row,
    user,
    method,
    refusal,
):
    version = DatasetVersion.no_workspace_objects.create(dataset=row.dataset)
    member = DatasetVersionItem.no_workspace_objects.create(
        dataset_version=version,
        input={"text": "result"},
    )
    run = ExperimentRun.no_workspace_objects.create(dataset_version=version)
    target = SimpleNamespace(id=member.example_id, dataset_id=row.dataset_id)
    root = post(auth_client, target, run_id=str(run.id))
    if refusal == "tenant":
        Dataset.no_workspace_objects.filter(id=row.dataset_id).update(
            organization=Organization.objects.create(name="Another organization"),
        )
    else:
        OrganizationMembership.no_workspace_objects.filter(user=user).update(
            level=Level.VIEWER,
            role="Viewer",
        )
        WorkspaceMembership.no_workspace_objects.filter(user=user).update(
            level=Level.WORKSPACE_VIEWER,
            role="workspace_viewer",
        )
    if method == "get":
        response = auth_client.get(url(target), {"run_id": str(run.id)})
    else:
        payload = {"body": "Not permitted"}
        if method == "post":
            payload["run_id"] = str(run.id)
        response = getattr(auth_client, method)(
            url(target, root if method != "post" else None),
            payload,
            format="json",
        )
    if refusal == "viewer" and method == "get":
        assert response.status_code == 200
        result = response.json()["result"]
        assert result["me"]["perms"] == {"view": False, "edit": False}
        assert result["threads"][0]["root"] == root
    else:
        assert response.status_code == (404 if refusal == "tenant" else 403)
        assert response.json() == {
            "status": False,
            "result": (
                "Dataset not found"
                if refusal == "tenant"
                else "Workspace write access required"
            ),
        }


def test_anonymous_requests_are_refused(api_client, row):
    response = api_client.get(url(row))
    assert response.status_code in {401, 403}
