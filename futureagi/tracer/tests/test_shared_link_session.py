"""Public share links for sessions behave like trace links.

A session link is issued once (only its digest is stored), is bound to the
project it was authorized in, is unique while live (409), rotates and
revokes, and every public read passes through the project's current privacy
projection. Real Django + Postgres fixtures; the shared trace sub-view's
ClickHouse read is stubbed. Bearers are synthetic and never logged.
"""

import hashlib
import logging
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.models.shared_link import ResourceType, SharedLink
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession

pytestmark = pytest.mark.django_db

URL = "/tracer/shared-links/"
PII = "jane.roe.session@example.com"
PLAIN = "session refund plan content"


@pytest.fixture(autouse=True)
def _legacy_sessions_only():
    """These cases use Postgres rows; the ClickHouse seams find nothing.

    Sessions that live in ClickHouse are covered by test_shared_link_session_ch.
    """
    with (
        patch("tracer.views.shared_link._ch_session_fields", return_value=None),
        patch("tracer.views.shared_link._ch_session_members", return_value=[]),
    ):
        yield


def _create(client, resource_id, access_type="public"):
    return client.post(
        URL,
        {
            "resource_type": "session",
            "resource_id": str(resource_id),
            "access_type": access_type,
        },
        format="json",
    )


def _share(client, session, access_type="public"):
    response = _create(client, session.id, access_type)
    assert response.status_code == 201, response.content
    return response.json()["result"]


def _resolve(api_client, token):
    return api_client.get(f"/tracer/shared/{token}/")


@pytest.fixture
def traces(trace_session, observe_project):
    """Three traces of the session, created out of order, started in order."""
    now = timezone.now()
    made = []
    for name, offset in (("third", 3), ("first", 1), ("second", 2)):
        made.append(
            Trace.objects.create(
                project=observe_project,
                session=trace_session,
                name=name,
                input={"prompt": f"{PLAIN} {PII} {name}"},
                output={"response": f"{PLAIN} {name}"},
            )
        )
        Trace.objects.filter(pk=made[-1].pk).update(
            created_at=now + timedelta(minutes=offset)
        )
    return made


def test_session_is_a_resource_type():
    assert ResourceType.SESSION.value == "session"


def test_create_issues_bearer_once_and_stores_only_its_digest(
    auth_client, trace_session, traces
):
    created = _share(auth_client, trace_session)
    bearer = created["token"]
    assert bearer and created["share_url"].endswith(f"/shared/{bearer}")

    row = SharedLink._base_manager.get(pk=created["id"])
    assert row.resource_type == "session"
    assert row.token is None
    assert row.token_hash == hashlib.sha256(bearer.encode()).hexdigest()
    assert row.trace_project_id == trace_session.project_id

    listed = auth_client.get(
        URL, {"resource_type": "session", "resource_id": str(trace_session.id)}
    ).json()["result"]
    assert [item["id"] for item in listed] == [created["id"]]
    assert listed[0]["token"] is None and listed[0]["share_url"] is None
    assert bearer not in str(listed)


def test_second_live_link_is_409_and_revoke_frees_it(
    auth_client, trace_session, traces
):
    first = _share(auth_client, trace_session)
    second = _create(auth_client, trace_session.id, "restricted")
    assert second.status_code == 409, second.content
    assert second.json()["code"] == "active_link_exists"
    assert first["token"] not in second.content.decode()
    assert (
        SharedLink._base_manager.filter(
            resource_type="session", resource_id=str(trace_session.id)
        ).count()
        == 1
    )

    assert auth_client.delete(f"{URL}{first['id']}/").status_code == 200
    assert _create(auth_client, trace_session.id).status_code == 201


def test_unknown_or_malformed_session_is_not_found(auth_client):
    assert _create(auth_client, uuid.uuid4()).status_code == 404
    assert _create(auth_client, "not-a-uuid").status_code == 404


def test_session_of_another_organization_is_refused(auth_client, db):
    other_org = Organization.objects.create(name="Other Org")
    other_project = Project.objects.create(
        name="Other",
        organization=other_org,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    foreign = TraceSession.objects.create(project=other_project, name="Foreign")
    assert _create(auth_client, foreign.id).status_code == 404


def test_public_read_lists_traces_in_order(
    auth_client, api_client, trace_session, traces
):
    token = _share(auth_client, trace_session)["token"]
    response = _resolve(api_client, token)
    assert response.status_code == 200, response.content
    body = response.json()
    assert body["resource_type"] == "session"
    assert body["resource_id"] == str(trace_session.id)
    assert body["access_type"] == "public"
    data = body["data"]
    assert data["session_id"] == str(trace_session.id)
    assert data["project"]["id"] == str(trace_session.project_id)
    assert [t["name"] for t in data["traces"]] == ["first", "second", "third"]
    ids = {str(t.id): t.name for t in traces}
    assert [ids[t["trace_id"]] for t in data["traces"]] == ["first", "second", "third"]
    for entry in data["traces"]:
        assert entry["start_time"]
        assert PLAIN in str(entry["input"])


def test_public_read_applies_hide_io(auth_client, api_client, trace_session, traces):
    token = _share(auth_client, trace_session)["token"]
    project = trace_session.project
    project.metadata = {"pii_redaction_enabled": True, "pii_redaction_mode": "hide_io"}
    project.save()

    data = _resolve(api_client, token).json()["data"]
    text = str(data)
    assert PLAIN not in text and PII not in text
    # structure survives
    assert [t["name"] for t in data["traces"]] == ["first", "second", "third"]


def test_public_read_fails_closed_when_policy_unreadable(
    auth_client, api_client, trace_session, traces
):
    token = _share(auth_client, trace_session)["token"]
    with patch(
        "tracer.utils.shared_trace_projection._redaction_mode",
        side_effect=RuntimeError("down"),
    ):
        text = str(_resolve(api_client, token).json()["data"])
    assert PLAIN not in text and PII not in text


def test_restricted_session_link_needs_authentication(
    auth_client, api_client, trace_session, traces
):
    token = _share(auth_client, trace_session, "restricted")["token"]
    assert _resolve(api_client, token).status_code == 401
    assert _resolve(auth_client, token).status_code == 200


def test_rotate_replaces_bearer(auth_client, api_client, trace_session, traces):
    created = _share(auth_client, trace_session)
    rotated = auth_client.post(f"{URL}{created['id']}/rotate/").json()["result"]
    assert rotated["token"] and rotated["token"] != created["token"]
    assert rotated["token_revision"] == created["token_revision"] + 1
    assert _resolve(api_client, created["token"]).status_code == 404
    assert _resolve(api_client, rotated["token"]).status_code == 200
    row = SharedLink._base_manager.get(pk=created["id"])
    assert row.token is None
    assert row.token_hash == hashlib.sha256(rotated["token"].encode()).hexdigest()


def test_revoked_and_expired_links_are_gone(
    auth_client, api_client, trace_session, traces
):
    created = _share(auth_client, trace_session)
    SharedLink._base_manager.filter(pk=created["id"]).update(
        expires_at=timezone.now() - timedelta(minutes=1)
    )
    assert _resolve(api_client, created["token"]).status_code == 410
    SharedLink._base_manager.filter(pk=created["id"]).update(expires_at=None)
    assert _resolve(api_client, created["token"]).status_code == 200

    assert auth_client.delete(f"{URL}{created['id']}/").status_code == 200
    assert _resolve(api_client, created["token"]).status_code == 410
    assert auth_client.post(f"{URL}{created['id']}/rotate/").status_code == 400


def test_unbound_link_fails_closed(auth_client, api_client, trace_session, traces):
    created = _share(auth_client, trace_session)
    SharedLink._base_manager.filter(pk=created["id"]).update(trace_project_id=None)
    assert _resolve(api_client, created["token"]).status_code == 404
    listed = auth_client.get(URL, {"resource_type": "session"}).json()["result"]
    assert listed == []


def test_session_moved_to_another_project_is_refused(
    auth_client, api_client, trace_session, traces, organization, workspace
):
    token = _share(auth_client, trace_session)["token"]
    other = Project.objects.create(
        name="Elsewhere",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    TraceSession.objects.filter(pk=trace_session.pk).update(project=other)
    assert _resolve(api_client, token).status_code == 404


def test_traces_of_another_project_are_not_listed(
    auth_client, api_client, trace_session, traces, project
):
    foreign = Trace.objects.create(
        project=project, session=trace_session, name="foreign", input={}, output={}
    )
    token = _share(auth_client, trace_session)["token"]
    data = _resolve(api_client, token).json()["data"]
    assert str(foreign.id) not in str(data)


def test_trace_opens_through_the_session_link(
    auth_client, api_client, trace_session, traces, project
):
    token = _share(auth_client, trace_session)["token"]
    member = traces[0]
    foreign = Trace.objects.create(project=project, name="elsewhere")
    stub = {"trace": {"id": str(member.id)}, "observation_spans": []}
    with patch(
        "tracer.views.shared_link._resolve_shared_trace", return_value=stub
    ) as read:
        ok = api_client.get(f"/tracer/shared/{token}/traces/{member.id}/")
        assert ok.status_code == 200, ok.content
        assert read.call_args.args[2] == str(trace_session.project_id)
        for other in (foreign.id, uuid.uuid4(), "nope"):
            miss = api_client.get(f"/tracer/shared/{token}/traces/{other}/")
            assert miss.status_code == 404
    # a revoked link opens nothing
    link = SharedLink._base_manager.get(resource_type="session")
    auth_client.delete(f"{URL}{link.id}/")
    gone = api_client.get(f"/tracer/shared/{token}/traces/{member.id}/")
    assert gone.status_code == 410


def test_trace_link_cannot_open_other_traces_of_a_session(
    auth_client, api_client, trace_session, traces
):
    # The sub-route stays closed for resource types that do not own it.
    created = auth_client.post(
        URL,
        {"resource_type": "project", "resource_id": str(trace_session.project_id)},
        format="json",
    ).json()["result"]
    response = api_client.get(
        f"/tracer/shared/{created['token']}/traces/{traces[0].id}/"
    )
    assert response.status_code in (401, 404)


def test_bearer_never_reaches_logs(
    auth_client, api_client, trace_session, traces, capfd
):
    records = []

    class _Collect(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = _Collect(level=logging.DEBUG)
    root = logging.getLogger()
    previous = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        created = _share(auth_client, trace_session)
        bearer = created["token"]
        rotated = auth_client.post(f"{URL}{created['id']}/rotate/").json()["result"]
        _resolve(api_client, bearer)
        _resolve(api_client, rotated["token"])
    finally:
        root.removeHandler(handler)
        root.setLevel(previous)
    out, err = capfd.readouterr()
    logged = "\n".join(records)
    for secret in (bearer, rotated["token"]):
        assert secret not in logged
        assert secret not in out and secret not in err
