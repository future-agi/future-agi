"""Membership is scoped and complete before count and pagination."""

import json
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from model_hub.models.skills_hub import HubSkillBlob
from model_hub.models.skills_hub_v12 import HubSkillContextQuarantine
from model_hub.selectors.skills_hub import LibraryEvidence, list_skills
from model_hub.services.skills_hub import limits
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.v11.types import SkillPrincipal, SkillScope
from model_hub.services.skills_hub.versions import create_skill

pytestmark = pytest.mark.django_db


@pytest.fixture
def evidence(organization, workspace, user):
    return LibraryEvidence(
        SkillPrincipal(
            SkillScope(organization.pk, workspace.pk), user.pk, None, "human"
        )
    )


def test_content_rechecks_head_and_quarantine(
    organization, workspace, evidence, hub_skill, publish_skill, make_skill_files
):
    version = publish_skill(
        hub_skill, files=make_skill_files(body="Special handoff")
    ).version

    def search():
        return list_skills(
            organization, workspace, content_search="handoff", evidence=evidence
        )

    def quarantine(revision, active):
        HubSkillContextQuarantine.objects.create(
            organization=organization,
            workspace=workspace,
            version=version,
            revision=revision,
            active=active,
            reason="Test",
        )

    matched = search()
    assert matched.exists()
    quarantine(1, True)
    assert not matched.exists() and not search().exists()
    quarantine(2, False)
    assert search().exists()
    publish_skill(hub_skill, files=make_skill_files(body="Changed"))
    assert not matched.exists() and not search().exists()


def test_quarantined_and_unavailable_retained_dependency_prevents_matching(
    organization,
    workspace,
    hub_other_workspace,
    hub_actor,
    hub_skill,
    publish_skill,
    evidence,
):
    from model_hub.models.skills_hub import HubSkill
    from model_hub.models.skills_hub_v12 import HubSkillContextDependency

    parent = publish_skill(hub_skill).version
    child = create_skill(
        organization=organization,
        workspace=workspace,
        actor=hub_actor,
        name="child",
        description=hub_skill.description,
        tags=[],
    )
    pinned = publish_skill(child).version
    dependency = HubSkillContextDependency.objects.create(
        organization=organization,
        workspace=workspace,
        parent_version=parent,
        child_version=pinned,
        child_skill=child,
        mount="reference",
        requested_selector={"version": 1},
    )

    def matches():
        return list_skills(
            organization,
            workspace,
            evidence=evidence,
            tag="support",
            content_search="request",
        )

    safe = matches()
    assert safe.exists()
    HubSkillContextQuarantine.objects.create(
        organization=organization,
        workspace=workspace,
        version=pinned,
        revision=1,
        active=True,
        reason="Synthetic",
    )
    assert not safe.exists() and not matches().exists()
    HubSkillContextQuarantine.objects.create(
        organization=organization,
        workspace=workspace,
        version=pinned,
        revision=2,
        active=False,
        reason="Cleared",
    )
    assert matches().exists()
    HubSkillContextDependency.objects.filter(pk=dependency.pk).update(
        workspace=hub_other_workspace
    )
    assert not matches().exists()
    dependency.delete()
    assert matches().exists()
    HubSkill.no_workspace_objects.filter(pk=hub_skill.pk).update(deleted=True)
    assert not safe.exists() and not matches().exists()


@pytest.mark.parametrize(
    "cap", ["MAX_CONTENT_HEADS", "MAX_CONTENT_FILES", "MAX_CONTENT_BYTES"]
)
def test_content_cap_is_an_error_not_a_prefix(
    cap, monkeypatch, organization, workspace, hub_skill, publish_skill, evidence
):
    version = publish_skill(hub_skill).version
    if cap == "MAX_CONTENT_BYTES":
        HubSkillBlob.objects.filter(files__version=version).update(size_bytes=0)
        version.files.update(size_bytes=0)
    monkeypatch.setattr(limits, cap, 0)
    with pytest.raises(SkillsHubError) as exc:
        list_skills(
            organization, workspace, evidence=evidence, content_search="request"
        )
    assert (exc.value.code, exc.value.status) == ("content_search_too_large", 503)


def test_content_search_skips_only_a_skill_over_the_credential_value_budget(
    organization,
    workspace,
    hub_actor,
    hub_skill,
    publish_skill,
    make_skill_files,
    evidence,
):
    values = [{"token": f"synthetic-value-{index:03d}"} for index in range(129)]
    keys = {"path": "references/keys.json", "content": json.dumps(values)}
    publish_skill(
        hub_skill, files=make_skill_files(body="Special handoff", extra=[keys])
    )
    ordinary = create_skill(
        organization=organization,
        workspace=workspace,
        actor=hub_actor,
        name="ordinary",
        description=hub_skill.description,
        tags=[],
    )
    publish_skill(
        ordinary, files=make_skill_files(ordinary.name, body="Special handoff")
    )
    found = list_skills(
        organization, workspace, evidence=evidence, content_search="handoff"
    )
    assert list(found) == [ordinary]
    # Reported to the caller as one release left out of file-text search.
    assert evidence.content_skipped == 1 and evidence.content_withheld == 1


def test_content_search_withholds_an_unsafe_release_and_reports_it(
    organization, workspace, hub_skill, publish_skill, make_skill_files, evidence
):
    def search(phrase):
        return list(
            list_skills(
                organization, workspace, evidence=evidence, content_search=phrase
            )
        )

    publish_skill(hub_skill, files=make_skill_files(body="Special handoff"))
    assert search("handoff") == [hub_skill] and evidence.content_withheld == 0
    assert evidence.content_skipped == 0
    # Outside parsed JSON a credential value has no trusted end and another
    # file can repeat it, so the whole release is left out and counted.
    phrase = "true horse battery staple"
    settings = {
        "path": "references/settings.yaml",
        "content": f'"password": {phrase}\n',
    }
    copy = {"path": "references/copy.md", "content": f"Sign in with {phrase}."}
    files = make_skill_files(body="Special handoff", extra=[settings, copy])
    publish_skill(hub_skill, files=files)
    assert search("handoff") == [] and evidence.content_withheld == 1
    assert search("horse battery") == [] and evidence.content_withheld == 1
    assert evidence.content_skipped == 1
    assert not any("horse" in hit["snippet"] for hit in evidence.hits.values())


def test_content_search_counts_an_unreadable_release_apart_from_credentials(
    organization, workspace, hub_skill, publish_skill, make_skill_files, evidence
):
    broken = {"path": "references/broken.json", "content": '{"note": "handoff"'}
    files = make_skill_files(body="Special handoff", extra=[broken])
    publish_skill(hub_skill, files=files)
    found = list_skills(
        organization, workspace, evidence=evidence, content_search="handoff"
    )
    assert list(found) == []
    # Left out, so the search is incomplete, but not for credential-like values.
    assert evidence.content_skipped == 1 and evidence.content_withheld == 0


def test_search_only_through_eligible_tenant_files(
    organization,
    workspace,
    hub_other_workspace,
    hub_other_organization,
    hub_actor,
    hub_skill,
    make_skill_files,
    publish_skill,
    evidence,
):
    shared = {"path": "references/shared.md", "content": "shared handoff instructions"}
    version = publish_skill(hub_skill, files=make_skill_files(extra=[shared])).version
    foreign = create_skill(
        organization=organization,
        workspace=hub_other_workspace,
        actor=hub_actor,
        name="foreign-author",
        description=hub_skill.description,
        tags=[],
    )
    publish_skill(foreign, files=make_skill_files(foreign.name, extra=[shared]))

    def found():
        return list(
            list_skills(
                organization, workspace, evidence=evidence, content_search="handoff"
            )
        )

    assert found() == [hub_skill]
    # Simulate inconsistent historical data: no file of this version is safe
    # to search if we cannot scan every file for repeated sensitive values.
    blob = version.files.get(path=shared["path"]).blob
    HubSkillBlob.objects.filter(pk=blob.pk).update(organization=hub_other_organization)
    assert found() == []
    for bad in [
        None,
        LibraryEvidence(
            SkillPrincipal(
                SkillScope(organization.pk, hub_other_workspace.pk),
                evidence.principal.user_id,
                None,
                "human",
            )
        ),
    ]:
        with pytest.raises(SkillsHubError) as exc:
            list_skills(organization, workspace, evidence=bad, used_by_agent_id=uuid4())
        assert exc.value.status == 403


def test_ordinary_list_does_not_read_evidence(
    organization, workspace, hub_skill, publish_skill
):
    from model_hub.models.skills_hub import HubSkillDraft, HubSkillFile
    from model_hub.models.skills_hub_v11 import HubSkillTestRun

    publish_skill(hub_skill)
    with (
        CaptureQueriesContext(connection) as captured,
        patch(
            "model_hub.services.skills_hub.runtime_api.library_evidence_ids"
        ) as runtime,
    ):
        assert list(list_skills(organization, workspace)) == [hub_skill]
    runtime.assert_not_called()
    sql = " ".join(item["sql"] for item in captured)
    assert (
        HubSkillFile._meta.db_table not in sql
        and HubSkillTestRun._meta.db_table not in sql
    )
    assert f'"{HubSkillDraft._meta.db_table}"."files"' not in sql


def test_content_search_query_stages_are_page_independent(
    organization,
    workspace,
    evidence,
    hub_actor,
    hub_skill,
    publish_skill,
    make_skill_files,
):
    def publish(skill):
        publish_skill(
            skill,
            files=make_skill_files(
                skill.name,
                extra=[
                    {"path": "references/z.md", "content": "handoff"},
                    {
                        "path": "references/a.md",
                        "content": "α" * 160 + "HANDOFF" + "β" * 160,
                    },
                ],
            ),
        )

    def capture(size):
        with CaptureQueriesContext(connection) as captured:
            qs = list_skills(
                organization,
                workspace,
                evidence=evidence,
                content_search="handoff",
                order="asc",
                sort="name",
            )
            assert qs.count() == size
            page = list(qs[:25])
        assert len(page) == size
        assert all(
            hit["path"] == "references/a.md"
            and len(hit["snippet"]) <= 160
            and "HANDOFF" in hit["snippet"]
            for hit in evidence.hits.values()
        )
        return len(captured)

    publish(hub_skill)
    one = capture(1)
    for index in range(24):
        skill = create_skill(
            organization=organization,
            workspace=workspace,
            actor=hub_actor,
            name=f"a-skill-{index}",
            description=hub_skill.description,
            tags=[],
        )
        publish(skill)
    assert capture(25) == one
    # An intersection must not discard a match beyond the first unfiltered page.
    combined = list_skills(
        organization,
        workspace,
        evidence=evidence,
        content_search="handoff",
        tag="support",
        sort="name",
        order="asc",
    )
    assert combined.count() == 1 and list(combined[:1]) == [hub_skill]


def test_agent_filter_uses_live_definition_and_current_version(
    organization, workspace, hub_other_workspace, evidence, hub_skill
):
    from simulate.models import AgentDefinition, AgentVersion, AgentVersionSkill

    def agent_in(selected):
        return AgentDefinition.no_workspace_objects.create(
            agent_name=f"text-reader-{selected.pk}",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=organization,
            workspace=selected,
        )

    def version(agent, status):
        return agent.create_version(
            "Test",
            "Test",
            status=status,
            organization_id=organization.pk,
            workspace=agent.workspace,
        )

    def matches(agent_id):
        return list_skills(
            organization, workspace, evidence=evidence, used_by_agent_id=agent_id
        ).exists()

    agent = agent_in(workspace)
    active = version(agent, "active")
    newer = version(agent, "draft")
    AgentVersionSkill.objects.create(agent_version=newer, skill=hub_skill)
    assert not matches(agent.pk)
    AgentVersion.no_workspace_objects.filter(pk=active.pk).update(status="archived")
    assert matches(agent.pk)
    # An active version may reference the local definition but belong to a
    # different workspace. Exclude it before ranking the local draft.
    foreign_head = version(agent, "active")
    AgentVersion.no_workspace_objects.filter(pk=foreign_head.pk).update(
        workspace=hub_other_workspace
    )
    assert matches(agent.pk)
    AgentVersionSkill.objects.create(agent_version=foreign_head, skill=hub_skill)
    AgentVersion.no_workspace_objects.filter(pk=newer.pk).update(deleted=True)
    assert not matches(agent.pk)
    AgentVersionSkill.objects.create(agent_version=active, skill=hub_skill)
    assert matches(agent.pk)
    AgentDefinition.no_workspace_objects.filter(pk=agent.pk).update(deleted=True)
    assert not matches(agent.pk)
    foreign = agent_in(hub_other_workspace)
    AgentVersionSkill.objects.create(
        agent_version=version(foreign, "active"), skill=hub_skill
    )
    assert not matches(foreign.pk) and not matches(uuid4())


def test_runtime_counts_are_batched_and_fail_closed(
    organization,
    workspace,
    hub_skill,
    publish_skill,
    hub_actor,
    evidence,
    monkeypatch,
    make_skill_files,
):
    from model_hub.models.skills_hub import HubSkillLabelEvent, HubSkillUsageDaily
    from model_hub.services.skills_hub import runtime_api
    from tracer.models.project import Project

    def found(**params):
        return list_skills(organization, workspace, evidence=evidence, **params).count()

    now = timezone.now() - timedelta(seconds=1)

    def publish(skill):
        version = publish_skill(skill).version
        publish_skill(skill, files=make_skill_files(skill.name, body="New release"))
        HubSkillLabelEvent.objects.create(
            skill=skill, label="canary", from_version=1, to_version=2
        )
        HubSkillUsageDaily.objects.create(
            skill=skill,
            version=version,
            day=now.date(),
            channel="sdk",
            consumer_key="synthetic",
            sdk_language="python",
            sdk_version="99.0.0",
            tracing_mode="on",
            count=1,
            last_at=now,
        )

    publish(hub_skill)
    with patch.object(runtime_api, "read_runtime_statement", return_value=[]) as stage:
        assert found(no_runtime_load_days=7) == 0
        stage.assert_not_called()
        Project.objects.create(
            organization=organization,
            workspace=workspace,
            trace_type="observe",
            name="Synthetic",
            model_type="GenerativeLLM",
        )
        assert found() == 1
        assert found(no_runtime_load_days=7, search="missing") == 0
        stage.assert_not_called()
        with CaptureQueriesContext(connection) as one:
            assert found(no_runtime_load_days=7) == 1
        stage.assert_called_once()
        stage.reset_mock()
        combined = {"no_runtime_load_days": 7, "regressed_after_last_label_move": True}
        with CaptureQueriesContext(connection) as one_move:
            assert found(**combined) == 0
        assert stage.call_count == 2
        for index in range(24):
            skill = create_skill(
                organization=organization,
                workspace=workspace,
                actor=hub_actor,
                name=f"policy-{index}",
                description=hub_skill.description,
                tags=[],
            )
            publish(skill)
        stage.reset_mock()
        with CaptureQueriesContext(connection) as many:
            assert found(no_runtime_load_days=7) == 25
        stage.assert_called_once()
        assert len(many) == len(one)
        stage.reset_mock()
        with CaptureQueriesContext(connection) as many_moves:
            assert found(**combined) == 0
        assert stage.call_count == 2 and len(many_moves) == len(one_move)
        with monkeypatch.context() as caps:
            caps.setattr(runtime_api, "MAX_PROJECTS", 1)
            Project.objects.create(
                organization=organization,
                workspace=workspace,
                trace_type="observe",
                name="Second synthetic project",
                model_type="GenerativeLLM",
            )
            # ProjectScope uses its own shared ceiling, so exercise that policy
            # with the same small bound rather than seeding fifty projects.
            caps.setattr("model_hub.services.skills_hub.runtime_usage.MAX_PROJECTS", 1)
            with pytest.raises(SkillsHubError) as exc:
                found(no_runtime_load_days=7)
            assert exc.value.code == "runtime_read_too_large"
        stage.side_effect = SkillsHubError(
            "runtime_read_unavailable", "Try again.", status=503
        )
        with pytest.raises(SkillsHubError) as exc:
            found(no_runtime_load_days=7)
        assert exc.value.code == "runtime_read_unavailable" and exc.value.status == 503
        monkeypatch.setattr(runtime_api, "CATALOG_LIMIT", 24)
        with pytest.raises(SkillsHubError) as exc:
            found(no_runtime_load_days=7)
        assert exc.value.code == "runtime_read_too_large"


def test_regression_filter_reads_exactly_one_label(
    organization, workspace, evidence, hub_skill, publish_skill
):
    publish_skill(hub_skill, labels=["production"])

    def found(label):
        return list(
            list_skills(
                organization,
                workspace,
                evidence=evidence,
                regressed_after_last_label_move=True,
                label=label,
            )
        )

    with patch(
        "model_hub.services.skills_hub.runtime_api.library_evidence_ids",
        return_value=[hub_skill.pk],
    ) as runtime:
        for label, read in (
            ("production", "production"),
            (["production"], "production"),
            # Repeats and blanks are not extra labels.
            (["latest", "", "latest"], "latest"),
            ([], ""),
        ):
            runtime.reset_mock()
            assert found(label) == [hub_skill], label
            assert runtime.call_args.kwargs["label"] == read, label
        runtime.reset_mock()
        # Callers that skip the query serializer get the same refusal.
        with pytest.raises(SkillsHubError) as exc:
            found(["production", "latest"])
        assert (exc.value.code, exc.value.status) == ("invalid_selector", 400)
        runtime.assert_not_called()
    # Without the regression check, several labels are any of them.
    several = list_skills(organization, workspace, label=["missing", "production"])
    assert list(several) == [hub_skill]
