"""Row layouts live beside the grid views in one table and never mix with them.

Signs in with a real token: the workspace write check runs in authentication,
which ``force_authenticate`` skips.
"""

import hashlib
import json
import uuid
from types import SimpleNamespace

import pytest

from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.dataset_share import DatasetAccessRecord
from model_hub.models.dataset_views import DatasetSavedView
from model_hub.models.develop_dataset import Cell, Column, Row
from model_hub.serializers.dataset_views import (
    DatasetViewListResponseSerializer,
    DatasetViewResponseSerializer,
)
from model_hub.services.dataset_splits import update_saved_split_names
from model_hub.tests.test_datasets_list_query_folders_stars import (
    _create_user_with_membership,
    _jwt_client,
    _make_dataset,
    _setup_multi_tenant_env,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

VIEWS_URL = "/model-hub/r3/saved-views/"
GRID_STATE = {"density": "compact", "q": "refund"}
HTML = "<div id='out'></div><script>fa.onRow(function (row) {})</script>"


def _seat(env, role, level, ws_role, prefix):
    return _create_user_with_membership(
        env["org_a"],
        env["ws_a1"],
        org_role=role,
        org_level=level,
        ws_role=ws_role,
        ws_level=level,
        prefix=prefix,
    )


@pytest.fixture
def scope(db):
    env = _setup_multi_tenant_env()
    org, workspace = env["org_a"], env["ws_a1"]
    users = {
        "admin": env["admin_a1"],
        "viewer": env["viewer_a1"],
        "member": _seat(
            env,
            OrganizationRoles.MEMBER,
            Level.MEMBER,
            OrganizationRoles.WORKSPACE_MEMBER,
            "layout-member",
        ),
        "operator": _seat(
            env,
            OrganizationRoles.OPERATOR,
            Level.OPERATOR,
            OrganizationRoles.WORKSPACE_OPERATOR,
            "layout-operator",
        ),
        # An organization Member can hold a Viewer seat in one workspace.
        "seated": _create_user_with_membership(
            org,
            workspace,
            org_role=OrganizationRoles.MEMBER,
            org_level=Level.MEMBER,
            ws_role=OrganizationRoles.WORKSPACE_VIEWER,
            ws_level=Level.WORKSPACE_VIEWER,
            prefix="layout-seated",
        ),
    }
    dataset = _make_dataset(org, workspace, env["admin_a1"], "Tickets")
    column = Column.no_workspace_objects.create(
        name="message",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
    )
    return SimpleNamespace(
        env=env,
        org=org,
        workspace=workspace,
        dataset=dataset,
        column=column,
        users=users,
        **{name: _jwt_client(user, org, workspace) for name, user in users.items()},
    )


def _layout(scope, **changes):
    """A layout as the Customize panel sends it."""
    return {
        "v": 1,
        "row_kind": "row",
        "columns": 2,
        "fields": [
            {
                "column_id": str(scope.column.id),
                "column_name": "message",
                "view": "markdown",
                "side": "right",
                "hidden": False,
            }
        ],
        "controls": [
            {
                "id": "ctl_1",
                "label": "Mark as refund",
                "kind": "set_field",
                "column_id": str(scope.column.id),
                "value": "refund",
            }
        ],
        **changes,
    }


def _post(scope, client, *, surface="rowLayout", **changes):
    body = {
        "surface": surface,
        "scope": str(scope.dataset.id),
        "name": "Refund review",
        "state": GRID_STATE if surface == "grid" else {"layout": _layout(scope)},
        "shared": False,
        **changes,
    }
    return client.post(VIEWS_URL, body, format="json")


def _saved(scope, client, **changes):
    response = _post(scope, client, **changes)
    assert response.status_code == 200, response.json()
    DatasetViewResponseSerializer(data=response.json()).is_valid(raise_exception=True)
    return response.json()["result"]


def _put(scope, client, view_id, **changes):
    body = {
        "surface": "rowLayout",
        "name": "Refund review",
        "state": {"layout": _layout(scope, columns=1)},
        "shared": False,
        **changes,
    }
    return client.put(f"{VIEWS_URL}{view_id}/", body, format="json")


def _listed(scope, client, surface="rowLayout", **params):
    response = client.get(
        VIEWS_URL, {"surface": surface, "scope": str(scope.dataset.id), **params}
    )
    assert response.status_code == 200, response.json()
    DatasetViewListResponseSerializer(data=response.json()).is_valid(
        raise_exception=True
    )
    return response.json()["result"]


def _stored(view_id):
    return DatasetSavedView.objects.get(id=view_id)


def test_member_creates_changes_and_deletes_a_shared_layout(scope):
    created = _saved(scope, scope.member, shared=True)
    assert created["surface"] == "rowLayout"
    assert created["name"] == "Refund review"
    assert created["state"] == {"layout": _layout(scope)}
    assert (created["shared"], created["mine"], created["can_delete"]) == (
        True,
        True,
        True,
    )

    changed = _put(
        scope, scope.member, created["id"], name="Refund triage", shared=True
    )
    assert changed.status_code == 200, changed.json()
    DatasetViewResponseSerializer(data=changed.json()).is_valid(raise_exception=True)
    result = changed.json()["result"]
    assert result["id"] == created["id"]
    assert result["created_at"] == created["created_at"]
    assert result["name"] == "Refund triage"
    assert result["state"]["layout"]["columns"] == 1

    (seen,) = _listed(scope, scope.viewer)["results"]
    assert seen["id"] == created["id"]
    assert seen["name"] == "Refund triage"
    assert seen["state"] == result["state"]
    assert (seen["mine"], seen["can_delete"]) == (False, False)

    deleted = scope.member.delete(f"{VIEWS_URL}{created['id']}/")
    assert deleted.status_code == 200, deleted.json()
    assert _listed(scope, scope.member)["results"] == []
    assert _put(scope, scope.member, created["id"]).status_code == 404

    restored = scope.member.post(
        VIEWS_URL,
        {
            "surface": "rowLayout",
            "scope": str(scope.dataset.id),
            "restore_id": created["id"],
        },
        format="json",
    )
    assert restored.status_code == 200, restored.json()
    assert restored.json()["result"]["name"] == "Refund triage"


def test_a_change_can_make_a_shared_layout_private_and_back(scope):
    layout = _saved(scope, scope.member, shared=True)
    assert _put(scope, scope.member, layout["id"]).status_code == 200
    assert _listed(scope, scope.admin)["results"] == []
    assert _put(scope, scope.member, layout["id"], shared=True).status_code == 200
    assert [v["id"] for v in _listed(scope, scope.admin)["results"]] == [layout["id"]]


def test_layouts_and_grid_views_never_share_a_list(scope):
    layout = _saved(scope, scope.member, shared=True)
    # The same person may give a grid view the same name.
    grid = _saved(scope, scope.member, surface="grid", shared=True)
    # A row stored without the marker is a grid view, whatever its state holds.
    unmarked = DatasetSavedView.objects.create(
        dataset=scope.dataset,
        created_by=scope.users["member"],
        name="Unmarked",
        state={"layout": {"density": "tall"}},
        shared=True,
    )

    for client in (scope.member, scope.viewer, scope.admin):
        grids = _listed(scope, client, "grid")["results"]
        assert [v["id"] for v in grids] == [grid["id"], str(unmarked.id)]
        assert {v["surface"] for v in grids} == {"grid"}
        (seen,) = _listed(scope, client)["results"]
        assert seen["id"] == layout["id"]
        assert "surface" not in seen["state"]


def test_paging_follows_one_surface(scope):
    layouts, grids = [], []
    for number in range(3):
        name = f"View {number}"
        layouts.append(_saved(scope, scope.member, name=name)["id"])
        grids.append(_saved(scope, scope.member, surface="grid", name=name)["id"])

    for surface, expected in (("rowLayout", layouts), ("grid", grids)):
        seen, after = [], {}
        for _ in expected:
            page = _listed(scope, scope.member, surface, page_size=1, **after)
            seen.extend(v["id"] for v in page["results"])
            after = {"after": page["next"]}
        assert seen == expected
        assert page["next"] is None

    crossed = scope.member.get(
        VIEWS_URL,
        {"surface": "grid", "scope": str(scope.dataset.id), "after": layouts[0]},
    )
    assert crossed.status_code == 404


def test_one_surface_cannot_change_or_restore_the_other(scope):
    layout = _saved(scope, scope.member)
    grid = _saved(scope, scope.member, surface="grid")

    as_grid = _put(scope, scope.member, layout["id"], surface="grid", state=GRID_STATE)
    assert as_grid.status_code == 404
    assert _put(scope, scope.member, grid["id"]).status_code == 404
    assert _stored(grid["id"]).state == GRID_STATE

    DatasetSavedView.objects.filter(id=layout["id"]).update(deleted=True)
    restored = scope.member.post(
        VIEWS_URL,
        {
            "surface": "grid",
            "scope": str(scope.dataset.id),
            "restore_id": layout["id"],
        },
        format="json",
    )
    assert restored.status_code == 404
    assert _stored(layout["id"]).deleted is True


def test_a_grid_view_can_be_changed_by_its_author_under_the_same_rules(scope):
    grid = _saved(scope, scope.member, surface="grid", shared=True)
    change = {"surface": "grid", "name": "Open refunds", "shared": True}
    refused = _put(scope, scope.admin, grid["id"], state={"q": "x"}, **change)
    assert refused.status_code == 403
    changed = _put(scope, scope.member, grid["id"], state={"q": "open"}, **change)
    assert changed.status_code == 200, changed.json()
    assert changed.json()["result"]["state"] == {"q": "open"}
    unknown = _put(
        scope, scope.member, grid["id"], state={"surface": "rowLayout"}, **change
    )
    assert unknown.status_code == 400
    assert _stored(grid["id"]).state == {"q": "open"}


@pytest.mark.parametrize("reader", ["viewer", "operator", "seated"])
def test_a_read_only_role_keeps_only_private_layouts(scope, reader):
    client, user = getattr(scope, reader), scope.users[reader]
    own = _saved(scope, client)
    assert (own["mine"], own["can_delete"]) == (True, True)
    assert _put(scope, client, own["id"], name="Mine").status_code == 200

    assert _post(scope, client, name="All", shared=True).status_code == 403
    assert _put(scope, client, own["id"], shared=True).status_code == 403
    assert _stored(own["id"]).shared is False
    # Nobody else sees it, an administrator neither.
    assert _listed(scope, scope.admin)["results"] == []
    assert _put(scope, scope.admin, own["id"]).status_code == 404
    assert scope.admin.delete(f"{VIEWS_URL}{own['id']}/").status_code == 404
    assert scope.member.delete(f"{VIEWS_URL}{own['id']}/").status_code == 404

    # Shared by this person before their role was lowered.
    DatasetSavedView.objects.filter(id=own["id"]).update(shared=True)
    (seen,) = _listed(scope, client)["results"]
    assert (seen["mine"], seen["can_delete"]) == (True, False)
    assert _put(scope, client, own["id"], shared=False).status_code == 403
    assert client.delete(f"{VIEWS_URL}{own['id']}/").status_code == 403
    stored = _stored(own["id"])
    assert (stored.shared, stored.deleted) == (True, False)
    assert stored.created_by_id == user.id


def test_only_the_author_changes_a_shared_layout(scope):
    layout = _saved(scope, scope.member, shared=True)
    before = _stored(layout["id"]).state
    for client in (scope.admin, scope.viewer, scope.operator):
        refused = _put(scope, client, layout["id"], shared=True)
        assert refused.status_code == 403, refused.json()
    assert _stored(layout["id"]).state == before
    for client in (scope.viewer, scope.operator):
        assert client.delete(f"{VIEWS_URL}{layout['id']}/").status_code == 403
    # An administrator may take a shared one away, as with grid views.
    assert scope.admin.delete(f"{VIEWS_URL}{layout['id']}/").status_code == 200


def test_another_organization_reaches_no_layout(scope):
    layout = _saved(scope, scope.member, shared=True)
    env = scope.env
    other = _jwt_client(env["admin_b"], env["org_b"], env["ws_b"])
    listed = other.get(
        VIEWS_URL, {"surface": "rowLayout", "scope": str(scope.dataset.id)}
    )
    assert listed.status_code == 404
    assert _post(scope, other).status_code == 404
    assert _put(scope, other, layout["id"], shared=True).status_code == 404
    assert other.delete(f"{VIEWS_URL}{layout['id']}/").status_code == 404
    assert _stored(layout["id"]).deleted is False


@pytest.mark.parametrize("surface", ["rowLayout", "grid"])
def test_a_dataset_closed_to_a_person_shows_them_no_views(scope, surface):
    _saved(scope, scope.admin, surface=surface, shared=True)
    assert len(_listed(scope, scope.member, surface)["results"]) == 1
    DatasetAccessRecord.objects.create(
        dataset=scope.dataset, workspace_level="none", grants=[]
    )
    listed = scope.member.get(
        VIEWS_URL, {"surface": surface, "scope": str(scope.dataset.id)}
    )
    assert listed.status_code in (403, 404)
    assert "Refund review" not in listed.content.decode()
    assert _post(scope, scope.member, surface=surface).status_code in (403, 404)
    assert len(_listed(scope, scope.admin, surface)["results"]) == 1


def test_a_name_is_free_again_only_after_its_layout_is_gone(scope):
    first = _saved(scope, scope.member)
    taken = _post(scope, scope.member)
    assert taken.status_code == 409
    assert taken.json()["message"] == "A layout with that name already exists."
    second = _saved(scope, scope.member, name="Second")
    assert _put(scope, scope.member, second["id"]).status_code == 409
    assert _listed(scope, scope.member)["results"][1]["name"] == "Second"
    # Another person's own layout may have the same name.
    _saved(scope, scope.viewer)
    assert scope.member.delete(f"{VIEWS_URL}{first['id']}/").status_code == 200
    assert _put(scope, scope.member, second["id"]).status_code == 200


def test_a_change_names_every_field(scope):
    layout = _saved(scope, scope.member, shared=True)
    body = {
        "surface": "rowLayout",
        "name": "Refund review",
        "state": {"layout": _layout(scope)},
        "shared": True,
    }
    for missing in body:
        partial = {k: v for k, v in body.items() if k != missing}
        response = scope.member.put(
            f"{VIEWS_URL}{layout['id']}/", partial, format="json"
        )
        assert response.status_code == 400, missing
    assert _stored(layout["id"]).shared is True


def test_a_full_size_renderer_is_stored_with_the_digest_of_its_code(scope):
    html = HTML + "é" * ((64 * 1024 - len(HTML)) // 2)
    renderer = {"html": html, "height": 240, "author": "Asha", "sha256": "claimed"}
    fields = _layout(scope)["fields"] * 300
    layout = _layout(scope, renderer=renderer, fields=fields)
    saved = _saved(scope, scope.member, state={"layout": layout})
    assert saved["state"]["layout"]["renderer"] == {
        **renderer,
        "sha256": hashlib.sha256(html.encode()).hexdigest(),
    }

    changed = _put(
        scope,
        scope.member,
        saved["id"],
        state={
            "layout": {
                **saved["state"]["layout"],
                "renderer": {
                    **saved["state"]["layout"]["renderer"],
                    "html": "<p>new</p>",
                },
            }
        },
    )
    assert changed.status_code == 200, changed.json()
    assert (
        changed.json()["result"]["state"]["layout"]["renderer"]["sha256"]
        == hashlib.sha256(b"<p>new</p>").hexdigest()
    )

    larger = _layout(scope, renderer={"html": html + "é", "height": 240})
    refused = _post(scope, scope.member, name="Large", state={"layout": larger})
    assert refused.status_code == 400
    assert "64 KiB" in refused.json()["message"]


def test_a_layout_outlives_a_deleted_column(scope):
    layout = _saved(scope, scope.member)
    scope.column.deleted = True
    scope.column.save(update_fields=["deleted"])
    assert scope.member.delete(f"{VIEWS_URL}{layout['id']}/").status_code == 200
    restored = scope.member.post(
        VIEWS_URL,
        {
            "surface": "rowLayout",
            "scope": str(scope.dataset.id),
            "restore_id": layout["id"],
        },
        format="json",
    )
    assert restored.status_code == 200, restored.json()
    assert restored.json()["result"]["state"] == layout["state"]


def test_renaming_or_removing_a_split_leaves_layouts_alone(scope):
    layout = _saved(scope, scope.member)
    before = _stored(layout["id"]).state
    update_saved_split_names(scope.dataset, "train", "training")
    update_saved_split_names(scope.dataset, "train")
    assert _stored(layout["id"]).state == before


def test_a_layout_button_change_is_saved_with_a_version(scope):
    """The change a button adds (controlOps.js controlOp), as Save version sends it."""
    row = Row.objects.create(dataset=scope.dataset, order=0)
    cell = Cell.objects.create(
        dataset=scope.dataset, row=row, column=scope.column, value="open"
    )
    layout = _saved(scope, scope.member, shared=True)
    (button,) = layout["state"]["layout"]["controls"]
    body = {
        "base_version_id": None,
        "operations": [
            {
                "op": "update_cell",
                "row_id": str(row.id),
                "column_id": button["column_id"],
                "value": button["value"],
                "source": {
                    "kind": "layout",
                    "layout_id": layout["id"],
                    "name": layout["name"],
                },
            }
        ],
    }
    versions = f"/model-hub/datasets/{scope.dataset.id}/versions/"
    refused = scope.viewer.post(versions, body, format="json")
    assert refused.status_code == 403, refused.content
    cell.refresh_from_db()
    assert cell.value == "open"

    response = scope.member.post(versions, body, format="json")
    assert response.status_code == 201, response.content
    cell.refresh_from_db()
    assert cell.value == "refund"


def test_status_and_tag_button_changes_are_saved_with_the_other_changes(scope):
    """Every status and the longest tag a stored layout may hold can be saved."""
    row = Row.objects.create(dataset=scope.dataset, order=0)
    cell = Cell.objects.create(
        dataset=scope.dataset, row=row, column=scope.column, value="open"
    )
    review = {"id": "ctl_1", "label": "Review", "kind": "set_status"}
    archive = {"id": "ctl_2", "label": "Archive", "kind": "set_status"}
    tag = {"id": "ctl_3", "label": "Tag it", "kind": "add_tag", "tag": "t" * 64}
    controls = [
        {**review, "status": "needs_review"},
        {**archive, "status": "archived", "reason": "Duplicate"},
        tag,
    ]
    layout = _saved(
        scope,
        scope.member,
        state={"layout": _layout(scope, controls=controls)},
        shared=True,
    )
    first, second, third = layout["state"]["layout"]["controls"]
    ids = [str(row.id)]
    operations = [
        {"op": "set_status", "row_ids": ids, "status": first["status"]},
        {
            "op": "set_status",
            "row_ids": ids,
            "status": second["status"],
            "reason": second["reason"],
        },
        {"op": "set_tags", "row_ids": ids, "add": [third["tag"]], "remove": []},
        {
            "op": "update_cell",
            "row_id": str(row.id),
            "column_id": str(scope.column.id),
            "value": "typed by hand",
        },
    ]
    versions = f"/model-hub/datasets/{scope.dataset.id}/versions/"
    response = scope.member.post(
        versions,
        {"base_version_id": None, "operations": operations},
        format="json",
    )
    assert response.status_code == 201, response.content
    row.refresh_from_db()
    cell.refresh_from_db()
    assert row.metadata["status"] == "archived"
    assert row.metadata["status_reason"] == "Duplicate"
    assert row.metadata["metadata"]["tags"] == ["t" * 64]
    assert cell.value == "typed by hand"


FIELD = {"column_id": "c", "column_name": "n", "view": "auto", "side": "left"}
BUTTON = {"id": "ctl_1", "label": "Go"}


@pytest.mark.parametrize(
    "change",
    [
        {"v": 2},
        {"v": True},
        {"row_kind": "grid"},
        {"columns": 3},
        {"theme": "dark"},
        {"fields": None},
        {"fields": ["message"]},
        {"fields": [{**FIELD, "column_id": None}]},
        {"fields": [{**FIELD, "column_name": {"a": 1}}]},
        {"fields": [{**FIELD, "label": ["not", "text"]}]},
        {"fields": [{**FIELD, "side": "middle"}]},
        {"fields": [{**FIELD, "hidden": "yes"}]},
        {"fields": [{**FIELD, "query": "x"}]},
        {"controls": {"id": "ctl_1"}},
        {"controls": [{**BUTTON, "kind": "delete_rows"}]},
        {"controls": [{**BUTTON, "kind": "set_field", "column_id": "c"}]},
        {"controls": [{**BUTTON, "kind": "add_tag", "tag": "t", "value": "v"}]},
        {"controls": [{**BUTTON, "kind": "add_tag", "tag": "t" * 65}]},
        {"controls": [{**BUTTON, "kind": "set_status", "status": ""}]},
        {"controls": [{**BUTTON, "kind": "set_status", "status": "done"}]},
        {"controls": [{**BUTTON, "kind": "set_status", "status": "archived"}]},
        {"renderer": "<p>"},
        {"renderer": {"html": "<p>", "height": 5}},
        {"renderer": {"html": 5, "height": 240}},
        {"renderer": {"html": "<p>", "height": 240, "src": "https://x.test"}},
    ],
)
def test_a_layout_other_people_cannot_draw_is_refused(scope, change):
    response = _post(
        scope, scope.member, state={"layout": _layout(scope, **change)}, shared=True
    )
    assert response.status_code == 400, response.json()
    assert not DatasetSavedView.objects.exists()


@pytest.mark.parametrize("text", ["a\x00b", "\ud800"])
def test_text_the_database_cannot_store_is_refused(scope, text):
    renderer = {"html": text, "height": 240}
    body = {
        "surface": "rowLayout",
        "scope": str(scope.dataset.id),
        "name": "Refund review",
        "state": {"layout": _layout(scope, renderer=renderer)},
    }
    # As a browser sends it: these characters are escaped in the JSON text.
    response = scope.member.post(
        VIEWS_URL, json.dumps(body), content_type="application/json"
    )
    assert response.status_code == 400, response.content
    assert "cannot be stored" in response.json()["message"]
    assert not DatasetSavedView.objects.exists()


@pytest.mark.parametrize(
    "state",
    [
        {},
        [],
        {"layout": None},
        {"layout": {}, "surface": "grid"},
        {"q": "refund"},
    ],
)
def test_a_layout_state_holds_only_a_layout(scope, state):
    assert _post(scope, scope.member, state=state).status_code == 400
    assert not DatasetSavedView.objects.exists()


def test_a_layout_name_fits_the_column(scope):
    assert _saved(scope, scope.member, name="n" * 110)["name"] == "n" * 110
    refused = _post(scope, scope.member, name="n" * 111)
    assert refused.status_code == 400
    assert "110 characters" in refused.json()["message"]
    unknown = scope.member.get(
        VIEWS_URL, {"surface": "matrix", "scope": str(uuid.uuid4())}
    )
    assert unknown.status_code == 400
