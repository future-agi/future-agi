"""The map layout activities (tfc.temporal.topics.layout).

A layout run checks the licence, the Topics switch and the map switch again
and skips quietly when any is off; place_only routes to placement. The
10-minute placement covers only live, map-enabled projects that have a
layout.
"""

from __future__ import annotations

import sys
import types

import pytest

from tfc.temporal.topics import layout as layout_module
from tracer.services.topics import gate, map_gate
from tracer.tests._topics import live
from tracer.tests.test_topics_map_1_read import layout as make_layout

pytestmark = pytest.mark.django_db


@pytest.fixture
def job(monkeypatch):
    calls = []
    fake = types.ModuleType("ee.agenthub.topics.map_job")
    fake.layout_lens = lambda project_id, lens: (
        calls.append(("layout", project_id, lens))
        or {
            "points": 10,
            "placed": 2,
            "layout_version": "v2",
            "skipped": None,
        }
    )
    fake.place_lens = lambda project_id, lens: (
        calls.append(("place", project_id, lens))
        or {
            "points": 0,
            "placed": 3,
            "layout_version": "v1",
            "skipped": None,
        }
    )
    monkeypatch.setattr(layout_module, "_map_job", lambda: fake)
    monkeypatch.setattr(layout_module, "_licensed", lambda organization_id: True)
    monkeypatch.setattr(gate, "enabled_for", lambda organization, user=None: True)
    monkeypatch.setattr(map_gate, "map_enabled", lambda organization, user=None: True)
    return calls


def _input(project, lens="want", place_only=False):
    return {"project_id": str(project.id), "lens": lens, "place_only": place_only}


def test_a_full_layout_runs_layout_lens(observe_project, job):
    result = layout_module.run_layout(_input(observe_project))
    assert result["layout_version"] == "v2"
    assert job == [("layout", str(observe_project.id), "want")]


def test_place_only_runs_place_lens(observe_project, job):
    result = layout_module.run_layout(_input(observe_project, "short", place_only=True))
    assert result["placed"] == 3
    assert job == [("place", str(observe_project.id), "short")]


def test_it_skips_without_the_licence(observe_project, job, monkeypatch):
    monkeypatch.setattr(layout_module, "_licensed", lambda organization_id: False)
    assert layout_module.run_layout(_input(observe_project))["skipped"] == "license"
    assert job == []


def test_it_skips_while_topics_is_off(observe_project, job, monkeypatch):
    monkeypatch.setattr(gate, "enabled_for", lambda organization, user=None: False)
    assert layout_module.run_layout(_input(observe_project))["skipped"] == "off"
    assert job == []


def test_it_skips_while_the_map_is_off(observe_project, job, monkeypatch):
    monkeypatch.setattr(map_gate, "map_enabled", lambda organization, user=None: False)
    assert layout_module.run_layout(_input(observe_project))["skipped"] == "off"
    assert job == []


def test_it_skips_an_unmapped_lens_or_a_missing_project(observe_project, job):
    assert layout_module.run_layout(_input(observe_project, "tone"))["skipped"] == "off"
    missing = {"project_id": "00000000-0000-4000-8000-000000000000", "lens": "want"}
    assert layout_module.run_layout(missing)["skipped"] == "off"
    assert job == []


def test_it_skips_when_the_layout_job_is_not_in_the_build(
    observe_project, job, monkeypatch
):
    monkeypatch.setattr(layout_module, "_map_job", lambda: None)
    assert (
        layout_module.run_layout(_input(observe_project))["skipped"] == "not_in_build"
    )


def test_a_missing_layout_job_module_reads_as_not_in_build(monkeypatch):
    import ee.agenthub.topics as topics_package

    monkeypatch.delattr(topics_package, "map_job", raising=False)
    monkeypatch.setitem(sys.modules, "ee.agenthub.topics.map_job", None)
    assert layout_module._map_job() is None


def test_an_entitlement_outage_is_retried(monkeypatch):
    from temporalio.exceptions import ApplicationError

    from tfc import ee_gating

    def unavailable(*args, **kwargs):
        raise ee_gating.FeatureUnavailable("topics")

    monkeypatch.setattr(ee_gating, "check_ee_feature", unavailable)
    monkeypatch.setattr(ee_gating, "entitlements_unavailable", lambda exc: True)
    with pytest.raises(ApplicationError) as raised:
        layout_module._licensed("org")
    assert raised.value.non_retryable is False

    monkeypatch.setattr(ee_gating, "entitlements_unavailable", lambda exc: False)
    assert layout_module._licensed("org") is False


def test_place_targets_are_live_map_enabled_projects_with_a_layout(
    observe_project, organization, user, monkeypatch
):
    from tracer.models.topics import TopicConfig, TopicConfigStatus
    from tracer.tests._topics import elsewhere

    live(observe_project)
    make_layout(observe_project, "want")
    make_layout(observe_project, "did")
    # Laid out but not live.
    off = elsewhere(organization, user)
    TopicConfig.objects.create(project=off, status=TopicConfigStatus.OFF)
    make_layout(off, "want")
    monkeypatch.setattr(gate, "enabled_for", lambda organization, user=None: True)
    monkeypatch.setattr(map_gate, "map_enabled", lambda organization, user=None: True)

    targets = layout_module.place_targets()

    assert targets == [
        {
            "project_id": str(observe_project.id),
            "organization_id": str(organization.id),
            "lens": "want",
        },
        {
            "project_id": str(observe_project.id),
            "organization_id": str(organization.id),
            "lens": "did",
        },
    ]

    monkeypatch.setattr(map_gate, "map_enabled", lambda organization, user=None: False)
    assert layout_module.place_targets() == []


def test_place_targets_are_capped(observe_project, monkeypatch):
    live(observe_project)
    for lens in ("want", "short", "feel"):
        make_layout(observe_project, lens)
    monkeypatch.setattr(gate, "enabled_for", lambda organization, user=None: True)
    monkeypatch.setattr(map_gate, "map_enabled", lambda organization, user=None: True)
    assert len(layout_module.place_targets(limit=2)) == 2
