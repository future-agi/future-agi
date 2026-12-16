"""Public, API-key trace deletion (GDPR erasure).

``DELETE /tracer/public/v1/projects/<project_id>/traces/<trace_id>`` and the bulk
``POST /tracer/public/v1/projects/<project_id>/traces/delete`` soft-delete traces
through the same tree soft-delete the Observe UI uses, scoped and
authenticated exactly like the public query API.
"""

import json
import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from accounts.models.audit_log import AuditLog
from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace

BASE = "/tracer/public/v1/projects"
SECRET_TEXT = "very private customer prompt"
AUDIT_ACTION = "tracer.traces_deleted"

pytestmark = pytest.mark.django_db


def _new_key(organization, user, name="Trace Delete Key"):
    secret = f"secret_{uuid.uuid4().hex}"
    key = OrgApiKey.objects.create(
        organization=organization,
        user=user,
        api_key=f"td_{uuid.uuid4().hex}",
        secret_key=secret,
        name=name,
        enabled=True,
        type="user",
    )
    return key, secret


@pytest.fixture
def key_client(organization, user):
    key, secret = _new_key(organization, user)
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=secret)
    return client


def _project(organization, workspace, name):
    return Project.no_workspace_objects.create(
        name=f"{name} {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _trace(project, name="trace"):
    trace = Trace.no_workspace_objects.create(
        project=project,
        name=name,
        input={"prompt": SECRET_TEXT},
        output={"text": SECRET_TEXT},
    )
    ObservationSpan.no_workspace_objects.create(
        id=uuid.uuid4().hex,
        project=project,
        trace=trace,
        name="root",
        observation_type="llm",
        # In the past, inside the public API's default time window.
        start_time=timezone.now() - timedelta(minutes=10),
        input={"prompt": SECRET_TEXT},
    )
    return trace


@pytest.fixture
def world(organization, user, workspace):
    project = _project(organization, workspace, "Delete")
    sibling = _project(organization, workspace, "Delete Sibling")
    other_org = Organization.objects.create(name="Other Delete Org")
    other_user = User.objects.create_user(
        email=f"td-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other User",
        organization=other_org,
    )
    other_workspace = Workspace.no_workspace_objects.create(
        name="Other Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=other_user,
    )
    foreign = _project(other_org, other_workspace, "Foreign")
    return type(
        "World",
        (),
        {
            "project": project,
            "sibling": sibling,
            "foreign": foreign,
            "traces": [_trace(project, f"t{i}") for i in range(3)],
            "sibling_trace": _trace(sibling, "sibling"),
            "foreign_trace": _trace(foreign, "foreign"),
        },
    )


def _single(project, trace_id):
    return f"{BASE}/{project.id}/traces/{trace_id}"


def _bulk(project):
    return f"{BASE}/{project.id}/traces/delete"


def _deleted(trace):
    trace = Trace.all_objects.get(pk=trace.pk)
    spans = ObservationSpan.all_objects.filter(trace_id=trace.pk)
    return trace.deleted and all(span.deleted for span in spans)


def _alive(trace):
    trace = Trace.all_objects.get(pk=trace.pk)
    spans = ObservationSpan.all_objects.filter(trace_id=trace.pk)
    return not trace.deleted and not any(span.deleted for span in spans)


# ---------------------------------------------------------------------------
# single delete
# ---------------------------------------------------------------------------


class TestSingleDelete:
    def test_deletes_the_trace_and_its_spans(
        self, key_client, world, django_capture_on_commit_callbacks
    ):
        target, keep = world.traces[0], world.traces[1]
        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.delete(_single(world.project, target.id))

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert _deleted(target)
        assert _alive(keep)
        assert not Trace.objects.filter(pk=target.pk).exists()

    def test_trailing_slash_is_accepted(self, key_client, world):
        response = key_client.delete(_single(world.project, world.traces[0].id) + "/")
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert _deleted(world.traces[0])

    def test_is_idempotent_absent_traces_are_a_consistent_404(self, key_client, world):
        url = _single(world.project, world.traces[0].id)
        assert key_client.delete(url).status_code == status.HTTP_204_NO_CONTENT

        again = key_client.delete(url)
        missing = key_client.delete(_single(world.project, uuid.uuid4()))
        garbage = key_client.delete(_single(world.project, "not-a-uuid"))

        for response in (again, missing, garbage):
            assert response.status_code == status.HTTP_404_NOT_FOUND
            assert response.json()["code"] == "not_found"
        assert again.json() == missing.json() == garbage.json()

    def test_trace_of_another_project_is_a_404_and_untouched(self, key_client, world):
        response = key_client.delete(_single(world.project, world.sibling_trace.id))

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert _alive(world.sibling_trace)

    def test_project_of_another_organization_is_a_404(self, key_client, world):
        response = key_client.delete(_single(world.foreign, world.foreign_trace.id))

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert _alive(world.foreign_trace)

    @pytest.mark.parametrize(
        "project_id", ["a" * 36, "0" * 31 + "-", "a" * 32 + "-" * 4]
    )
    def test_malformed_project_id_is_a_404(self, key_client, world, project_id):
        single = key_client.delete(f"{BASE}/{project_id}/traces/{uuid.uuid4()}")
        bulk = key_client.post(
            f"{BASE}/{project_id}/traces/delete",
            {"trace_ids": [str(uuid.uuid4())]},
            format="json",
        )

        assert single.status_code == status.HTTP_404_NOT_FOUND
        assert bulk.status_code == status.HTTP_404_NOT_FOUND

    def test_requires_an_api_key(self, world):
        response = APIClient().delete(_single(world.project, world.traces[0].id))

        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )
        assert _alive(world.traces[0])

    def test_is_rate_limited(self, key_client, world, settings):
        settings.TRACER_PUBLIC_TRACE_DELETE_KEY_THROTTLE_RATE = "2/min"

        codes = [
            key_client.delete(_single(world.project, trace.id)).status_code
            for trace in world.traces
        ]

        assert codes == [204, 204, 429]
        assert _alive(world.traces[2])

    def test_delete_budget_is_separate_from_the_read_budget(
        self, key_client, world, settings
    ):
        settings.TRACER_PUBLIC_QUERY_KEY_THROTTLE_RATE = "1/min"
        settings.TRACER_PUBLIC_QUERY_ORG_THROTTLE_RATE = "1/min"

        first = key_client.delete(_single(world.project, world.traces[0].id))
        second = key_client.delete(_single(world.project, world.traces[1].id))

        assert (first.status_code, second.status_code) == (204, 204)


# ---------------------------------------------------------------------------
# bulk delete
# ---------------------------------------------------------------------------


class TestBulkDelete:
    def test_deletes_the_listed_traces_and_reports_the_rest(self, key_client, world):
        missing = str(uuid.uuid4())
        ids = [str(world.traces[0].id), str(world.traces[1].id)]
        response = key_client.post(
            _bulk(world.project),
            {"trace_ids": [*ids, ids[0], missing, str(world.sibling_trace.id)]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert sorted(body["deleted"]) == sorted(ids)
        assert sorted(body["not_found"]) == sorted(
            [missing, str(world.sibling_trace.id)]
        )
        assert _deleted(world.traces[0]) and _deleted(world.traces[1])
        assert _alive(world.traces[2])
        assert _alive(world.sibling_trace)

    def test_repeating_a_bulk_delete_reports_everything_not_found(
        self, key_client, world
    ):
        payload = {"trace_ids": [str(world.traces[0].id)]}
        key_client.post(_bulk(world.project), payload, format="json")

        again = key_client.post(_bulk(world.project), payload, format="json")

        assert again.status_code == status.HTTP_200_OK
        assert again.json() == {
            "deleted": [],
            "not_found": [str(world.traces[0].id)],
        }

    def test_accepts_one_thousand_ids(self, key_client, world):
        ids = [str(world.traces[0].id)] + [str(uuid.uuid4()) for _ in range(999)]
        response = key_client.post(
            _bulk(world.project), {"trace_ids": ids}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["deleted"] == [str(world.traces[0].id)]
        assert len(response.json()["not_found"]) == 999

    @pytest.mark.parametrize(
        "payload",
        [
            {"trace_ids": [str(uuid.uuid4()) for _ in range(1001)]},
            {"trace_ids": []},
            {},
            {"trace_ids": "abc"},
            {"trace_ids": [str(uuid.uuid4())], "extra": 1},
        ],
    )
    def test_rejects_invalid_bodies_without_deleting(self, key_client, world, payload):
        response = key_client.post(_bulk(world.project), payload, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert all(_alive(trace) for trace in world.traces)

    def test_over_cap_with_real_ids_deletes_nothing(self, key_client, world):
        ids = [str(t.id) for t in world.traces] + [
            str(uuid.uuid4()) for _ in range(998)
        ]
        response = key_client.post(
            _bulk(world.project), {"trace_ids": ids}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert all(_alive(trace) for trace in world.traces)

    def test_project_of_another_organization_is_a_404(self, key_client, world):
        response = key_client.post(
            _bulk(world.foreign),
            {"trace_ids": [str(world.foreign_trace.id)]},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert _alive(world.foreign_trace)

    def test_is_rate_limited(self, key_client, world, settings):
        settings.TRACER_PUBLIC_TRACE_DELETE_ORG_THROTTLE_RATE = "1/min"
        url = _bulk(world.project)

        first = key_client.post(
            url, {"trace_ids": [str(world.traces[0].id)]}, format="json"
        )
        second = key_client.post(
            url, {"trace_ids": [str(world.traces[1].id)]}, format="json"
        )

        assert first.status_code == status.HTTP_200_OK
        assert second.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert _alive(world.traces[1])


# ---------------------------------------------------------------------------
# audit and read-path visibility
# ---------------------------------------------------------------------------


class TestAuditAndVisibility:
    def test_audit_log_records_ids_but_no_trace_content(self, key_client, world):
        ids = sorted(str(t.id) for t in world.traces[:2])
        key_client.post(_bulk(world.project), {"trace_ids": ids}, format="json")
        key_client.delete(_single(world.project, world.traces[2].id))

        entries = list(
            AuditLog.objects.filter(
                organization=world.project.organization, action=AUDIT_ACTION
            ).order_by("created_at")
        )

        assert len(entries) == 2
        bulk, single = entries
        assert bulk.target_id == world.project.id
        assert sorted(bulk.metadata["trace_ids"]) == ids
        assert bulk.metadata["count"] == 2
        assert bulk.metadata["source"] == "public_api"
        assert bulk.metadata["project_id"] == str(world.project.id)
        assert single.metadata["trace_ids"] == [str(world.traces[2].id)]
        dumped = json.dumps([e.metadata for e in entries]) + json.dumps(
            [e.changes for e in entries]
        )
        assert SECRET_TEXT not in dumped
        assert "t0" not in [e.metadata.get("name") for e in entries]

    def test_nothing_deleted_writes_no_audit_entry(self, key_client, world):
        key_client.delete(_single(world.project, uuid.uuid4()))
        key_client.post(
            _bulk(world.project), {"trace_ids": [str(uuid.uuid4())]}, format="json"
        )

        assert not AuditLog.objects.filter(action=AUDIT_ACTION).exists()

    def test_deletion_is_mirrored_to_clickhouse_as_tombstones(
        self, key_client, world, monkeypatch, django_capture_on_commit_callbacks
    ):
        """The public query API and the trace list read ClickHouse; the delete
        must reach it as ``is_deleted`` rows with a newer version."""

        from tracer.services.clickhouse.v2 import span_writer, trace_writer

        monkeypatch.setenv("CH25_SPAN_DUAL_WRITE", "1")
        mirrored_traces, mirrored_spans = [], []
        monkeypatch.setattr(
            trace_writer,
            "mirror_traces_to_clickhouse",
            lambda ids: mirrored_traces.extend(str(i) for i in ids) or True,
        )
        monkeypatch.setattr(
            span_writer,
            "mirror_spans_to_clickhouse",
            lambda rows, **kw: mirrored_spans.extend(rows),
        )
        target = world.traces[0]
        before = ObservationSpan.all_objects.get(trace_id=target.pk).updated_at

        with django_capture_on_commit_callbacks(execute=True):
            response = key_client.delete(_single(world.project, target.id))

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert mirrored_traces == [str(target.id)]
        assert len(mirrored_spans) == 1
        row = mirrored_spans[0]
        assert row["deleted"] is True
        assert str(row["trace_id"]) == str(target.id)
        assert row["updated_at"] > before


# ---------------------------------------------------------------------------
# end to end through ClickHouse (the store the public query API reads)
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestDeletedTracesLeaveThePublicQueryApi:
    @pytest.fixture
    def mirrored(self, world, monkeypatch, django_capture_on_commit_callbacks):
        """Write the world's traces to ClickHouse through the ingest mirrors,
        with the legacy CDC chain dropped (the dual-write deployment)."""

        from tracer.services.clickhouse.v2.span_writer import (
            mirror_spans_to_clickhouse,
            span_to_pg_row,
        )
        from tracer.services.clickhouse.v2.trace_writer import (
            mirror_traces_to_clickhouse,
        )
        from tracer.tests._ch_seed import truncate_ch_spans

        monkeypatch.setenv("CH25_DROP_LEGACY_CDC_CHAIN", "1")
        truncate_ch_spans()
        traces = [*world.traces, world.sibling_trace]
        mirror_traces_to_clickhouse([t.id for t in traces])
        mirror_spans_to_clickhouse(
            [
                span_to_pg_row(span, None)
                for span in ObservationSpan.no_workspace_objects.filter(
                    trace_id__in=[t.id for t in traces]
                )
            ]
        )
        yield world
        truncate_ch_spans()

    def _listed(self, client, project):
        response = client.get(f"/tracer/public/v1/projects/{project.id}/traces/")
        assert response.status_code == status.HTTP_200_OK, response.content
        return {row["id"] for row in response.json()["data"]}

    def _read(self, client, project, trace_id):
        return client.get(
            f"/tracer/public/v1/projects/{project.id}/traces/{trace_id}/"
        ).status_code

    def test_deleted_traces_disappear_from_list_and_detail(
        self, key_client, mirrored, django_capture_on_commit_callbacks
    ):
        world = mirrored
        ids = {str(t.id) for t in world.traces}
        assert self._listed(key_client, world.project) == ids

        with django_capture_on_commit_callbacks(execute=True):
            single = key_client.delete(_single(world.project, world.traces[0].id))
        with django_capture_on_commit_callbacks(execute=True):
            bulk = key_client.post(
                _bulk(world.project),
                {"trace_ids": [str(world.traces[1].id)]},
                format="json",
            )

        assert single.status_code == status.HTTP_204_NO_CONTENT
        assert bulk.status_code == status.HTTP_200_OK
        assert self._listed(key_client, world.project) == {str(world.traces[2].id)}
        assert self._read(key_client, world.project, world.traces[0].id) == 404
        assert self._read(key_client, world.project, world.traces[1].id) == 404
        assert self._read(key_client, world.project, world.traces[2].id) == 200
        assert self._read(key_client, world.sibling, world.sibling_trace.id) == 200
