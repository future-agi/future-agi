"""Application/ORM regression for the async ingestion entrypoint.

Requires the full Django test environment and database. Redis payload retrieval and
the post-conversion write boundary are mocked, not project resolution, pricing,
workspace management or custom-model queries. This is not a broker/Temporal or
ClickHouse integration test; run the activity's original body like other ingestion
tests to preserve the surrounding database test transaction.
"""
import json
from unittest.mock import patch

import pytest
from django.core.cache import cache

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.custom_models import CustomAIModel
from model_hub.tests.test_ingestion_pricing_workspace import Converted, MODEL, payload
from tfc.middleware.workspace_context import (
    clear_workspace_context, get_current_organization, get_current_user,
    get_current_workspace, set_workspace_context, workspace_context,
    workspace_scope_is_empty,
)
from tracer.models.project import Project
from tracer.utils.otel import _convert_single_span
from tracer.utils.pii_scrubber import PIIScrubError
from tracer.utils.trace_ingestion import _parse_otel_request, bulk_create_observation_span_task

pytestmark = pytest.mark.django_db


@pytest.fixture
def pricing_projects(organization, user):
    clear_workspace_context()
    cache.clear()
    projects = []
    for label, price in (("A", 1), ("B", 9)):
        workspace = Workspace.objects.create(
            name="pricing-" + label, organization=organization, created_by=user,
        )
        project = Project.no_workspace_objects.create(
            name="async-pricing", organization=organization, workspace=workspace,
            user=user, trace_type="observe", model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        )
        CustomAIModel.no_workspace_objects.create(
            user_model_id="price-" + label, match_pattern="workspace-priced-*",
            # A wins if an erroneous org-wide lookup runs, independent of UUID age.
            match_priority=100 if label == "A" else 0,
            input_token_cost=price, output_token_cost=0,
            provider="openai", key_config={}, organization=organization,
            workspace=workspace, user=user,
        )
        projects.append(project)
    yield projects
    cache.clear()
    clear_workspace_context()


def ingest(project, organization, user, **attributes):
    caller = get_current_workspace()
    request = payload(project=project.name, **attributes)

    def capture(rows):
        assert get_current_workspace() is caller  # No binding leaks past pricing.
        raise Converted(rows)

    with patch("tracer.utils.trace_ingestion.payload_storage") as storage, patch(
        "tracer.utils.trace_ingestion._fetch_or_create_traces", side_effect=capture,
    ):
        storage.retrieve.return_value = json.dumps(request).encode()
        with pytest.raises(Converted) as result:
            bulk_create_observation_span_task._original_func(
                "workspace-pricing", str(organization.id), str(user.id), str(project.workspace_id),
            )
    converted = result.value.rows[0]
    assert converted["project"].pk == project.pk
    return converted["observation_span"]["cost"]


@pytest.mark.parametrize("first", [0, 1])
def test_real_activity_prices_competing_workspaces_cold_and_cached(pricing_projects, organization, user, first):
    a, b = pricing_projects
    for project in (pricing_projects[first], b, a, b, a):
        assert get_current_workspace() is None
        assert ingest(project, organization, user) == (1 if project == a else 9)
        assert get_current_workspace() is None


def test_real_activity_restores_prebound_context(pricing_projects, organization, user):
    a, b = pricing_projects
    with workspace_context(a.workspace, organization=organization, user=user):
        assert ingest(b, organization, user) == 9
        assert get_current_workspace() == a.workspace
        assert get_current_organization() == organization
        assert get_current_user() == user


def test_wrong_org_workspace_cannot_turn_pricing_into_org_wide_lookup(pricing_projects, organization, user):
    a, b = pricing_projects
    assert ingest(a, organization, user) == 1  # Warm a competing valid cache.
    other = Organization.objects.create(name="other-pricing-org")
    foreign_workspace = Workspace.objects.create(
        name="foreign-pricing", organization=other, created_by=user,
    )
    # Simulate a legacy inconsistent FK, bypassing model validation deliberately.
    Project.no_workspace_objects.filter(pk=b.pk).update(workspace=foreign_workspace)
    b.refresh_from_db()
    # A fresh activity must reject this mismatched organization/workspace at
    # project resolution. A legacy project already handed to the converter
    # must still fail closed for custom prices but preserve explicit charges.
    with pytest.raises(PIIScrubError, match="Project privacy policy could not be resolved"):
        ingest(b, organization, user)
    org_id = str(organization.id)
    for attributes, expected in (({}, 0), ({"gen_ai.cost.total": 7}, 7)):
        span, = _parse_otel_request(payload(project=b.name, **attributes))
        row = _convert_single_span(span, {(b.name, org_id, "observe"): b}, {}, org_id)
        assert row["observation_span"]["cost"] == expected
    assert get_current_workspace() is None


def test_denied_scope_rejects_activity_before_conversion(pricing_projects, organization, user):
    _, b = pricing_projects
    set_workspace_context(workspace=None, require_workspace=True)
    with patch("tracer.utils.trace_ingestion.payload_storage") as storage, patch(
        "tracer.utils.trace_ingestion.bulk_convert_otel_spans_to_observation_spans",
    ) as convert:
        storage.retrieve.return_value = json.dumps(payload(project=b.name)).encode()
        with pytest.raises(PIIScrubError, match="Project privacy policy could not be resolved"):
            bulk_create_observation_span_task._original_func(
                "workspace-pricing", str(organization.id), str(user.id), str(b.workspace_id),
            )
        convert.assert_not_called()
    assert get_current_workspace() is None
    assert workspace_scope_is_empty()


@pytest.mark.parametrize("attributes,expected", [({}, 0), ({"gen_ai.cost.total": 7}, 7)])
def test_denied_scope_stays_denied_with_already_resolved_project(
    pricing_projects, organization, attributes, expected,
):
    _, b = pricing_projects
    org_id = str(organization.id)
    spans = _parse_otel_request(payload(project=b.name, **attributes))
    set_workspace_context(workspace=None, require_workspace=True)
    converted = _convert_single_span(
        spans[0], {(b.name, org_id, "observe"): b}, {}, org_id,
    )
    assert converted["observation_span"]["cost"] == expected
    assert get_current_workspace() is None
    assert workspace_scope_is_empty()


def test_default_workspace_retains_legacy_null_custom_rule(pricing_projects, organization, user, workspace):
    a, b = pricing_projects
    assert workspace.is_default
    Project.no_workspace_objects.filter(pk=a.pk).update(workspace=workspace)
    a.refresh_from_db()
    CustomAIModel.no_workspace_objects.filter(
        organization=organization, user_model_id="price-A",
    ).update(workspace=None)
    assert ingest(a, organization, user) == 1
    assert ingest(b, organization, user) == 9
