"""Mounted projection HTTP reads over an isolated real CH25 database."""

from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

import pytest
from django.conf import settings

from tracer.models.project import Project
from tracer.tests.test_skill_filters import skill

INTERACTIVE_WALL_MS = int(cast(Any, settings).INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS)

pytestmark = pytest.mark.django_db
URL = "/tracer/trace/skill-projection/"
START = datetime(2026, 11, 1, 12, tzinfo=UTC)


@pytest.fixture
def project(organization, workspace):
    return Project.objects.create(
        organization=organization,
        workspace=workspace,
        name="Visible",
        trace_type="observe",
        model_type="GenerativeLLM",
    )


@pytest.fixture
def server_caps():
    """The server execution cap of every ClickHouse statement a request sent."""
    return []


def test_graph_cache_identity_is_tenant_project_query_and_metric_bound():
    from tracer.services.trajectdb.skill_graph import skill_graph_cache_key

    args = {
        "project_id": "p",
        "organization_id": "o",
        "workspace_id": "w",
        "filters": [],
        "interval": "hour",
        "metric_id": "cost",
    }
    key = skill_graph_cache_key(**args)
    for field in args:
        changed = [skill("agent", "changed")] if field == "filters" else "changed"
        assert skill_graph_cache_key(**{**args, field: changed}) != key


def test_graph_cache_key_unchanged_without_denylist_and_bound_with_one(monkeypatch):
    import hashlib
    import json

    from tracer.services.trajectdb.skill_graph import (
        CACHE_NAMESPACE,
        skill_graph_cache_key,
    )

    args = {
        "project_id": "p",
        "organization_id": "o",
        "workspace_id": "w",
        "filters": [],
        "interval": "hour",
        "metric_id": "cost",
    }
    pre_b7_identity = {
        "project": "p",
        "organization": "o",
        "workspace": "w",
        "filters": [],
        "interval": "hour",
        "metric": "cost",
        "split_by": "skill_version",
    }
    pre_b7_key = (
        CACHE_NAMESPACE
        + ":"
        + hashlib.sha256(
            json.dumps(pre_b7_identity, sort_keys=True, default=str).encode()
        ).hexdigest()
    )
    # An empty denylist keeps the pre-B7 key, so a rollout is not a cold cache.
    monkeypatch.setattr(settings, "SKILLS_LOAD_VIA_DENYLIST", {})
    assert skill_graph_cache_key(**args) == pre_b7_key
    # Any entry retires the cached series.
    monkeypatch.setattr(
        settings, "SKILLS_LOAD_VIA_DENYLIST", {str(uuid4()): ["host.claude-code"]}
    )
    assert skill_graph_cache_key(**args) != pre_b7_key


