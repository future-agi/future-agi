"""Real ClickHouse: a narrowed picker catalogue answers what the full one would."""

from types import SimpleNamespace

import pytest

from model_hub.models.skills_hub import HubSkillLabel
from model_hub.services.skills_hub import runtime_reads
from model_hub.services.skills_hub.v11.types import SkillPrincipal, SkillScope
from model_hub.services.skills_hub.versions import create_skill
from tracer.models.project import Project
from tracer.services.clickhouse.read_budget import ReadDeadline
from tracer.tests import test_skill_filters as evidence
from tracer.tests.test_skill_runtime_limits import _NativeReads

pytestmark = [pytest.mark.django_db, pytest.mark.integration]
skill_query_client = evidence.skill_query_client


@pytest.fixture
def native_reads(skill_query_client, monkeypatch):
    from conftest import _ch_test_native_client

    with _ch_test_native_client(database=skill_query_client.database) as native:
        reads = _NativeReads(native, per_query_settings=True)
        monkeypatch.setattr(runtime_reads, "V2AnalyticsQueryService", lambda: reads)
        # The runtime_session wall, not the request's 3 s, on a shared test VM.
        monkeypatch.setattr(
            runtime_reads,
            "ReadDeadline",
            SimpleNamespace(start=lambda _total_ms: ReadDeadline.start(60_000)),
        )
        yield reads


@pytest.fixture
def seeded(
    organization,
    workspace,
    hub_actor,
    hub_skill,
    publish_skill,
    make_skill_files,
    skill_query_client,
):
    """Two skills, five versions, three of them loaded in the project.

    hub_skill's production version (v1) was not loaded; the other skill's
    production version (v2) was.
    """
    project = Project.objects.create(
        organization=organization,
        workspace=workspace,
        name="Narrowed",
        trace_type="observe",
        model_type="GenerativeLLM",
    )
    other = create_skill(
        organization=organization,
        workspace=workspace,
        actor=hub_actor,
        name="billing-desk",
        description="Use when a billing request needs a clear and verifiable next step.",
        tags=["billing"],
    )
    other.protected_label_names = []
    other.save(update_fields=["protected_label_names"])

    def publish(skill, count):
        return [
            publish_skill(
                skill, files=make_skill_files(skill.name, body=f"Procedure {n}.")
            ).version
            for n in range(count)
        ]

    first, second, third = publish(hub_skill, 3)
    _, other_live = publish(other, 2)
    HubSkillLabel.objects.update_or_create(
        skill=hub_skill, name="production", defaults={"version": first}
    )
    HubSkillLabel.objects.update_or_create(
        skill=other, name="production", defaults={"version": other_live}
    )
    rows = []
    for version, agent in (
        (second, "agent-two"),
        (third, "agent-three"),
        (other_live, "agent-billing"),
    ):
        row = evidence.span_row(str(project.pk), f"load-{version.pk}", agent=agent)
        row["span_attributes"].update(
            {
                "fi.skill.id": str(version.skill_id),
                "fi.skill.version_id": str(version.pk),
                "fi.skill.version": version.number,
                "fi.skill.name": version.skill.name,
                "fi.skill.digest": version.digest,
                "fi.skills.version_ids": [str(version.pk)],
            }
        )
        rows.append(row)
    evidence.insert_rows(skill_query_client, rows)
    return project, {str(hub_skill.pk): first.number, str(other.pk): other_live.number}


@pytest.mark.parametrize("field", ["skill.agent", "skill.name", "skill.version_id"])
def test_narrowed_catalogue_matches_full_catalogue(
    user,
    organization,
    workspace,
    seeded,
    native_reads,
    monkeypatch,
    field,
):
    project, production = seeded
    principal = SkillPrincipal(
        SkillScope(organization.pk, workspace.pk), user.pk, None, "human"
    )
    query = {
        "project_id": str(project.pk),
        "field": field,
        "load_result": "loaded",
        "q": "",
        "limit": 100,
        "from": evidence.START,
        "to": evidence.END,
    }

    def read():
        return runtime_reads.filter_values(
            principal=principal, workspace=workspace, query=query
        )

    full = read()
    assert not any("loaded_version_found" in call for call in native_reads.calls)
    # Five versions, three loaded: below the catalogue, at or above the loads.
    monkeypatch.setattr(runtime_reads, "CATALOG_LIMIT", 3)
    narrowed = read()
    assert any("loaded_version_found" in call for call in native_reads.calls)
    assert full["values"]
    assert narrowed == full
    if field == "skill.name":
        # Unloaded production version (label read) and loaded one (catalogue).
        assert {
            item["value"]: item.get("production_version") for item in full["values"]
        } == production
