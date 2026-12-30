"""Per-call simulated vs production provenance for voice-provider Observe imports.

A voice-provider Observe project can hold both calls the Simulator placed and
real customer calls. Each call is classified on its own: by a canonical
simulation mark on its root span, or by a provider call id that matches one of
the organization's simulated CallExecution rows.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status

from simulate.models import EvidenceImport
from simulate.selectors.evidence_import import evidence_document
from simulate.tests.test_call_execution_action_scope import (
    _create_text_call_execution,
)
from simulate.tests.test_evidence_import_api import (
    ENVIRONMENTS,
    T0,
    _create,
    _evidence,
    _observe,
)
from simulate.tests.test_evidence_import_api import client as client
from simulate.tests.test_evidence_import_api import environment as environment
from simulate.tests.test_evidence_import_api import project as project
from tracer.selectors.observe_evidence import Turn, _simulated_by_source
from tracer.services.simulation_visibility import (
    RESOURCE_MARK_KEY,
    SIMULATION_ORIGIN_VALUE,
)

pytestmark = pytest.mark.django_db


def _root(attrs_string: dict[str, str]) -> SimpleNamespace:
    return SimpleNamespace(
        attrs_string=attrs_string,
        attrs_number={},
        attrs_bool={},
        attributes_extra="",
        resource_attrs="",
    )


def _call_evidence(source_id: str, text: str, *, simulated: bool):
    """A call whose transcript differs from every other, so no case repeats one."""
    trace = str(uuid.uuid4())
    return replace(
        _evidence(source_id),
        trace_ids=(trace,),
        turns=(
            Turn("user", text, False, trace, T0),
            Turn("agent", f"Reply to {text}", False, trace, T0),
        ),
        simulated=simulated,
    )


def _review_url(environment, import_id) -> str:
    return f"{ENVIRONMENTS}/{environment.id}/evidence-imports/{import_id}/review/"


def _case_url(env, import_id, case_id) -> str:
    return f"{ENVIRONMENTS}/{env.id}/evidence-imports/{import_id}/cases/{case_id}/"


class TestSimulatedBySource:
    def test_marks_and_simulated_provider_ids_classify_each_call(
        self, organization, workspace, project
    ):
        call = _create_text_call_execution(organization, workspace)
        sim_vapi_id = f"vapi-sim-{uuid.uuid4().hex[:12]}"
        call.service_provider_call_id = sim_vapi_id
        call.save(update_fields=["service_provider_call_id"])
        sim, prod, marked, generic = (str(uuid.uuid4()) for _ in range(4))

        result = _simulated_by_source(
            project,
            "call",
            {
                sim: {sim: _root({"vapi.call_id": sim_vapi_id})},
                prod: {prod: _root({"vapi.call_id": "vapi-prod-call"})},
                marked: {marked: _root({RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE})},
                # A generic key is not a provider call id, so it never matches.
                generic: {generic: _root({"call_id": sim_vapi_id})},
            },
        )

        assert result == {sim: True, prod: False, marked: True, generic: False}

    def test_only_call_reads_are_classified(self, project):
        session = str(uuid.uuid4())

        assert _simulated_by_source(project, "session", {session: {}}) == {}


class TestCallImportProvenance:
    def test_a_mixed_project_marks_each_call_and_the_review_stays_database_only(
        self, client, environment, project
    ):
        sim, prod = str(uuid.uuid4()), str(uuid.uuid4())
        found = {
            sim: _call_evidence(sim, "Simulated caller asks", simulated=True),
            prod: _call_evidence(prod, "Real customer asks", simulated=False),
        }

        with _observe(found):
            response = _create(
                client, environment, project, ids=[sim, prod], source_kind="call"
            )

        assert response.status_code == status.HTTP_201_CREATED, response.data
        by_source = {case["source_id"]: case for case in response.data["cases"]}
        assert by_source[sim]["simulated"] is True
        assert by_source[prod]["simulated"] is False
        assert response.data["simulated"] is False
        assert response.data["production"] is True

        # The review is polled: it must never read Observe, so it keeps the
        # import-level provenance and has no per-case flag.
        with (
            patch(
                "simulate.selectors.evidence_import.observe_evidence",
                side_effect=AssertionError("the review must not read Observe"),
            ),
            patch(
                "tracer.services.trajectdb.span_reader.get_reader",
                side_effect=AssertionError("the review must not read Observe"),
            ),
        ):
            review = client.get(_review_url(environment, response.data["id"]))

        assert review.status_code == status.HTTP_200_OK, review.data
        assert review.data["simulated"] is False
        assert review.data["production"] is True
        assert all("simulated" not in case for case in review.data["cases"])

        made = EvidenceImport.no_workspace_objects.get(id=response.data["id"])
        case_ids = dict(made.cases.values_list("source_id", "id"))
        with _observe(found):
            sim_detail = client.get(
                _case_url(environment, response.data["id"], case_ids[sim])
            )
            prod_detail = client.get(
                _case_url(environment, response.data["id"], case_ids[prod])
            )

        assert sim_detail.status_code == status.HTTP_200_OK, sim_detail.data
        assert sim_detail.data["simulated"] is True
        assert prod_detail.status_code == status.HTTP_200_OK, prod_detail.data
        assert prod_detail.data["simulated"] is False

        doc = evidence_document(made, list(case_ids.values()), evidence=found)

        assert "Some of these calls are simulated and some are production" in doc
        assert f"== case {case_ids[sim]} (call {sim}, simulated," in doc
        assert f"== case {case_ids[prod]} (call {prod}, production," in doc

    def test_an_all_simulated_call_import_reads_as_simulated(
        self, client, environment, project
    ):
        sim = str(uuid.uuid4())
        found = {sim: _call_evidence(sim, "Simulated caller asks", simulated=True)}

        with _observe(found):
            response = _create(
                client, environment, project, ids=[sim], source_kind="call"
            )

        assert response.status_code == status.HTTP_201_CREATED, response.data
        assert response.data["simulated"] is True
        assert response.data["production"] is False
        assert response.data["cases"][0]["simulated"] is True

        made = EvidenceImport.no_workspace_objects.get(id=response.data["id"])
        doc = evidence_document(
            made, list(made.cases.values_list("id", flat=True)), evidence=found
        )

        assert "These calls are simulated runs, not production." in doc
        assert "come from a Simulator project" not in doc
