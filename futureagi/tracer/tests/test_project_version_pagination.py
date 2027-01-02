"""Pagination clamping tests for ProjectVersionViewSet endpoints."""

import csv
import io
import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from common.utils import page_limits
from model_hub.models.ai_model import AIModel
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.models.trace import Trace
from tracer.views.project_version import _parse_zero_based_pagination

SMALL_CAP = 40


@pytest.fixture
def small_cap(monkeypatch):
    """A cap small enough to seed more rows than it."""
    monkeypatch.setattr(page_limits, "API_MAX_PAGE_SIZE", SMALL_CAP)
    return SMALL_CAP


def _seed_project_versions(
    organization, workspace, count: int, *, with_spans: bool = False
) -> tuple[Project, list[ProjectVersion]]:
    project = Project.no_workspace_objects.create(
        name=f"Paginated Project {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="experiment",
        metadata={},
    )
    versions = ProjectVersion.no_workspace_objects.bulk_create(
        [
            ProjectVersion(
                project=project,
                name=f"run-{i:04d}",
                version=f"v{i}",
                metadata={},
                avg_eval_score=0.5,
            )
            for i in range(count)
        ]
    )
    if with_spans:
        now = timezone.now()
        traces = Trace.no_workspace_objects.bulk_create(
            [
                Trace(
                    project=project,
                    project_version=pv,
                    name=f"trace-{i}",
                    metadata={},
                    input={"prompt": "hi"},
                    output={"response": "ok"},
                )
                for i, pv in enumerate(versions)
            ]
        )
        ObservationSpan.no_workspace_objects.bulk_create(
            [
                ObservationSpan(
                    id=f"span-{uuid.uuid4().hex}",
                    project=project,
                    project_version=pv,
                    trace=trace,
                    name="root",
                    observation_type="llm",
                    start_time=now - timedelta(seconds=1),
                    end_time=now,
                    input={"prompt": "hi"},
                    output={"response": "ok"},
                    latency_ms=10,
                    cost=0.001,
                    status="OK",
                )
                for pv, trace in zip(versions, traces, strict=True)
            ]
        )
    return project, versions


def _seed_other_org_version(user) -> ProjectVersion:
    other_org = Organization.objects.create(name=f"Other Org {uuid.uuid4().hex[:6]}")
    other_ws = Workspace.no_workspace_objects.create(
        name=f"Other WS {uuid.uuid4().hex[:6]}",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    other_project = Project.no_workspace_objects.create(
        name=f"Other Project {uuid.uuid4().hex[:6]}",
        organization=other_org,
        workspace=other_ws,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="experiment",
        metadata={},
    )
    return ProjectVersion.no_workspace_objects.create(
        project=other_project,
        name="other-org-secret-run",
        version="v1",
        metadata={},
    )


@pytest.mark.parametrize(
    ("raw_page", "raw_size", "expected"),
    [
        (None, None, (0, 30)),
        ("0", "15", (0, 15)),
        ("2", "40", (2, 40)),
        ("0", "0", (0, 30)),
        ("0", "-10", (0, 30)),
        ("0", "abc", (0, 30)),
        ("0", "540", (0, SMALL_CAP)),
        ("-3", "25", (0, 25)),
        ("abc", "25", (0, 25)),
        (1, 500, (1, SMALL_CAP)),
    ],
)
def test_parse_zero_based_pagination(small_cap, raw_page, raw_size, expected):
    assert _parse_zero_based_pagination(raw_page, raw_size) == expected


def test_parse_zero_based_pagination_serves_large_pages_by_default():
    assert _parse_zero_based_pagination("0", "1000") == (0, 1_000)


@pytest.mark.django_db
class TestProjectVersionPaginationClamping:
    """Verify page_size clamping on get_project_version_ids, get_export_data, and list_runs."""

    def test_get_project_version_ids_clamps_oversized_page_size(
        self, auth_client, organization, workspace, user, small_cap
    ):
        _seed_project_versions(organization, workspace, small_cap + 5)
        other_version = _seed_other_org_version(user)

        response = auth_client.get(
            "/tracer/project-version/get_project_version_ids/",
            {"page_number": 0, "page_size": small_cap + 1000},
        )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["count"] == small_cap + 5
        assert len(result["project_version_ids"]) == small_cap
        assert result["next"] is True
        returned_ids = {row["id"] for row in result["project_version_ids"]}
        assert str(other_version.id) not in returned_ids

    @pytest.mark.parametrize(
        ("params", "expected_len"),
        [
            ({}, 30),
            ({"page_number": 0, "page_size": 7}, 7),
            ({"page_number": 0, "page_size": 0}, 30),
            ({"page_number": 0, "page_size": -5}, 30),
            ({"page_number": 0, "page_size": "abc"}, 30),
            ({"page_number": -2, "page_size": 7}, 7),
            ({"page_number": "bad", "page_size": 7}, 7),
        ],
    )
    def test_get_project_version_ids_handles_invalid_and_normal_params(
        self, auth_client, organization, workspace, params, expected_len
    ):
        _seed_project_versions(organization, workspace, 35)

        response = auth_client.get(
            "/tracer/project-version/get_project_version_ids/", params
        )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["count"] == 35
        assert len(result["project_version_ids"]) == expected_len

    def test_large_pages_return_every_run(self, auth_client, organization, workspace):
        project, _ = _seed_project_versions(
            organization, workspace, 205, with_spans=True
        )

        listed = auth_client.get(
            "/tracer/project-version/list_runs/",
            {"project_id": str(project.id), "page_number": 0, "page_size": 500},
        )
        exported = auth_client.post(
            "/tracer/project-version/get_export_data/?page_number=0&page_size=1000",
            {"project_id": str(project.id)},
            format="json",
        )

        assert listed.status_code == status.HTTP_200_OK
        assert len(listed.json()["result"]["table"]) == 205
        assert exported.status_code == status.HTTP_200_OK
        body = b"".join(exported.streaming_content).decode("utf-8")
        assert len(list(csv.DictReader(io.StringIO(body)))) == 205

    def test_list_runs_clamps_page_size_above_api_max(
        self, auth_client, organization, workspace, user, small_cap
    ):
        project, _ = _seed_project_versions(
            organization, workspace, small_cap + 3, with_spans=True
        )
        other_version = _seed_other_org_version(user)

        # The serializer accepts up to 500; the view clamps to API_MAX_PAGE_SIZE.
        response = auth_client.get(
            "/tracer/project-version/list_runs/",
            {
                "project_id": str(project.id),
                "page_number": 0,
                "page_size": 500,
            },
        )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["metadata"]["total_rows"] == small_cap + 3
        assert len(result["table"]) == small_cap
        returned_ids = {row["id"] for row in result["table"]}
        assert str(other_version.id) not in returned_ids

    @pytest.mark.parametrize(
        ("query_params", "expected_rows"),
        [
            ("", 30),
            ("page_number=0&page_size=4", 4),
            ("page_number=0&page_size=0", 30),
            ("page_number=0&page_size=-5", 30),
            ("page_number=0&page_size=abc", 30),
            ("page_number=-2&page_size=4", 4),
        ],
    )
    def test_get_export_data_handles_invalid_and_normal_params(
        self, auth_client, organization, workspace, query_params, expected_rows
    ):
        project, _ = _seed_project_versions(
            organization, workspace, 35, with_spans=True
        )
        url = "/tracer/project-version/get_export_data/"
        if query_params:
            url = f"{url}?{query_params}"

        response = auth_client.post(
            url,
            {"project_id": str(project.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        body = b"".join(response.streaming_content).decode("utf-8")
        rows = list(csv.DictReader(io.StringIO(body)))
        assert len(rows) == expected_rows

    def test_get_export_data_clamps_oversized_page_size(
        self, auth_client, organization, workspace, user, small_cap
    ):
        project, _ = _seed_project_versions(
            organization, workspace, small_cap + 3, with_spans=True
        )
        other_version = _seed_other_org_version(user)

        response = auth_client.post(
            f"/tracer/project-version/get_export_data/?page_number=0&page_size={small_cap + 500}",
            {"project_id": str(project.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        body = b"".join(response.streaming_content).decode("utf-8")
        rows = list(csv.DictReader(io.StringIO(body)))
        assert len(rows) == small_cap
        assert all(row.get("run_name") != other_version.name for row in rows)
