"""An agent connected onto a finished Build from scratch environment: no copy is made, the
environment runs the agent, and a later agent replaces it."""

from __future__ import annotations

import pytest

from simulate.models import HostedHarnessJob, HostedHarnessScenario
from simulate.serializers.harness_release import HarnessReleaseAgentRequestSerializer
from simulate.services import harness_designs as designs
from simulate.services import harness_releases as releases
from simulate.services.hosted_harness import HostedHarnessError, create_hosted_job
from simulate.tests.test_harness_compositions import (  # noqa: F401 (fixture)
    _canonical,
    _connection,
    _environment,
    _run,
    _suite,
    _version,
    archives,
)


def _built(organization, suite, modality=None, key="desk"):
    """A finished Build from scratch environment whose suite is `suite`."""
    payload = designs.design_payload(
        organization, name="Refund desk", requirements="", modality=modality
    )
    job, _ = create_hosted_job(organization, payload, idempotency_key=key)
    job.payload["metadata"]["design_result"] = {"suite": {"id": str(suite.id)}}
    job.state = HostedHarnessJob.State.COMPLETED
    job.save(update_fields=["payload", "state"])
    return job


def _connect(organization, workspace, suite, built, version, target="agent_shopmate"):
    connection = _connection(target)
    return releases.create_composition(
        organization,
        workspace,
        suite=suite,
        agent=connection,
        agent_version=version,
        name="Retail",
        idempotency_key=f"adaptation:{target}",
        binding=_canonical(version, connection, suite.environment),
        onto=str(built.id),
    )


@pytest.fixture
def suite(organization, archives):  # noqa: F811
    return _suite(archives, _environment(organization), ["refund", "late"])


@pytest.fixture
def built(organization, suite):
    return _built(organization, suite)


def _environments(organization):
    return HostedHarnessJob.no_workspace_objects.filter(
        organization=organization, environment__isnull=True
    ).count()


@pytest.mark.django_db
class TestConnectTarget:
    def test_a_finished_design_is_adapted_to_its_suite(self, built, suite):
        assert releases.connect_target(built) == suite
        assert releases.connect_target(built, suite.id) == suite

    def test_another_suite_is_refused(self, organization, archives, built):  # noqa: F811
        other = _suite(archives, _environment(organization, letter="f"), ["x"], "b")
        with pytest.raises(HostedHarnessError) as refused:
            releases.connect_target(built, other.id)
        assert refused.value.code == "environment_suite_mismatch"

    def test_an_unfinished_design_or_another_environment_is_refused(
        self, organization, suite, built
    ):
        unfinished = _built(organization, suite, key="unfinished")
        unfinished.state = HostedHarnessJob.State.RUNNING
        not_a_design = built
        not_a_design.payload["metadata"].pop("design")
        for job in (unfinished, not_a_design):
            with pytest.raises(HostedHarnessError) as refused:
                releases.connect_target(job)
            assert refused.value.code == "environment_not_connectable"
        with pytest.raises(HostedHarnessError) as missing:
            releases.connect_target(None)
        assert missing.value.status_code == 404

    def test_a_decided_type_takes_only_agents_of_that_type(self, organization, suite):
        voice = _built(organization, suite, modality="voice", key="voice")
        with pytest.raises(HostedHarnessError) as refused:
            releases.adaptation_payload(
                organization,
                suite=suite,
                agent=_connection(),
                agent_version=_version(organization),
                name="Refund desk",
                target=voice,
            )
        assert refused.value.code == "agent_type_mismatch"

    def test_the_adaptation_names_the_environment_it_connects_to(
        self, organization, suite, built
    ):
        payload = releases.adaptation_payload(
            organization,
            suite=suite,
            agent=_connection(),
            agent_version=_version(organization),
            name="Refund desk",
            target=built,
        )
        assert payload["metadata"]["adaptation"]["target_id"] == str(built.id)


@pytest.mark.django_db
class TestConnectInPlace:
    def test_the_agent_lands_on_the_environment_without_a_copy(
        self, organization, workspace, suite, built
    ):
        before = _environments(organization)
        connected = _connect(
            organization, workspace, suite, built, _version(organization)
        )
        assert connected.id == built.id
        assert _environments(organization) == before
        connected.refresh_from_db()
        metadata = connected.payload["metadata"]
        assert metadata["name"] == "Refund desk" and "design" in metadata
        assert metadata["release_composition"]["suite"]["digest"] == suite.digest
        assert connected.payload["agent"]["config"]["agent_id"] == "agent_shopmate"
        assert connected.run_test is not None
        assert set(
            HostedHarnessScenario.no_workspace_objects.filter(
                job=connected
            ).values_list("scenario_key", flat=True)
        ) == {"refund", "late"}

    def test_its_runs_launch_the_composition_not_the_builder(
        self, organization, workspace, suite, built
    ):
        connected = _connect(
            organization, workspace, suite, built, _version(organization)
        )
        run = _run(connected, "refund")
        metadata = run.payload["metadata"]
        assert run.environment_id == built.id
        assert "design" not in metadata and "release_composition" in metadata

    def test_a_later_agent_replaces_the_first_and_keeps_the_scenario_rows(
        self, organization, workspace, suite, built
    ):
        first = _connect(organization, workspace, suite, built, _version(organization))
        rows = dict(
            HostedHarnessScenario.no_workspace_objects.filter(job=first).values_list(
                "scenario_key", "id"
            )
        )
        old_test = first.run_test_id
        run = _run(first, "refund")
        second = _connect(
            organization, workspace, suite, built, _version(organization), "agent_other"
        )
        second.refresh_from_db()
        assert second.payload["agent"]["config"]["agent_id"] == "agent_other"
        assert second.run_test_id != old_test
        assert (
            dict(
                HostedHarnessScenario.no_workspace_objects.filter(
                    job=second
                ).values_list("scenario_key", "id")
            )
            == rows
        )
        run.refresh_from_db()
        assert run.run_test_id == old_test

    def test_an_earlier_code_agents_settings_do_not_outlive_it(
        self, organization, workspace, suite, built
    ):
        built.payload["metadata"]["code_agent"] = {"start": "python agent.py"}
        built.save(update_fields=["payload"])
        connected = _connect(
            organization, workspace, suite, built, _version(organization)
        )
        connected.refresh_from_db()
        assert "code_agent" not in connected.payload["metadata"]

    def test_an_environment_that_is_no_longer_a_finished_design_is_left_alone(
        self, organization, workspace, suite, built
    ):
        built.deleted = True
        built.save(update_fields=["deleted"])
        with pytest.raises(HostedHarnessError) as refused:
            _connect(organization, workspace, suite, built, _version(organization))
        assert refused.value.code == "environment_not_found"


def test_the_request_names_a_suite_or_an_environment():
    base = {"agent_version_id": "1" * 32, "name": "n", "idempotency_key": "k"}
    assert not HarnessReleaseAgentRequestSerializer(data=base).is_valid()
    for extra in ({"suite_id": "2" * 32}, {"environment_id": "3" * 32}):
        assert HarnessReleaseAgentRequestSerializer(data={**base, **extra}).is_valid()


def _adapted(organization, suite, built, tmp_path):
    """A reviewed, approved adaptation whose sandbox sealed a binding for `built`."""
    import json

    from simulate.tests.test_harness_compositions import RESULT
    from simulate.tests.test_hosted_harness_conversation import _payload

    version = _version(organization)
    connection = _connection()
    payload = _payload()
    payload["agent"] = connection
    payload["metadata"] = {
        "name": "Refund desk · ShopMate",
        "adaptation": {
            "mode": "review",
            "approved_at": "2026-12-03T00:00:00Z",
            "suite": {"digest": suite.digest},
            "agent_version_id": str(version.id),
            "target_id": str(built.id),
        },
    }
    job, _ = create_hosted_job(organization, payload, idempotency_key="adapt-desk")
    binding = _canonical(version, connection, suite.environment)
    (tmp_path / "result.json").write_text(
        json.dumps({**RESULT, "suite": {"digest": suite.digest, "derived": False}})
    )
    (tmp_path / "binding.json").write_text(json.dumps(binding))
    verified = {
        "schema_version": releases.ADAPTATION_VERIFIED_SCHEMA,
        "binding": {"digest": binding["digest"], "mode": "canonical"},
    }
    return releases.complete_adaptation(job, tmp_path, verified)


@pytest.mark.django_db
class TestAdaptationOnto:
    def test_a_completed_adaptation_lands_on_the_environment(
        self, organization, suite, built, tmp_path
    ):
        before = _environments(organization)
        settled = _adapted(organization, suite, built, tmp_path)
        assert settled.state == HostedHarnessJob.State.COMPLETED
        result = settled.payload["metadata"]["adaptation_result"]
        assert result["composition_id"] == str(built.id)
        built.refresh_from_db()
        assert built.run_test_id is not None
        # The adaptation itself is the only new job.
        assert _environments(organization) == before + 1

    def test_a_failed_provisioning_leaves_the_environment_as_it_was(
        self, organization, suite, built, tmp_path, monkeypatch
    ):
        from simulate.services import alk_simulate_ingestion

        def broken(*args, **kwargs):
            raise alk_simulate_ingestion.ALKSimulateIngestionError("no scenarios")

        monkeypatch.setattr(
            alk_simulate_ingestion, "provision_alk_sim_run_test", broken
        )
        settled = _adapted(organization, suite, built, tmp_path)
        assert settled.state == HostedHarnessJob.State.FAILED, settled.failure
        assert settled.failure["message"] == "no scenarios", settled.failure
        built.refresh_from_db()
        assert "agent" not in built.payload
        assert "release_composition" not in built.payload["metadata"]
