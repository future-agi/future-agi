"""A new grouping split by an attribute's values, and its examples (E30, E31,
E32 with ``attribute`` and ``preview_id``).

The design's split plan makes one group per value of the attribute ("From
the attribute … · N values"). Its preview groups the newest units Topics read
by their stored value with no model, so it works on Basic and model reading
alike, and on an install whose models are refused. Create stores it as a list
lens of those values with the attribute's key. Examples come from a finished
preview's groups, read with no model; without a preview, a project whose
models can't be reached is told examples need one, not to try again.

ClickHouse, models and Temporal are never reached: they are stubbed."""

from __future__ import annotations

import sys
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone
from rest_framework import status

pytest.importorskip("ee.agenthub.topics")

from ee.agenthub.insights.units import UnitText  # noqa: E402
from ee.agenthub.topics import discover, lens_preview  # noqa: E402
from tracer.models.topics import TopicConfig  # noqa: E402
from tracer.services.topics import lens_attribute, setup_preview, store  # noqa: E402
from tracer.tests._topics import live, switch_on  # noqa: E402
from tracer.tests.test_instant_eval_insights_licensing import (  # noqa: E402
    _keep_service_state as _keep_service_state,
)
from tracer.views.topics import enable as enable_views  # noqa: E402
from tracer.views.topics import lenses as lens_views  # noqa: E402

pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]

LENSES = "/tracer/topics/lenses/"
EXAMPLES = "/tracer/topics/lenses/preview/"
GROUPS = "/tracer/topics/lenses/preview-groups/"
PREVIEW_URL = "/tracer/topics/setup/preview/"
QUESTION = "Which Repo language is it?"
KEY = "repo_language"
# Newest first: 3 python, 2 go, 1 rust, 1 with no value.
VALUES = ["python", "go", "python", "rust", None, "Python", "go"]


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
def no_model(monkeypatch):
    """A model-reading project on an install whose models are refused, in an
    organization that may not use them: nothing may reach a model."""
    from ee.agenthub.insights import llm

    monkeypatch.setattr(
        llm,
        "setup_refusal",
        lambda: llm.InsightModelSetupError("needs a license", llm.LICENSE),
    )
    monkeypatch.setattr("tfc.ee_gates.insights_turing_denied", lambda org_id: True)

    def never(*args, **kwargs):
        raise AssertionError("no model is read")

    monkeypatch.setattr(lens_preview, "preview", never)
    monkeypatch.setattr(
        enable_views, "_start_lens_groups_preview", lambda input_: never()
    )


@pytest.fixture
def read_units(observe_project):
    now = timezone.now()
    for index, value in enumerate(VALUES):
        store.upsert_fact(
            observe_project,
            "sessions",
            f"u{index}",
            started_at=now - timedelta(minutes=index + 1),
            outcome="resolved" if index % 2 else "unresolved",
            attrs={KEY: value} if value else {"other": "x"},
        )
    return observe_project


def groups_body(project, **body):
    return {
        "project_id": str(project.id),
        "name": "Repo language",
        "question": QUESTION,
        "attribute": KEY,
        **body,
    }


def preview_attribute(client, project):
    response = client.post(GROUPS, groups_body(project), format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["result"]["preview_id"]


# ─── E32 ─────────────────────────────────────────────────────────────────────
def test_an_attribute_grouping_previews_one_group_per_value_with_no_model(
    auth_client, read_units, no_model
):
    live(read_units, reading_mode="model", basic_only=False)

    preview_id = preview_attribute(auth_client, read_units)

    shown = auth_client.get(f"{PREVIEW_URL}{preview_id}/").json()["result"]
    assert shown["status"] == "done"
    assert shown["kind"] == "lens"
    assert shown["sampled"] == len(VALUES)
    groups = [(t["name"], t["sessions"]) for t in shown["topics"]]
    # One group per value (any case), biggest first; no value goes to Other.
    assert groups == [("python", 3), ("go", 2), ("rust", 1), ("Other", 1)]
    entry = setup_preview.get(preview_id)
    assert sorted(entry["topics"][0]["session_ids"]) == ["u0", "u2", "u5"]


@pytest.mark.parametrize("stored", [[], [{"other": "x"}, {KEY: ""}]])
def test_an_attribute_preview_with_no_values_fails_saying_so(
    auth_client, observe_project, stored
):
    """With no unit read, or none holding the attribute, the preview would
    show only Other and Create would refuse it: it fails at once instead,
    saying why, with the code that offers no retry."""
    now = timezone.now()
    for index, attrs in enumerate(stored):
        store.upsert_fact(
            observe_project,
            "sessions",
            f"n{index}",
            started_at=now - timedelta(minutes=index + 1),
            outcome="resolved",
            attrs=attrs,
        )
    live(observe_project)

    preview_id = preview_attribute(auth_client, observe_project)

    shown = auth_client.get(f"{PREVIEW_URL}{preview_id}/").json()["result"]
    assert shown["status"] == "failed"
    assert shown["error_code"] == setup_preview.NO_VALUES_CODE
    assert shown["error"] == lens_views.NO_VALUES
    assert shown["topics"] == []


def test_an_attribute_that_cant_split_is_refused(auth_client, observe_project):
    for body in (
        groups_body(observe_project, attribute="session_id"),
        groups_body(observe_project, mode="list", labels=["python"]),
    ):
        response = auth_client.post(GROUPS, body, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST, body


# ─── E31 ─────────────────────────────────────────────────────────────────────
def test_examples_come_from_the_previews_groups_with_no_model(
    auth_client, read_units, no_model, monkeypatch
):
    live(read_units, reading_mode="model", basic_only=False)
    preview_id = preview_attribute(auth_client, read_units)
    loaded = []

    def load_units(project_id, unit, unit_ids, *, redact_pii=False):
        loaded.append(list(unit_ids))
        return {
            unit_id: UnitText(unit_id=unit_id, excerpt=f"opening of {unit_id}")
            for unit_id in unit_ids
        }

    monkeypatch.setattr(discover, "load_units", load_units)
    body = {
        "project_id": str(read_units.id),
        "question": QUESTION,
        "preview_id": preview_id,
        "sample_size": 4,
    }

    first = auth_client.post(EXAMPLES, body, format="json")

    assert first.status_code == status.HTTP_200_OK, first.content
    rows = first.json()["result"]["rows"]
    # One from each group in turn, so the examples show several groups.
    assert [row["label"] for row in rows] == ["python", "go", "rust", "Other"]
    assert rows[0] == {
        "session_id": "u0",
        "excerpt": "opening of u0",
        "label": "python",
    }
    more = auth_client.post(EXAMPLES, {**body, "page": 1}, format="json")
    assert more.status_code == status.HTTP_200_OK, more.content
    shown = [row["session_id"] for row in rows]
    next_ones = [row["session_id"] for row in more.json()["result"]["rows"]]
    assert next_ones == ["u2", "u6", "u5", "u0"]
    assert next_ones != shown


def test_examples_never_show_a_session_or_its_opening_words_twice(
    auth_client, read_units, no_model, monkeypatch
):
    live(read_units, reading_mode="model", basic_only=False)
    preview_id = preview_attribute(auth_client, read_units)
    loaded = []
    # u1 opens with u0's words, as many seeded sessions do.
    said = {"u1": "Where is my order?", "u0": "Where is  my order?"}

    def load_units(project_id, unit, unit_ids, *, redact_pii=False):
        loaded.append(list(unit_ids))
        return {
            unit_id: UnitText(
                unit_id=unit_id, excerpt=said.get(unit_id, f"opening of {unit_id}")
            )
            for unit_id in unit_ids
        }

    monkeypatch.setattr(discover, "load_units", load_units)
    body = {
        "project_id": str(read_units.id),
        "question": QUESTION,
        "preview_id": preview_id,
        "sample_size": 4,
    }

    pages = []
    for page in range(3):
        response = auth_client.post(EXAMPLES, {**body, "page": page}, format="json")
        assert response.status_code == status.HTTP_200_OK, response.content
        pages.append([row["session_id"] for row in response.json()["result"]["rows"]])

    assert pages[0] == ["u0", "u3", "u4", "u2"]
    assert pages[1] == ["u6", "u5", "u0", "u3"]
    assert all(len(set(shown)) == len(shown) for shown in pages)
    assert "u1" not in {unit_id for shown in pages for unit_id in shown}
    # More examples reads only the units it shows.
    assert loaded[1:] == [["u6", "u5", "u0", "u3"], ["u4", "u2", "u6", "u5"]]


def test_a_unit_in_two_groups_is_an_example_once():
    entry = {
        "topics": [
            {"name": "python", "session_ids": ["u0", "u1"]},
            {"name": "go", "session_ids": ["u1", "u2"]},
        ]
    }

    assert lens_attribute.examples(entry, size=5) == [
        ("u0", "python"),
        ("u1", "go"),
        ("u2", "go"),
    ]
    rows = [
        {"session_id": "a", "excerpt": "Hi there", "label": "x"},
        {"session_id": "b", "excerpt": "hi  THERE", "label": "y"},
        {"session_id": "a", "excerpt": "Other words", "label": "x"},
        {"session_id": "c", "excerpt": "Other words", "label": "z"},
        {"session_id": "d", "excerpt": "New", "label": "z"},
    ]
    kept = [row["session_id"] for row in lens_attribute.distinct(rows)]
    assert kept == ["a", "c", "d"]


def test_examples_on_an_install_whose_models_are_refused_need_a_model(
    auth_client, observe_project, monkeypatch
):
    from ee.agenthub.insights import llm

    live(observe_project, reading_mode="model", basic_only=False)
    monkeypatch.setattr(
        llm,
        "setup_refusal",
        lambda: llm.InsightModelSetupError("needs a license", llm.LICENSE),
    )

    response = auth_client.post(
        EXAMPLES,
        {"project_id": str(observe_project.id), "question": QUESTION},
        format="json",
    )

    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    assert response.json()["message"] == lens_views.EXAMPLES_NEED_MODEL


def test_examples_of_a_preview_that_ended_ask_for_a_new_one(
    auth_client, observe_project
):
    response = auth_client.post(
        EXAMPLES,
        {
            "project_id": str(observe_project.id),
            "question": QUESTION,
            "preview_id": "6f1c2b0e-8d1d-4a43-9d3e-0f1f2a3b4c5d",
        },
        format="json",
    )

    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    assert response.json()["message"] == lens_views.PREVIEW_GONE


# ─── E30 ─────────────────────────────────────────────────────────────────────
def test_an_attribute_grouping_is_created_as_a_list_of_its_values(
    auth_client, read_units, no_model, monkeypatch
):
    started = []
    monkeypatch.setattr(
        lens_views,
        "_start_lens_backfill",
        lambda project_id, organization_id, lens_id: started.append(lens_id),
    )
    live(read_units, reading_mode="model", basic_only=False)

    response = auth_client.post(
        LENSES,
        {
            "project_id": str(read_units.id),
            "name": "Repo language",
            "question": QUESTION,
            "attribute": KEY,
        },
        format="json",
    )

    # No model gate: the grouping sorts by stored values.
    assert response.status_code == status.HTTP_200_OK, response.content
    assert started == ["repo-language"]
    stored = TopicConfig.objects.get(project=read_units).lenses[-1]
    assert stored["mode"] == "list"
    assert stored["labels"] == ["python", "go", "rust"]
    assert stored["attribute"] == KEY


def test_an_attribute_with_no_values_is_not_created(
    auth_client, observe_project, monkeypatch
):
    monkeypatch.setattr(lens_views, "_start_lens_backfill", lambda *args: "started")
    live(observe_project)

    response = auth_client.post(
        LENSES,
        {
            "project_id": str(observe_project.id),
            "name": "Repo language",
            "question": QUESTION,
            "attribute": KEY,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["message"] == lens_views.NO_VALUES


# ─── The values ──────────────────────────────────────────────────────────────
def test_a_units_value_names_its_group():
    labels = ["python", "go"]
    assert lens_attribute.value_text({KEY: "  Python  "}, KEY) == "Python"
    assert lens_attribute.value_text({KEY: True}, KEY) == "true"
    assert lens_attribute.value_text({KEY: 3.0}, KEY) == "3"
    assert lens_attribute.value_text({KEY: "  "}, KEY) is None
    assert lens_attribute.value_text({}, KEY) is None
    assert len(lens_attribute.value_text({KEY: "x" * 300}, KEY)) == 60
    assert lens_attribute.label_of({KEY: "PYTHON"}, KEY, labels) == "python"
    assert lens_attribute.label_of({KEY: "rust"}, KEY, labels) == "Other"
    assert lens_attribute.label_of({}, KEY, labels) == "Other"
    assert not lens_attribute.readable("session_id")
    assert not lens_attribute.readable("")
    assert lens_attribute.readable(KEY)


def test_a_grouping_keeps_its_most_held_values(observe_project):
    now = timezone.now()
    for index in range(lens_attribute.MAX_VALUES + 3):
        for copy in range(index + 1):
            store.upsert_fact(
                observe_project,
                "sessions",
                f"v{index}-{copy}",
                started_at=now - timedelta(minutes=1),
                attrs={KEY: f"value {index:02d}"},
            )
    store.upsert_fact(
        observe_project,
        "sessions",
        "named-other",
        started_at=now - timedelta(minutes=1),
        attrs={KEY: "Other"},
    )

    found = lens_attribute.values(
        observe_project,
        unit="sessions",
        key=KEY,
        window=(now - timedelta(days=30), now),
    )

    assert len(found) == lens_attribute.MAX_VALUES
    assert found[0] == f"value {lens_attribute.MAX_VALUES + 2:02d}"
    assert "Other" not in found
