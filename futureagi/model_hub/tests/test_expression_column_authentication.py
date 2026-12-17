"""Expression previews through real sign-in: a Viewer reads, never writes.

These requests carry a real access token, so the authentication write guard
runs: only a body the handler's own schema reads as a preview skips it.
"""

import pytest
from rest_framework.test import APIClient

from model_hub.models.develop_dataset import Cell, Column
from model_hub.tests.test_expression_columns import (
    PASSWORD,
    _member,
    _tenant,
    body,
    path,
)
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context


def signed_in(user, tenant):
    client = APIClient(HTTP_HOST="localhost")
    login = client.post(
        "/accounts/token/", {"email": user.email, "password": PASSWORD}, format="json"
    )
    assert login.status_code == 200, login.content
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {login.data['access']}",
        HTTP_X_ORGANIZATION_ID=str(tenant["org"].id),
        HTTP_X_WORKSPACE_ID=str(tenant["workspace"].id),
    )
    return client


def counts(tenant):
    return (
        Column.no_workspace_objects.filter(dataset=tenant["dataset"]).count(),
        Cell.no_workspace_objects.filter(dataset=tenant["dataset"]).count(),
    )


@pytest.fixture
def signed(db):
    a, b = _tenant("auth-a"), _tenant("auth-b")
    viewer = _member(a, "viewer", Level.VIEWER, Level.VIEWER, "workspace_viewer")
    writer = _member(a, "writer", Level.MEMBER, Level.MEMBER, "workspace_member")
    try:
        yield (
            a,
            b,
            {
                "viewer": signed_in(viewer, a),
                "writer": signed_in(writer, a),
                "foreign": signed_in(b["user"], b),
            },
        )
    finally:
        clear_workspace_context()


@pytest.mark.django_db
def test_signed_in_viewer_previews_but_cannot_create(signed):
    a, _b, clients = signed
    before = counts(a)
    preview = clients["viewer"].post(path(a), body(dry_run=True), format="json")
    assert preview.status_code == 200, preview.content
    assert [c["output"] for c in preview.json()["result"]["preview_results"]] == [
        "14",
        "14",
    ]
    created = clients["viewer"].post(path(a), body(), format="json")
    assert created.status_code == 403, created.content
    assert counts(a) == before


@pytest.mark.django_db
@pytest.mark.parametrize(
    "extra",
    [
        {"dry_run": "true", "unexpected": True},
        {"dry_run": False},
        {"dry_run": True, "first_n_rows": 0},
    ],
)
def test_preview_marker_does_not_exempt_other_bodies(signed, extra):
    # Only a body the handler validates as a preview skips the write guard;
    # an invalid or non-preview body from a Viewer is refused before the view.
    a, _b, clients = signed
    before = counts(a)
    response = clients["viewer"].post(path(a), body(**extra), format="json")
    assert response.status_code == 403, response.content
    assert counts(a) == before


@pytest.mark.django_db
def test_signed_in_writer_creates_and_other_tenant_is_refused(signed):
    a, b, clients = signed
    created = clients["writer"].post(path(a), body(), format="json")
    assert created.status_code == 200, created.content
    after = counts(a)
    assert after == (2, 4)
    for dry_run in (True, False):
        # Another organization's member, in their own workspace, cannot see
        # this dataset: the same 404 as a dataset that does not exist.
        foreign = clients["foreign"].post(path(a), body(dry_run=dry_run), format="json")
        assert foreign.status_code == 404, foreign.content
        assert foreign.json() == {"status": False, "result": "Dataset not found"}
        assert counts(a) == after
    own = clients["foreign"].post(path(b), body(dry_run=True), format="json")
    assert own.status_code == 200, own.content
