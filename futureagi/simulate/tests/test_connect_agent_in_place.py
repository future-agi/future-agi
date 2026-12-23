"""An agent connected onto a finished Build from scratch environment: no copy is made, the
environment runs the agent, and a later agent replaces it."""

from __future__ import annotations

import pytest

from simulate.models import AgentVersion, HostedHarnessJob, HostedHarnessScenario
from simulate.serializers.harness_release import HarnessReleaseAgentRequestSerializer
from simulate.services import harness_designs as designs
from simulate.services import harness_releases as releases
from simulate.services.harness_environment import _agent as environment_agent
from simulate.services.harness_fit import connect_status
from simulate.services.harness_provider import serialize_job
from simulate.services.harness_versioning.read import versioning_flags
from simulate.services.harness_versioning.versions import (
    default_agent_version_id,
    default_pair,
    move_agent_default,
)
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
from simulate.tests.test_harness_release_fit import (  # noqa: F401 (fixtures)
    fitted,
    retail,
    shopmate,
)


def _built(organization, suite, modality="chat", key="desk"):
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

    def test_an_undecided_type_takes_no_agent(self, organization, suite):
        undecided = _built(organization, suite, modality=None, key="undecided")
        with pytest.raises(HostedHarnessError) as refused:
            releases.adaptation_payload(
                organization,
                suite=suite,
                agent=_connection(),
                agent_version=_version(organization),
                name="Refund desk",
                target=undecided,
            )
        assert refused.value.code == "agent_type_undecided"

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
        # It is an environment now: listed, run and evaluated as one, no longer a builder.
        assert not designs.is_design(metadata)
        assert metadata["release_composition"]["suite"]["digest"] == suite.digest
        assert connected.payload["agent"]["config"]["agent_id"] == "agent_shopmate"
        assert connected.run_test is not None
        assert connected.scenario_count == connected.payload["scenario_count"]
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
        assert run.environment_id == built.id
        assert designs.design_launch_for(run) is None
        assert "release_composition" in run.payload["metadata"]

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
        run.state = HostedHarnessJob.State.COMPLETED
        run.save(update_fields=["state"])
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

    def test_its_environment_endpoints_answer_once_connected(
        self, auth_client, organization, workspace, suite, built
    ):
        available = (
            f"/simulate/api/harness-environments/{built.id}/evaluations/available/"
        )
        assert auth_client.get(available).status_code == 404
        _connect(organization, workspace, suite, built, _version(organization))
        response = auth_client.get(available)
        assert response.status_code == 200, response.content

    def test_its_versions_show_once_connected(
        self, auth_client, settings, organization, workspace, suite, built
    ):
        settings.HARNESS_VERSIONING_ENABLED = True
        versions = f"/simulate/api/harness-environments/{built.id}/versions/"
        assert auth_client.get(versions).status_code == 404
        assert serialize_job(built)["versioning"]["enabled"] is False
        _connect(organization, workspace, suite, built, _version(organization))
        built.refresh_from_db()
        assert versioning_flags(built)["enabled"] is True
        listed = auth_client.get(versions)
        assert listed.status_code == 200, listed.content
        assert len(listed.json()["environment"]) == 1
        assert len(listed.json()["suite"]) == 1
        # Another agent on the same releases finds the same versions again.
        _connect(
            organization, workspace, suite, built, _version(organization), "agent_other"
        )
        again = auth_client.get(versions).json()
        assert [one["id"] for one in again["suite"]] == [
            one["id"] for one in listed.json()["suite"]
        ]

    def test_a_customize_copy_shows_no_versions(self, settings, built):
        settings.HARNESS_VERSIONING_ENABLED = True
        built.payload["metadata"]["customization"] = {"change": "add a refund tool"}
        built.save(update_fields=["payload"])
        assert serialize_job(built)["versioning"]["enabled"] is False

    def test_a_reconnect_brings_back_a_deleted_scenario_its_suite_lists(
        self, organization, workspace, suite, built
    ):
        _connect(organization, workspace, suite, built, _version(organization))
        HostedHarnessScenario.no_workspace_objects.filter(
            job=built, scenario_key="late"
        ).update(deleted=True)
        _connect(
            organization, workspace, suite, built, _version(organization), "agent_other"
        )
        assert set(
            HostedHarnessScenario.no_workspace_objects.filter(job=built).values_list(
                "scenario_key", flat=True
            )
        ) == {"refund", "late"}

    def test_a_connected_design_drops_scenarios_its_suite_no_longer_has(
        self, settings, organization, workspace, suite, built
    ):
        # A real design arrives with numbered rows from its build, one the suite has
        # since dropped included.
        HostedHarnessScenario.no_workspace_objects.bulk_create(
            [
                HostedHarnessScenario(job=built, scenario_key=key, number=number)
                for number, key in enumerate(("refund", "late", "dropped"), start=1)
            ]
        )
        settings.HARNESS_VERSIONING_ENABLED = True
        _connect(organization, workspace, suite, built, _version(organization))
        built.refresh_from_db()
        pair = default_pair(built)
        assert pair is not None
        assert sorted(pair.suite.members.values_list("scenario_key", flat=True)) == [
            "late",
            "refund",
        ]

    def test_the_connected_version_is_the_environments_agent(
        self, auth_client, settings, organization, workspace, suite, built
    ):
        settings.HARNESS_VERSIONING_ENABLED = True
        connected = _version(organization)
        newer = AgentVersion.no_workspace_objects.create(
            agent_definition=connected.agent_definition,
            version_number=3,
            version_name="v3",
            status="active",
            organization=organization,
            description="",
            commit_message="",
        )
        _connect(organization, workspace, suite, built, connected)
        built.refresh_from_db()
        assert environment_agent(built)["active_version"] == "v1"
        listed = auth_client.get(
            f"/simulate/api/harness-environments/{built.id}/versions/"
        ).json()
        defaults = {one["id"]: one["is_default"] for one in listed["agent"]}
        assert defaults[str(connected.id)] is True
        assert defaults[str(newer.id)] is False

    def test_its_agent_default_moves_only_by_connecting(
        self, organization, workspace, suite, built
    ):
        connected = _version(organization)
        _connect(organization, workspace, suite, built, connected)
        with pytest.raises(HostedHarnessError) as refused:
            move_agent_default(built, connected.id, expected_default_id=connected.id)
        assert refused.value.code == "version_not_pickable"

    def test_a_later_agent_outranks_an_earlier_pin(
        self, organization, workspace, suite, built
    ):
        built.agent_version = _version(organization)
        built.save(update_fields=["agent_version"])
        connected = _version(organization)
        _connect(organization, workspace, suite, built, connected, "agent_other")
        built.refresh_from_db()
        assert built.agent_version_id is None
        assert default_agent_version_id(built) == connected.id

    def test_no_agent_is_connected_while_a_run_is_in_flight(
        self, organization, workspace, suite, built
    ):
        first = _connect(organization, workspace, suite, built, _version(organization))
        _run(first, "refund")
        with pytest.raises(HostedHarnessError) as refused:
            _connect(
                organization,
                workspace,
                suite,
                built,
                _version(organization),
                "agent_other",
            )
        assert refused.value.code == "environment_run_in_progress"
        first.refresh_from_db()
        assert first.payload["agent"]["config"]["agent_id"] == "agent_shopmate"

    def test_an_adaptations_owed_run_is_not_started_for_a_later_agent(
        self, organization, workspace, suite, built
    ):
        from simulate.tests.test_hosted_harness_conversation import _payload

        connected = _connect(
            organization, workspace, suite, built, _version(organization)
        )
        payload = _payload()
        payload["metadata"] = {
            "adaptation": {"target_id": str(connected.id)},
            "adaptation_result": {"binding_digest": "sha256:" + "0" * 64},
        }
        earlier, _ = create_hosted_job(organization, payload, idempotency_key="owed")
        releases._run_measurable(earlier, str(connected.id))
        result = earlier.payload["metadata"]["adaptation_result"]
        assert result["run_failure"]["code"] == "composition_replaced"
        assert not HostedHarnessJob.no_workspace_objects.filter(
            environment=connected
        ).exists()

    def test_a_connected_environment_takes_another_agent(
        self, organization, workspace, suite, built
    ):
        connected = _connect(
            organization, workspace, suite, built, _version(organization)
        )
        assert releases.connect_target(connected) == suite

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

    version = _version(organization)
    job = _pending(
        organization,
        suite,
        built,
        version,
        key="adapt-desk",
        approved_at="2026-12-03T00:00:00Z",
    )
    binding = _canonical(version, _connection(), suite.environment)
    (tmp_path / "result.json").write_text(
        json.dumps({**RESULT, "suite": {"digest": suite.digest, "derived": False}})
    )
    (tmp_path / "binding.json").write_text(json.dumps(binding))
    verified = {
        "schema_version": releases.ADAPTATION_VERIFIED_SCHEMA,
        "binding": {"digest": binding["digest"], "mode": "canonical"},
    }
    return releases.complete_adaptation(job, tmp_path, verified)


def _pending(organization, suite, built, version, key="pending-desk", approved_at=None):
    """An adaptation of `version` onto `built`, still checking it unless `approved_at`."""
    from simulate.tests.test_hosted_harness_conversation import _payload

    payload = _payload()
    payload["agent"] = _connection()
    payload["metadata"] = {
        "name": "Refund desk · ShopMate",
        "adaptation": {
            "mode": "review",
            "suite": {"digest": suite.digest},
            "agent_version_id": str(version.id),
            "target_id": str(built.id),
            **({"approved_at": approved_at} if approved_at else {}),
        },
    }
    job, _ = create_hosted_job(organization, payload, idempotency_key=key)
    return job


@pytest.mark.django_db
class TestConnectStatus:
    def test_an_environment_never_connected_has_none(self, built):
        assert connect_status(built) is None

    def test_a_pending_connect_is_found_from_the_environment(
        self, organization, suite, built
    ):
        version = _version(organization)
        pending = _pending(organization, suite, built, version)
        status = connect_status(built)
        assert status["job_id"] == str(pending.id)
        assert status["state"] == "checking"
        assert status["agent"]["version_id"] == str(version.id)
        assert status["agent"]["version"] == "v1"
        pending.state = HostedHarnessJob.State.FAILED
        pending.failure = {"code": "adaptation_failed", "message": "no binding"}
        pending.save(update_fields=["state", "failure"])
        status = connect_status(built)
        assert status["state"] == "failed"
        assert status["failure"]["code"] == "adaptation_failed"

    def test_a_completed_connect_is_ready_and_lets_another_through(
        self, organization, suite, built, tmp_path
    ):
        _adapted(organization, suite, built, tmp_path)
        assert connect_status(built)["state"] == "ready"
        releases.refuse_pending_connect(built)

    def test_a_binding_that_was_not_composed_reads_failed(
        self, organization, suite, built
    ):
        pending = _pending(organization, suite, built, _version(organization))
        pending.state = HostedHarnessJob.State.COMPLETED
        pending.payload["metadata"]["adaptation_result"] = {
            "compose": {"code": "compose_unsupported", "message": "no world tool"}
        }
        pending.save(update_fields=["state", "payload"])
        status = connect_status(built)
        assert status["state"] == "failed"
        assert status["failure"]["code"] == "compose_unsupported"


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


@pytest.mark.django_db
class TestConnectRequest:
    """`POST harness-adaptations` with `environment_id`, through the API."""

    def _post(self, auth_client, shopmate, environment_id):  # noqa: F811
        import uuid

        return auth_client.post(
            "/simulate/api/harness-adaptations/",
            {
                "environment_id": str(environment_id),
                "agent_version_id": str(shopmate.id),
                "name": "Refund desk",
                "idempotency_key": f"connect-{uuid.uuid4()}",
            },
            format="json",
        )

    def test_an_environment_it_cannot_see_is_not_found(
        self,
        auth_client,
        shopmate,  # noqa: F811
        fitted,  # noqa: F811
    ):
        import uuid

        response = self._post(auth_client, shopmate, uuid.uuid4())
        assert response.status_code == 404, response.content

    def test_a_second_connect_waits_for_the_first(
        self,
        auth_client,
        organization,
        shopmate,  # noqa: F811
        fitted,  # noqa: F811
        retail,  # noqa: F811
    ):
        environment = _built(organization, retail, key="pending-api")
        _pending(organization, retail, environment, shopmate)
        response = self._post(auth_client, shopmate, environment.id)
        assert response.status_code == 409, response.content
        assert response.json()["error"] == "environment_connect_in_progress"

    def test_an_unfinished_design_is_refused(
        self,
        auth_client,
        organization,
        shopmate,  # noqa: F811
        fitted,  # noqa: F811
        retail,  # noqa: F811
    ):
        unfinished = _built(organization, retail, key="unfinished-api")
        unfinished.state = HostedHarnessJob.State.RUNNING
        unfinished.save(update_fields=["state"])
        response = self._post(auth_client, shopmate, unfinished.id)
        assert response.status_code == 409, response.content
        assert response.json()["error"] == "environment_not_connectable"


@pytest.mark.django_db
class TestConnectKeepsItsAgent:
    def test_a_saved_agent_with_the_same_assistant_does_not_replace_it(
        self, settings, organization, workspace
    ):
        from simulate.models import AgentDefinition, HarnessAgentVersionRuntime
        from simulate.services.harness_agent_versions import (
            create_agent_version,
            reused_agent_runtime,
        )

        settings.HARNESS_VERSIONING_ENABLED = True
        definition = AgentDefinition.objects.create(
            agent_name="riley",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            provider="vapi",
            assistant_id="asst-1",
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        create_agent_version(
            definition,
            parent=None,
            env=None,
            source={"kind": "provider"},
            agent_payload={
                "connector": "vapi",
                "mode": "connect_only",
                "config": {"assistant_id": "asst-1", "inbound": True},
            },
            trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
        )
        payload = {
            "agent": {
                "connector": "vapi",
                "mode": "provider_import",
                "config": {"assistant_id": "asst-1"},
            },
            "metadata": {"name": "Refund desk"},
        }
        assert reused_agent_runtime(organization.id, workspace.id, payload) is not None

        payload["metadata"]["adaptation"] = {"agent_version_id": "v1"}
        assert reused_agent_runtime(organization.id, workspace.id, payload) is None


@pytest.mark.django_db
class TestHostedAgentAttachInPlace:
    def _post(self, client, **body):
        from simulate.serializers.harness_job import HOSTED_AGENT_MODELS

        return client.post(
            "/simulate/api/harness-hosted-agents/",
            {
                "name": "Hosted OCR agent",
                "instructions": "Read the invoice and answer accurately.",
                "model": HOSTED_AGENT_MODELS[0],
                "idempotency_key": f"hosted-{body.pop('key', '1')}",
                **body,
            },
            format="json",
        )

    def test_with_environment_id_attaches_in_place_and_replays_idempotently(
        self, auth_client, organization, workspace, suite
    ):
        built = _built(organization, suite, modality="ocr_document", key="ocr-design")
        built.workspace = workspace
        built.save(update_fields=["workspace"])
        before = _environments(organization)

        first = self._post(
            auth_client,
            key="attach-1",
            environment_id=str(built.id),
            suite_id=str(suite.id),
        )
        assert first.status_code == 201, first.content
        body = first.json()
        assert body["id"] == str(built.id)
        assert _environments(organization) == before

        built.refresh_from_db()
        assert built.payload["agent"]["connector"] == releases.HOSTED_AGENT
        assert built.run_test is not None
        assert str(built.run_test.agent_version_id) == body["agent_version_id"]

        # Exact same request + idempotency key replays cleanly without creating a second agent version.
        replay = self._post(
            auth_client,
            key="attach-1",
            environment_id=str(built.id),
            suite_id=str(suite.id),
        )
        assert replay.status_code == 201, replay.content
        assert replay.json() == body
        assert _environments(organization) == before

        # Same idempotency key with different instructions raises 409 idempotency_conflict.
        conflict = self._post(
            auth_client,
            key="attach-1",
            environment_id=str(built.id),
            suite_id=str(suite.id),
            instructions="Different instructions entirely.",
        )
        assert conflict.status_code == 409, conflict.content
        assert conflict.json()["error"] == "idempotency_conflict"

    def test_without_environment_id_creates_new_composition_as_before(
        self, auth_client, organization, workspace, suite
    ):
        before = _environments(organization)
        created = self._post(
            auth_client,
            key="standalone-1",
            suite_id=str(suite.id),
        )
        assert created.status_code == 201, created.content
        body = created.json()
        assert _environments(organization) == before + 1

        replay = self._post(
            auth_client,
            key="standalone-1",
            suite_id=str(suite.id),
        )
        assert replay.status_code == 201, replay.content
        assert replay.json() == body
        assert _environments(organization) == before + 1

    def test_p1_12_refuses_voice_and_undecided_targets_for_hosted_agent_in_place(
        self, auth_client, organization, workspace, suite
    ):
        from simulate.models import AgentDefinition

        voice_built = _built(organization, suite, modality="voice", key="voice-onto")
        voice_built.workspace = workspace
        voice_built.save(update_fields=["workspace"])
        defs_before = AgentDefinition.no_workspace_objects.filter(
            organization=organization
        ).count()

        refused_voice = self._post(
            auth_client,
            key="attach-voice-1",
            environment_id=str(voice_built.id),
            suite_id=str(suite.id),
        )
        assert refused_voice.status_code == 409, refused_voice.content
        assert refused_voice.json()["error"] == "agent_type_mismatch"
        assert (
            AgentDefinition.no_workspace_objects.filter(
                organization=organization
            ).count()
            == defs_before
        )

        undecided_built = _built(
            organization, suite, modality=None, key="undecided-onto"
        )
        undecided_built.workspace = workspace
        undecided_built.save(update_fields=["workspace"])
        refused_undecided = self._post(
            auth_client,
            key="attach-undecided-1",
            environment_id=str(undecided_built.id),
            suite_id=str(suite.id),
        )
        assert refused_undecided.status_code == 409, refused_undecided.content
        assert refused_undecided.json()["error"] == "agent_type_undecided"

    def test_p2_26_hosted_agent_idempotency_is_cleared_by_later_agent_connect(
        self, auth_client, organization, workspace, suite
    ):
        built = _built(organization, suite, modality="chat", key="clear-idemp")
        built.workspace = workspace
        built.save(update_fields=["workspace"])

        first = self._post(
            auth_client,
            key="k1",
            environment_id=str(built.id),
            suite_id=str(suite.id),
        )
        assert first.status_code == 201, first.content
        built.refresh_from_db()
        assert (
            built.payload["metadata"]["hosted_agent_idempotency"]["key"] == "hosted-k1"
        )

        # Connecting a different agent onto the same environment must clear hosted_agent_idempotency.
        _connect(organization, workspace, suite, built, _version(organization), "agent_other")
        built.refresh_from_db()
        assert "hosted_agent_idempotency" not in built.payload["metadata"]
