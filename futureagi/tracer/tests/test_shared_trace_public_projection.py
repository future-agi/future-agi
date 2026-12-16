"""A shared trace leaves only through the project's current privacy policy.

Privacy settings act at ingestion, so a trace stored before its project
turned privacy on still holds raw content in Postgres and ClickHouse. Every
trace detail a share link returns (the trace link's full read, its oversized
spans-only fallback and a shared Error Feed issue's trace read) is projected
at read time: ``mask_pii`` masks PII in every content field, ``hide_io``
hides every content field, and when the policy cannot be applied (engines
unavailable, a scrub failure) the content is hidden rather than sent raw.
Credential-shaped strings (provider keys) are masked on every public trace
payload, privacy on or off.

The fixture content is synthetic: example.com addresses, a 555 phone number
and an obviously fake key.
"""

import uuid
from contextlib import ExitStack
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from tracer.models.observation_span import ObservationSpan
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.trace_detail_reads import (
    TraceDetailReadUnavailable,
)
from tracer.tests._ch_seed import seed_ch_span
from tracer.utils.pii_scrubber import PIIScrubError

FULL_READ = (
    "tracer.services.clickhouse.v2.query_builders.trace_detail.retrieve_trace_detail_ch"
)

TRACE_EMAIL = "jane.roe.share@example.com"
TRACE_PHONE = "+1 415 555 0142"
TRACE_KEY = "sk-live-SyntheticShareKeyTrace0123456789"
SPAN_EMAIL = "sam.lee.share@example.com"
SPAN_PHONE = "+1 415 555 0177"
SPAN_KEY = "sk-live-SyntheticShareKeySpan0123456789"
ATTR_EMAIL = "attr.owner.share@example.com"
EVENT_EMAIL = "event.owner.share@example.com"
CHILD_EMAIL = "child.tool.share@example.com"
CHILD_KEY = "sk-live-SyntheticShareKeyChild0123456789"
# Plain content with no PII: mask_pii keeps it, hide_io hides it.
PLAIN = "refund plan for the share fixture"

PII_VALUES = (
    TRACE_EMAIL,
    TRACE_PHONE,
    SPAN_EMAIL,
    SPAN_PHONE,
    ATTR_EMAIL,
    EVENT_EMAIL,
    CHILD_EMAIL,
)
KEY_VALUES = (TRACE_KEY, SPAN_KEY, CHILD_KEY)
RAW_VALUES = PII_VALUES + KEY_VALUES


@pytest.fixture
def stored_trace(db, project, project_version):
    """A trace stored with raw sensitive content, privacy still off."""
    trace = Trace.objects.create(
        project=project,
        project_version=project_version,
        name="support conversation",
        input={"prompt": f"{PLAIN}. Email {TRACE_EMAIL}"},
        output={"response": f"Call {TRACE_PHONE}"},
        metadata={"customer": TRACE_EMAIL, "note": f"use {TRACE_KEY}"},
    )
    started = timezone.now() - timedelta(seconds=5)
    root = ObservationSpan.objects.create(
        id=f"span_{uuid.uuid4().hex[:16]}",
        project=project,
        trace=trace,
        name="agent run",
        observation_type="llm",
        start_time=started,
        end_time=timezone.now(),
        input={"messages": [{"role": "user", "content": f"I am {SPAN_EMAIL}"}]},
        output=f"{PLAIN}. Reach me on {SPAN_PHONE}",
        model="gpt-4",
        latency_ms=500,
        status="ERROR",
        status_message=f"delivery failed for {SPAN_EMAIL}",
        metadata={"session_note": f"key {SPAN_KEY}"},
        span_attributes={
            "llm.input_messages.0.message.content": f"I am {SPAN_EMAIL}",
            "user.contact": ATTR_EMAIL,
            "custom.secret_hint": SPAN_KEY,
            "gen_ai.request.model": "gpt-4",
        },
        span_events=[
            {
                "name": "exception",
                "timestamp": started.isoformat(),
                "attributes": {"exception.message": f"bounce from {EVENT_EMAIL}"},
            }
        ],
    )
    child = ObservationSpan.objects.create(
        id=f"child_{uuid.uuid4().hex[:16]}",
        project=project,
        trace=trace,
        parent_span_id=root.id,
        name="lookup customer",
        observation_type="tool",
        start_time=started + timedelta(seconds=1),
        end_time=started + timedelta(seconds=2),
        input={"query": CHILD_EMAIL},
        output={"result": f"found {CHILD_EMAIL}", "token": CHILD_KEY},
        latency_ms=200,
        status="OK",
        metadata={"owner": CHILD_EMAIL},
        span_attributes={"tool.parameters": f'{{"email": "{CHILD_EMAIL}"}}'},
    )
    seed_ch_span(root)
    seed_ch_span(child)
    return trace


def _share_trace(client, trace_id):
    response = client.post(
        "/tracer/shared-links/",
        data={
            "resource_type": "trace",
            "resource_id": str(trace_id),
            "access_type": "public",
        },
        format="json",
    )
    assert response.status_code == status.HTTP_201_CREATED, response.content
    return response.json()["result"]["token"]


def _enable_privacy(project, mode):
    """Privacy turned on after the content was stored."""
    metadata = dict(project.metadata or {})
    metadata.update({"pii_redaction_enabled": True, "pii_redaction_mode": mode})
    project.metadata = metadata
    project.save(update_fields=["metadata"])


def _leaked(response, values):
    body = response.content.decode()
    return [value for value in values if value in body]


def _resolve(client, token):
    response = client.get(f"/tracer/shared/{token}/")
    assert response.status_code == status.HTTP_200_OK, response.content
    return response


def _force_fallback():
    return patch(
        FULL_READ, side_effect=TraceDetailReadUnavailable("span_limit_exceeded")
    )


@pytest.mark.django_db
@pytest.mark.parametrize("fallback", [False, True], ids=["full_read", "spans_only"])
def test_mask_pii_project_shares_no_stored_pii(
    api_client, auth_client, project, stored_trace, fallback
):
    token = _share_trace(auth_client, stored_trace.id)
    _enable_privacy(project, "mask_pii")

    if fallback:
        with _force_fallback():
            response = _resolve(api_client, token)
        assert response.json()["data"]["detail_limited"] is True
    else:
        response = _resolve(api_client, token)

    assert _leaked(response, RAW_VALUES) == []
    data = response.json()["data"]
    assert data["summary"]["total_spans"] == 2
    body = response.content.decode()
    if fallback:
        # A detail-limited (oversized) trace is never masked inside a public
        # request: its content is hidden instead.
        assert PLAIN not in body
        assert "[hidden]" in body
    else:
        # Masking keeps the content that is not PII, and says what it removed.
        assert PLAIN in body
        assert "<EMAIL_ADDRESS>" in body
    [root] = data["observation_spans"]
    assert root["observation_span"]["name"] == "agent run"
    assert len(root["children"]) == 1
    assert root["observation_span"]["span_attributes"]["gen_ai.request.model"] == (
        "gpt-4"
    )


@pytest.mark.django_db
@pytest.mark.parametrize("fallback", [False, True], ids=["full_read", "spans_only"])
def test_hide_io_project_shares_no_stored_content(
    api_client, auth_client, project, stored_trace, fallback
):
    token = _share_trace(auth_client, stored_trace.id)
    _enable_privacy(project, "hide_io")

    if fallback:
        with _force_fallback():
            response = _resolve(api_client, token)
    else:
        response = _resolve(api_client, token)

    assert _leaked(response, RAW_VALUES + (PLAIN,)) == []
    data = response.json()["data"]
    assert data["trace"]["id"] == str(stored_trace.id)
    [root] = data["observation_spans"]
    span = root["observation_span"]
    assert span["name"] == "agent run"
    assert span["input"] != {
        "messages": [{"role": "user", "content": f"I am {SPAN_EMAIL}"}]
    }
    assert "[hidden]" in response.content.decode()
    assert span["span_attributes"]["gen_ai.request.model"] == "gpt-4"


@pytest.mark.django_db
def test_privacy_disabled_project_keeps_content_but_masks_credentials(
    api_client, auth_client, stored_trace
):
    token = _share_trace(auth_client, stored_trace.id)

    response = _resolve(api_client, token)

    # The owner chose no privacy policy: the content is shared as stored, but
    # a provider key never leaves through a public link.
    body = response.content.decode()
    assert TRACE_EMAIL in body
    assert SPAN_EMAIL in body
    assert PLAIN in body
    assert _leaked(response, KEY_VALUES) == []


@pytest.mark.django_db
@pytest.mark.parametrize("fallback", [False, True], ids=["full_read", "spans_only"])
def test_scrub_failure_hides_content_instead_of_sending_it(
    api_client, auth_client, project, stored_trace, fallback
):
    token = _share_trace(auth_client, stored_trace.id)
    _enable_privacy(project, "mask_pii")

    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "tracer.utils.pii_scrubber.scrub_pii_in_string",
                side_effect=PIIScrubError("PII redaction failed"),
            )
        )
        if fallback:
            stack.enter_context(_force_fallback())
        response = _resolve(api_client, token)

    assert _leaked(response, RAW_VALUES + (PLAIN,)) == []
    assert "[hidden]" in response.content.decode()


@pytest.mark.django_db
def test_unavailable_engines_hide_content_instead_of_sending_it(
    api_client, auth_client, project, stored_trace
):
    token = _share_trace(auth_client, stored_trace.id)
    _enable_privacy(project, "mask_pii")

    with patch("tracer.utils.pii_scrubber._ensure_engines", return_value=False):
        response = _resolve(api_client, token)

    assert _leaked(response, RAW_VALUES + (PLAIN,)) == []
    assert "[hidden]" in response.content.decode()


@pytest.fixture
def error_feed_licensed():
    with patch("tfc.ee_gating.check_ee_feature", return_value=None) as gate:
        yield gate


def _error_issue_with_trace(project, trace):
    from tracer.models.trace_error_analysis import (
        ErrorClusterTraces,
        TraceErrorGroup,
    )

    now = timezone.now()
    group = TraceErrorGroup.objects.create(
        project=project,
        cluster_id="E-PROJECTED",
        target_type="error_feed",
        source="eval",
        error_type="Refund Policy Check",
        issue_group="Refund Policy Check",
        title="Agent promises refunds outside the policy window",
        first_seen=now - timedelta(days=2),
        last_seen=now,
        total_events=1,
        unique_traces=1,
    )
    ErrorClusterTraces.objects.create(cluster=group, trace_id=str(trace.id))
    return group


@pytest.mark.django_db
@pytest.mark.parametrize(
    "mode,hidden", [("mask_pii", RAW_VALUES), ("hide_io", RAW_VALUES + (PLAIN,))]
)
def test_shared_issue_trace_follows_the_privacy_policy(
    api_client,
    auth_client,
    project,
    stored_trace,
    error_feed_licensed,
    mode,
    hidden,
):
    group = _error_issue_with_trace(project, stored_trace)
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
    token = response.json()["result"]["token"]
    _enable_privacy(project, mode)

    resolved = api_client.get(f"/tracer/shared/{token}/traces/{stored_trace.id}/")

    assert resolved.status_code == status.HTTP_200_OK, resolved.content
    assert resolved.json()["result"]["trace"]["id"] == str(stored_trace.id)
    assert _leaked(resolved, hidden) == []
