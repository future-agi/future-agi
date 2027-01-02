"""New groupings V2 (E30 POST lenses/, E31 POST lenses/preview/, E32 POST
lenses/preview-groups/).

E30 needs the model gate, keeps where an Ask grouping came from, seeds the
new lens's sorting progress, starts its sort and takes the lens back when
the sort can't start. E31 is bounded at 30 an hour and reads the project's
unit. E32 starts a grouping preview of kind "lens" with its month of units.

ClickHouse, models and Temporal are never reached: they are stubbed."""

from __future__ import annotations

import sys
import uuid

import pytest
from django.core.cache import cache
from rest_framework import status

pytest.importorskip("ee.agenthub.topics")

from ee.agenthub.topics import lens_preview  # noqa: E402
from tracer.models.topics import TopicConfig  # noqa: E402
from tracer.services import instant_eval_rows as rows  # noqa: E402
from tracer.services.topics import setup_preview  # noqa: E402
from tracer.tests._topics import live, switch_on  # noqa: E402
from tracer.tests.test_instant_eval_insights_licensing import (  # noqa: E402
    _keep_service_state as _keep_service_state,
)
from tracer.views.topics import config as config_views  # noqa: E402
from tracer.views.topics import enable as enable_views  # noqa: E402
from tracer.views.topics import lenses as lens_views  # noqa: E402

pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]

CONFIG = "/tracer/topics/config/"
LENSES = "/tracer/topics/lenses/"
PREVIEW = "/tracer/topics/lenses/preview/"
GROUPS = "/tracer/topics/lenses/preview-groups/"
PREVIEW_URL = "/tracer/topics/setup/preview/"
QUESTION = "Which plan is the user on?"


def absent(monkeypatch, dotted: str) -> None:
    parent, _, name = dotted.rpartition(".")
    monkeypatch.setitem(sys.modules, dotted, None)
    if parent in sys.modules and sys.modules[parent] is not None:
        monkeypatch.delattr(sys.modules[parent], name, raising=False)


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    from ee.usage.deployment import DeploymentMode

    switch_on(settings, monkeypatch, "turing_models")
    monkeypatch.setattr(DeploymentMode, "is_cloud", staticmethod(lambda: False))
    monkeypatch.setattr(setup_preview, "default_unit", lambda project: "sessions")
    absent(monkeypatch, "ee.agenthub.topics.billing")
    cache.clear()
    return settings


@pytest.fixture
def backfills(monkeypatch):
    started = []

    def start(project_id, organization_id, lens_id):
        started.append((project_id, organization_id, lens_id))
        return f"topics-lens-{project_id}-{lens_id}"

    monkeypatch.setattr(lens_views, "_start_lens_backfill", start)
    return started


def add_lens(client, project, **body):
    lens = {"name": "Plan", "question": QUESTION, **body}
    return client.post(LENSES, {"project_id": str(project.id), **lens}, format="json")


# ─── E30 ─────────────────────────────────────────────────────────────────────
def test_a_new_lens_starts_its_sort(
    auth_client, observe_project, organization, backfills
):
    live(observe_project)

    response = add_lens(auth_client, observe_project)

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["lens_id"] == "plan"
    assert result["status"] == "sorting"
    assert set(result["estimate"]) == {"sessions_per_month", "credits_per_month"}
    assert result["estimate"]["credits_per_month"] is None
    assert backfills == [(str(observe_project.id), str(organization.id), "plan")]
    config = TopicConfig.objects.get(project=observe_project)
    stored = config.lenses[-1]
    assert stored["enabled"] is True
    progress = config.backfill_progress["lenses"]["plan"]
    assert progress["done"] == 0
    assert progress["total"] is None
    assert progress["finished_at"] is None
    assert progress["started_at"]


@pytest.mark.parametrize("name", ["Did", "DID", "did?"])
def test_a_lens_named_like_the_map_lens_gets_its_own_id(
    auth_client, observe_project, organization, backfills, monkeypatch, name
):
    """The map-only lens's id is never handed out, so the grouping is shown,
    sorted and kept like any other."""
    monkeypatch.setattr(
        config_views,
        "_coverage",
        lambda project: {
            "sessions_total": None,
            "sessions_sorted": None,
            "last_sorted_at": None,
            "sorting": None,
        },
    )
    live(observe_project)

    response = add_lens(auth_client, observe_project, name=name)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["lens_id"] == "did-2"
    config = TopicConfig.objects.get(project=observe_project)
    assert config.lenses[-1]["id"] == "did-2"
    assert "did-2" in config.backfill_progress["lenses"]
    assert "did" not in config.backfill_progress["lenses"]
    assert backfills == [(str(observe_project.id), str(organization.id), "did-2")]

    shown = auth_client.get(CONFIG, {"project_id": str(observe_project.id)})
    assert shown.status_code == status.HTTP_200_OK, shown.content
    lenses = shown.json()["result"]["lenses"]
    assert any(lens["id"] == "did-2" and lens["name"] == name for lens in lenses)

    saved = auth_client.put(
        CONFIG,
        {"project_id": str(observe_project.id), "lenses": lenses},
        format="json",
    )

    assert saved.status_code == status.HTTP_200_OK, saved.content
    kept = TopicConfig.objects.get(project=observe_project).lenses
    assert any(isinstance(lens, dict) and lens["id"] == "did-2" for lens in kept)


def test_an_ask_grouping_keeps_where_it_came_from(
    auth_client, observe_project, backfills
):
    live(observe_project)
    task_id = str(uuid.uuid4())

    response = add_lens(
        auth_client, observe_project, **{"from": {"kind": "ask", "task_id": task_id}}
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    stored = TopicConfig.objects.get(project=observe_project).lenses[-1]
    assert stored["from"] == {"kind": "ask", "task_id": task_id, "config_id": None}


def test_a_new_lens_needs_the_model_gate(
    auth_client, observe_project, backfills, monkeypatch
):
    live(observe_project)
    monkeypatch.setattr("tfc.ee_gates.insights_turing_denied", lambda org_id: True)

    response = add_lens(auth_client, observe_project)

    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert backfills == []
    assert TopicConfig.objects.get(project=observe_project).lenses == []


def test_a_sort_that_cant_start_takes_the_lens_back(
    auth_client, observe_project, monkeypatch
):
    live(observe_project)

    def fail(*args):
        raise RuntimeError("temporal down")

    monkeypatch.setattr(lens_views, "_start_lens_backfill", fail)

    response = add_lens(auth_client, observe_project)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    config = TopicConfig.objects.get(project=observe_project)
    assert all(
        not (isinstance(lens, dict) and lens.get("id") == "plan")
        for lens in config.lenses
    )
    assert "plan" not in (config.backfill_progress.get("lenses") or {})


# ─── E31 ─────────────────────────────────────────────────────────────────────
def test_lens_previews_are_bounded_at_30_an_hour(
    auth_client, observe_project, monkeypatch
):
    calls = []

    def preview(project_id, **kwargs):
        calls.append(kwargs["unit"])
        return []

    monkeypatch.setattr(lens_preview, "preview", preview)
    body = {"project_id": str(observe_project.id), "question": QUESTION}
    for _ in range(30):
        ok = auth_client.post(PREVIEW, body, format="json")
        assert ok.status_code == status.HTTP_200_OK, ok.content

    refused = auth_client.post(PREVIEW, body, format="json")

    assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert len(calls) == 30
    # The project's unit is passed through.
    assert set(calls) == {"sessions"}


def test_a_lens_preview_reads_with_what_the_agent_does(
    auth_client, observe_project, monkeypatch
):
    """As the sort of the grouping will read its sessions."""
    said = []

    def preview(project_id, *, agent_description="", **kwargs):
        said.append(agent_description)
        return []

    monkeypatch.setattr(lens_preview, "preview", preview)
    body = {"project_id": str(observe_project.id), "question": QUESTION}
    assert auth_client.post(PREVIEW, body, format="json").status_code == 200
    live(observe_project)
    config = TopicConfig.objects.get(project=observe_project)
    config.agent_description = "Answers questions about parcels."
    config.save()
    assert auth_client.post(PREVIEW, body, format="json").status_code == 200
    assert said == ["", "Answers questions about parcels."]


def test_a_lens_preview_reads_traces_for_a_project_without_sessions(
    observe_project, monkeypatch
):
    seen = []

    def count_population(project_id, unit, filters, **kwargs):
        seen.append(("count", unit))
        return rows.Population(2, False, None, None, filters)

    def pick_rows(project_id, unit, filters, *, n, after, **kwargs):
        seen.append(("pick", unit))
        return []

    monkeypatch.setattr(rows, "count_population", count_population)
    monkeypatch.setattr(rows, "pick_rows", pick_rows)

    found = lens_preview.preview(
        str(observe_project.id), question=QUESTION, unit="traces"
    )

    assert found == []
    assert seen == [("count", "traces"), ("pick", "traces")]


# ─── E32 ─────────────────────────────────────────────────────────────────────
def test_a_list_grouping_needs_its_groups(auth_client, observe_project):
    response = auth_client.post(
        GROUPS,
        {
            "project_id": str(observe_project.id),
            "name": "Plan",
            "question": QUESTION,
            "mode": "list",
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST


def test_a_grouping_preview_starts_with_its_month(
    auth_client, observe_project, organization, monkeypatch
):
    started = []
    monkeypatch.setattr(
        enable_views, "_start_lens_groups_preview", lambda i: started.append(i)
    )
    monkeypatch.setattr(
        rows,
        "count_population",
        lambda project_id, unit, filters, **kw: rows.Population(
            1234, False, None, None, filters
        ),
    )

    response = auth_client.post(
        GROUPS,
        {
            "project_id": str(observe_project.id),
            "name": "Plan",
            "question": QUESTION,
            "mode": "list",
            "labels": ["Free", "Pro"],
            "sample_size": 200,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    preview_id = response.json()["result"]["preview_id"]
    (input_,) = started
    assert input_.preview_id == preview_id
    assert input_.organization_id == str(organization.id)
    assert input_.mode == "list"
    assert input_.labels == ["Free", "Pro"]
    assert input_.sample_size == 200
    assert input_.unit == "sessions"
    entry = setup_preview.get(preview_id)
    assert entry["kind"] == "lens"
    assert entry["sessions_per_month"] == 1234

    shown = auth_client.get(f"{PREVIEW_URL}{preview_id}/").json()["result"]
    assert shown["kind"] == "lens"
    assert shown["first_finding"] is None
    assert shown["daily"] == []


def test_a_grouping_preview_with_no_model_to_read_it_fails_at_once(
    auth_client, observe_project, monkeypatch
):
    """Read with a model this install can never reach (the managed models
    with no license key): the preview is failed at once with the reason,
    starts nothing and spends none of the hour's previews."""
    from ee.agenthub.insights import llm

    started = []
    monkeypatch.setattr(
        enable_views, "_start_lens_groups_preview", lambda i: started.append(i)
    )
    monkeypatch.setattr(
        llm,
        "setup_refusal",
        lambda: llm.InsightModelSetupError("needs a license", llm.LICENSE),
    )
    if not TopicConfig.objects.filter(project=observe_project).update(basic_only=False):
        TopicConfig.objects.create(project=observe_project)

    response = auth_client.post(
        GROUPS,
        {"project_id": str(observe_project.id), "name": "Plan", "question": QUESTION},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert started == []
    preview_id = response.json()["result"]["preview_id"]
    shown = auth_client.get(f"{PREVIEW_URL}{preview_id}/").json()["result"]
    assert shown["status"] == "failed"
    assert shown["error_code"] == "no_model"
    assert shown["error"] == setup_preview.FAILURES["no_model"]


def test_a_grouping_preview_that_cant_start_is_failed(
    auth_client, observe_project, monkeypatch
):
    def fail(input_):
        raise RuntimeError("temporal down")

    monkeypatch.setattr(enable_views, "_start_lens_groups_preview", fail)
    monkeypatch.setattr(
        rows,
        "count_population",
        lambda project_id, unit, filters, **kw: rows.Population(
            1, False, None, None, filters
        ),
    )

    response = auth_client.post(
        GROUPS,
        {"project_id": str(observe_project.id), "name": "Plan", "question": QUESTION},
        format="json",
    )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


PRODUCTION = {
    "column_id": "deployment.environment",
    "filter_config": {
        "filter_type": "text",
        "filter_op": "equals",
        "filter_value": "production",
        "col_type": "SPAN_ATTRIBUTE",
    },
}


def test_a_grouping_preview_reads_only_the_saved_environment(
    auth_client, observe_project, monkeypatch
):
    live(observe_project, environment="production")
    counted = []
    monkeypatch.setattr(enable_views, "_start_lens_groups_preview", lambda i: None)

    def count_population(project_id, unit, filters, **kw):
        counted.append(filters)
        return rows.Population(1234, False, None, None, filters)

    monkeypatch.setattr(rows, "count_population", count_population)

    response = auth_client.post(
        GROUPS,
        {"project_id": str(observe_project.id), "name": "Plan", "question": QUESTION},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    (filters,) = counted
    assert PRODUCTION in filters
    entry = setup_preview.get(response.json()["result"]["preview_id"])
    assert entry["scope_filters"] == [PRODUCTION]


def test_a_grouping_preview_samples_the_scope_its_view_kept(
    observe_project, monkeypatch
):
    """Not the config's scope read again: the view's, with the environment
    and the asking user's binding."""
    from types import SimpleNamespace

    from tfc.temporal.topics import activities
    from tfc.temporal.topics import enable as enable_workflow

    live(observe_project, environment="production")
    kept = [{**PRODUCTION, "column_id": "kept"}, PRODUCTION]
    preview_id = setup_preview.start(
        organization_id=observe_project.organization_id,
        project_id=observe_project.id,
        scope_filters=kept,
        kind=setup_preview.LENS,
        question=QUESTION,
    )
    asked = []

    def discover(project_id, **kwargs):
        asked.append(kwargs["scope_filters"])
        return {"population": 3, "sampled": 0, "topics": []}

    library = SimpleNamespace(EmbeddingsUnavailable=RuntimeError, discover=discover)
    monkeypatch.setattr(enable_workflow, "_discover", lambda: library)
    monkeypatch.setattr(activities, "require_license", lambda organization_id: None)

    enable_workflow.run_lens_groups_preview(
        enable_workflow.TopicLensGroupsPreviewInput(
            preview_id=preview_id,
            organization_id=str(observe_project.organization_id),
            project_id=str(observe_project.id),
            name="Plan",
            question=QUESTION,
        )
    )

    assert asked == [kept]


def test_a_lens_preview_reads_only_the_saved_environment(
    auth_client, observe_project, monkeypatch
):
    scopes = []

    def preview(project_id, *, scope_filters=None, **kwargs):
        scopes.append(scope_filters)
        return []

    monkeypatch.setattr(lens_preview, "preview", preview)
    live(observe_project, environment="production")
    body = {"project_id": str(observe_project.id), "question": QUESTION}

    assert auth_client.post(PREVIEW, body, format="json").status_code == 200
    assert scopes == [[PRODUCTION]]
