"""Dataset split writes, membership reads and exports use the authorized live rows.

Two organizations, one owner each, plus a member and a viewer of the first
organization's workspace. Every refused write is checked for "nothing changed",
not only for its status code.
"""

import uuid
from types import SimpleNamespace

import pytest
from rest_framework.exceptions import PermissionDenied

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
)
from model_hub.models.dataset_splits import DatasetSplit, DatasetSplitMembership
from model_hub.models.dataset_views import DatasetSavedView
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.services.dataset_splits import project_split_membership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)


def _tenant(label):
    """A new organization with its own owner, default workspace and dataset."""
    clear_workspace_context()
    org = Organization.objects.create(name=f"Splits Org {label}")
    set_workspace_context(organization=org)
    user = User.objects.create_user(
        email=f"splits-{label}-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="synthetic-split-password",
        name=f"Splits {label}",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    workspace = Workspace.objects.create(
        name=f"Splits Workspace {label}",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "role": "workspace_admin",
            "level": Level.OWNER,
            "is_active": True,
            "organization_membership": membership,
        },
    )
    set_workspace_context(workspace=workspace, organization=org, user=user)
    dataset = Dataset.objects.create(
        name=f"splits-{label}-{uuid.uuid4().hex[:6]}",
        organization=org,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
    )
    column = Column.objects.create(
        name="question",
        data_type=DataTypeChoices.TEXT.value,
        dataset=dataset,
        source=SourceChoices.OTHERS.value,
    )
    rows = [Row.objects.create(dataset=dataset, order=i) for i in range(2)]
    for i, row in enumerate(rows):
        Cell.objects.create(
            dataset=dataset, row=row, column=column, value=f"{label}-value-{i}"
        )
    clear_workspace_context()
    return {
        "org": org,
        "user": user,
        "workspace": workspace,
        "dataset": dataset,
        "column": column,
        "rows": rows,
    }


def _client(tenant):
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=tenant["user"])
    client.set_workspace(tenant["workspace"])
    return client


def _org_member(org, workspace, level, role, tag, org_role="Member"):
    """An organization user whose one workspace membership has ``level``."""
    set_workspace_context(workspace=workspace, organization=org)
    user = User.objects.create_user(
        email=f"splits-{tag}-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="synthetic-split-password",
        name=f"{tag} user",
        organization=org,
        organization_role=org_role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=org,
        defaults={"role": org_role, "level": level, "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "role": role,
            "level": level,
            "is_active": True,
            "organization_membership": membership,
        },
    )
    clear_workspace_context()
    return user


def path(tenant, suffix=""):
    return f"/model-hub/datasets/{tenant['dataset'].id}/splits/{suffix}"


def result(response):
    assert response.status_code == 200, response.content
    return response.json()["result"]


def split(client, tenant, name="train"):
    return result(client.post(path(tenant), {"name": name}, format="json"))


def assign(client, tenant, rows, add=(), remove=()):
    return client.post(
        path(tenant, "membership/"),
        {
            "row_ids": [str(row.id) for row in rows],
            "add": list(add),
            "remove": list(remove),
        },
        format="json",
    )


def row_splits(client, tenant, row):
    return client.get(path(tenant, "membership/"), {"row_id": str(row.id)})


@pytest.fixture
def scopes(db):
    a, b = _tenant("splits-a"), _tenant("splits-b")
    ca, cb = _client(a), _client(b)
    yield a, b, ca, cb
    ca.stop_workspace_injection()
    cb.stop_workspace_injection()
    clear_workspace_context()


@pytest.fixture
def access_scopes(db):
    """Tenant A's owner, member and viewer, and tenant B's owner."""
    a, b = _tenant("access-a"), _tenant("access-b")
    actors = {"owner": a, "foreign": b}
    for name, level in (("member", Level.MEMBER), ("viewer", Level.VIEWER)):
        user = _org_member(
            a["org"], a["workspace"], level, f"workspace_{name}", name, name.title()
        )
        actors[name] = {**a, "user": user}
    clients = {key: _client(value) for key, value in actors.items()}
    yield a, b, clients
    for client in clients.values():
        client.stop_workspace_injection()
    clear_workspace_context()


@pytest.fixture
def no_workspace_scopes(access_scopes):
    """Tenant A's dataset is a legacy dataset with no workspace, like every
    seeded demo dataset.

    Adds a member of a second, non-default workspace in the same organization,
    and a default-workspace user whose workspace role cannot edit rows.
    """
    a, b, clients = access_scopes
    Dataset._base_manager.filter(pk=a["dataset"].pk).update(workspace=None)
    a["dataset"].refresh_from_db()
    set_workspace_context(organization=a["org"])
    other = Workspace.objects.create(
        name=f"splits-other-{uuid.uuid4().hex[:6]}",
        organization=a["org"],
        is_default=False,
        is_active=True,
        created_by=a["user"],
    )
    clear_workspace_context()
    a["other_workspace"] = other
    member = _org_member(a["org"], other, Level.MEMBER, "workspace_member", "other")
    a["reader"] = _org_member(
        a["org"],
        a["workspace"],
        Level.WORKSPACE_VIEWER,
        "workspace_viewer",
        "reader",
    )
    extra = {
        "other_workspace": _client({**a, "user": member, "workspace": other}),
        "reader": _client({**a, "user": a["reader"]}),
    }
    yield a, b, {**clients, **extra}
    for client in extra.values():
        client.stop_workspace_injection()
    clear_workspace_context()


@pytest.mark.django_db
class TestDatasetSplits:
    def test_crud_persists_and_counts_live_memberships(self, scopes):
        a, _, ca, _ = scopes
        created = split(ca, a)
        assert created["name"] == "train"
        assert created["color"] == "info"
        assert created["row_count"] == 0
        assert result(assign(ca, a, a["rows"][:1], [created["id"]])) == {"updated": 1}
        listing = result(ca.get(path(a)))
        assert [(s["id"], s["row_count"]) for s in listing["splits"]] == [
            (created["id"], 1)
        ]
        assert listing["no_split_count"] == 1
        updated = result(
            ca.patch(
                path(a, f"{created['id']}/"),
                {
                    "name": "training",
                    "description": "Current training examples",
                    "color": "success",
                },
                format="json",
            )
        )
        assert updated["description"] == "Current training examples"
        assert updated["color"] == "success"
        assert updated["row_count"] == 1
        assert result(ca.get(path(a)))["splits"][0]["name"] == "training"
        assert result(ca.delete(path(a, f"{created['id']}/"))) == {
            "deleted": created["id"]
        }
        assert result(ca.get(path(a))) == {"splits": [], "no_split_count": 2}
        assert not DatasetSplitMembership.objects.filter(
            row__dataset=a["dataset"]
        ).exists()

    def test_membership_is_idempotent_and_removes_only_named_splits(self, scopes):
        a, _, ca, _ = scopes
        train, test = split(ca, a), split(ca, a, "test")
        for _ in range(2):
            result(assign(ca, a, a["rows"][:1], [train["id"], test["id"]]))
        assert DatasetSplitMembership.objects.filter(row=a["rows"][0]).count() == 2
        assert set(result(row_splits(ca, a, a["rows"][0]))["split_ids"]) == {
            train["id"],
            test["id"],
        }
        result(assign(ca, a, a["rows"][:1], remove=[train["id"]]))
        assert result(row_splits(ca, a, a["rows"][0]))["split_ids"] == [test["id"]]
        counts = {s["name"]: s["row_count"] for s in result(ca.get(path(a)))["splits"]}
        assert counts == {"test": 1, "train": 0}

    def test_deleted_rows_leave_counts_and_membership_reads(self, scopes):
        a, _, ca, _ = scopes
        train = split(ca, a)
        result(assign(ca, a, a["rows"], [train["id"]]))
        a["rows"][1].deleted = True
        a["rows"][1].save(update_fields=["deleted"])
        listing = result(ca.get(path(a)))
        assert listing["splits"][0]["row_count"] == 1
        assert listing["no_split_count"] == 0
        assert row_splits(ca, a, a["rows"][1]).status_code == 404
        # A deleted row cannot be assigned either.
        assert assign(ca, a, a["rows"][1:], [train["id"]]).status_code == 400

    def test_foreign_ids_and_mixed_batches_leave_membership_unchanged(self, scopes):
        a, b, ca, cb = scopes
        own, foreign = split(ca, a), split(cb, b)
        attempts = [
            cb.get(path(a)),
            cb.post(path(a), {"name": "intrusion"}, format="json"),
            cb.patch(path(a, f"{own['id']}/"), {"name": "intrusion"}, format="json"),
            cb.delete(path(a, f"{own['id']}/")),
            assign(cb, a, a["rows"][:1], [own["id"]]),
            row_splits(cb, a, a["rows"][0]),
            ca.patch(
                path(a, f"{foreign['id']}/"), {"name": "intrusion"}, format="json"
            ),
            ca.delete(path(a, f"{foreign['id']}/")),
            assign(ca, a, [a["rows"][0], b["rows"][0]], [own["id"]]),
            assign(ca, a, a["rows"], [own["id"], foreign["id"]]),
            row_splits(ca, a, b["rows"][0]),
            cb.get(path(a, "export/"), {"split_id": own["id"]}),
            ca.get(path(a, "export/"), {"split_id": foreign["id"]}),
        ]
        assert all(r.status_code in (400, 403, 404) for r in attempts), [
            (r.status_code, r.content) for r in attempts
        ]
        assert result(ca.get(path(a)))["splits"] == [{**own, "row_count": 0}]
        assert [s["name"] for s in result(cb.get(path(b)))["splits"]] == ["train"]
        assert DatasetSplit.objects.filter(dataset=a["dataset"]).count() == 1
        assert not DatasetSplitMembership.objects.exists()

    def test_export_reads_only_selected_live_rows_and_columns(self, scopes):
        a, _, ca, _ = scopes
        train = split(ca, a)
        result(assign(ca, a, a["rows"][:1], [train["id"]]))
        exported = result(ca.get(path(a, "export/"), {"split_id": train["id"]}))
        assert exported["dataset_id"] == str(a["dataset"].id)
        assert exported["split"]["id"] == train["id"]
        assert exported["rows"] == [
            {"row_id": str(a["rows"][0].id), "fields": {"question": "splits-a-value-0"}}
        ]
        a["rows"][0].deleted = True
        a["rows"][0].save(update_fields=["deleted"])
        assert (
            result(ca.get(path(a, "export/"), {"split_id": train["id"]}))["rows"] == []
        )

    def test_invalid_requests_fail_without_writes(self, scopes):
        a, _, ca, _ = scopes
        for body in (
            {"name": "Bad name"},
            {"name": "none"},
            {"name": "x" * 31},
            {"name": "ok", "color": "not-a-color"},
            {"name": "ok", "version_id": "bogus"},
        ):
            assert ca.post(path(a), body, format="json").status_code == 400, body
        own = split(ca, a)
        duplicate = ca.post(path(a), {"name": "train"}, format="json")
        assert duplicate.status_code == 409, duplicate.content
        assert duplicate.json()["result"] == "A split with that name already exists."
        assert ca.patch(path(a, f"{own['id']}/"), {}, format="json").status_code == 400
        assert assign(ca, a, a["rows"], [own["id"]], [own["id"]]).status_code == 400
        assert assign(ca, a, a["rows"]).status_code == 400
        assert assign(ca, a, [], [own["id"]]).status_code == 400
        assert (
            ca.get(path(a, "membership/"), {"row_id": "not-a-uuid"}).status_code == 400
        )
        assert ca.get(path(a, "export/")).status_code == 400
        assert [s["name"] for s in result(ca.get(path(a)))["splits"]] == ["train"]
        assert result(ca.get(path(a)))["splits"][0]["row_count"] == 0

    def test_read_only_role_cannot_change_splits(self, access_scopes):
        a, _, clients = access_scopes
        own = split(clients["owner"], a)
        assert result(clients["viewer"].get(path(a)))["splits"][0]["id"] == own["id"]
        for response in (
            clients["viewer"].post(path(a), {"name": "blocked"}, format="json"),
            clients["viewer"].patch(
                path(a, f"{own['id']}/"), {"name": "blocked"}, format="json"
            ),
            clients["viewer"].delete(path(a, f"{own['id']}/")),
            assign(clients["viewer"], a, a["rows"], [own["id"]]),
        ):
            assert response.status_code == 403, response.content
        result(assign(clients["member"], a, a["rows"][:1], [own["id"]]))
        assert result(clients["owner"].get(path(a)))["splits"][0]["row_count"] == 1
        assert [s["name"] for s in result(clients["owner"].get(path(a)))["splits"]] == [
            "train"
        ]

    def test_row_membership_read_is_scoped_to_the_dataset(self, scopes):
        a, b, ca, cb = scopes
        own = split(ca, a)
        split(cb, b, "foreign")
        result(assign(ca, a, a["rows"][:1], [own["id"]]))
        assert result(row_splits(ca, a, a["rows"][0])) == {
            "row_id": str(a["rows"][0].id),
            "split_ids": [own["id"]],
        }
        assert result(row_splits(ca, a, a["rows"][1])) == {
            "row_id": str(a["rows"][1].id),
            "split_ids": [],
        }
        assert row_splits(ca, a, b["rows"][0]).status_code == 404

    def test_rename_preserves_saved_filter_and_referenced_split_is_not_deleted(
        self, scopes
    ):
        a, _, ca, _ = scopes
        own = split(ca, a)
        view = DatasetSavedView.objects.create(
            dataset=a["dataset"],
            created_by=a["user"],
            name="Train rows",
            state={"splits": "train,none"},
        )
        result(ca.patch(path(a, f"{own['id']}/"), {"name": "training"}, format="json"))
        view.refresh_from_db()
        assert view.state["splits"] == "training,none"
        assert ca.delete(path(a, f"{own['id']}/")).status_code == 400
        assert DatasetSplit.objects.filter(pk=own["id"]).exists()
        view.deleted = True
        view.save(update_fields=["deleted"])
        result(ca.delete(path(a, f"{own['id']}/")))
        assert not DatasetSplit.objects.filter(pk=own["id"]).exists()

    def test_split_changes_touch_the_dataset(self, scopes):
        a, _, ca, _ = scopes

        def stamp():
            return Dataset.no_workspace_objects.get(pk=a["dataset"].pk).updated_at

        before = stamp()
        own = split(ca, a)
        after_create = stamp()
        assert after_create > before
        result(assign(ca, a, a["rows"][:1], [own["id"]]))
        after_assign = stamp()
        assert after_assign > after_create
        result(ca.delete(path(a, f"{own['id']}/")))
        assert stamp() > after_assign


@pytest.mark.django_db
class TestDatasetWithNoWorkspace:
    """A dataset with no workspace is part of its organization's default
    workspace, so its splits open there too. Other workspaces and organizations
    still cannot reach it."""

    def test_default_workspace_member_writes_and_reads_splits(
        self, no_workspace_scopes
    ):
        a, _, clients = no_workspace_scopes
        member = clients["member"]
        assert result(member.get(path(a))) == {"splits": [], "no_split_count": 2}
        own = split(member, a)
        result(assign(member, a, a["rows"][:1], [own["id"]]))
        assert result(member.get(path(a)))["splits"][0]["row_count"] == 1
        a["dataset"].refresh_from_db()
        assert a["dataset"].workspace_id is None

    @pytest.mark.parametrize("actor", ["other_workspace", "foreign"])
    def test_other_workspaces_and_organizations_get_not_found(
        self, no_workspace_scopes, actor
    ):
        a, _, clients = no_workspace_scopes
        own = split(clients["member"], a)
        client = clients[actor]
        for response in (
            client.get(path(a)),
            client.post(path(a), {"name": "intrusion"}, format="json"),
            client.patch(path(a, f"{own['id']}/"), {"name": "taken"}, format="json"),
            client.delete(path(a, f"{own['id']}/")),
            assign(client, a, a["rows"][:1], [own["id"]]),
            row_splits(client, a, a["rows"][0]),
            client.get(path(a, "export/"), {"split_id": own["id"]}),
        ):
            assert response.status_code == 404, response.content
        assert [
            (s["id"], s["name"], s["row_count"])
            for s in result(clients["member"].get(path(a)))["splits"]
        ] == [(own["id"], "train", 0)]

    def test_default_workspace_user_who_cannot_edit_rows_cannot_change_splits(
        self, no_workspace_scopes
    ):
        a, _, clients = no_workspace_scopes
        # An organization Member whose default-workspace role is viewer cannot
        # edit rows and cells, so every split write is refused.
        assert not a["reader"].can_write_to_workspace(a["workspace"])
        reader = clients["reader"]
        assert result(reader.get(path(a))) == {"splits": [], "no_split_count": 2}
        own = split(clients["member"], a)
        for response in (
            reader.post(path(a), {"name": "blocked"}, format="json"),
            reader.patch(path(a, f"{own['id']}/"), {"name": "blocked"}, format="json"),
            reader.delete(path(a, f"{own['id']}/")),
            assign(reader, a, a["rows"][:1], [own["id"]]),
        ):
            assert response.status_code == 403, response.content
        assert [
            (s["id"], s["name"], s["row_count"])
            for s in result(reader.get(path(a)))["splits"]
        ] == [(own["id"], "train", 0)]

    def test_no_workspace_rows_are_never_admitted_from_a_non_default_workspace(
        self, no_workspace_scopes
    ):
        from model_hub.utils.workspace_scope import legacy_dataset_filter

        a, _, clients = no_workspace_scopes
        default, other = a["workspace"], a["other_workspace"]
        datasets = Dataset.no_workspace_objects.filter(pk=a["dataset"].pk)
        rows = Row.no_workspace_objects.filter(dataset=a["dataset"])
        by_row = "dataset__workspace"
        assert datasets.filter(legacy_dataset_filter(default)).count() == 1
        assert rows.filter(legacy_dataset_filter(default, by_row)).count() == 2
        assert not datasets.filter(legacy_dataset_filter(other)).exists()
        assert not rows.filter(legacy_dataset_filter(other, by_row)).exists()
        assert not datasets.filter(legacy_dataset_filter(None)).exists()
        own = split(clients["member"], a)
        result(assign(clients["member"], a, a["rows"][:1], [own["id"]]))
        projected = [{"row_id": str(a["rows"][0].id)}]
        project_split_membership(
            projected,
            a["dataset"],
            SimpleNamespace(organization=a["org"], workspace=default),
            lambda **_: None,
        )
        assert projected[0]["row_meta"]["split_ids"] == [own["id"]]
        with pytest.raises(PermissionDenied):
            project_split_membership(
                [{"row_id": str(a["rows"][0].id)}],
                a["dataset"],
                SimpleNamespace(organization=a["org"], workspace=other),
                lambda **_: None,
            )

    def test_default_workspace_viewer_reads_but_cannot_write(self, no_workspace_scopes):
        a, _, clients = no_workspace_scopes
        viewer = clients["viewer"]
        own = split(clients["member"], a)
        assert [s["id"] for s in result(viewer.get(path(a)))["splits"]] == [own["id"]]
        for response in (
            viewer.post(path(a), {"name": "blocked"}, format="json"),
            viewer.patch(path(a, f"{own['id']}/"), {"name": "blocked"}, format="json"),
            viewer.delete(path(a, f"{own['id']}/")),
            assign(viewer, a, a["rows"], [own["id"]]),
        ):
            assert response.status_code == 403, response.content
        assert result(viewer.get(path(a)))["splits"][0]["row_count"] == 0
