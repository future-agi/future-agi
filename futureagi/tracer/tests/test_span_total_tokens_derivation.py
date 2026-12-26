"""Tests for total_tokens derivation across OTLP and REST span ingest."""

import uuid
from types import SimpleNamespace
from unittest import mock

import pytest
from django.utils import timezone
from rest_framework import status

from tracer.models.observation_span import ObservationSpan
from tracer.utils import otel
from tracer.utils.otel import NumberFieldError, fill_total_tokens, total_or_sum


def test_total_or_sum_derives_and_respects_reported_values():
    assert total_or_sum(None, 120, 45) == 165
    assert total_or_sum(200, 120, 45) == 200
    assert total_or_sum(None, 120, None) is None
    assert total_or_sum(None, None, 45) is None
    assert total_or_sum(None, 2_147_483_647, 1) is None


def test_fill_total_tokens_create_and_partial_update():
    row = {"prompt_tokens": 120, "completion_tokens": 45}
    fill_total_tokens(row)
    assert row["total_tokens"] == 165

    stored = SimpleNamespace(
        prompt_tokens=120,
        completion_tokens=45,
        total_tokens=165,
    )
    patch_comp = {"completion_tokens": 50}
    fill_total_tokens(patch_comp, stored)
    assert patch_comp["total_tokens"] == 170

    patch_explicit = {"completion_tokens": 50, "total_tokens": 200}
    fill_total_tokens(patch_explicit, stored)
    assert patch_explicit["total_tokens"] == 200

    stored_null = SimpleNamespace(
        prompt_tokens=120,
        completion_tokens=45,
        total_tokens=None,
    )
    patch_name = {"name": "renamed"}
    fill_total_tokens(patch_name, stored_null)
    assert patch_name["total_tokens"] == 165

    with pytest.raises(NumberFieldError):
        fill_total_tokens({"prompt_tokens": "abc", "completion_tokens": 45})


@pytest.mark.django_db
def test_bulk_create_derives_total_tokens_and_rejects_non_numeric(
    auth_client,
    project,
    trace,
):
    now = timezone.now()
    base = {
        "project": str(project.id),
        "trace": str(trace.id),
        "name": "chat",
        "observation_type": "llm",
        "model": "gpt-4o-mini",
        "start_time": now.isoformat(),
        "end_time": now.isoformat(),
    }

    cases = [
        ("derived", {"prompt_tokens": 120, "completion_tokens": 45}, 165, 120),
        (
            "reported",
            {"prompt_tokens": 120, "completion_tokens": 45, "total_tokens": 200},
            200,
            120,
        ),
        ("prompt-only", {"prompt_tokens": 120}, None, 120),
        (
            "neg-total",
            {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": -5},
            15,
            10,
        ),
        (
            "overflow-total",
            {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 2**31},
            15,
            10,
        ),
        ("neg-prompt", {"prompt_tokens": -3, "completion_tokens": 45}, None, -3),
    ]
    ids = {}
    payload = []
    for label, fields, _, _ in cases:
        sid = f"span-{label}-{uuid.uuid4().hex[:8]}"
        ids[label] = sid
        payload.append({**base, "id": sid, **fields})

    resp = auth_client.post(
        "/tracer/observation-span/bulk_create/",
        {"observation_spans": payload},
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data

    for label, _, expected_total, expected_prompt in cases:
        span = ObservationSpan.objects.get(id=ids[label])
        assert span.total_tokens == expected_total, label
        assert span.prompt_tokens == expected_prompt, label

    bad_id = f"span-bad-{uuid.uuid4().hex[:8]}"
    bad_resp = auth_client.post(
        "/tracer/observation-span/bulk_create/",
        {
            "observation_spans": [
                {**base, "id": bad_id, "prompt_tokens": "abc", "completion_tokens": 45}
            ]
        },
        format="json",
    )
    assert bad_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert not ObservationSpan.objects.filter(id=bad_id).exists()


@pytest.mark.django_db
def test_single_span_create_and_patch_derive_total_tokens(
    auth_client,
    project,
    trace,
):
    now = timezone.now()
    sid = f"span-single-{uuid.uuid4().hex[:8]}"
    create_resp = auth_client.post(
        "/tracer/observation-span/",
        {
            "id": sid,
            "project": str(project.id),
            "trace": str(trace.id),
            "name": "chat",
            "observation_type": "llm",
            "model": "gpt-4o-mini",
            "start_time": now.isoformat(),
            "end_time": now.isoformat(),
            "prompt_tokens": 120,
            "completion_tokens": 45,
        },
        format="json",
    )
    assert create_resp.status_code in (
        status.HTTP_200_OK,
        status.HTTP_201_CREATED,
    ), create_resp.data
    span = ObservationSpan.objects.get(id=sid)
    assert span.total_tokens == 165

    patch_comp = auth_client.patch(
        f"/tracer/observation-span/{sid}/",
        {"completion_tokens": 50},
        format="json",
    )
    assert patch_comp.status_code == status.HTTP_200_OK, patch_comp.data
    span.refresh_from_db()
    assert span.total_tokens == 170

    patch_explicit = auth_client.patch(
        f"/tracer/observation-span/{sid}/",
        {"completion_tokens": 50, "total_tokens": 200},
        format="json",
    )
    assert patch_explicit.status_code == status.HTTP_200_OK, patch_explicit.data
    span.refresh_from_db()
    assert span.total_tokens == 200

    ObservationSpan.objects.filter(id=sid).update(
        prompt_tokens=120, completion_tokens=45, total_tokens=None
    )
    patch_name = auth_client.patch(
        f"/tracer/observation-span/{sid}/",
        {"name": "chat-renamed"},
        format="json",
    )
    assert patch_name.status_code == status.HTTP_200_OK, patch_name.data
    span.refresh_from_db()
    assert span.total_tokens == 165


def test_otel_native_converters_derive_total_tokens():
    base_span = {
        "name": "chat",
        "project_name": "proj",
        "project_type": "observe",
        "trace_id": uuid.uuid4().hex,
        "span_id": uuid.uuid4().hex[:16],
        "start_time": 1_700_000_000_000_000_000,
        "end_time": 1_700_000_001_000_000_000,
        "status": {"status_code": "OK"},
        "attributes": {
            "fi.span.kind": "LLM",
            "llm.model_name": "gpt-4o-mini",
            "llm.token_count.prompt": 120,
            "llm.token_count.completion": 45,
        },
    }
    fake_project = SimpleNamespace(id="project", trace_type="observe")
    projects = {("proj", "org", "observe"): fake_project}

    with (
        mock.patch.object(otel, "calculate_cost", return_value=None),
        mock.patch.object(otel, "calculate_cost_from_tokens", return_value=0),
        mock.patch.object(otel, "get_or_create_project", return_value=fake_project),
        mock.patch.object(otel, "get_or_create_project_version", return_value=None),
    ):
        converted = otel.convert_otel_span_to_observation_span(
            dict(base_span, attributes=dict(base_span["attributes"])),
            "org",
        )
        assert converted["observation_span"]["total_tokens"] == 165

        single = otel._convert_single_span(
            dict(base_span, attributes=dict(base_span["attributes"])),
            projects,
            {},
            "org",
        )
        assert single["observation_span"]["total_tokens"] == 165

        explicit_attrs = {**base_span["attributes"], "llm.token_count.total": 7}
        explicit = otel.convert_otel_span_to_observation_span(
            dict(base_span, attributes=explicit_attrs),
            "org",
        )
        assert explicit["observation_span"]["total_tokens"] == 7
