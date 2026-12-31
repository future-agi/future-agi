"""Finite source-policy fixtures for readers that exercise real PostgreSQL gates."""

import pytest


@pytest.fixture
def ninety_day_source_policy(workspace, settings):
    from ee.usage.models.usage import PlanEntitlement

    settings.METRICS_RETENTION_DAYS_PROVIDER = (
        "tfc.capabilities.retention.current_trace_retention_days"
    )
    policy, _ = PlanEntitlement.objects.update_or_create(
        organization=workspace.organization,
        plan="free",
        feature="retention_traces_days",
        defaults={"value_int": 90},
    )
    return policy


@pytest.fixture
def retained_sql_case(
    ninety_day_source_policy, observe_project, workspace, monkeypatch
):
    """SQL-focused parts plus real scope/policy/consumed-cut reader admission."""
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace
    from uuid import uuid4

    from django.utils import timezone

    from tracer.models.derived_metric import MetricProjectRefresh
    from tracer.services.derived_metrics.queries import Scope

    at = datetime(2026, 1, 10, 12, tzinfo=UTC)

    def _case(text="mean(y)", kind="custom"):
        scope = Scope(uuid4(), uuid4(), uuid4())
        metric = SimpleNamespace(
            id=uuid4(),
            organization_id=scope.organization,
            workspace_id=scope.workspace,
            project_id=scope.project,
        )
        definition = SimpleNamespace(
            id=uuid4(),
            metric_id=metric.id,
            version=1,
            kind=kind,
            level="conversation",
            formula=text,
            inputs=[
                {
                    "alias": a,
                    "source": "span",
                    "field": "attribute_number",
                    "attribute_key": a,
                    "reducer": "latest",
                }
                for a in ("y", "x")
            ],
            field_spec={},
            weighting="inverse_probability",
            cohort_key="",
            group_dims=[],
            unit="",
            value_format="number",
            selection_unit="session",
        )
        attempt = uuid4()
        manifest = SimpleNamespace(
            project_id=scope.project,
            checkpoint_attempt_id=attempt,
            allowed_attempts=lambda: [(1, attempt)],
        )
        return scope, metric, definition, attempt, manifest

    now = at + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: now)
    watermark = int((at + timedelta(hours=2)).timestamp()) * 10**9
    state = MetricProjectRefresh.for_project(observe_project.pk)
    state.watermark_ns = watermark
    state.save(update_fields=["watermark_ns"])

    def make(text="mean(y)"):
        _, metric, definition, attempt, manifest = _case(text)
        scope = Scope(workspace.organization_id, workspace.id, observe_project.id)
        metric.organization_id = scope.organization
        metric.workspace_id = scope.workspace
        metric.project_id = scope.project
        manifest.id = uuid4()
        manifest.project_id = scope.project
        manifest.published_by = SimpleNamespace(
            source_ceilings={
                "retention_floor": (now - timedelta(days=90)).isoformat(),
                "read_watermark_ns": watermark,
            }
        )
        return scope, metric, definition, attempt, manifest

    return make
