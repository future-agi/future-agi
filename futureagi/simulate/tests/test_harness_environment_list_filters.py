import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from accounts.models import Organization
from accounts.models.workspace import Workspace
from simulate.constants.harness_environment import ADAPTATION_APPROVAL_PREFIX
from simulate.models import (
    HarnessAgentVersionRuntime,
    HostedHarnessConversation,
    HostedHarnessJob,
    HostedHarnessStageOutput,
    TestExecution,
)
from simulate.services.harness_environment import (
    _listed_documents,
    _run_link,
    annotate_for_list,
    environment_row,
    environment_run_counts,
    filter_for_list,
    listed_status_counts,
    with_version_contract,
)
from simulate.services.hosted_harness_conversation import conversation_runs
from simulate.tests.test_agent_overview_api import (
    AGENTS,
    ENVIRONMENTS,
    _agent,
    _environment,
    _environment_version,
    _job,
    _pinned_environment,
    _register,
    _rows,
    _run_of,
    _run_test,
)

State = HostedHarnessJob.State


def _get(auth_client, workspace, **params):
    response = auth_client.get(
        ENVIRONMENTS, params, HTTP_X_WORKSPACE_ID=str(workspace.id)
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()


def _ids(body):
    return {row["id"] for row in body["results"]}


def _set(job, **fields):
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(**fields)
    job.refresh_from_db()
    return job


def _payload(job, **parts):
    return _set(job, payload={**job.payload, **parts})


def _contract(job, data):
    HostedHarnessStageOutput.no_workspace_objects.create(
        job=job, title="Contract", summary="", kind="contract", data=data
    )


@pytest.mark.django_db
def test_list_query_count_does_not_grow_with_page_size(
    auth_client, organization, workspace, django_assert_num_queries
):
    agent = _agent(organization, workspace, "Northwind")
    expected = {}
    for minute in range(12):
        job = _payload(
            _environment(agent, minute), metadata={"adaptation": {"mode": "review"}}
        )
        prompt = ADAPTATION_APPROVAL_PREFIX if minute % 2 else "Other question"
        HostedHarnessConversation.no_workspace_objects.create(
            job=job,
            organization=organization,
            workspace=workspace,
            blocking_input={"prompt": prompt},
        )
        _register(job, "s1", "s2", "s3", minutes=minute)
        _run_of(job, minute + 20, ["s1"])
        _run_of(job, minute + 40, ["s2"])
        expected[str(job.id)] = "awaiting_approval" if minute % 2 else "building"

    # Warm authentication and middleware caches before comparing like requests.
    # The full page too: each finished last run's pass rate is cached once read,
    # so both requests below read it from the cache and compare like with like.
    _get(auth_client, workspace, limit=1)
    _get(auth_client, workspace, limit=len(expected))
    with CaptureQueriesContext(connection) as one:
        small = _get(auth_client, workspace, limit=1)
    with django_assert_num_queries(len(one)):
        page = _get(auth_client, workspace, limit=len(expected))
    # Cold: no last run's pass rate cached, so both requests read every one of them, still in like queries.
    cache.clear()
    with CaptureQueriesContext(connection) as cold_one:
        _get(auth_client, workspace, limit=1)
    cache.clear()
    with django_assert_num_queries(len(cold_one)):
        _get(auth_client, workspace, limit=len(expected))
    assert len(small["results"]) == 1
    assert {row["id"]: row["status"] for row in page["results"]} == expected
    assert page["status_counts"] == small["status_counts"]
    for row in page["results"]:
        assert row["last_run"] is not None
        assert row["scenario_count"] == 3
        assert row["runs_count"] == 2


@pytest.mark.django_db
def test_status_filter_matches_the_status_each_row_reports(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    by_state = {
        state: _set(_environment(agent, minute), state=state)
        for minute, state in enumerate(
            (
                State.QUEUED,
                State.PROVISIONING,
                State.RUNNING,
                State.FINALIZING,
                State.CLEANING_UP,
                State.COMPLETED,
                State.FAILED,
                State.CANCELED,
            )
        )
    }
    reading = _payload(
        _set(
            _environment(agent, 9),
            state=State.RECEIVED,
            current_stage="understanding_agent",
        ),
        metadata={"design_review": {"status": "reading"}},
    )
    awaiting = _set(
        _environment(agent, 10), state=State.RECEIVED, current_stage="awaiting_approval"
    )
    needs_input = _set(
        _environment(agent, 11),
        state=State.PARKED,
        current_stage="awaiting_user_input",
    )
    expected = {
        "reading": {State.RECEIVED},
        "awaiting_approval": {"awaiting"},
        "needs_input": {"needs_input"},
        "building": {State.QUEUED, State.PROVISIONING},
        "running": {State.RUNNING, State.FINALIZING, State.CLEANING_UP},
        "completed": {State.COMPLETED},
        "failed": {State.FAILED, State.CANCELED},
    }

    for wanted, states in expected.items():
        body = _get(auth_client, workspace, status=wanted)
        assert _ids(body) == {
            str(
                awaiting.id
                if s == "awaiting"
                else needs_input.id
                if s == "needs_input"
                else reading.id
                if s == State.RECEIVED
                else by_state[s].id
            )
            for s in states
        }
        assert {row["status"] for row in body["results"]} == {wanted}

    counts = _get(auth_client, workspace, status="failed")["status_counts"]
    assert counts == {
        "reading": 1,
        "reading_sources": 0,
        "applying_sources": 0,
        "source_failed": 0,
        "needs_review": 0,
        "awaiting_approval": 1,
        "needs_input": 1,
        "building": 2,
        "running": 3,
        "completed": 1,
        "failed": 2,
    }


@pytest.mark.django_db
def test_source_review_statuses_are_first_class_filters_and_disjoint_counts(
    auth_client, organization, workspace
):
    from datetime import timedelta

    from django.utils import timezone

    from simulate.models import HarnessSourceReview

    agent = _agent(organization, workspace, "Sourced")
    expires = timezone.now() + timedelta(minutes=30)

    def _with_review(offset, *, review_state, draft_digest="", preview=None):
        job = _payload(
            _set(
                _environment(agent, offset),
                state=State.RECEIVED,
                current_stage="awaiting_approval",
            ),
            metadata={"design_review": {"status": "awaiting_approval"}},
        )
        review = HarnessSourceReview.objects.create(
            organization=organization,
            workspace=workspace,
            owner=job,
            owner_kind=HarnessSourceReview.Owner.BUILD_JOB,
            state=review_state,
            basis={"revision": 1, "schema_digest": None},
            draft_digest=draft_digest,
            preview=preview or {},
            expires_at=expires,
        )
        job.payload["metadata"]["source_review_id"] = str(review.id)
        job.save(update_fields=["payload"])
        return job

    agent_reading = _payload(
        _set(
            _environment(agent, 1),
            state=State.RECEIVED,
            current_stage="understanding_agent",
        ),
        metadata={"design_review": {"status": "reading"}},
    )
    reading_sources = _with_review(
        2, review_state=HarnessSourceReview.State.READING, draft_digest="", preview={}
    )
    applying_sources = _with_review(
        3,
        review_state=HarnessSourceReview.State.READING,
        draft_digest="sha256:" + "a" * 64,
        preview={"sources": [{"pin": {"source_id": "src_1"}}]},
    )
    source_failed = _with_review(
        4,
        review_state=HarnessSourceReview.State.NEEDS_REPAIR,
        preview={
            "diagnostics": [
                {"code": "source_parse_failed", "severity": "blocking", "span": {}}
            ]
        },
    )
    needs_review = _with_review(
        5,
        review_state=HarnessSourceReview.State.NEEDS_REPAIR,
        draft_digest="sha256:" + "b" * 64,
        preview={
            "diagnostics": [
                {
                    "code": "source_privacy_unresolved",
                    "severity": "blocking",
                    "span": {"source_id": "src_1"},
                }
            ]
        },
    )
    ready = _with_review(
        6,
        review_state=HarnessSourceReview.State.READY,
        draft_digest="sha256:" + "c" * 64,
        preview={"diagnostics": []},
    )
    parked_input = _set(
        _environment(agent, 7),
        state=State.PARKED,
        current_stage="awaiting_user_input",
    )

    by_status = {
        "reading": agent_reading,
        "reading_sources": reading_sources,
        "applying_sources": applying_sources,
        "source_failed": source_failed,
        "needs_review": needs_review,
        "awaiting_approval": ready,
        "needs_input": parked_input,
    }
    listed = _get(auth_client, workspace)
    assert listed["count"] == len(by_status)
    assert sum(listed["status_counts"].values()) == listed["count"]
    for status_name, job in by_status.items():
        assert listed["status_counts"][status_name] == 1
        filtered = _get(auth_client, workspace, status=status_name)
        assert _ids(filtered) == {str(job.id)}
        assert [row["status"] for row in filtered["results"]] == [status_name]


@pytest.mark.django_db
def test_an_adaptation_and_a_design_review_both_wait_for_approval(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    adaptation = _payload(
        _environment(agent, 1), metadata={"adaptation": {"mode": "review"}}
    )
    HostedHarnessConversation.no_workspace_objects.create(
        job=adaptation,
        organization=organization,
        workspace=workspace,
        blocking_input={"prompt": ADAPTATION_APPROVAL_PREFIX},
    )
    design = _payload(
        _set(
            _environment(agent, 2),
            state=State.RECEIVED,
            current_stage="awaiting_approval",
        ),
        metadata={"design_review": {"status": "awaiting_approval"}},
    )
    _set(_environment(agent, 3), state=State.QUEUED)

    body = _get(auth_client, workspace, status="awaiting_approval")

    assert _ids(body) == {str(adaptation.id), str(design.id)}
    assert {row["status"] for row in body["results"]} == {"awaiting_approval"}
    for wanted, count in body["status_counts"].items():
        assert count == _get(auth_client, workspace, status=wanted)["count"]
    assert body["status_counts"]["awaiting_approval"] == 2
    assert body["status_counts"]["building"] == 1


@pytest.mark.django_db
def test_only_a_design_review_reading_the_agent_lists_as_reading(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    reading = _payload(
        _set(
            _environment(agent, 1),
            state=State.RECEIVED,
            current_stage="understanding_agent",
        ),
        metadata={"design_review": {"status": "reading"}},
    )
    hosted = _set(
        _environment(agent, 2),
        state=State.PROVISIONING,
        current_stage="understanding_agent",
    )
    adaptation = _payload(
        _set(
            _environment(agent, 3),
            state=State.PROVISIONING,
            current_stage="understanding_agent",
        ),
        metadata={"adaptation": {"mode": "review"}},
    )
    HostedHarnessConversation.no_workspace_objects.create(
        job=adaptation,
        organization=organization,
        workspace=workspace,
        blocking_input={"prompt": "Should cancel take a reason?"},
    )

    listed = _get(auth_client, workspace)
    building = _get(auth_client, workspace, status="building")

    assert {row["id"]: row["status"] for row in listed["results"]} == {
        str(reading.id): "reading",
        str(hosted.id): "building",
        str(adaptation.id): "building",
    }
    assert _ids(_get(auth_client, workspace, status="reading")) == {str(reading.id)}
    assert _ids(building) == {str(hosted.id), str(adaptation.id)}
    for wanted, count in listed["status_counts"].items():
        assert count == _get(auth_client, workspace, status=wanted)["count"]
    assert listed["status_counts"]["reading"] == 1
    assert listed["status_counts"]["building"] == 2


@pytest.mark.django_db
def test_a_design_waiting_on_its_sources_or_its_proposal_waits_for_approval(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    design = {"design": {"name": "returns desk"}}
    in_review = _payload(
        _set(
            _environment(agent, 1),
            state=State.QUEUED,
            current_stage="awaiting_source_review",
        ),
        metadata=design,
    )
    proposed = _payload(
        _set(_environment(agent, 2), state=State.QUEUED), metadata=design
    )
    HostedHarnessConversation.no_workspace_objects.create(
        job=proposed,
        organization=organization,
        workspace=workspace,
        blocking_input={"design_proposal": {"name": "returns desk"}},
    )
    building = _set(_environment(agent, 3), state=State.QUEUED)

    listed = _get(auth_client, workspace)
    waiting = _get(auth_client, workspace, status="awaiting_approval")

    assert {row["id"]: row["status"] for row in listed["results"]} == {
        str(in_review.id): "awaiting_approval",
        str(proposed.id): "awaiting_approval",
        str(building.id): "building",
    }
    assert _ids(waiting) == {str(in_review.id), str(proposed.id)}
    assert _ids(_get(auth_client, workspace, status="building")) == {str(building.id)}
    for wanted, count in listed["status_counts"].items():
        assert count == _get(auth_client, workspace, status=wanted)["count"]
    assert listed["status_counts"]["awaiting_approval"] == 2
    assert listed["status_counts"]["building"] == 1


@pytest.mark.django_db
def test_agent_type_filter_matches_the_type_each_row_reports(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    vapi = _payload(_environment(agent, 1), agent={"connector": " Vapi "})
    http = _payload(_environment(agent, 2), agent={"connector": "http"})
    auto_voice = _payload(_environment(agent, 3), agent={"connector": "auto"})
    _contract(auto_voice, {"modality": "Voice"})
    legacy_voice = _set(
        _payload(_environment(agent, 4), agent={"connector": "auto"}),
        stage_outputs=[{"kind": "contract", "data": {"modality": "voice"}}],
    )
    shadowed = _set(
        _environment(agent, 5),
        stage_outputs=[{"kind": "contract", "data": {"modality": "voice"}}],
    )
    _contract(shadowed, {"modality": "chat"})
    bare = _environment(agent, 6)

    voice = _get(auth_client, workspace, agent_type="voice")
    chat = _get(auth_client, workspace, agent_type="chat")

    assert _ids(voice) == {str(vapi.id), str(auto_voice.id), str(legacy_voice.id)}
    assert _ids(chat) == {str(http.id), str(shadowed.id), str(bare.id)}
    assert {row["agent_type"] for row in voice["results"]} == {"voice"}
    assert {row["agent_type"] for row in chat["results"]} == {"chat"}


@pytest.mark.django_db
def test_an_environment_for_a_browser_agent_reads_and_filters_as_browser(
    auth_client, organization, workspace
):
    # A browser agent is stored as chat that needs a browser: the label and the filter read the need.
    agent = _agent(organization, workspace, "Northwind")
    from_snapshot = _payload(_environment(agent, 1), agent={"connector": "auto"})
    _contract(from_snapshot, {"modality": "chat", "environment_needs": ["browser"]})
    from_version = _payload(_environment(agent, 2), agent={"connector": "auto"})
    version = _environment_version(from_version, 1)
    version.documents = {
        "contract": {"modality": "chat", "environment_needs": ["browser"]}
    }
    version.save(update_fields=["documents"])
    from_version = _set(from_version, environment_version=version)
    # The default version's contract wins over the snapshot, as it does for voice.
    superseded = _payload(_environment(agent, 3), agent={"connector": "auto"})
    _contract(superseded, {"modality": "chat", "environment_needs": ["browser"]})
    plain = _environment_version(superseded, 1)
    plain.documents = {"contract": {"modality": "chat"}}
    plain.save(update_fields=["documents"])
    superseded = _set(superseded, environment_version=plain)
    chat_agent = _payload(_environment(agent, 4), agent={"connector": "auto"})
    _contract(chat_agent, {"modality": "chat"})
    vapi = _payload(_environment(agent, 5), agent={"connector": "vapi"})

    browser = _get(auth_client, workspace, agent_type="browser")
    chat = _get(auth_client, workspace, agent_type="chat")
    voice = _get(auth_client, workspace, agent_type="voice")

    assert _ids(browser) == {str(from_snapshot.id), str(from_version.id)}
    assert _ids(chat) == {str(superseded.id), str(chat_agent.id)}
    assert _ids(voice) == {str(vapi.id)}
    assert {row["agent_type"] for row in browser["results"]} == {"browser"}
    assert {row["agent_type"] for row in chat["results"]} == {"chat"}
    every = {
        row["id"]: row["agent_type"] for row in _get(auth_client, workspace)["results"]
    }
    assert every[str(from_snapshot.id)] == "browser"


@pytest.mark.django_db
def test_a_browser_agent_whose_contract_names_no_modality_filters_as_browser(
    auth_client, organization, workspace
):
    # A contract need not name a modality: the row reads browser, so the filter must list it.
    agent = _agent(organization, workspace, "Northwind")
    from_snapshot = _payload(_environment(agent, 1), agent={"connector": "auto"})
    _contract(from_snapshot, {"environment_needs": ["browser"]})
    from_version = _payload(_environment(agent, 2), agent={"connector": "auto"})
    version = _environment_version(from_version, 1)
    version.documents = {"contract": {"environment_needs": ["browser"]}}
    version.save(update_fields=["documents"])
    from_version = _set(from_version, environment_version=version)
    plain = _payload(_environment(agent, 3), agent={"connector": "auto"})
    no_modality = _environment_version(plain, 1)
    no_modality.documents = {"contract": {"agent": "support"}}
    no_modality.save(update_fields=["documents"])
    plain = _set(plain, environment_version=no_modality)

    browser = _get(auth_client, workspace, agent_type="browser")
    chat = _get(auth_client, workspace, agent_type="chat")

    assert _ids(browser) == {str(from_snapshot.id), str(from_version.id)}
    assert _ids(chat) == {str(plain.id)}
    every = {
        row["id"]: row["agent_type"] for row in _get(auth_client, workspace)["results"]
    }
    assert every[str(from_version.id)] == "browser"
    assert every[str(plain.id)] == "chat"


@pytest.mark.django_db
def test_an_environment_for_a_computer_use_agent_reads_and_filters_as_computer(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    desktop_snapshot = _payload(_environment(agent, 1), agent={"connector": "auto"})
    _contract(desktop_snapshot, {"environment_needs": ["desktop"]})
    computer_version = _payload(_environment(agent, 2), agent={"connector": "auto"})
    version = _environment_version(computer_version, 1)
    version.documents = {"contract": {"environment_needs": ["computer"]}}
    version.save(update_fields=["documents"])
    computer_version = _set(computer_version, environment_version=version)
    browser_agent = _payload(_environment(agent, 3), agent={"connector": "auto"})
    _contract(browser_agent, {"environment_needs": ["browser"]})

    computer = _get(auth_client, workspace, agent_type="computer")
    browser = _get(auth_client, workspace, agent_type="browser")

    assert _ids(computer) == {str(desktop_snapshot.id), str(computer_version.id)}
    assert _ids(browser) == {str(browser_agent.id)}
    assert {row["agent_type"] for row in computer["results"]} == {"computer"}
    every = {
        row["id"]: row["agent_type"] for row in _get(auth_client, workspace)["results"]
    }
    assert every[str(desktop_snapshot.id)] == "computer"
    assert every[str(computer_version.id)] == "computer"


@pytest.mark.django_db
def test_a_design_is_filtered_by_its_recorded_type(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")

    def design(minutes, modality):
        return _payload(
            _environment(agent, minutes), metadata={"design": {"modality": modality}}
        )

    voice, chat, undecided = design(1, "voice"), design(2, "chat"), design(3, None)

    assert _ids(_get(auth_client, workspace, agent_type="voice")) == {str(voice.id)}
    # An undecided design reports no type, so neither filter claims it.
    assert _ids(_get(auth_client, workspace, agent_type="chat")) == {str(chat.id)}
    rows = _get(auth_client, workspace)["results"]
    assert {row["id"]: row["agent_type"] for row in rows}[str(undecided.id)] is None


@pytest.mark.django_db
def test_filter_for_list_filters_on_the_projected_agent_type(organization, workspace):
    agent = _agent(organization, workspace, "Northwind")
    voice = _payload(_environment(agent, 1), agent={"connector": "vapi"})
    chat = _payload(_environment(agent, 2), agent={"connector": "http"})
    undecided = _payload(
        _environment(agent, 3), metadata={"design": {"modality": None}}
    )
    jobs = HostedHarnessJob.no_workspace_objects.filter(
        id__in=[voice.id, chat.id, undecided.id]
    )

    def filtered(agent_type):
        # Evaluated, so a lookup the ORM cannot resolve fails here.
        return set(
            filter_for_list(jobs, agent_type=agent_type).values_list("id", flat=True)
        )

    assert filtered("voice") == {voice.id}
    assert filtered("chat") == {chat.id}


@pytest.mark.django_db
def test_agent_type_filter_matches_settings_over_contract_precedence(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    # Browser settings win over a contract that names desktop/computer.
    browser_settings_desktop_contract = _payload(
        _environment(agent, 1),
        agent={"connector": "auto"},
        metadata={"browser_allowed_sites": ["https://example.com"]},
    )
    _contract(
        browser_settings_desktop_contract,
        {"modality": "chat", "environment_needs": ["desktop"]},
    )
    # Browser settings win over a contract with modality="voice" under auto connector.
    browser_settings_voice_contract = _payload(
        _environment(agent, 2),
        agent={"connector": "auto"},
        metadata={"surface_works_by": "page"},
    )
    _contract(browser_settings_voice_contract, {"modality": "voice"})
    # Desktop settings win over a contract with modality="voice" under auto connector.
    desktop_settings_voice_contract = _payload(
        _environment(agent, 3),
        agent={"connector": "auto"},
        metadata={"desktop_environment": True},
    )
    _contract(desktop_settings_voice_contract, {"modality": "voice"})
    # Disabled desktop_environment dict must not match as computer.
    desktop_disabled_voice_contract = _payload(
        _environment(agent, 4),
        agent={"connector": "auto"},
        metadata={"desktop_environment": {"enabled": False}},
    )
    _contract(desktop_disabled_voice_contract, {"modality": "voice"})

    all_rows = {
        row["id"]: row["agent_type"] for row in _get(auth_client, workspace)["results"]
    }
    assert all_rows[str(browser_settings_desktop_contract.id)] == "browser"
    assert all_rows[str(browser_settings_voice_contract.id)] == "browser"
    assert all_rows[str(desktop_settings_voice_contract.id)] == "computer"
    assert all_rows[str(desktop_disabled_voice_contract.id)] == "voice"

    assert _ids(_get(auth_client, workspace, agent_type="browser")) == {
        str(browser_settings_desktop_contract.id),
        str(browser_settings_voice_contract.id),
    }
    assert _ids(_get(auth_client, workspace, agent_type="computer")) == {
        str(desktop_settings_voice_contract.id),
    }
    assert _ids(_get(auth_client, workspace, agent_type="voice")) == {
        str(desktop_disabled_voice_contract.id),
    }


@pytest.mark.django_db
def test_agent_filter_includes_failed_and_canceled_builds_linked_via_metadata(
    auth_client, organization, workspace
):
    target = _agent(organization, workspace, "Northwind")
    other = _agent(organization, workspace, "Contoso")

    failed_meta = _set(
        _payload(
            _environment(target, 1),
            metadata={"agent_definition_id": str(target.id)},
        ),
        run_test=None,
        agent_version=None,
        state=State.FAILED,
    )
    canceled_meta = _set(
        _payload(
            _environment(target, 2),
            metadata={"agent_definition_id": str(target.id)},
        ),
        run_test=None,
        agent_version=None,
        state=State.CANCELED,
    )
    pinned = _pinned_environment(target, 3)
    other_env = _set(
        _payload(
            _environment(other, 4),
            metadata={"agent_definition_id": str(other.id)},
        ),
        run_test=None,
        agent_version=None,
        state=State.FAILED,
    )

    unfiltered = {
        row["id"]: (row["agent"] or {}).get("id")
        for row in _get(auth_client, workspace)["results"]
    }
    assert unfiltered[str(failed_meta.id)] == str(target.id)
    assert unfiltered[str(canceled_meta.id)] == str(target.id)
    assert unfiltered[str(other_env.id)] == str(other.id)

    filtered = _get(auth_client, workspace, agent_definition_id=str(target.id))
    assert _ids(filtered) == {
        str(failed_meta.id),
        str(canceled_meta.id),
        str(pinned.id),
    }
    assert {row["agent"]["id"] for row in filtered["results"]} == {str(target.id)}


@pytest.mark.django_db
def test_agent_filter_follows_the_metadata_agent_version_before_the_definition(
    auth_client, organization, workspace
):
    target = _agent(organization, workspace, "Northwind")
    other = _agent(organization, workspace, "Contoso")
    target_version = target.create_version(
        description="p", commit_message="v1", status="active"
    )

    def unlinked(minutes, metadata):
        return _set(
            _payload(_environment(target, minutes), metadata=metadata),
            run_test=None,
            agent_version=None,
            state=State.FAILED,
        )

    version_only = unlinked(1, {"build_agent_version_id": str(target_version.id)})
    version_wins = unlinked(
        2,
        {
            "admitted_agent_version_id": str(target_version.id),
            "agent_definition_id": str(other.id),
        },
    )
    stale_version = unlinked(
        3,
        {
            "build_agent_version_id": str(uuid.uuid4()),
            "agent_definition_id": str(other.id),
        },
    )

    shown = {
        row["id"]: (row["agent"] or {}).get("id")
        for row in _get(auth_client, workspace)["results"]
    }
    assert shown[str(version_only.id)] == str(target.id)
    assert shown[str(version_wins.id)] == str(target.id)
    assert shown[str(stale_version.id)] == str(other.id)

    assert _ids(_get(auth_client, workspace, agent_definition_id=str(target.id))) == {
        str(version_only.id),
        str(version_wins.id),
    }
    assert _ids(_get(auth_client, workspace, agent_definition_id=str(other.id))) == {
        str(stale_version.id),
    }

    rows = _rows(auth_client)
    for agent, builds in (
        (target, {version_only, version_wins}),
        (other, {stale_version}),
    ):
        assert rows[agent.agent_name]["environment_count"] == len(builds)
        assert {env["id"] for env in rows[agent.agent_name]["environments"]} == {
            str(build.id) for build in builds
        }


@pytest.mark.django_db
def test_cross_tenant_metadata_build_does_not_affect_delete_guard_or_owned_by(
    auth_client, organization, workspace
):
    from accounts.models import Organization
    from simulate.selectors.agent_environments import (
        environment_jobs,
        owned_by,
        owned_by_any,
    )
    from simulate.services.agent_overview import testing_environment_counts

    target = _agent(organization, workspace, "Northwind")
    other_org = Organization.objects.create(name="Other Tenant Org")
    cross_tenant_build = _set(
        _payload(
            _environment(target, 1),
            metadata={"agent_definition_id": str(target.id)},
        ),
        organization=other_org,
        workspace=None,
        run_test=None,
        agent_version=None,
        state=State.FAILED,
    )
    assert cross_tenant_build.organization_id == other_org.id
    assert testing_environment_counts([target.id]) == {}
    assert environment_jobs().filter(owned_by(target.id)).count() == 0
    assert environment_jobs().filter(owned_by_any([target.id])).count() == 0
    assert (
        _ids(_get(auth_client, workspace, agent_definition_id=str(target.id))) == set()
    )


@pytest.mark.django_db
def test_search_matches_the_shown_name_or_the_repository(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    renamed = _set(_environment(agent, 1), name="Refund Desk")
    from_metadata = _payload(
        _set(_environment(agent, 2), name=""),
        metadata={"agent_name": "Billing Line"},
    )
    from_repo = _payload(
        _set(_environment(agent, 3), name=""),
        source={"kind": "github", "repository": "acme/returns-bot"},
    )
    _set(_environment(agent, 4), name="Unrelated")

    assert _ids(_get(auth_client, workspace, search="refund")) == {str(renamed.id)}
    assert _ids(_get(auth_client, workspace, search="BILLING")) == {
        str(from_metadata.id)
    }
    assert _ids(_get(auth_client, workspace, search="acme/")) == {str(from_repo.id)}
    assert len(_ids(_get(auth_client, workspace, search="   "))) == 4


@pytest.mark.django_db
@pytest.mark.parametrize(
    "source", ["run", "pinned", "metadata_version", "metadata_definition", "slug"]
)
def test_search_matches_the_displayed_agent_after_rename(
    auth_client, organization, workspace, source
):
    agent = _agent(
        organization,
        workspace,
        "simulation-abcdef" if source == "slug" else "Northwind",
    )
    job = (
        _pinned_environment(agent, 1) if source == "pinned" else _environment(agent, 1)
    )
    metadata = {"agent_name": "Northwind" if source == "slug" else "Stale label"}
    if source.startswith("metadata"):
        _set(job, run_test=None)
        if source == "metadata_version":
            version = agent.create_version(
                description="p", commit_message="v1", status="active"
            )
            metadata.update(
                build_agent_version_id="invalid",
                design_review={"agent_version_id": str(version.id)},
            )
        else:
            metadata["agent_definition_id"] = str(agent.id)
    _payload(_set(job, name="Refund Desk"), metadata=metadata)
    _set(_environment(agent, 2), run_test=None, name="Unlinked")

    row = _get(auth_client, workspace, search="Refund")["results"][0]
    assert row["agent"]["name"] == "Northwind"
    assert _ids(_get(auth_client, workspace, search="  oRTHwin  ")) == {str(job.id)}
    assert _ids(_get(auth_client, workspace, search=str(job.id))) == {str(job.id)}
    for hidden in ("Stale label", "simulation-abcdef", str(job.id)[:8]):
        assert not _ids(_get(auth_client, workspace, search=hidden))


@pytest.mark.django_db
def test_shared_run_test_uses_each_environments_own_label(
    auth_client, organization, workspace, django_assert_num_queries
):
    run = _run_test(_agent(organization, workspace, "simulation-123abc"))
    expected = {}
    for minute, label in enumerate(("East Coast", "West Coast")):
        job = _payload(_job(run, minutes=minute), metadata={"agent_name": label})
        expected[str(job.id)] = label

    rows = _get(auth_client, workspace)["results"]
    assert {row["id"]: row["agent"]["name"] for row in rows} == expected
    for job_id, label in expected.items():
        assert _ids(_get(auth_client, workspace, search=label)) == {job_id}
    with django_assert_num_queries(1):
        matches = filter_for_list(
            HostedHarnessJob.no_workspace_objects.filter(workspace=workspace),
            search="coast",
        )
        assert {str(pk) for pk in matches.values_list("pk", flat=True)} == set(expected)


@pytest.mark.django_db
def test_agent_search_filters_before_paging(auth_client, organization, workspace):
    agent = _agent(organization, workspace, "Northwind")
    for minute in range(4):
        job = _environment(agent, minute)
        if minute != 2:
            _payload(job, agent={"connector": "retell"})
        _set(job, state=State.FAILED if minute == 3 else State.COMPLETED)
    options = {
        "search": "north",
        "agent_type": "voice",
        "status": "completed",
        "limit": 1,
    }
    for page, name in enumerate(("env-1", "env-0"), start=1):
        body = _get(auth_client, workspace, page=page, **options)
        assert body["count"] == 2
        assert [row["name"] for row in body["results"]] == [name]
        assert sum(body["status_counts"].values()) == 4


@pytest.mark.django_db
def test_agent_search_respects_tenant_scope(auth_client, organization, workspace, user):
    sibling = Workspace.objects.create(
        name="Sibling", organization=organization, created_by=user
    )
    local = _agent(organization, workspace, "Local")
    for minute, (org, ws) in enumerate(
        ((organization, sibling), (Organization.objects.create(name="Elsewhere"), None))
    ):
        foreign = _agent(org, ws, "Outsider")
        _environment(foreign, minute)
        version = foreign.create_version(
            description="p", commit_message="v1", status="active"
        )
        _payload(
            _set(_environment(local, minute + 2), run_test=None),
            metadata={
                "agent_version_id": str(version.id),
                "agent_definition_id": str(foreign.id),
            },
        )
    assert not _ids(_get(auth_client, workspace, search="Outsider"))


@pytest.mark.django_db
def test_filters_combine_and_reset_nothing_in_the_counts(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    match = _payload(
        _set(_environment(agent, 1), name="Refund voice", state=State.COMPLETED),
        agent={"connector": "retell"},
    )
    _set(_environment(agent, 2), name="Refund chat", state=State.COMPLETED)
    _payload(
        _set(_environment(agent, 3), name="Refund voice", state=State.FAILED),
        agent={"connector": "retell"},
    )

    body = _get(
        auth_client, workspace, search="refund", status="completed", agent_type="voice"
    )

    assert _ids(body) == {str(match.id)}
    assert body["count"] == 1
    assert sum(body["status_counts"].values()) == 3


@pytest.mark.django_db
def test_each_row_names_its_agent_and_default_environment_version(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    linked = _environment(agent, 1)
    version = _environment_version(linked, 3)
    _set(linked, environment_version=version)
    unlinked = _job(_run_test(agent), minutes=2)
    _set(unlinked, run_test=None)

    rows = {row["id"]: row for row in _get(auth_client, workspace)["results"]}

    assert rows[str(linked.id)]["agent"] == {"id": str(agent.id), "name": "Northwind"}
    assert rows[str(linked.id)]["environment_version"] == {
        "id": str(version.id),
        "version_number": 3,
    }
    assert rows[str(unlinked.id)]["agent"] is None
    assert rows[str(unlinked.id)]["environment_version"] is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "params",
    [{"status": "ready"}, {"agent_type": "robotics"}, {"search": "x" * 256}],
)
def test_unknown_filter_values_are_refused(auth_client, workspace, params):
    response = auth_client.get(
        ENVIRONMENTS, params, HTTP_X_WORKSPACE_ID=str(workspace.id)
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content


@pytest.mark.django_db
def test_an_upload_agent_without_a_stored_setup_reports_its_source(
    auth_client, organization, workspace
):
    upload = _agent(organization, workspace, "Folder Test", provider="")
    version = upload.create_version(
        description="", commit_message="v1", status="active"
    )
    HarnessAgentVersionRuntime.objects.create(
        agent_version=version,
        agent_definition=upload,
        organization=organization,
        hash="sha256:" + "1" * 64,
        source_kind="archive",
        trigger="creation",
    )
    hosted = _agent(organization, workspace, "Northwind")

    response = auth_client.get(AGENTS, {"limit": 50})

    assert response.status_code == status.HTTP_200_OK, response.content
    rows = {row["agent_name"]: row for row in response.json()["results"]}
    assert rows["Folder Test"]["agent_kind"] is None
    assert rows["Folder Test"]["source"] == "archive"
    assert rows[hosted.agent_name]["source"] == "vapi"


@pytest.mark.django_db
def test_a_design_is_listed_where_every_environment_list_reads(
    auth_client, organization, workspace, user
):
    from types import SimpleNamespace

    from simulate.services.harness_provider import listed_environments

    agent = _agent(organization, workspace, "Northwind")
    environment = _environment(agent, 1)
    design = _payload(
        _environment(agent, 2), metadata={"design": {"name": "returns desk"}}
    )

    # A design is listed like an environment, on the Environments list and in the one
    # definition the Epochs list reads; only environment actions leave it out.
    assert _ids(_get(auth_client, workspace)) >= {str(environment.id), str(design.id)}
    request = SimpleNamespace(
        user=user, organization=organization, workspace=workspace, headers={}
    )
    assert set(listed_environments(request).values_list("id", flat=True)) >= {
        environment.id,
        design.id,
    }


@pytest.mark.django_db
def test_the_list_request_selects_no_stored_document(
    auth_client, organization, workspace
):
    contract = {"one_liner": "Books rides", "tools": [{"name": "book"}]}
    environment = _environment(_agent(organization, workspace, "Northwind"), 1)
    _set(
        environment,
        stage_outputs=[{"kind": "contract", "data": contract}],
        environment_version=_environment_version(environment, 1),
    )
    _contract(environment, contract)
    _run_of(environment, 10, ["a"])
    selected = []

    def record(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        columns = {column[0] for column in context["cursor"].description or ()}
        selected.append((sql, columns))
        return result

    with connection.execute_wrapper(record):
        body = _get(auth_client, workspace)

    row = next(row for row in body["results"] if row["id"] == str(environment.id))
    assert (row["description"], row["tools_count"]) == ("Books rides", 1)
    assert row["last_run"] is not None
    stage_output = HostedHarnessStageOutput._meta.db_table
    assert any(f'FROM "{stage_output}"' in sql for sql, _ in selected)
    assert [
        sql
        for sql, columns in selected
        if "stage_outputs" in columns
        or (f'FROM "{stage_output}"' in sql and "data" in columns)
    ] == []


_LISTED_SHAPES = {
    "normalized": (
        [{"kind": "contract", "data": {"one_liner": "stale", "modality": "chat"}}],
        {
            "contract": {"one_liner": "N", "modality": "voice", "tools": [1, 2]},
            "sub_goals": {
                "sub_goals": [{"name": "a"}, {"name": ""}, {"id": 2}, "loose"]
            },
        },
        None,
        ("N", "voice", 2, 1),
    ),
    "normalized contract, live sub-goals": (
        [{"kind": "sub_goals", "data": {"sub_goals": [{"name": "a"}, {"name": "b"}]}}],
        {"contract": {"one_liner": "N", "tools": []}},
        None,
        ("N", None, 0, 2),
    ),
    "live only": (
        [
            "loose",
            {"kind": "contract", "data": {"one_liner": "L", "modality": "chat"}},
            {"kind": "contract", "data": {"one_liner": "second", "tools": [1]}},
            {"kind": "sub_goals", "data": {"sub_goals": [{"name": "x"}, None]}},
        ],
        {},
        None,
        ("L", "chat", None, 1),
    ),
    "first entry without data": (
        [
            {"kind": "contract"},
            {"kind": "contract", "data": {"one_liner": "later", "tools": [1]}},
            {"kind": "sub_goals"},
            {"kind": "sub_goals", "data": {"sub_goals": [{"name": "x"}]}},
        ],
        {},
        None,
        (None, None, None, None),
    ),
    "non-object documents": (
        [
            {"kind": "contract", "data": ["one_liner"]},
            {"kind": "sub_goals", "data": "sub_goals"},
        ],
        {},
        None,
        (None, None, None, None),
    ),
    "non-list members": (
        [
            {"kind": "contract", "data": {"one_liner": 7, "tools": {"a": 1}}},
            {"kind": "sub_goals", "data": {"sub_goals": {"name": "x"}}},
        ],
        {},
        None,
        (7, None, None, None),
    ),
    "normalized JSON null": (
        [{"kind": "contract", "data": {"one_liner": "live", "tools": [1]}}],
        {"contract": None, "sub_goals": None},
        None,
        (None, None, None, None),
    ),
    "live JSON null": (
        [{"kind": "contract", "data": None}, {"kind": "sub_goals", "data": None}],
        {},
        None,
        (None, None, None, None),
    ),
    "version stamped": (
        [{"kind": "contract", "data": {"one_liner": "live", "tools": [1]}}],
        {},
        {
            "contract": {"one_liner": "authored", "modality": "chat", "tools": [1]},
            "run_contract": {
                "one_liner": "sealed",
                "modality": "voice",
                "tools": [1, 2, 3],
            },
            "run_contract_version": "stamp",
        },
        ("sealed", "voice", 3, None),
    ),
    "version unstamped": (
        [{"kind": "contract", "data": {"one_liner": "live", "tools": [1]}}],
        {},
        {
            "contract": {"one_liner": "authored", "modality": "chat", "tools": [1]},
            "run_contract": {
                "one_liner": "sealed",
                "modality": "voice",
                "tools": [1, 2, 3],
            },
        },
        ("authored", "chat", 1, None),
    ),
    "version with an empty contract": (
        [{"kind": "contract", "data": {"one_liner": "live", "tools": [1]}}],
        {},
        {"contract": {}},
        ("live", None, 1, None),
    ),
    "version without a contract": (
        [{"kind": "contract", "data": {"one_liner": "live", "tools": [1]}}],
        {},
        {"run_contract": {"one_liner": "sealed"}},
        ("live", None, 1, None),
    ),
}


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("live", "normalized", "documents", "expected"),
    list(_LISTED_SHAPES.values()),
    ids=list(_LISTED_SHAPES),
)
def test_a_listed_row_reads_what_every_other_reader_reads(
    organization, workspace, live, normalized, documents, expected
):
    from django.db.models import JSONField, Value

    from simulate.selectors.environment_documents import (
        RUN_CONTRACT_VERSION,
        contract_data,
        recorded_contract,
        row_stage_output,
    )
    from simulate.services.harness_environment import (
        _listed_documents,
        _sub_goals_count,
        _tools_count,
        annotate_for_list,
        with_version_contract,
    )

    environment = _environment(_agent(organization, workspace, "Northwind"), 1)
    fields = {"stage_outputs": live}
    if documents is not None:
        if documents.get("run_contract_version") == "stamp":
            documents = {**documents, "run_contract_version": RUN_CONTRACT_VERSION}
        version = _environment_version(environment, 1)
        version.documents = documents
        version.save(update_fields=["documents"])
        fields["environment_version"] = version
    _set(environment, **fields)
    for kind, data in normalized.items():
        output = HostedHarnessStageOutput.no_workspace_objects.create(
            job=environment, kind=kind, data={}
        )
        HostedHarnessStageOutput.no_workspace_objects.filter(id=output.id).update(
            data=Value(data, JSONField())
        )

    listed = _listed_documents(
        with_version_contract(
            annotate_for_list(
                HostedHarnessJob.no_workspace_objects.filter(id=environment.id)
            )
        ).get()
    )
    job = HostedHarnessJob.no_workspace_objects.select_related(
        "environment_version"
    ).get(id=environment.id)
    job.row_outputs = list(
        HostedHarnessStageOutput.no_workspace_objects.filter(
            job=job, kind__in=("contract", "sub_goals"), deleted=False
        )
    )
    contract = (
        recorded_contract(job.environment_version.documents)
        if job.environment_version
        else {}
    ) or contract_data(job)
    read = (
        contract.get("one_liner"),
        contract.get("modality"),
        _tools_count(contract),
        _sub_goals_count(row_stage_output(job, "sub_goals")),
    )

    assert read == expected
    assert (
        listed.contract.get("one_liner"),
        listed.contract.get("modality"),
        listed.tools_count,
        listed.sub_goals_count,
    ) == read


@pytest.mark.django_db
@pytest.mark.parametrize("bulk", [False, True], ids=["delete", "bulk-delete"])
def test_a_deleted_run_leaves_the_run_counts_the_chat_runs_and_the_run_link(
    auth_client, organization, workspace, bulk
):
    environment = _environment(_agent(organization, workspace, "Northwind"), 1)
    # Not begun yet: no execution, and it still counts.
    queued = _job(environment.run_test, minutes=2, environment=environment)
    older, older_run = _run_of(environment, 10, ["s1"])
    newer, newer_run = _run_of(environment, 20, ["s1"])
    for run in (older_run, newer_run):
        _set(run, state=State.COMPLETED)

    if bulk:
        response = auth_client.post(
            f"/simulate/run-tests/{environment.run_test_id}/delete-test-executions/",
            {"test_execution_ids": [str(newer.id)]},
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
    else:
        response = auth_client.delete(
            f"/simulate/test-executions/{newer.id}/delete/",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
    assert response.status_code == status.HTTP_200_OK, response.content

    annotated = annotate_for_list(
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id)
    ).get()
    assert annotated.simulation_run_count == 2
    assert environment_run_counts([environment.id]) == {environment.id: 2}
    assert environment_row(environment)["runs_count"] == 2
    conversation = HostedHarnessConversation.no_workspace_objects.create(
        job=environment, organization=organization, workspace=workspace
    )
    assert {row["run_id"] for row in conversation_runs(conversation)["runs"]} == {
        str(queued.id),
        str(older_run.id),
    }
    assert _run_link(environment)["test_execution_id"] == str(older.id)


@pytest.mark.django_db
def test_a_bulk_delete_waits_for_a_run_still_finishing(
    auth_client, organization, workspace
):
    environment = _environment(_agent(organization, workspace, "Northwind"), 1)
    older, older_run = _run_of(environment, 10, ["s1"])
    newer, newer_run = _run_of(environment, 20, ["s1"])
    _set(older_run, state=State.COMPLETED)
    # Its calls ended, so its execution reads as done, while the job still winds down.
    _set(newer_run, state=State.FINALIZING)

    response = auth_client.post(
        f"/simulate/run-tests/{environment.run_test_id}/delete-test-executions/",
        {"test_execution_ids": [str(older.id), str(newer.id)]},
        format="json",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert str(newer.id) in response.content.decode()
    # Nothing was deleted: both runs still count, and the newest is still linked.
    assert TestExecution.objects.filter(id__in=[older.id, newer.id]).count() == 2
    newer_run.refresh_from_db()
    assert (newer_run.test_execution_id, newer_run.deleted) == (newer.id, False)
    assert environment_run_counts([environment.id]) == {environment.id: 2}
    assert _run_link(environment)["test_execution_id"] == str(newer.id)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "state, result, expected",
    [
        (State.QUEUED, {}, "building"),
        (State.PROVISIONING, {}, "building"),
        (State.RUNNING, {}, "building"),
        (State.COMPLETED, {}, "building"),
        (State.FAILED, {}, "failed"),
        (State.CANCELED, {}, "failed"),
        (State.COMPLETED, {"run_failure": {"message": "No capacity"}}, "failed"),
        (
            State.COMPLETED,
            {"compose": {"message": "No measurable scenarios"}},
            "failed",
        ),
    ],
)
def test_automatic_adaptation_is_listed_until_run_dispatch(
    auth_client, organization, workspace, state, result, expected
):
    agent = _agent(organization, workspace, "Automatic")
    job = _payload(
        _set(_environment(agent, 1), state=state),
        metadata={"adaptation": {"mode": "run"}, "adaptation_result": result},
    )
    body = _get(auth_client, workspace)
    row = next(row for row in body["results"] if row["id"] == str(job.id))
    assert row["status"] == expected
    assert row["source_kind"] == "adaptation_run"
    assert row["runs_count"] == 1
    assert body["status_counts"][expected] == 1
    assert _ids(_get(auth_client, workspace, status=expected)) == {str(job.id)}
    for other in {
        "building",
        "completed",
        "running",
        "failed",
        "awaiting_approval",
        "reading",
        "reading_sources",
        "applying_sources",
        "source_failed",
        "needs_review",
    } - {expected}:
        assert body["status_counts"][other] == 0
        assert not _ids(_get(auth_client, workspace, status=other))


@pytest.mark.django_db
@pytest.mark.parametrize("existing_environment", [False, True])
def test_automatic_adaptation_is_replaced_by_composition_only_after_dispatch(
    auth_client, organization, workspace, existing_environment
):
    from simulate.tests.test_agent_overview_api import _detail, _register, _rows

    agent = _agent(organization, workspace, "Automatic")
    composition = _set(_environment(agent, 2), state=State.COMPLETED)
    _register(composition, "leave-balance", minutes=3)
    adaptation = {"mode": "run"}
    if existing_environment:
        adaptation["environment_id"] = str(composition.id)
    job = _payload(
        _set(_environment(agent, 1), state=State.COMPLETED),
        metadata={
            "adaptation": adaptation,
            "adaptation_result": {"composition_id": str(composition.id)},
        },
    )
    assert _ids(_get(auth_client, workspace)) == {str(job.id)}

    def assert_run_plan_accessible():
        response = auth_client.get(
            f"{ENVIRONMENTS}{composition.id}/run-plan/",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
        assert response.status_code == 200, response.data
        assert response.data["calls"] == 1

    assert_run_plan_accessible()

    assert _detail(auth_client, agent)["environment_count"] == 1
    assert _rows(auth_client)["Automatic"]["environment_count"] == 1
    # Dispatch may fail after a composition is sealed; don't display a second
    # apparently-ready environment that hides the failed selected run.
    metadata = job.payload["metadata"]
    metadata["adaptation_result"]["run_failure"] = {"message": "No capacity"}
    _payload(job, metadata=metadata)
    body = _get(auth_client, workspace)
    assert _ids(body) == {str(job.id)}
    assert body["status_counts"]["failed"] == 1
    assert_run_plan_accessible()
    metadata["adaptation_result"].pop("run_failure")
    metadata["adaptation_result"]["run"] = {
        "job_id": "child",
        "run_test_id": "rt",
        "test_execution_id": "execution",
    }
    _payload(job, metadata=metadata)
    assert _ids(_get(auth_client, workspace)) == {str(composition.id)}


@pytest.mark.django_db
def test_a_handoff_during_the_request_never_lists_both_rows(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Handoff")
    job = _payload(_environment(agent, 1), metadata={"adaptation": {"mode": "run"}})
    composed = []

    def compose_then_count(*args, **kwargs):
        composition = _environment(agent, 2)
        composed.append(composition.id)
        _payload(
            job,
            metadata={
                "adaptation": {"mode": "run"},
                "adaptation_result": {"composition_id": str(composition.id)},
            },
        )
        return listed_status_counts(*args, **kwargs)

    with patch(
        "simulate.views.harness_environment.listed_status_counts",
        side_effect=compose_then_count,
    ):
        body = _get(auth_client, workspace)

    assert composed
    assert _ids(body) == {str(job.id)}


@pytest.mark.django_db
def test_the_list_reads_the_newest_output_of_each_kind(organization, workspace):
    environment = _environment(_agent(organization, workspace, "Northwind"), 1)
    now = timezone.now()
    for age, names in ((60, ["a"]), (0, ["a", "b", "c"]), (120, ["a", "b"])):
        for kind, data in (
            ("contract", {"tools": names}),
            ("sub_goals", {"sub_goals": [{"name": name} for name in names]}),
        ):
            output = HostedHarnessStageOutput.no_workspace_objects.create(
                job=environment, kind=kind, data=data
            )
            HostedHarnessStageOutput.no_workspace_objects.filter(id=output.id).update(
                created_at=now - timedelta(minutes=age)
            )

    listed = _listed_documents(
        with_version_contract(
            annotate_for_list(
                HostedHarnessJob.no_workspace_objects.filter(id=environment.id)
            )
        ).get()
    )

    assert (listed.tools_count, listed.sub_goals_count) == (3, 3)


@pytest.mark.django_db
@pytest.mark.parametrize("same_scope", [True, False])
def test_pending_parent_handoff_respects_nullable_workspace_scope(
    organization, workspace, same_scope
):
    from simulate.selectors.agent_environments import (
        deduplicate_environment_rows,
        listed_environment_jobs,
    )

    agent = _agent(organization, workspace, "Scoped automatic")
    composition = _set(_environment(agent, 2), state=State.COMPLETED, workspace=None)
    job = _payload(
        _set(
            _environment(agent, 1),
            state=State.COMPLETED,
            workspace=None if same_scope else workspace,
        ),
        metadata={
            "adaptation": {"mode": "run"},
            "adaptation_result": {"composition_id": str(composition.id)},
        },
    )
    listed = set(
        deduplicate_environment_rows(listed_environment_jobs())
        .filter(organization=organization)
        .values_list("id", flat=True)
    )
    assert job.id in listed
    assert (composition.id in listed) is not same_scope
    assert listed_environment_jobs().filter(id=composition.id).exists()


_MISSING = object()
_CLASS_METADATA = (
    _MISSING,
    None,
    "text",
    [],
    {},
    {"adaptation": None},
    {"adaptation": {}},
    {"adaptation": {"mode": None}},
    {"adaptation": {"mode": "other"}},
    {"adaptation": {"mode": "review"}},
    {"adaptation": {"mode": "run"}},
    {"adaptation": {"mode": "run"}, "adaptation_result": None},
    {"adaptation": {"mode": "run"}, "adaptation_result": {}},
    {"adaptation": {"mode": "run"}, "adaptation_result": {"run": None}},
    {"adaptation": {"mode": "run"}, "adaptation_result": {"run": {"job_id": "c"}}},
    {"adaptation": {"mode": "run"}, "adaptation_result": {"run_failure": None}},
    {
        "adaptation": {"mode": "run"},
        "adaptation_result": {"run_failure": {"message": "No capacity"}},
    },
    {"adaptation": {"mode": "run"}, "adaptation_result": {"compose": None}},
    {"adaptation": {"mode": "run"}, "adaptation_result": {"compose": {"error": "x"}}},
    {"adaptation": {"mode": "review"}, "benchmark_job": None},
    {"adaptation": {"mode": "run"}, "benchmark_job": {"schema_version": "v1"}},
    {"benchmark_job": {"schema_version": "v1"}},
)


@pytest.mark.django_db
def test_listing_class_matches_the_listed_and_automatic_rules_row_by_row(
    organization, workspace
):
    from django.db.models import F

    from simulate.selectors.agent_environments import (
        AUTO_FAILED,
        AUTO_FAILED_BIT,
        AUTO_FAILED_CLASSES,
        LISTED,
        LISTED_BIT,
        LISTED_CLASSES,
        UNSTARTED_AUTO,
        UNSTARTED_AUTO_BIT,
        UNSTARTED_AUTO_CLASSES,
        with_listing_class,
    )

    run_test = _run_test(_agent(organization, workspace, "Classes"))
    cases = {}
    minute = 0
    for metadata in _CLASS_METADATA:
        for state in (State.COMPLETED, State.FAILED, State.CANCELED, State.RECEIVED):
            payload = {"source": {"kind": "github"}}
            if metadata is not _MISSING:
                payload["metadata"] = metadata
            job = _set(_job(run_test, minutes=minute), state=state, payload=payload)
            cases[job.id] = (metadata, state)
            minute += 1

    jobs = HostedHarnessJob.no_workspace_objects.filter(id__in=list(cases))
    codes = dict(
        with_listing_class(jobs)
        .annotate(list_code=F("list_class"))
        .values_list("id", "list_code")
    )
    listed = set(jobs.filter(LISTED).values_list("id", flat=True))
    unstarted = set(jobs.filter(UNSTARTED_AUTO).values_list("id", flat=True))
    failed = set(jobs.filter(AUTO_FAILED).values_list("id", flat=True))

    assert listed and unstarted and failed and set(cases) - listed
    for job_id, case in cases.items():
        code = codes[job_id]
        assert (
            bool(code & LISTED_BIT),
            bool(code & UNSTARTED_AUTO_BIT),
            bool(code & AUTO_FAILED_BIT),
        ) == (job_id in listed, job_id in unstarted, job_id in failed), case
    for classes, expected in (
        (LISTED_CLASSES, listed),
        (UNSTARTED_AUTO_CLASSES, unstarted),
        (AUTO_FAILED_CLASSES, failed),
    ):
        classified = with_listing_class(jobs).filter(list_class__in=classes)
        assert set(classified.values_list("id", flat=True)) == expected


@pytest.mark.django_db
def test_pending_compositions_match_the_pending_parent_rule(
    organization, workspace, user
):
    from simulate.selectors.agent_environments import (
        deduplicate_environment_rows,
        environment_jobs,
        in_scope,
        listed_environment_jobs,
        listed_environment_scope,
        pending_adaptation_parent,
        pending_composition_ids,
        pending_composition_keys,
    )

    sibling = Workspace.objects.create(
        name="Sibling", organization=organization, created_by=user
    )
    elsewhere = Organization.objects.create(name="Elsewhere")
    tenants = (
        (organization, workspace),
        (organization, sibling),
        (organization, None),
        (elsewhere, None),
    )
    run_test = _run_test(_agent(organization, workspace, "Compositions"))
    minutes = iter(range(1000))

    def place(tenant, **metadata):
        return _payload(
            _set(
                _job(run_test, minutes=next(minutes)),
                state=State.COMPLETED,
                organization=tenant[0],
                workspace=tenant[1],
            ),
            metadata=metadata,
        )

    def compose(parent, child, reference=str, mode="run", **result):
        composition_id = reference(place(child).id)
        place(
            parent,
            adaptation={"mode": mode},
            adaptation_result={"composition_id": composition_id, **result},
        )

    for parent in tenants:
        for child in tenants:
            compose(parent, child)
    here = tenants[0]
    compose(here, here, reference=lambda job_id: str(job_id).upper())
    compose(here, here, reference=lambda job_id: job_id.hex)
    compose(here, here, reference=lambda job_id: "not-a-uuid")
    compose(here, here, mode="review")
    compose(here, here, run={"job_id": "child"})
    compose(here, here, run_failure={"message": "No capacity"})

    everything = environment_jobs().filter(organization__in=[organization, elsewhere])
    hidden_keys = set(
        everything.filter(pending_adaptation_parent()).values_list(
            "organization_id", "workspace_id", "id"
        )
    )
    all_keys = set(everything.values_list("organization_id", "workspace_id", "id"))
    assert len(hidden_keys) == len(tenants) + 1
    assert pending_composition_keys(everything) & all_keys == hidden_keys

    for tenant_organization, tenant_workspace in tenants:
        jobs = everything.filter(
            in_scope(tenant_workspace), organization=tenant_organization
        )
        ids = set(jobs.values_list("id", flat=True))
        hidden = set(
            jobs.filter(pending_adaptation_parent()).values_list("id", flat=True)
        )
        shown = set(
            deduplicate_environment_rows(listed_environment_jobs())
            .filter(in_scope(tenant_workspace), organization=tenant_organization)
            .values_list("id", flat=True)
        )
        scope = listed_environment_scope(tenant_organization, tenant_workspace)

        assert hidden and shown
        assert set(pending_composition_ids(jobs)) & ids == hidden
        assert set(scope.candidates.values_list("id", flat=True)) == ids - hidden
        assert set(scope.listed.values_list("id", flat=True)) == shown


@pytest.mark.django_db
def test_unfiltered_list_takes_its_count_from_the_status_counts(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Northwind")
    for minute in range(3):
        _set(_environment(agent, minute), state=State.COMPLETED)
    _environment(agent, 3)
    _get(auth_client, workspace, limit=2)
    _get(auth_client, workspace, limit=2, search="Northwind")

    with CaptureQueriesContext(connection) as unfiltered:
        body = _get(auth_client, workspace, limit=2)
    with CaptureQueriesContext(connection) as searched:
        matched = _get(auth_client, workspace, limit=2, search="Northwind")

    assert not [q for q in unfiltered.captured_queries if '"__count"' in q["sql"]]
    assert len(searched.captured_queries) == len(unfiltered.captured_queries) + 1
    for key in ("count", "total_pages", "current_page", "previous", "results"):
        assert body[key] == matched[key]
    assert body["status_counts"] == matched["status_counts"]
    assert body["count"] == 4 == sum(body["status_counts"].values())
    assert body["next"] is not None
    assert matched["next"] is not None
    for params in ({}, {"search": "Northwind"}):
        response = auth_client.get(
            ENVIRONMENTS,
            {"limit": 2, "page": 3, **params},
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
@pytest.mark.parametrize("same_workspace", [True, False])
@pytest.mark.parametrize("canonical", [True, False])
def test_list_hides_a_pending_composition_only_for_its_own_adaptation(
    auth_client, organization, workspace, user, same_workspace, canonical
):
    agent = _agent(organization, workspace, "Scoped automatic")
    composition = _set(_environment(agent, 2), state=State.COMPLETED)
    sibling = Workspace.objects.create(
        name="Sibling", organization=organization, created_by=user
    )
    reference = str(composition.id) if canonical else str(composition.id).upper()
    job = _payload(
        _set(
            _environment(agent, 1),
            state=State.COMPLETED,
            workspace=workspace if same_workspace else sibling,
        ),
        metadata={
            "adaptation": {"mode": "run"},
            "adaptation_result": {"composition_id": reference},
        },
    )

    listed = _ids(_get(auth_client, workspace))

    assert (str(composition.id) in listed) is not (same_workspace and canonical)
    assert (str(job.id) in listed) is same_workspace
