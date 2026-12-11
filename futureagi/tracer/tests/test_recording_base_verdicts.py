"""The verdict each surface serves each recording gate fixture with, against
the verdicts the base served.

``BASE_VERDICTS`` holds, for every gate fixture and every surface, the verdict
the base served and how many distinct URLs it served for the fixture's trace
(every row of the trace on the span list and the span CSV). They were recorded
by hosted CI run 48218804016 on the base, from the artifact
``junit-results-main-*`` (one case per organization state and surface, the
verdict of each fixture as ``KEEP:<n>`` or ``WITHHOLD:<n>``).

A fixture is KEEP where it serves at least as many URLs as its state's
control, a trace of the same content that names no call, no mark and no
provider call id, and WITHHOLD where it serves fewer.

The build serves each fixture as the base did, except where ``CHANGES`` lists
it: each entry is a KEEP that is now WITHHOLD, with its reason. No WITHHOLD
becomes KEEP, and a withheld row serves no more URLs than the base served: it
holds no URL at all, and no URL under any key that names a recording.

Every trace holds the same recordings and an ordinary URL (``_content``); a
fixture adds only its link, mark, run reference or provider call id. The trace
row list and the trace comparison serve the trace's Postgres trace row, the
same for every fixture (``_header``), gated by the trace's spans.

The first part of a fixture's name is its organization state:
- ``org-with-calls``: the organization has simulation calls, and no two
  fixtures name the same call;
- ``org-without-calls``: the organization has no simulation call;
- ``org-unknown``: the gates are handed no organization
  (``simulation_recordings.request_organization`` answers ``None``), while the
  request's project scope is unchanged. The span detail and the playground
  take their organization elsewhere, so this state has no verdicts there.

The lists and their exports read the real ClickHouse ``spans`` table of the
test database. The span detail by physical reference and the eval playground
read the trace store through the stand-ins of their own tests (the evidence
read answers from the spans of the trace); the playground's served payload is
the span context the judge is handed.
"""

from __future__ import annotations

import csv
import io
import json
import re
import uuid
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from django.core.cache import cache
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.tests.test_eval_playground_call_recording_gate import (
    _stand_in_trace_store,
    evidence_execute_for,
)
from model_hub.views import separate_evals as playground
from simulate.models.test_execution import CallExecution
from simulate.tests.test_call_recording_read_paths import _own, _voice_run
from tracer.models.trace import Trace
from tracer.services import simulation_recordings
from tracer.services.simulation_visibility import (
    RESOURCE_MARK_KEY,
    SIMULATION_FILTER_INCLUDE,
    SIMULATION_MARK_KEY,
    SIMULATION_ORIGIN_VALUE,
    SIMULATION_RUN_ID_KEY,
)
from tracer.tests.test_recording_responses_tracer import (
    DOCS_URL,
    _trace_rows,
    _with_docs,
)
from tracer.tests.test_simulation_call_recordings import (
    CHILD_ATTRIBUTES,
    _trace_reader,
    _trace_row,
    ch_span,
    linked_attributes,
    linked_call,
    span_row,
)
from tracer.tests.test_simulation_call_recordings_lists import (
    _provider_call,
    _Seeded,
    provider_call_attributes,
    run_trace_list,
    span_rows,
    trace_export,
    trace_list,
    voice_export,
    voice_list,
)
from tracer.views import observation_span as span_views

pytestmark = pytest.mark.integration

CONTROL = "control"
WITH_CALLS = "org-with-calls"
WITHOUT_CALLS = "org-without-calls"
UNKNOWN_ORGANIZATION = "org-unknown"
KEEP = "KEEP"
WITHHOLD = "WITHHOLD"
# The level of a run that keeps no recordings, and of one that keeps them.
NO_RECORDINGS = "traces"
RECORDINGS = "full"
# A run reference by its run test; ``SIMULATION_RUN_ID_KEY`` names the run
# itself (a hosted harness run, or else the test execution).
RUN_TEST_ID_KEY = "fi.simulation.run_test_id"
# The provider call id field a provider call id fixture's call holds.
PROVIDER_ID_FIELD = "customer_call_id"
# A URL as served in JSON or CSV text: a scheme, "://", then every character
# up to the first space, quote, backslash or angle bracket (a backslash ends a
# URL quoted in JSON text that is itself held as a string).
URL_PATTERN: re.Pattern[str] = re.compile(
    r"[A-Za-z][A-Za-z0-9+.-]*://[^\s\x22\x27\\<>]+"
)
# A key names a recording where its text holds one of these.
RECORDING_KEY_TOKENS = ("recording", "stereo", "audio")
# What the stand-in judge of the playground answers.
JUDGE_RESULT: dict[str, Any] = {
    "output": "Passed",
    "reason": "model-free capture",
    "model": "",
    "metadata": {},
    "output_type": "Pass/Fail",
    "log_id": None,
}


# --- The base verdicts --------------------------------------------------------

# Recorded by hosted CI run 48218804016 on the base, artifact
# ``junit-results-main-*``: ``<state>.<fixture>`` -> surface -> verdict:count.
BASE_VERDICTS: dict[str, dict[str, str]] = {
    "org-unknown.call-id-of-no-call": {
        "run_trace_list": "WITHHOLD:0",
        "span_csv": "WITHHOLD:0",
        "span_list": "WITHHOLD:0",
        "trace_comparison": "WITHHOLD:0",
        "trace_csv": "WITHHOLD:0",
        "trace_row_list": "WITHHOLD:0",
        "traces_of_session_list": "WITHHOLD:0",
        "voice_csv": "WITHHOLD:0",
        "voice_list": "WITHHOLD:0",
    },
    "org-unknown.control": {
        "run_trace_list": "KEEP:4",
        "span_csv": "KEEP:4",
        "span_list": "KEEP:4",
        "trace_comparison": "KEEP:4",
        "trace_csv": "KEEP:4",
        "trace_row_list": "KEEP:4",
        "traces_of_session_list": "KEEP:4",
        "voice_csv": "KEEP:2",
        "voice_list": "KEEP:3",
    },
    "org-unknown.mark-only": {
        "run_trace_list": "KEEP:4",
        "span_csv": "KEEP:4",
        "span_list": "KEEP:4",
        "trace_comparison": "KEEP:4",
        "trace_csv": "KEEP:4",
        "trace_row_list": "KEEP:4",
        "traces_of_session_list": "KEEP:4",
        "voice_csv": "KEEP:2",
        "voice_list": "KEEP:3",
    },
    "org-unknown.provider-id-of-no-call": {
        "run_trace_list": "KEEP:4",
        "span_csv": "KEEP:4",
        "span_list": "KEEP:4",
        "trace_comparison": "KEEP:4",
        "trace_csv": "KEEP:4",
        "trace_row_list": "KEEP:4",
        "traces_of_session_list": "KEEP:4",
        "voice_csv": "KEEP:2",
        "voice_list": "KEEP:3",
    },
    "org-with-calls.call-beside-execution-without-recordings": {
        "playground_span_context": "KEEP:4",
        "run_trace_list": "KEEP:4",
        "span_csv": "KEEP:4",
        "span_detail_by_reference": "KEEP:4",
        "span_list": "KEEP:4",
        "trace_comparison": "KEEP:4",
        "trace_csv": "KEEP:4",
        "trace_row_list": "KEEP:4",
        "traces_of_session_list": "KEEP:4",
        "voice_csv": "KEEP:2",
        "voice_list": "KEEP:3",
    },
    "org-with-calls.call-beside-run-without-recordings": {
        "playground_span_context": "KEEP:4",
        "run_trace_list": "KEEP:4",
        "span_csv": "KEEP:4",
        "span_detail_by_reference": "KEEP:4",
        "span_list": "KEEP:4",
        "trace_comparison": "KEEP:4",
        "trace_csv": "KEEP:4",
        "trace_row_list": "KEEP:4",
        "traces_of_session_list": "KEEP:4",
        "voice_csv": "KEEP:2",
        "voice_list": "KEEP:3",
    },
    "org-with-calls.call-id-of-no-call": {
        "playground_span_context": "WITHHOLD:0",
        "run_trace_list": "WITHHOLD:0",
        "span_csv": "WITHHOLD:0",
        "span_detail_by_reference": "WITHHOLD:0",
        "span_list": "WITHHOLD:0",
        "trace_comparison": "WITHHOLD:0",
        "trace_csv": "WITHHOLD:0",
        "trace_row_list": "WITHHOLD:0",
        "traces_of_session_list": "WITHHOLD:0",
        "voice_csv": "WITHHOLD:0",
        "voice_list": "WITHHOLD:0",
    },
    "org-with-calls.call-in-span-metadata": {
        "playground_span_context": "WITHHOLD:0",
        "run_trace_list": "WITHHOLD:1",
        "span_csv": "WITHHOLD:0",
        "span_detail_by_reference": "WITHHOLD:0",
        "span_list": "WITHHOLD:0",
        "trace_comparison": "WITHHOLD:2",
        "trace_csv": "WITHHOLD:1",
        "trace_row_list": "WITHHOLD:0",
        "traces_of_session_list": "WITHHOLD:1",
        "voice_csv": "WITHHOLD:0",
        "voice_list": "WITHHOLD:1",
    },
    "org-with-calls.call-of-other-organization": {
        "playground_span_context": "WITHHOLD:0",
        "run_trace_list": "WITHHOLD:0",
        "span_csv": "WITHHOLD:0",
        "span_detail_by_reference": "WITHHOLD:0",
        "span_list": "WITHHOLD:0",
        "trace_comparison": "WITHHOLD:0",
        "trace_csv": "WITHHOLD:0",
        "trace_row_list": "WITHHOLD:0",
        "traces_of_session_list": "WITHHOLD:0",
        "voice_csv": "WITHHOLD:0",
        "voice_list": "WITHHOLD:0",
    },
    "org-with-calls.call-of-unowned-run": {
        "playground_span_context": "KEEP:4",
        "run_trace_list": "KEEP:4",
        "span_csv": "KEEP:4",
        "span_detail_by_reference": "KEEP:4",
        "span_list": "KEEP:4",
        "trace_comparison": "KEEP:4",
        "trace_csv": "KEEP:4",
        "trace_row_list": "KEEP:4",
        "traces_of_session_list": "KEEP:4",
        "voice_csv": "KEEP:2",
        "voice_list": "KEEP:3",
    },
    "org-with-calls.call-on-child-span": {
        "playground_span_context": "WITHHOLD:0",
        "run_trace_list": "KEEP:4",
        "span_csv": "WITHHOLD:0",
        "span_detail_by_reference": "WITHHOLD:0",
        "span_list": "WITHHOLD:0",
        "trace_comparison": "WITHHOLD:2",
        "trace_csv": "KEEP:4",
        "trace_row_list": "WITHHOLD:0",
        "traces_of_session_list": "KEEP:4",
        "voice_csv": "KEEP:2",
        "voice_list": "KEEP:3",
    },
    "org-with-calls.call-with-recordings": {
        "playground_span_context": "KEEP:4",
        "run_trace_list": "KEEP:4",
        "span_csv": "KEEP:4",
        "span_detail_by_reference": "KEEP:4",
        "span_list": "KEEP:4",
        "trace_comparison": "KEEP:4",
        "trace_csv": "KEEP:4",
        "trace_row_list": "KEEP:4",
        "traces_of_session_list": "KEEP:4",
        "voice_csv": "KEEP:2",
        "voice_list": "KEEP:3",
    },
    "org-with-calls.call-without-recordings": {
        "playground_span_context": "WITHHOLD:0",
        "run_trace_list": "WITHHOLD:1",
        "span_csv": "WITHHOLD:0",
        "span_detail_by_reference": "WITHHOLD:0",
        "span_list": "WITHHOLD:0",
        "trace_comparison": "WITHHOLD:2",
        "trace_csv": "WITHHOLD:1",
        "trace_row_list": "WITHHOLD:0",
        "traces_of_session_list": "WITHHOLD:1",
        "voice_csv": "WITHHOLD:0",
        "voice_list": "WITHHOLD:1",
    },
    "org-with-calls.control": {
        "playground_span_context": "KEEP:4",
        "run_trace_list": "KEEP:4",
        "span_csv": "KEEP:4",
        "span_detail_by_reference": "KEEP:4",
        "span_list": "KEEP:4",
        "trace_comparison": "KEEP:4",
        "trace_csv": "KEEP:4",
        "trace_row_list": "KEEP:4",
        "traces_of_session_list": "KEEP:4",
        "voice_csv": "KEEP:2",
        "voice_list": "KEEP:3",
    },
    "org-with-calls.execution-reference-of-unowned-run": {
        "playground_span_context": "KEEP:4",
        "run_trace_list": "KEEP:4",
        "span_csv": "KEEP:4",
        "span_detail_by_reference": "KEEP:4",
        "span_list": "KEEP:4",
        "trace_comparison": "KEEP:4",
        "trace_csv": "KEEP:4",
        "trace_row_list": "KEEP:4",
        "traces_of_session_list": "KEEP:4",
        "voice_csv": "KEEP:2",
        "voice_list": "KEEP:3",
    },
    "org-with-calls.link-not-a-call-id": {
        "playground_span_context": "KEEP:4",
        "run_trace_list": "KEEP:4",
        "span_csv": "KEEP:4",
        "span_detail_by_reference": "KEEP:4",
        "span_list": "KEEP:4",
        "trace_comparison": "KEEP:4",
        "trace_csv": "KEEP:4",
        "trace_row_list": "KEEP:4",
        "traces_of_session_list": "KEEP:4",
        "voice_csv": "KEEP:2",
        "voice_list": "KEEP:3",
    },
    "org-with-calls.mark-only": {
        "playground_span_context": "KEEP:4",
        "run_trace_list": "KEEP:4",
        "span_csv": "KEEP:4",
        "span_detail_by_reference": "KEEP:4",
        "span_list": "KEEP:4",
        "trace_comparison": "KEEP:4",
        "trace_csv": "KEEP:4",
        "trace_row_list": "KEEP:4",
        "traces_of_session_list": "KEEP:4",
        "voice_csv": "KEEP:2",
        "voice_list": "KEEP:3",
    },
    "org-with-calls.mark-with-call-with-recordings": {
        "playground_span_context": "KEEP:4",
        "run_trace_list": "KEEP:4",
        "span_csv": "KEEP:4",
        "span_detail_by_reference": "KEEP:4",
        "span_list": "KEEP:4",
        "trace_comparison": "KEEP:4",
        "trace_csv": "KEEP:4",
        "trace_row_list": "KEEP:4",
        "traces_of_session_list": "KEEP:4",
        "voice_csv": "KEEP:2",
        "voice_list": "KEEP:3",
    },
    "org-with-calls.provider-id-of-no-call": {
        "playground_span_context": "KEEP:4",
        "run_trace_list": "KEEP:4",
        "span_csv": "KEEP:4",
        "span_detail_by_reference": "KEEP:4",
        "span_list": "KEEP:4",
        "trace_comparison": "KEEP:4",
        "trace_csv": "KEEP:4",
        "trace_row_list": "KEEP:4",
        "traces_of_session_list": "KEEP:4",
        "voice_csv": "KEEP:2",
        "voice_list": "KEEP:3",
    },
    "org-with-calls.provider-id-with-recordings": {
        "playground_span_context": "KEEP:4",
        "run_trace_list": "KEEP:4",
        "span_csv": "KEEP:4",
        "span_detail_by_reference": "KEEP:4",
        "span_list": "KEEP:4",
        "trace_comparison": "KEEP:4",
        "trace_csv": "KEEP:4",
        "trace_row_list": "KEEP:4",
        "traces_of_session_list": "KEEP:4",
        "voice_csv": "KEEP:2",
        "voice_list": "KEEP:3",
    },
    "org-with-calls.provider-id-without-recordings": {
        "playground_span_context": "WITHHOLD:0",
        "run_trace_list": "WITHHOLD:1",
        "span_csv": "WITHHOLD:0",
        "span_detail_by_reference": "WITHHOLD:0",
        "span_list": "WITHHOLD:0",
        "trace_comparison": "WITHHOLD:2",
        "trace_csv": "WITHHOLD:1",
        "trace_row_list": "WITHHOLD:0",
        "traces_of_session_list": "WITHHOLD:1",
        "voice_csv": "WITHHOLD:0",
        "voice_list": "WITHHOLD:1",
    },
    "org-with-calls.run-reference-with-recordings": {
        "playground_span_context": "KEEP:4",
        "run_trace_list": "KEEP:4",
        "span_csv": "KEEP:4",
        "span_detail_by_reference": "KEEP:4",
        "span_list": "KEEP:4",
        "trace_comparison": "KEEP:4",
        "trace_csv": "KEEP:4",
        "trace_row_list": "KEEP:4",
        "traces_of_session_list": "KEEP:4",
        "voice_csv": "KEEP:2",
        "voice_list": "KEEP:3",
    },
    "org-with-calls.run-reference-without-recordings": {
        "playground_span_context": "KEEP:4",
        "run_trace_list": "KEEP:4",
        "span_csv": "KEEP:4",
        "span_detail_by_reference": "KEEP:4",
        "span_list": "KEEP:4",
        "trace_comparison": "KEEP:4",
        "trace_csv": "KEEP:4",
        "trace_row_list": "KEEP:4",
        "traces_of_session_list": "KEEP:4",
        "voice_csv": "KEEP:2",
        "voice_list": "KEEP:3",
    },
    "org-without-calls.call-id-of-no-call": {
        "playground_span_context": "WITHHOLD:0",
        "run_trace_list": "WITHHOLD:0",
        "span_csv": "WITHHOLD:0",
        "span_detail_by_reference": "WITHHOLD:0",
        "span_list": "WITHHOLD:0",
        "trace_comparison": "KEEP:4",
        "trace_csv": "WITHHOLD:0",
        "trace_row_list": "KEEP:4",
        "traces_of_session_list": "WITHHOLD:0",
        "voice_csv": "WITHHOLD:0",
        "voice_list": "WITHHOLD:0",
    },
    "org-without-calls.control": {
        "playground_span_context": "KEEP:4",
        "run_trace_list": "KEEP:4",
        "span_csv": "KEEP:4",
        "span_detail_by_reference": "KEEP:4",
        "span_list": "KEEP:4",
        "trace_comparison": "KEEP:4",
        "trace_csv": "KEEP:4",
        "trace_row_list": "KEEP:4",
        "traces_of_session_list": "KEEP:4",
        "voice_csv": "KEEP:2",
        "voice_list": "KEEP:3",
    },
    "org-without-calls.mark-only": {
        "playground_span_context": "KEEP:4",
        "run_trace_list": "KEEP:4",
        "span_csv": "KEEP:4",
        "span_detail_by_reference": "KEEP:4",
        "span_list": "KEEP:4",
        "trace_comparison": "KEEP:4",
        "trace_csv": "KEEP:4",
        "trace_row_list": "KEEP:4",
        "traces_of_session_list": "KEEP:4",
        "voice_csv": "KEEP:2",
        "voice_list": "KEEP:3",
    },
    "org-without-calls.provider-id-of-no-call": {
        "playground_span_context": "KEEP:4",
        "run_trace_list": "KEEP:4",
        "span_csv": "KEEP:4",
        "span_detail_by_reference": "KEEP:4",
        "span_list": "KEEP:4",
        "trace_comparison": "KEEP:4",
        "trace_csv": "KEEP:4",
        "trace_row_list": "KEEP:4",
        "traces_of_session_list": "KEEP:4",
        "voice_csv": "KEEP:2",
        "voice_list": "KEEP:3",
    },
    "org-without-calls.run-reference-without-recordings": {
        "playground_span_context": "KEEP:4",
        "run_trace_list": "KEEP:4",
        "span_csv": "KEEP:4",
        "span_detail_by_reference": "KEEP:4",
        "span_list": "KEEP:4",
        "trace_comparison": "KEEP:4",
        "trace_csv": "KEEP:4",
        "trace_row_list": "KEEP:4",
        "traces_of_session_list": "KEEP:4",
        "voice_csv": "KEEP:2",
        "voice_list": "KEEP:3",
    },
}


@dataclass(frozen=True)
class _Fixture:
    """One gate fixture: a trace whose root span holds ``attributes`` and, in
    its metadata column, ``metadata``, with one child span holding ``child``
    where given."""

    name: str
    attributes: dict[str, Any]
    metadata: dict[str, Any] | None = None
    child: dict[str, Any] | None = None


@dataclass(frozen=True)
class _Context:
    """What a surface's requests need: the signed-in client, the projects the
    fixtures are seeded into, and the test's monkeypatch."""

    client: Any
    observe_project: Any
    project: Any
    project_version: Any
    monkeypatch: pytest.MonkeyPatch


# --- Fixtures -----------------------------------------------------------------


def _content(extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """A pulled voice call's attributes, its recordings and an ordinary URL
    among them (``_with_docs``), with ``extra``; no link unless ``extra``
    holds one."""
    return {**_with_docs(linked_attributes(None)), **(extra or {})}


def _linking(call_id: object) -> dict[str, Any]:
    """``_content`` linked to ``call_id``."""
    return _content({SIMULATION_MARK_KEY: str(call_id)})


def _provider_content(provider_call_id: str) -> dict[str, Any]:
    """``_content`` whose raw provider log names ``provider_call_id``, with no
    link."""
    return _with_docs(provider_call_attributes(provider_call_id))


def _marked(
    attributes: dict[str, Any], references: dict[str, object] | None = None
) -> dict[str, Any]:
    """``attributes`` with the origin mark and the run references given."""
    marked = {**attributes, RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE}
    for key, value in (references or {}).items():
        marked[key] = str(value)
    return marked


def _run(
    organization: Any, workspace: Any, level: str | None, calls: int = 1
) -> tuple[Any, Any]:
    """A run test owned at ``level`` (owned by no environment for ``None``),
    with ``calls`` calls, and its test execution."""
    run_test, execution, _ = _voice_run(organization, workspace, calls=calls)
    _own(run_test, level, organization, workspace)
    return run_test, execution


def _other_organization_call(user: Any) -> Any:
    """A call of another organization, of a run that keeps no recordings."""
    suffix = uuid.uuid4().hex[:8]
    other = Organization.objects.create(name=f"Other Org {suffix}")
    other_workspace = Workspace.objects.create(
        name=f"Other Workspace {suffix}",
        organization=other,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    return linked_call(other, other_workspace, NO_RECORDINGS)


def _with_calls(organization: Any, workspace: Any, user: Any) -> list[_Fixture]:
    """The fixtures of an organization with calls.

    ``mark-only`` and ``run-reference-without-recordings`` carry the origin
    mark, match no call and name no run that keeps recordings. The last two
    link a call that keeps recordings beside a run reference to a run of the
    organization that keeps none: by its run test, and by its test execution,
    as the hosted runner names its run.
    """
    without = linked_call(organization, workspace, NO_RECORDINGS)
    kept = linked_call(organization, workspace, RECORDINGS)
    unowned = linked_call(organization, workspace, None)
    other = _other_organization_call(user)
    in_metadata = linked_call(organization, workspace, NO_RECORDINGS)
    on_child = linked_call(organization, workspace, NO_RECORDINGS)
    marked_call = linked_call(organization, workspace, RECORDINGS)
    beside_run = linked_call(organization, workspace, RECORDINGS)
    beside_execution = linked_call(organization, workspace, RECORDINGS)
    provider_without = _provider_call(
        organization, workspace, NO_RECORDINGS, PROVIDER_ID_FIELD
    )
    provider_kept = _provider_call(
        organization, workspace, RECORDINGS, PROVIDER_ID_FIELD
    )
    kept_run, _ = _run(organization, workspace, RECORDINGS)
    unkept_run, unkept_execution = _run(organization, workspace, NO_RECORDINGS)
    _, unowned_execution = _run(organization, workspace, None)
    return [
        _Fixture(CONTROL, _content()),
        _Fixture("call-without-recordings", _linking(without.id)),
        _Fixture("call-with-recordings", _linking(kept.id)),
        _Fixture("call-of-unowned-run", _linking(unowned.id)),
        _Fixture("call-id-of-no-call", _linking(uuid.uuid4())),
        _Fixture("call-of-other-organization", _linking(other.id)),
        _Fixture("link-not-a-call-id", _linking("not-a-call-id")),
        _Fixture(
            "call-in-span-metadata",
            _content(),
            metadata={"call_execution_id": str(in_metadata.id)},
        ),
        _Fixture(
            "call-on-child-span",
            _content(),
            child={**CHILD_ATTRIBUTES, SIMULATION_MARK_KEY: str(on_child.id)},
        ),
        _Fixture(
            "provider-id-without-recordings",
            _provider_content(provider_without),
        ),
        _Fixture("provider-id-with-recordings", _provider_content(provider_kept)),
        _Fixture(
            "provider-id-of-no-call",
            _provider_content(f"provider-{uuid.uuid4().hex}"),
        ),
        _Fixture(
            "mark-with-call-with-recordings",
            _marked(_linking(marked_call.id)),
        ),
        _Fixture(
            "run-reference-with-recordings",
            _marked(_content(), {RUN_TEST_ID_KEY: kept_run.id}),
        ),
        _Fixture(
            "execution-reference-of-unowned-run",
            _marked(_content(), {SIMULATION_RUN_ID_KEY: unowned_execution.id}),
        ),
        _Fixture("mark-only", _marked(_content())),
        _Fixture(
            "run-reference-without-recordings",
            _marked(_content(), {RUN_TEST_ID_KEY: unkept_run.id}),
        ),
        _Fixture(
            "call-beside-run-without-recordings",
            _marked(_linking(beside_run.id), {RUN_TEST_ID_KEY: unkept_run.id}),
        ),
        _Fixture(
            "call-beside-execution-without-recordings",
            _marked(
                _linking(beside_execution.id),
                {SIMULATION_RUN_ID_KEY: unkept_execution.id},
            ),
        ),
    ]


def _without_calls(organization: Any, workspace: Any, user: Any) -> list[_Fixture]:
    """The fixtures of an organization with no simulation call: its one run,
    which keeps no recordings, has no call."""
    unkept_run, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)
    return [
        _Fixture(CONTROL, _content()),
        _Fixture("call-id-of-no-call", _linking(uuid.uuid4())),
        _Fixture(
            "provider-id-of-no-call",
            _provider_content(f"provider-{uuid.uuid4().hex}"),
        ),
        _Fixture("mark-only", _marked(_content())),
        _Fixture(
            "run-reference-without-recordings",
            _marked(_content(), {RUN_TEST_ID_KEY: unkept_run.id}),
        ),
    ]


def _unknown_organization(
    organization: Any, workspace: Any, user: Any
) -> list[_Fixture]:
    """The fixtures read where the organization is unknown."""
    return [
        _Fixture(CONTROL, _content()),
        _Fixture("call-id-of-no-call", _linking(uuid.uuid4())),
        _Fixture(
            "provider-id-of-no-call",
            _provider_content(f"provider-{uuid.uuid4().hex}"),
        ),
        _Fixture("mark-only", _marked(_content())),
    ]


STATES: dict[str, Callable[[Any, Any, Any], list[_Fixture]]] = {
    WITH_CALLS: _with_calls,
    WITHOUT_CALLS: _without_calls,
    UNKNOWN_ORGANIZATION: _unknown_organization,
}


# --- What a surface serves ----------------------------------------------------


def _text(value: Any) -> str:
    """``value`` as served text, for its URLs to be counted."""
    return json.dumps(value, default=str)


def _url_count(text: str) -> int:
    """How many distinct URLs ``text`` holds."""
    return len({url.rstrip(".,;:)]}") for url in URL_PATTERN.findall(text)})


def _seeded(
    project: Any, fixtures: list[_Fixture], root_type: str, version: Any = None
) -> _Seeded:
    """Every fixture seeded into the ``spans`` table as a trace of
    ``project`` (and ``version``), its root span of ``root_type``."""
    seeded = _Seeded(project, version)
    for fixture in fixtures:
        seeded.add(
            fixture.name,
            fixture.attributes,
            root_type,
            children=() if fixture.child is None else (fixture.child,),
            metadata=fixture.metadata,
        )
    return seeded


def _header(name: str) -> dict[str, Any]:
    """The Postgres trace row of every fixture: ``_trace_row``, which holds
    recordings, with ``DOCS_URL`` too, its input naming the fixture so the
    comparison reads each trace as a case of its own."""
    row = _trace_row()
    row["metadata"] = {**row["metadata"], "help": DOCS_URL}
    row["input"] = {**row["input"], "case": name}
    return row


def _add_headers(seeded: _Seeded, project: Any, version: Any = None) -> None:
    """A Postgres trace row (``_header``) for every trace seeded, named as its
    fixture."""
    for name, trace_id in seeded.trace_ids.items():
        Trace.objects.create(
            id=trace_id,
            project=project,
            project_version=version,
            name=name,
            **_header(name),
        )


def _by_trace_id(seeded: _Seeded, rows: dict[str, Any]) -> dict[str, Any]:
    """Each fixture's row of an export keyed by trace id."""
    return {
        name: rows[trace_id]
        for name, trace_id in seeded.trace_ids.items()
        if trace_id in rows
    }


def _by_trace(
    seeded: _Seeded, rows: Iterable[dict[str, Any]], key: str
) -> dict[str, Any]:
    """Every row of each fixture's trace, by the trace id under ``key``."""
    names = {trace_id: name for name, trace_id in seeded.trace_ids.items()}
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        name = names.get(str(row.get(key)))
        if name is not None:
            grouped.setdefault(name, []).append(row)
    return grouped


def _csv_records(response: Any) -> list[dict[str, Any]]:
    """Every row of a CSV export, its body read as ``_csv_rows`` reads it."""
    assert response.status_code == status.HTTP_200_OK, response.content
    body = (
        b"".join(response.streaming_content)
        if getattr(response, "streaming", False)
        else response.content
    )
    return list(csv.DictReader(io.StringIO(body.decode())))


# --- Surfaces -----------------------------------------------------------------


def _span_list(context: _Context, fixtures: list[_Fixture]) -> dict[str, Any]:
    seeded = _seeded(context.observe_project, fixtures, "conversation")
    return _by_trace(seeded, span_rows(context.client, seeded), "trace_id")


def _span_csv(context: _Context, fixtures: list[_Fixture]) -> dict[str, Any]:
    seeded = _seeded(context.observe_project, fixtures, "conversation")
    response = context.client.get(
        "/tracer/observation-span/get_spans_export_data/",
        {
            "project_id": str(seeded.project.id),
            "filters": json.dumps(seeded.time_filter()),
        },
    )
    return _by_trace(seeded, _csv_records(response), "trace_id")


def _voice_list(context: _Context, fixtures: list[_Fixture]) -> dict[str, Any]:
    seeded = _seeded(context.observe_project, fixtures, "conversation")
    return dict(voice_list(context.client, seeded))


def _voice_csv(context: _Context, fixtures: list[_Fixture]) -> dict[str, Any]:
    seeded = _seeded(context.observe_project, fixtures, "conversation")
    return _by_trace_id(seeded, voice_export(context.client, seeded))


def _traces_of_session_list(
    context: _Context, fixtures: list[_Fixture]
) -> dict[str, Any]:
    seeded = _seeded(context.observe_project, fixtures, "conversation")
    return dict(trace_list(context.client, seeded))


def _trace_csv(context: _Context, fixtures: list[_Fixture]) -> dict[str, Any]:
    # Roots that are not conversations, so the export is the trace export. It
    # leaves simulated traces out by default; they are read in, so every
    # fixture reaches it.
    context.monkeypatch.setattr(
        "tracer.views.trace.resolve_simulation_filter",
        lambda *_args, **_kwargs: SIMULATION_FILTER_INCLUDE,
    )
    seeded = _seeded(context.observe_project, fixtures, "chain")
    return _by_trace_id(seeded, trace_export(context.client, seeded))


def _run_trace_list(context: _Context, fixtures: list[_Fixture]) -> dict[str, Any]:
    seeded = _seeded(context.project, fixtures, "chain", context.project_version)
    return dict(run_trace_list(context.client, seeded))


def _trace_row_list(context: _Context, fixtures: list[_Fixture]) -> dict[str, Any]:
    seeded = _seeded(context.observe_project, fixtures, "conversation")
    _add_headers(seeded, context.observe_project)
    return dict(_trace_rows(context.client, context.observe_project))


def _trace_comparison(context: _Context, fixtures: list[_Fixture]) -> dict[str, Any]:
    """Each fixture's trace as the comparison of one run serves it, a case a
    request, walked by ``index``."""
    seeded = _seeded(context.project, fixtures, "chain", context.project_version)
    _add_headers(seeded, context.project, context.project_version)
    names = {trace_id: name for name, trace_id in seeded.trace_ids.items()}
    served: dict[str, Any] = {}
    for index in range(len(fixtures)):
        response = context.client.post(
            "/tracer/trace/compare_traces/",
            {
                "project_version_ids": [str(context.project_version.id)],
                "index": index,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        result = response.json()["result"]
        # The view serves the first case for an index past its cases.
        assert result["total_traces"] == len(fixtures)
        assert result["index"] == index
        for entry in result["trace_comparison"].values():
            served[names[str(entry["id"])]] = entry
    return served


def _span_detail(context: _Context, fixture: _Fixture) -> Any:
    """The span detail of the fixture's root span by its physical reference.
    Its trace is decided by the evidence read, answered from the trace's
    spans (the root, and the child where the fixture has one)."""
    row = span_row(context.observe_project, fixture.attributes)
    row["metadata_json"] = json.dumps(fixture.metadata or {})
    trace_id, project_id = row["trace_id"], row["project_id"]
    spans = [ch_span(trace_id, project_id, fixture.attributes, row["metadata_json"])]
    evidence_spans: list[tuple[Any, Any]] = [(fixture.attributes, row["metadata_json"])]
    if fixture.child is not None:
        spans.append(ch_span(trace_id, project_id, fixture.child, "{}"))
        evidence_spans.append((fixture.child, "{}"))
    context.monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader", _trace_reader(spans, spans, [])
    )
    context.monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({trace_id: evidence_spans}),
    )
    context.monkeypatch.setattr(
        span_views, "read_physical_span_detail", lambda **_kwargs: row
    )
    response = context.client.get(
        f"/tracer/observation-span/{row['id']}/",
        {
            "project_id": str(context.observe_project.id),
            "trace_id": trace_id,
            "start_hour": row["start_hour"].isoformat(),
            "observation_type": row["observation_type"],
            "service_name": row["service_name"],
            "expected_start_time": row["start_time"].isoformat(),
            "expected_version": row["_version"],
        },
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    return response.data["result"]


def _span_detail_by_reference(
    context: _Context, fixtures: list[_Fixture]
) -> dict[str, Any]:
    # The reference read is stood in for below, so no store is opened.
    context.monkeypatch.setattr(span_views, "V2AnalyticsQueryService", object)
    return {item.name: _span_detail(context, item) for item in fixtures}


def _reader_span(
    project: Any,
    attributes: dict[str, Any],
    metadata: dict[str, Any] | None,
    trace_id: str,
    observation_type: str,
) -> SimpleNamespace:
    """A span as the stand-in reader of the playground's tests returns it."""
    return SimpleNamespace(
        id=str(uuid.uuid4()),
        project_id=str(project.id),
        trace_id=trace_id,
        name=observation_type,
        observation_type=observation_type,
        input=None,
        output=None,
        span_attributes=dict(attributes),
        resource_attributes={},
        status="OK",
        status_message=None,
        model=None,
        provider="vapi",
        start_time=None,
        end_time=None,
        latency_ms=None,
        cost=None,
        prompt_tokens=None,
        completion_tokens=None,
        total_tokens=None,
        metadata=dict(metadata or {}),
        tags=[],
    )


def _handed_span_context(context: _Context, judge: Mock, fixture: _Fixture) -> Any:
    """The span context the judge is handed for the fixture's root span. Its
    trace is read from the stand-in trace store, which holds the trace's
    spans, and the evidence read of the trace answers from them."""
    project = context.observe_project
    trace_id = str(uuid.uuid4())
    span = _reader_span(
        project, fixture.attributes, fixture.metadata, trace_id, "conversation"
    )
    trace_spans = [span]
    if fixture.child is not None:
        trace_spans.append(_reader_span(project, fixture.child, None, trace_id, "tts"))
    _stand_in_trace_store(context.monkeypatch, span, trace_spans)
    judge.reset_mock()
    response = context.client.post(
        "/model-hub/eval-playground/",
        {
            "template_id": str(uuid.uuid4()),
            "call_id": None,
            "run_test_id": None,
            "model": "",
            "config": {"data_injection": {"call_context": True}},
            "span_id": span.id,
        },
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    judge.assert_called_once()
    span_context = judge.call_args.kwargs["span_context"]
    # No span context is handed over only where the span's trace is not read.
    assert span_context is not None
    return span_context


def _playground_span_context(
    context: _Context, fixtures: list[_Fixture]
) -> dict[str, Any]:
    template = SimpleNamespace(config={}, model=None)
    context.monkeypatch.setattr(
        playground,
        "_get_accessible_eval_template_for_request",
        lambda *_a, **_k: template,
    )
    context.monkeypatch.setattr(
        "tfc.ee_gates.turing_oss_gate_for_template", lambda *_args: None
    )
    context.monkeypatch.setattr(
        playground, "_chspan_to_eval_playground_view", lambda span: span
    )
    judge = Mock(return_value=dict(JUDGE_RESULT))
    context.monkeypatch.setattr(playground, "run_eval_func", judge)
    return {
        fixture.name: _handed_span_context(context, judge, fixture)
        for fixture in fixtures
    }


SURFACES: dict[str, Callable[[_Context, list[_Fixture]], dict[str, Any]]] = {
    "span_list": _span_list,
    "span_csv": _span_csv,
    "voice_list": _voice_list,
    "voice_csv": _voice_csv,
    "traces_of_session_list": _traces_of_session_list,
    "trace_csv": _trace_csv,
    "run_trace_list": _run_trace_list,
    "trace_row_list": _trace_row_list,
    "trace_comparison": _trace_comparison,
    "span_detail_by_reference": _span_detail_by_reference,
    "playground_span_context": _playground_span_context,
}
# Surfaces that take their organization elsewhere than from
# ``request_organization``: the unknown state does not reach their gate.
OWN_ORGANIZATION_SURFACES = ("span_detail_by_reference", "playground_span_context")
CASES: list[Any] = [
    pytest.param(state, surface, id=f"{state}-{surface}")
    for state in STATES
    for surface in SURFACES
    if not (state == UNKNOWN_ORGANIZATION and surface in OWN_ORGANIZATION_SURFACES)
]


# --- The changes from the base ------------------------------------------------

ALL_SURFACES = tuple(SURFACES)
# The trace row list and the trace comparison serve Postgres trace rows: where
# the organization has no run, and a row's own metadata names no link or mark,
# the spans of their traces are not read.
HEADER_SURFACES = ("trace_row_list", "trace_comparison")
READ_SURFACES = tuple(name for name in ALL_SURFACES if name not in HEADER_SURFACES)
RECORDED_WHERE_UNKNOWN = tuple(
    name for name in ALL_SURFACES if name not in OWN_ORGANIZATION_SURFACES
)
# The per-row surfaces that now decide a row by every span of its trace.
TRACE_WIDE_ROW_SURFACES = (
    "run_trace_list",
    "trace_csv",
    "traces_of_session_list",
    "voice_csv",
    "voice_list",
)

MARK_WITHOUT_CALL = (
    "the origin mark matches no call and names no run that keeps recordings"
)
CALL_BESIDE_RUN = (
    "the matched call keeps recordings, while a run reference names a run of "
    "the organization that keeps none"
)
CALL_BESIDE_EXECUTION = (
    "as the run reference by run test, with the run named by the hosted "
    "runner's execution id"
)
PROVIDER_ID_WHERE_UNKNOWN = (
    "the organization is unknown: a provider call id cannot be matched to a "
    "call, so the trace is withheld"
)
LINK_ON_A_CHILD_SPAN = (
    "the link sits on a child span only: the row's trace is decided by every "
    "span of it, so the row is withheld, as the span list withholds it"
)

# KEEP on the base, WITHHOLD on the build: fixture -> (surfaces, reason).
CHANGES: dict[str, tuple[tuple[str, ...], str]] = {
    "org-with-calls.mark-only": (ALL_SURFACES, MARK_WITHOUT_CALL),
    "org-with-calls.run-reference-without-recordings": (
        ALL_SURFACES,
        MARK_WITHOUT_CALL,
    ),
    "org-with-calls.call-beside-run-without-recordings": (
        ALL_SURFACES,
        CALL_BESIDE_RUN,
    ),
    "org-with-calls.call-beside-execution-without-recordings": (
        ALL_SURFACES,
        CALL_BESIDE_EXECUTION,
    ),
    "org-with-calls.call-on-child-span": (
        TRACE_WIDE_ROW_SURFACES,
        LINK_ON_A_CHILD_SPAN,
    ),
    "org-without-calls.call-id-of-no-call": (
        HEADER_SURFACES,
        "the organization has a run, so the trace rows' spans are read and the "
        "call id names no call of it",
    ),
    "org-without-calls.mark-only": (ALL_SURFACES, MARK_WITHOUT_CALL),
    "org-without-calls.run-reference-without-recordings": (
        ALL_SURFACES,
        MARK_WITHOUT_CALL,
    ),
    "org-unknown.mark-only": (RECORDED_WHERE_UNKNOWN, MARK_WITHOUT_CALL),
    "org-unknown.provider-id-of-no-call": (
        RECORDED_WHERE_UNKNOWN,
        PROVIDER_ID_WHERE_UNKNOWN,
    ),
}


def _literal(fixture: str, surface: str) -> tuple[str, int]:
    """The base's verdict and URL count of ``fixture`` on ``surface``."""
    verdict, _, count = BASE_VERDICTS[fixture][surface].partition(":")
    return verdict, int(count)


def _expected(fixture: str, surface: str) -> tuple[str, int]:
    """The verdict the build serves ``fixture`` on ``surface`` with, and the
    URL count it equals (KEEP) or stays within (WITHHOLD)."""
    verdict, count = _literal(fixture, surface)
    if verdict == WITHHOLD:
        return WITHHOLD, count
    surfaces, _ = CHANGES.get(fixture, ((), ""))
    return (WITHHOLD if surface in surfaces else KEEP), count


# --- Checks -------------------------------------------------------------------


def _recording_named_values(value: Any) -> Iterator[Any]:
    """Every value held under a key that names a recording, at any depth."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, child in item.items():
                if any(token in str(key).lower() for token in RECORDING_KEY_TOKENS):
                    yield child
                stack.append(child)
        elif isinstance(item, (list, tuple)):
            stack.extend(item)


def _strict_problems(name: str, served: Any) -> list[str]:
    """Where a withheld row serves a URL: anywhere in the row, or under a key
    that names a recording (an empty value or none is no URL)."""
    problems = []
    if "://" in _text(served):
        problems.append(f"{name}: a URL is served in a withheld row")
    for value in _recording_named_values(served):
        if value not in ("", None) and "://" in _text(value):
            problems.append(f"{name}: a URL is served under a recording key")
    return problems


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


def test_the_base_verdicts_cover_every_recorded_case() -> None:
    """The literals hold 300 verdicts: every fixture of each state on every
    surface the state was recorded on (the unknown organization was not
    recorded on the span detail or the playground)."""
    for fixture, verdicts in BASE_VERDICTS.items():
        state = fixture.split(".", 1)[0]
        expected = (
            set(RECORDED_WHERE_UNKNOWN)
            if state == UNKNOWN_ORGANIZATION
            else set(ALL_SURFACES)
        )
        assert set(verdicts) == expected, fixture
    assert sum(len(verdicts) for verdicts in BASE_VERDICTS.values()) == 300


def test_every_change_is_a_kept_base_verdict_now_withheld() -> None:
    """A change lists KEEP literals only, so no WITHHOLD becomes KEEP and no
    change is listed twice for one surface."""
    for fixture, (surfaces, reason) in CHANGES.items():
        assert reason
        assert len(set(surfaces)) == len(surfaces), fixture
        for surface in surfaces:
            assert _literal(fixture, surface)[0] == KEEP, (fixture, surface)


@pytest.mark.django_db
@pytest.mark.parametrize(("state", "surface"), CASES)
def test_base_fixture_verdicts_are_at_least_as_strict_as_the_base(
    state: str,
    surface: str,
    auth_client: Any,
    observe_project: Any,
    project: Any,
    project_version: Any,
    organization: Any,
    workspace: Any,
    user: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each fixture of the state, seeded into one page of the surface, is
    served as its base verdict says, or withheld where ``CHANGES`` lists it.
    The control is served with its URLs (the keep side); each withheld row
    holds no URL at all (the withholding twin)."""
    fixtures = [
        replace(fixture, name=f"{state}.{fixture.name}")
        for fixture in STATES[state](organization, workspace, user)
    ]
    assert {fixture.name for fixture in fixtures} == {
        name for name in BASE_VERDICTS if name.startswith(f"{state}.")
    }
    if state == WITHOUT_CALLS:
        assert not CallExecution._base_manager.filter(
            test_execution__run_test__organization=organization
        ).exists()
    if state == UNKNOWN_ORGANIZATION:
        # The gates' input only: the request's project scope is read with the
        # request's own organization still.
        monkeypatch.setattr(
            simulation_recordings, "request_organization", lambda _request: None
        )
    context = _Context(
        auth_client, observe_project, project, project_version, monkeypatch
    )

    served = SURFACES[surface](context, fixtures)

    missing = [fixture.name for fixture in fixtures if fixture.name not in served]
    assert not missing, missing
    control = f"{state}.{CONTROL}"
    baseline = _url_count(_text(served[control]))
    # A surface that served the stored trace with no URL would read every
    # fixture as kept.
    assert baseline > 0, surface
    problems: list[str] = []
    kept = withheld = 0
    for fixture in fixtures:
        name = fixture.name
        count = _url_count(_text(served[name]))
        verdict = KEEP if count >= baseline else WITHHOLD
        expected, literal_count = _expected(name, surface)
        if verdict != expected:
            problems.append(f"{name}: {verdict}:{count}, expected {expected}")
        elif expected == KEEP:
            kept += 1
            if count != literal_count:
                problems.append(f"{name}: {count} URLs, base served {literal_count}")
        else:
            withheld += 1
            if count > literal_count:
                problems.append(f"{name}: {count} URLs, base served {literal_count}")
            problems.extend(_strict_problems(name, served[name]))
    assert not problems, problems
    # The keep side and its withholding twin are both on the page. The
    # organization of ``org-without-calls`` has a run, so the trace row list and
    # the trace comparison read the spans of their traces there too.
    assert kept > 0
    assert withheld > 0
