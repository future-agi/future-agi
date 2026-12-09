"""Shared projections survive deep trees, cover the Error Feed issue payload,
and bound the work masking may do in a public request.

- Depth: the credential scrub restarts per span and content value, so a deep
  span tree keeps every level in every mode, and a credential at the deepest
  span is still masked.
- Error Feed issue links: the issue, overview, traces and sidebar payload
  carries trace content (previews, evidence, reels, key moments, row inputs,
  eval values); it follows the issue project's current privacy policy.
- Budget: masking scans a bounded number of characters within a deadline;
  past either, or on a detail-limited (oversized) trace, the whole detail is
  hidden instead.

Masking is mocked (a fake that replaces the synthetic PII); every value is
synthetic: example.com addresses, a 555 phone number and an obviously fake
key.
"""

import json
import uuid
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from tracer.utils import shared_trace_projection
from tracer.utils.shared_trace_projection import project_shared_trace_detail

DEEP_EMAIL = "deep.owner.share@example.com"
DEEP_PHONE = "+1 415 555 0199"
DEEP_KEY = "sk-live-SyntheticShareKeyDeep0123456789"
PLAIN = "refund plan for the share fixture"
DEPTH = 20

PII_VALUES = (DEEP_EMAIL, DEEP_PHONE)
RAW_VALUES = PII_VALUES + (DEEP_KEY,)


def _fake_mask(text, *, strict=False):
    for value, marker in (
        (DEEP_EMAIL, "<EMAIL_ADDRESS>"),
        (DEEP_PHONE, "<PHONE_NUMBER>"),
    ):
        text = text.replace(value, marker)
    return text


@contextmanager
def _mocked_masking(fake=_fake_mask):
    with (
        patch("tracer.utils.pii_scrubber._ensure_engines", return_value=True),
        patch(
            "tracer.utils.pii_scrubber.scrub_pii_in_string", side_effect=fake
        ) as scrub,
    ):
        yield scrub


def _set_privacy(project, mode):
    metadata = dict(project.metadata or {})
    if mode is None:
        metadata["pii_redaction_enabled"] = False
    else:
        metadata.update({"pii_redaction_enabled": True, "pii_redaction_mode": mode})
    project.metadata = metadata
    project.save(update_fields=["metadata"])


def _span(level):
    span = {
        "id": f"span-{level}",
        "name": f"level {level}",
        "observation_type": "chain",
        "input": {"messages": [{"role": "user", "content": f"step {level}"}]},
        "output": f"{PLAIN} at {level}",
    }
    if level == DEPTH - 1:
        span["output"] = f"{PLAIN}. Mail {DEEP_EMAIL}, call {DEEP_PHONE}"
        span["metadata"] = {"note": f"use {DEEP_KEY}"}
        span["span_attributes"] = {
            "gen_ai.request.model": "gpt-4",
            "deep": {"a": {"b": {"c": {"d": f"key {DEEP_KEY} for {DEEP_EMAIL}"}}}},
        }
    return span


def _deep_detail(depth=DEPTH, **envelope):
    entry = None
    for level in reversed(range(depth)):
        entry = {
            "observation_span": _span(level),
            "eval_scores": [],
            "children": [] if entry is None else [entry],
        }
    return {
        "trace": {"id": str(uuid.uuid4()), "name": "deep trace", "input": PLAIN},
        "observation_spans": [entry],
        "summary": {"total_spans": depth},
        **envelope,
    }


def _levels(detail):
    spans = []
    [entry] = detail["observation_spans"]
    while True:
        assert isinstance(entry["children"], list), entry
        spans.append(entry["observation_span"])
        if not entry["children"]:
            return spans
        [entry] = entry["children"]


@pytest.mark.django_db
@pytest.mark.parametrize("mode", [None, "hide_io", "mask_pii"])
def test_every_level_of_a_deep_tree_survives_and_is_scrubbed(project, mode):
    _set_privacy(project, mode)

    with _mocked_masking():
        projected = project_shared_trace_detail(_deep_detail(), str(project.id))

    body = json.dumps(projected)
    assert "[hidden: depth]" not in body
    spans = _levels(projected)
    assert [span["name"] for span in spans] == [f"level {n}" for n in range(DEPTH)]
    assert spans[-1]["span_attributes"]["gen_ai.request.model"] == "gpt-4"
    # A credential at the deepest span never leaves, privacy on or off.
    assert DEEP_KEY not in body
    if mode is None:
        assert DEEP_EMAIL in body
        assert PLAIN in body
        assert isinstance(spans[-1]["span_attributes"]["deep"]["a"]["b"]["c"], dict)
    elif mode == "mask_pii":
        assert [value for value in PII_VALUES if value in body] == []
        assert PLAIN in body
        assert "<EMAIL_ADDRESS>" in body
    else:
        assert [value for value in RAW_VALUES + (PLAIN,) if value in body] == []
        assert spans[-1]["output"] == "[hidden]"


@pytest.mark.django_db
def test_mask_budget_exceeded_hides_the_whole_detail(project):
    _set_privacy(project, "mask_pii")

    with (
        patch.object(shared_trace_projection, "SHARED_MASK_MAX_CHARS", 64),
        _mocked_masking(),
    ):
        projected = project_shared_trace_detail(_deep_detail(), str(project.id))

    body = json.dumps(projected)
    assert [value for value in RAW_VALUES + (PLAIN,) if value in body] == []
    spans = _levels(projected)
    assert len(spans) == DEPTH
    assert all(span["output"] == "[hidden]" for span in spans)


@pytest.mark.django_db
def test_mask_deadline_passed_hides_the_whole_detail(project):
    _set_privacy(project, "mask_pii")

    with (
        patch.object(shared_trace_projection, "SHARED_MASK_MAX_SECONDS", -1),
        _mocked_masking(),
    ):
        projected = project_shared_trace_detail(_deep_detail(), str(project.id))

    body = json.dumps(projected)
    assert [value for value in RAW_VALUES + (PLAIN,) if value in body] == []
    assert "[hidden]" in body


@pytest.mark.django_db
def test_detail_limited_trace_on_a_mask_pii_project_is_hidden(project):
    _set_privacy(project, "mask_pii")
    detail = _deep_detail(detail_limited=True, detail_limited_reason="span_limit")

    with _mocked_masking() as scrub:
        projected = project_shared_trace_detail(detail, str(project.id))

    scrub.assert_not_called()
    body = json.dumps(projected)
    assert [value for value in RAW_VALUES + (PLAIN,) if value in body] == []
    assert projected["detail_limited"] is True
    assert len(_levels(projected)) == DEPTH


@pytest.mark.django_db
def test_masking_scans_each_leaf_string_once(project):
    _set_privacy(project, "mask_pii")
    repeated = f"Mail {DEEP_EMAIL}"
    detail = _deep_detail(depth=3)
    for entry in (detail["observation_spans"][0],):
        while entry:
            span = entry["observation_span"]
            span["output"] = repeated
            span["input"] = json.dumps({"content": repeated})
            entry = entry["children"][0] if entry["children"] else None

    with _mocked_masking() as scrub:
        projected = project_shared_trace_detail(detail, str(project.id))

    assert DEEP_EMAIL not in json.dumps(projected)
    scanned = [call.args[0] for call in scrub.call_args_list]
    assert scanned.count(repeated) == 1


# ---------------------------------------------------------------------------
# A shared Error Feed issue's payload
# ---------------------------------------------------------------------------


@pytest.fixture
def error_feed_licensed():
    with patch("tfc.ee_gating.check_ee_feature", return_value=None) as gate:
        yield gate


def _content(label):
    return f"{label}: {PLAIN}. Mail {DEEP_EMAIL}, call {DEEP_PHONE}, key {DEEP_KEY}"


def _issue_tabs(trace_ids):
    from tracer.types.feed_types import (
        AgentFlowGraph,
        EvaluationResult,
        FeedSidebar,
        KeyMoment,
        OverviewResponse,
        PatternSummary,
        RepresentativeTrace,
        SidebarAIMetadata,
        SidebarTimeline,
        TraceEvidence,
        TracesAggregates,
        TracesListRow,
        TracesTabResponse,
        TraceSummary,
    )

    def reel(label):
        return [
            {
                "label": "USER INPUT",
                "text": _content(f"{label} text"),
                "span": "agent run",
                "status": "ok",
                "isFailure": False,
                "raw": _content(f"{label} raw"),
                "meta": None,
            }
        ]

    overview = OverviewResponse(
        pattern_summary=PatternSummary(
            key_moments=[
                KeyMoment(
                    kevinified=_content("kevinified"), verbatim=_content("verbatim")
                )
            ]
        ),
        representative_traces=[
            RepresentativeTrace(
                id=trace_ids[0],
                status="fail",
                timestamp=timezone.now(),
                summary=TraceSummary(model="gpt-4"),
                evidence=TraceEvidence(
                    input=_content("evidence input"),
                    output=_content("evidence output"),
                    fail_reel=reel("fail"),
                    pass_reel=reel("pass"),
                    judge_reason=_content("judge"),
                    score=0.2,
                ),
                agent_flow=AgentFlowGraph(),
                root_causes=[
                    {"rank": 1, "title": "Refund", "description": _content("cause")}
                ],
                recommendations=[
                    {
                        "id": "E001",
                        "title": "Refund",
                        "description": _content("recommendation"),
                        "evidence": [_content("recommendation evidence")],
                    }
                ],
                what_changed={"summary": _content("what changed")},
            )
        ],
        representative_total=1,
    )
    traces = TracesTabResponse(
        aggregates=TracesAggregates(),
        traces=[
            TracesListRow(
                id=trace_id,
                input=_content(f"row {trace_id}"),
                timestamp=timezone.now(),
                latency_ms=10,
                tokens=5,
                cost=0.1,
                score=0.2,
                turns=1,
            )
            for trace_id in trace_ids
        ],
        total=len(trace_ids),
    )
    sidebar = FeedSidebar(
        timeline=SidebarTimeline(first_seen=None, last_seen=None, age_days=1),
        ai_metadata=SidebarAIMetadata(model="gpt-4", trace_id=trace_ids[0]),
        evaluations=[
            EvaluationResult(
                label="Refund Policy Check",
                type="deterministic",
                result="failed",
                value=_content("eval value"),
            )
        ],
    )
    return overview, traces, sidebar


@contextmanager
def _stored_issue_content(trace_ids):
    """The issue's reads return content stored before privacy was enabled."""
    from tracer.types.feed_types import RcaSummary, TracePreview
    from tracer.utils import feed as feed_service

    real_detail = feed_service.get_feed_detail
    overview, traces, sidebar = _issue_tabs(trace_ids)

    def detail(cluster_id, project_ids=None):
        core = real_detail(cluster_id, project_ids)
        if core is None:
            return None
        core.success_trace = TracePreview(
            trace_id=trace_ids[1],
            input=_content("success input"),
            output=_content("success output"),
        )
        core.representative_trace = TracePreview(
            trace_id=trace_ids[0],
            input=_content("representative input"),
            output=_content("representative output"),
        )
        core.rca = RcaSummary(
            synthesis=_content("rca synthesis"),
            confidence="H",
            trace=[
                {
                    "type": "step_result",
                    "call_id": "c1",
                    "tool": "read_span",
                    "result": {"content": _content("rca tool result")},
                }
            ],
        )
        return core

    with (
        patch("tracer.utils.feed.get_feed_detail", side_effect=detail),
        patch("tracer.utils.feed.get_overview_tab", return_value=overview),
        patch("tracer.utils.feed.get_traces_tab", return_value=traces),
        patch("tracer.utils.feed.get_sidebar", return_value=sidebar),
    ):
        yield


@pytest.fixture
def shared_issue(project, auth_client, error_feed_licensed):
    from tracer.models.trace_error_analysis import (
        ErrorClusterTraces,
        TraceErrorGroup,
    )

    now = timezone.now()
    group = TraceErrorGroup.objects.create(
        project=project,
        cluster_id="E-FEEDPROJ",
        target_type="error_feed",
        source="eval",
        error_type="Refund Policy Check",
        issue_group="Refund Policy Check",
        title="Agent promises refunds outside the policy window",
        first_seen=now - timedelta(days=2),
        last_seen=now,
        total_events=2,
        unique_traces=2,
    )
    trace_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    for trace_id in trace_ids:
        ErrorClusterTraces.objects.create(cluster=group, trace_id=trace_id)
    response = auth_client.post(
        "/tracer/shared-links/",
        data={
            "resource_type": "error_feed_issue",
            "resource_id": group.cluster_id,
            "access_type": "public",
            "emails": [],
        },
        format="json",
    )
    assert response.status_code == status.HTTP_201_CREATED, response.content
    return response.json()["result"]["token"], trace_ids


def _resolve_issue(api_client, token, trace_ids):
    with _stored_issue_content(trace_ids):
        response = api_client.get(f"/tracer/shared/{token}/")
    assert response.status_code == status.HTTP_200_OK, response.content
    return response


def _assert_issue_structure(data, trace_ids):
    assert data["issue"]["row"]["cluster_id"] == "E-FEEDPROJ"
    assert data["issue"]["representative_trace"]["trace_id"] == trace_ids[0]
    assert [row["id"] for row in data["traces"]["traces"]] == trace_ids
    assert data["traces"]["traces"][0]["latency_ms"] == 10
    [rep] = data["overview"]["representative_traces"]
    assert rep["id"] == trace_ids[0]
    assert rep["evidence"]["fail_reel"][0]["label"] == "USER INPUT"
    assert rep["evidence"]["fail_reel"][0]["span"] == "agent run"
    assert data["sidebar"]["evaluations"][0]["result"] == "failed"
    assert data["sidebar"]["ai_metadata"]["model"] == "gpt-4"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "mode,hidden",
    [("hide_io", RAW_VALUES + (PLAIN,)), ("mask_pii", RAW_VALUES)],
)
def test_shared_issue_payload_follows_the_privacy_policy(
    api_client, project, shared_issue, mode, hidden
):
    token, trace_ids = shared_issue
    _set_privacy(project, mode)

    with _mocked_masking():
        response = _resolve_issue(api_client, token, trace_ids)

    body = response.content.decode()
    assert [value for value in hidden if value in body] == []
    _assert_issue_structure(response.json()["data"], trace_ids)
    if mode == "mask_pii":
        assert PLAIN in body
        assert "<EMAIL_ADDRESS>" in body
    else:
        assert "[hidden]" in body


@pytest.mark.django_db
def test_shared_issue_payload_without_privacy_keeps_content_but_not_keys(
    api_client, shared_issue
):
    token, trace_ids = shared_issue

    response = _resolve_issue(api_client, token, trace_ids)

    body = response.content.decode()
    assert DEEP_EMAIL in body
    assert PLAIN in body
    assert DEEP_KEY not in body
    _assert_issue_structure(response.json()["data"], trace_ids)


@pytest.mark.django_db
def test_shared_issue_payload_hides_content_when_masking_fails(
    api_client, project, shared_issue
):
    token, trace_ids = shared_issue
    _set_privacy(project, "mask_pii")

    with patch("tracer.utils.pii_scrubber._ensure_engines", return_value=False):
        response = _resolve_issue(api_client, token, trace_ids)

    body = response.content.decode()
    assert [value for value in RAW_VALUES + (PLAIN,) if value in body] == []
    _assert_issue_structure(response.json()["data"], trace_ids)
