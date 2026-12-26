"""The review of a large import over HTTP: the light review read, reject and
merge, Observe select-all and the source peek, the environments of a project,
and who may change an import."""

from __future__ import annotations

import json
import uuid
from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models import Workspace
from accounts.tests.test_rbac_regressions import _viewer_client
from model_hub.services.bulk_selection import ResolveResult
from simulate.models import EvidenceImport, EvidenceImportCase
from simulate.selectors.evidence_import import (
    DRAFT_BATCH,
    MAX_IMPORT_CASES,
    MAX_IMPORT_SOURCES,
)
from simulate.selectors.evidence_review import _draft
from simulate.services import evidence_drafts
from simulate.services.harness_versioning import archives
from simulate.tests.test_agent_overview_api import _agent, _environment
from simulate.tests.test_evidence_import_api import (
    ENVIRONMENTS,
    SESSION,
    _create,
    _evidence,
    _observe,
)
from simulate.tests.test_evidence_import_api import client as client
from simulate.tests.test_evidence_import_api import environment as environment
from simulate.tests.test_evidence_import_api import project as project
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from tracer.models.observability_provider import ObservabilityProvider

pytestmark = pytest.mark.django_db

DRAFTED = EvidenceImportCase.Status.DRAFTED


def _import(environment, project, statuses, **fields) -> EvidenceImport:
    evidence_import = EvidenceImport.objects.create(
        organization=environment.organization,
        workspace=environment.workspace,
        environment=environment,
        project=project,
        source_kind="session",
        **fields,
    )
    EvidenceImportCase.objects.bulk_create(
        EvidenceImportCase(
            evidence_import=evidence_import,
            position=i,
            source_id=str(uuid.uuid4()),
            digest="d" * 64,
            parts={},
            status=one,
        )
        for i, one in enumerate(statuses)
    )
    return evidence_import


def _ids(evidence_import) -> list[str]:
    return [
        str(one)
        for one in evidence_import.cases.order_by("position").values_list(
            "id", flat=True
        )
    ]


def _route(environment, evidence_import, tail=""):
    return (
        f"{ENVIRONMENTS}/{environment.id}/evidence-imports/{evidence_import.id}/{tail}"
    )


class TestCreate:
    def test_more_sources_than_one_batch_are_taken_and_only_one_batch_is_read(
        self, client, environment, project
    ):
        ids = [str(uuid.uuid4()) for _ in range(45)]
        found = {one: _evidence(one) for one in ids}

        with _observe(found) as read:
            response = _create(client, environment, project, ids=ids)

        assert response.status_code == status.HTTP_201_CREATED, response.data
        made = EvidenceImport.no_workspace_objects.get(id=response.data["id"])
        assert made.cases.count() == 45
        assert sorted(read.call_args.args[2]) == sorted(ids[:DRAFT_BATCH])
        assert made.cases.filter(parts__isnull=True).count() == 45 - DRAFT_BATCH

    def test_a_select_all_resolves_through_the_session_resolver(
        self, client, environment, project
    ):
        ids = [str(uuid.uuid4()) for _ in range(45)]
        selection = {
            "mode": "filter",
            "source_type": "trace_session",
            "project_id": str(project.id),
            "filter": [],
            "exclude_ids": [],
        }
        resolved = ResolveResult(ids=ids, total_matching=45, truncated=False)

        with (
            patch(
                "model_hub.services.bulk_selection.resolve_filtered_session_ids",
                return_value=resolved,
            ) as resolver,
            _observe({one: _evidence(one) for one in ids}),
        ):
            response = client.post(
                f"{ENVIRONMENTS}/{environment.id}/evidence-imports/",
                {
                    "project_id": str(project.id),
                    "source_kind": "session",
                    "selection": selection,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED, response.data
        resolver.assert_called_once()
        made = EvidenceImport.no_workspace_objects.get(id=response.data["id"])
        assert sorted(made.cases.values_list("source_id", flat=True)) == sorted(ids)

    def test_a_select_all_of_calls_keeps_a_simulator_projects_own_calls(
        self, client, environment, project
    ):
        trace = str(uuid.uuid4())
        resolved = ResolveResult(ids=[trace], total_matching=1, truncated=False)

        with (
            patch(
                "model_hub.services.bulk_selection.resolve_filtered_trace_ids",
                return_value=resolved,
            ) as resolver,
            _observe({trace: _evidence(trace)}),
        ):
            response = client.post(
                f"{ENVIRONMENTS}/{environment.id}/evidence-imports/",
                {
                    "project_id": str(project.id),
                    "source_kind": "call",
                    "selection": {
                        "mode": "filter",
                        "source_type": "trace",
                        "project_id": str(project.id),
                        "is_voice_call": True,
                    },
                },
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED, response.data
        assert resolver.call_args.kwargs["is_voice_call"] is True
        assert resolver.call_args.kwargs["remove_simulation_calls"] is False

    def test_a_trace_import_works(self, client, environment, project):
        trace = str(uuid.uuid4())

        with _observe({trace: _evidence(trace)}):
            response = _create(
                client, environment, project, ids=[trace], source_kind="trace"
            )

        assert response.status_code == status.HTTP_201_CREATED, response.data

    def test_variants_make_two_generated_cases_of_each_readable_source(
        self, client, environment, project
    ):
        with _observe({SESSION: _evidence()}):
            response = _create(client, environment, project, goal="variants")

        assert response.status_code == status.HTTP_201_CREATED, response.data
        made = EvidenceImport.no_workspace_objects.get(id=response.data["id"])
        source = made.cases.get(source_id=SESSION, variant=0)
        variants = made.cases.filter(variant__gt=0)
        assert sorted(variants.values_list("variant", flat=True)) == [1, 2]
        assert set(variants.values_list("variant_of", flat=True)) == {source.id}

    @pytest.mark.parametrize(
        ("kind", "resolver"),
        [("session", "session"), ("call", "trace")],
        ids=["sessions", "calls"],
    )
    @pytest.mark.parametrize("more", [False, True], ids=["the-cap", "one-more"])
    def test_the_cap_counts_the_picked_sources_not_their_variants(
        self, client, environment, project, kind, resolver, more
    ):
        """A variants import of as many sources as an import takes is taken, with
        two variants of each; one more is refused, naming what was picked."""
        ids = [str(uuid.uuid4()) for _ in range(MAX_IMPORT_SOURCES)]
        resolved = ResolveResult(
            ids=ids, total_matching=len(ids) + more, truncated=more
        )

        with (
            patch(
                f"model_hub.services.bulk_selection.resolve_filtered_{resolver}_ids",
                return_value=resolved,
            ),
            _observe({one: _evidence(one) for one in ids[:DRAFT_BATCH]}),
        ):
            response = client.post(
                f"{ENVIRONMENTS}/{environment.id}/evidence-imports/",
                {
                    "project_id": str(project.id),
                    "source_kind": kind,
                    "goal": "variants",
                    "selection": {
                        "mode": "filter",
                        "source_type": "trace_session"
                        if kind == "session"
                        else "trace",
                        "project_id": str(project.id),
                        "is_voice_call": kind == "call",
                    },
                },
                format="json",
            )

        if more:
            assert response.status_code == status.HTTP_400_BAD_REQUEST
            assert response.json()["error"] == "evidence_import_too_large"
            assert response.json()["message"] == (
                f"An import takes up to 2,000 {kind}s. Pick fewer, or narrow the "
                "filter."
            )
            assert not EvidenceImport.no_workspace_objects.exists()
            return
        assert response.status_code == status.HTTP_201_CREATED, response.data
        made = EvidenceImport.no_workspace_objects.get(id=response.data["id"])
        assert made.cases.filter(variant=0).count() == MAX_IMPORT_SOURCES
        assert made.cases.count() == 3 * MAX_IMPORT_SOURCES == MAX_IMPORT_CASES


class TestReview:
    def test_the_review_reads_no_source(self, client, environment, project):
        made = _import(environment, project, [DRAFTED, "pending", "queued"])

        with (
            patch("simulate.selectors.evidence_import.observe_evidence") as observe,
            patch("simulate.selectors.evidence_import.dataset_evidence") as rows,
            patch("simulate.selectors.evidence_review.observe_evidence") as peeked,
        ):
            response = client.get(_route(environment, made, "review/"))

        assert response.status_code == status.HTTP_200_OK, response.data
        observe.assert_not_called()
        rows.assert_not_called()
        peeked.assert_not_called()
        progress = response.data["progress"]
        assert (progress["drafted"], progress["pending"], progress["queued"]) == (
            1,
            1,
            1,
        )
        assert progress["batch_size"] == DRAFT_BATCH

    def test_a_case_shows_its_source_redacted_and_its_draft(
        self, client, environment, project, storage
    ):
        made = _import(environment, project, [DRAFTED])
        case = made.cases.get()
        key = "refund-twice"
        object_key = f"harness-suites/{environment.organization_id}/draft/{key}.tar.gz"
        document = {
            "name": "Refunded twice",
            "scenario_key": key,
            "instruction": "Ask for a refund of order 42 again.",
            "sub_goals": [],
        }
        archives.put_archive(
            object_key,
            archives.pack_archive(
                {f"scenarios/{key}/scenario.json": json.dumps(document).encode()}
            ),
        )
        EvidenceImportCase.objects.filter(id=case.id).update(
            proposal_object_key=object_key, scenario_key=key
        )
        other = _import(environment, project, [DRAFTED]).cases.get()

        with _observe({case.source_id: _evidence(case.source_id)}):
            response = client.get(_route(environment, made, f"cases/{case.id}/"))
            elsewhere = client.get(_route(environment, made, f"cases/{other.id}/"))

        assert response.status_code == status.HTTP_200_OK, response.data
        body = response.json()
        assert (body["draft"]["name"], body["draft"]["instruction"]) == (
            "Refunded twice",
            "Ask for a refund of order 42 again.",
        )
        assert body["transcript"]["turns"], body
        assert elsewhere.status_code == status.HTTP_404_NOT_FOUND

    def test_reject_keeps_the_persons_reason(self, client, environment, project):
        made = _import(environment, project, [DRAFTED, "blocked"])

        response = client.post(
            _route(environment, made, "reject/"),
            {"case_ids": _ids(made), "reason": "Not our product"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        assert set(made.cases.values_list("status", "reason")) == {
            ("rejected", "Not our product")
        }
        assert {row["reason"] for row in response.data["cases"]} == {"Not our product"}

    def test_a_waiting_case_cannot_be_rejected(self, client, environment, project):
        made = _import(environment, project, ["pending"])

        response = client.post(
            _route(environment, made, "reject/"),
            {"case_ids": _ids(made), "reason": "No"},
            format="json",
        )

        assert response.status_code == status.HTTP_409_CONFLICT
        assert made.cases.get().status == "pending"

    def test_merge_keeps_one_draft_with_every_source(
        self, client, environment, project
    ):
        made = _import(environment, project, [DRAFTED, DRAFTED, DRAFTED])
        keep, *others = _ids(made)

        response = client.post(
            _route(environment, made, "merge/"),
            {"case_ids": [keep, *others], "keep": keep},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        merged = made.cases.exclude(id=keep)
        assert set(merged.values_list("status", flat=True)) == {"merged"}
        assert {str(one) for one in merged.values_list("merged_into", flat=True)} == {
            keep
        }
        row = next(row for row in response.data["cases"] if row["id"] == keep)
        assert {one["case_id"] for one in row["sources"]} == {keep, *others}

    def test_merge_refuses_a_case_not_drafted(self, client, environment, project):
        made = _import(environment, project, [DRAFTED, "blocked"])
        keep, other = _ids(made)

        response = client.post(
            _route(environment, made, "merge/"),
            {"case_ids": [keep, other], "keep": keep},
            format="json",
        )

        assert response.status_code == status.HTTP_409_CONFLICT
        assert made.cases.filter(status="merged").count() == 0


@pytest.mark.parametrize(
    ("tail", "body"),
    [
        ("draft/", {"all_pending": True}),
        ("draft/stop/", {}),
        ("reject/", {"case_ids": [], "reason": "No"}),
        ("merge/", {"case_ids": [], "keep": str(uuid.uuid4())}),
        ("add/", {"case_ids": []}),
        ("run-epoch/", {"case_ids": []}),
    ],
)
def test_a_viewer_cannot_change_an_import(
    organization, workspace, environment, project, tail, body
):
    made = _import(environment, project, [DRAFTED])
    viewer = _viewer_client(organization, workspace)

    response = viewer.post(_route(environment, made, tail), body, format="json")

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert made.cases.get().status == DRAFTED


class TestProjectLink:
    @pytest.fixture
    def linked(self, organization, workspace, project):
        agent = _agent(organization, workspace, "Support")
        agent.production_project = project
        agent.save(update_fields=["production_project"])
        return _environment(agent, 0)

    def test_the_environments_of_a_project_are_its_agents(
        self, client, linked, environment, project
    ):
        response = client.get(f"{ENVIRONMENTS}/", {"project_id": str(project.id)})

        assert response.status_code == status.HTTP_200_OK, response.data
        assert [row["id"] for row in response.data["results"]] == [str(linked.id)]

    def test_an_agent_observed_into_the_project_is_linked_while_observability_is_on(
        self, client, organization, workspace, linked, project
    ):
        def observed(name, enabled):
            agent = _agent(organization, workspace, name)
            agent.observability_provider = ObservabilityProvider.objects.create(
                project=project,
                provider="vapi",
                enabled=enabled,
                organization=organization,
                workspace=workspace,
            )
            agent.save(update_fields=["observability_provider"])
            return _environment(agent, 1)

        on, _off = observed("Voice", True), observed("Paused", False)

        response = client.get(f"{ENVIRONMENTS}/", {"project_id": str(project.id)})

        assert response.status_code == status.HTTP_200_OK, response.data
        assert {row["id"] for row in response.data["results"]} == {
            str(linked.id),
            str(on.id),
        }

    def test_another_workspaces_environments_of_the_project_are_not_listed(
        self, client, organization, workspace, user, linked, project
    ):
        elsewhere = Workspace.objects.create(
            name="Elsewhere", organization=organization, created_by=user
        )
        agent = _agent(organization, elsewhere, "Support elsewhere")
        agent.production_project = project
        agent.save(update_fields=["production_project"])
        _environment(agent, 1)

        response = client.get(f"{ENVIRONMENTS}/", {"project_id": str(project.id)})

        assert response.status_code == status.HTTP_200_OK, response.data
        assert [row["id"] for row in response.data["results"]] == [str(linked.id)]

    def test_a_peek_reads_one_source_redacted(self, client, linked, project):
        with patch(
            "simulate.selectors.evidence_review.observe_evidence",
            return_value={SESSION: _evidence()},
        ):
            response = client.get(
                f"{ENVIRONMENTS}/{linked.id}/evidence-sources/peek/",
                {"project_id": str(project.id), "kind": "session", "id": SESSION},
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        said = response.data["turns"][0]["text"]
        assert "jane.doe@example.com" not in said
        assert response.data["starting_state"] == "not_recorded"

    def test_a_viewer_can_peek(self, organization, workspace, linked, project):
        viewer = _viewer_client(organization, workspace)

        with patch(
            "simulate.selectors.evidence_review.observe_evidence",
            return_value={SESSION: _evidence()},
        ):
            response = viewer.get(
                f"{ENVIRONMENTS}/{linked.id}/evidence-sources/peek/",
                {"project_id": str(project.id), "kind": "session", "id": SESSION},
            )

        assert response.status_code == status.HTTP_200_OK, response.data

    def test_a_peek_of_a_project_not_linked_is_not_found(
        self, client, environment, project
    ):
        with patch(
            "simulate.selectors.evidence_review.observe_evidence",
            return_value={SESSION: _evidence()},
        ) as observe:
            response = client.get(
                f"{ENVIRONMENTS}/{environment.id}/evidence-sources/peek/",
                {"project_id": str(project.id), "kind": "session", "id": SESSION},
            )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        observe.assert_not_called()

    def test_a_peek_returns_503_when_observe_read_fails(self, client, linked, project):
        with patch(
            "simulate.selectors.evidence_review.observe_evidence",
            side_effect=RuntimeError("clickhouse unavailable"),
        ):
            response = client.get(
                f"{ENVIRONMENTS}/{linked.id}/evidence-sources/peek/",
                {"project_id": str(project.id), "kind": "session", "id": SESSION},
            )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, (
            response.data
        )
        assert response.data["error"] == "evidence_sources_unreadable"


class TestDraft:
    """What the review shows of a draft, and what never reaches the suite."""

    def _document(self, key):
        return {"name": key, "scenario_key": key, "sub_goals": ["refund_once"]}

    def test_the_builders_notes_are_kept_apart_from_the_proposal(self):
        key = "refund-twice"
        suite = {
            f"scenarios/{key}/scenario.json": json.dumps(self._document(key)).encode(),
            f"scenarios/{key}/{evidence_drafts.NOTES_FILE}": json.dumps(
                {"happened": "Refunded twice.", "assumptions": ["Order 42 exists"]}
            ).encode(),
        }

        proposal = evidence_drafts._proposal(suite, self._document(key), key)
        notes = evidence_drafts._draft_notes(suite, self._document(key))

        files = archives.read_archive(proposal)
        assert f"scenarios/{key}/scenario.json" in files
        assert not any(path.endswith(evidence_drafts.NOTES_FILE) for path in files)
        assert notes == {
            "happened": "Refunded twice.",
            "assumptions": ["Order 42 exists"],
        }

    def test_unreadable_notes_are_none(self):
        key = "refund-twice"
        suite = {f"scenarios/{key}/{evidence_drafts.NOTES_FILE}": b"not json"}

        assert evidence_drafts._draft_notes(suite, self._document(key)) is None

    def test_an_unmarked_sub_goal_is_not_critical(self, storage, organization):
        key = "refund-twice"
        body = archives.pack_archive(
            {f"scenarios/{key}/scenario.json": json.dumps(self._document(key)).encode()}
        )
        object_key = f"harness-suites/{organization.id}/draft/{key}.tar.gz"
        archives.put_archive(object_key, body)
        case = EvidenceImportCase(
            proposal_object_key=object_key,
            scenario_key=key,
            new_sub_goals=[{"name": "refund_once", "what": "One refund only"}],
        )

        [sub_goal] = _draft(case, {})["sub_goals"]

        assert sub_goal == {
            "name": "refund_once",
            "what": "One refund only",
            "critical": False,
            "new": True,
        }


class TestReviewPagination:
    """Optional cases pagination and progress-only polling on the review read."""

    def test_cases_offset_and_limit_slice_cases_while_keeping_full_progress(
        self, client, environment, project
    ):
        evidence_import = _import(
            environment,
            project,
            [DRAFTED, DRAFTED, DRAFTED, DRAFTED, DRAFTED],
        )
        all_ids = _ids(evidence_import)

        first = client.get(
            _route(environment, evidence_import, "review/"),
            {"cases_offset": 0, "cases_limit": 2},
        )
        second = client.get(
            _route(environment, evidence_import, "review/"),
            {"cases_offset": 2, "cases_limit": 2},
        )
        tail = client.get(
            _route(environment, evidence_import, "review/"),
            {"cases_offset": 4, "cases_limit": 10},
        )

        assert first.status_code == status.HTTP_200_OK, first.data
        assert second.status_code == status.HTTP_200_OK, second.data
        assert tail.status_code == status.HTTP_200_OK, tail.data
        assert [str(c["id"]) for c in first.data["cases"]] == all_ids[0:2]
        assert [str(c["id"]) for c in second.data["cases"]] == all_ids[2:4]
        assert [str(c["id"]) for c in tail.data["cases"]] == all_ids[4:5]
        for page in (first, second, tail):
            assert page.data["progress"]["total"] == 5
            assert page.data["progress"]["drafted"] == 5

    def test_cases_limit_zero_returns_progress_without_cases(
        self, client, environment, project
    ):
        evidence_import = _import(
            environment,
            project,
            [
                DRAFTED,
                EvidenceImportCase.Status.QUEUED,
                EvidenceImportCase.Status.BLOCKED,
            ],
        )

        response = client.get(
            _route(environment, evidence_import, "review/"),
            {"cases_limit": 0},
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["cases"] == []
        assert response.data["progress"]["total"] == 3
        assert response.data["progress"]["drafted"] == 1
        assert response.data["progress"]["queued"] == 1
        assert response.data["progress"]["blocked"] == 1

    @pytest.mark.parametrize(
        "params",
        [
            {"cases_offset": "-1"},
            {"cases_limit": "-5"},
            {"cases_offset": "abc"},
            {"cases_limit": "nope"},
        ],
    )
    def test_invalid_pagination_params_return_400(
        self, client, environment, project, params
    ):
        evidence_import = _import(environment, project, [DRAFTED])

        response = client.get(
            _route(environment, evidence_import, "review/"),
            params,
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
