"""An environment started from a prebuilt one, indexed as release-backed versions: its lock,
its split runs, and the invariant that it never has default version pointers."""

import json
import uuid
from types import SimpleNamespace

import pytest
from django.core.management import CommandError, call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from simulate.models import (
    HarnessEnvironmentVersion,
    HarnessLockedVersion,
    HarnessSuiteMember,
    HarnessSuiteRelease,
    HarnessSuiteVersion,
    HarnessTaskSplit,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.models.harness_versioning import ArchiveLayout, HashKind, VersionOrigin
from simulate.services import harness_composition_edits, hosted_harness_gateway
from simulate.services import harness_releases as releases
from simulate.services.harness_composition_edits import promote_composition_checkpoint
from simulate.services.harness_versioning.drafts import drafts_apply
from simulate.services.harness_versioning.read import run_version_labels
from simulate.services.harness_versioning.release_versions import (
    backfill_release_versions,
    land_release_pair,
)
from simulate.services.harness_versioning.run_warnings import created_run
from simulate.services.harness_versioning.versions import default_pair, is_versioned
from simulate.services.hosted_harness import (
    HostedHarnessError,
    VersionPicks,
    create_selected_harness_run,
)
from simulate.tests import test_harness_compositions as compositions
from simulate.tests.test_harness_release_fit import _proof, _routed_binding

pytestmark = pytest.mark.django_db

BASE = "/simulate/api/harness-environments"
KEYS = [f"s{index}" for index in range(20)]
ENVIRONMENT = compositions._sha("e")
SUITE = compositions._sha("a")
NOT_READY = "This environment's versions aren't ready to lock yet."


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True


@pytest.fixture
def archives(monkeypatch):
    stored = {}
    monkeypatch.setattr(releases, "_download", stored.__getitem__)
    monkeypatch.setattr(releases, "_upload", stored.__setitem__)
    return stored


@pytest.fixture
def copy(organization, workspace, archives):
    """An environment started from a prebuilt one, with a suite large enough to lock."""
    suite = compositions._suite(archives, compositions._environment(organization), KEYS)
    return compositions._hosted(organization, workspace, suite)


def _versions(job):
    return (
        list(HarnessEnvironmentVersion.no_workspace_objects.filter(job=job)),
        list(HarnessSuiteVersion.no_workspace_objects.filter(job=job)),
    )


def _no_pointers(job):
    """The invariant: a composition never has job-level version pointers."""
    job = HostedHarnessJob.no_workspace_objects.get(id=job.id)
    return (job.environment_version_id, job.suite_version_id) == (None, None)


def _preview(auth_client, job):
    response = auth_client.get(f"{BASE}/{job.id}/versions/lock-preview/")
    assert response.status_code == 200, response.content
    return response.json()


def _lock(auth_client, job, preview=None):
    preview = preview or _preview(auth_client, job)
    return auth_client.post(
        f"{BASE}/{job.id}/versions/lock/",
        {
            "environment_version_id": preview["environment_version_id"]
            or str(uuid.uuid4()),
            "suite_version_id": preview["suite_version_id"] or str(uuid.uuid4()),
        },
        format="json",
    )


def _split_run(job, split, key=None):
    run, created = create_selected_harness_run(
        job,
        scenario_keys=[],
        trials=1,
        idempotency_key=key or f"split-{uuid.uuid4()}",
        split=split,
    )
    return run, created


def _splits(job):
    return dict(
        HarnessTaskSplit.no_workspace_objects.filter(scenario__job=job).values_list(
            "scenario__scenario_key", "split"
        )
    )


def _publish(copy, archives, tmp_path, monkeypatch, keys):
    """Publish a chat change whose sealed suite holds ``keys``, as the composition chat
    does, and return the new suite release's digest."""
    copy.refresh_from_db()
    payload = copy.payload
    held = payload["metadata"]["release_composition"]
    held["binding"] = _routed_binding()
    copy.save(update_fields=["payload"])
    current = held["suite"]["digest"]
    change = tmp_path / f"change-{uuid.uuid4()}"
    suite_dir = change / "suite"
    for key in keys:
        (suite_dir / f"scenarios/{key}").mkdir(parents=True)
        (suite_dir / f"scenarios/{key}/scenario.json").write_text(
            json.dumps({"name": key})
        )
    (suite_dir / "proofs.json").write_text(
        json.dumps(
            {
                "runtime": {
                    "engine": "postgres",
                    "scenarios": {key: {"holds": True} for key in keys},
                }
            }
        )
    )
    (suite_dir / "provision.json").write_text(
        json.dumps({"personas": compositions._personas(keys)})
    )
    suite = compositions._seal(
        suite_dir,
        "suite.json",
        {
            "schema_version": releases.SUITE_RELEASE_SCHEMA,
            "name": "retail_base",
            "environment": {"digest": ENVIRONMENT},
            "parent": {"digest": current},
            "scenarios": [
                {"key": key, "path": f"scenarios/{key}", "origin": "base"}
                for key in keys
            ],
        },
    )
    proof = _proof(held["binding"], **dict.fromkeys(keys, "proved"))
    proof["suite"] = {"digest": suite["digest"]}
    (change / "binding-proof.json").write_text(json.dumps(proof))
    (change / "trajectories.json").write_text("{}")
    (change / "change.json").write_text(
        json.dumps(
            {
                "schema_version": "futureagi.composition-change.v1",
                "parent": current,
                "suite": suite["digest"],
                "binding_proof": {"digest": releases.proof_digest(proof)},
            }
        )
    )
    monkeypatch.setattr(
        harness_composition_edits, "_extract_change", lambda _checkpoint, _into: change
    )
    monkeypatch.setattr(hosted_harness_gateway, "authoring_basis", lambda _body: None)
    promote_composition_checkpoint(
        SimpleNamespace(id=uuid.uuid4()),
        copy,
        b"",
        digest=f"checkpoint-{uuid.uuid4()}",
        sequence=1,
        expected_revision=current,
        retire_runtime=False,
    )
    copy.refresh_from_db()
    return suite["digest"]


class TestRelease:
    def test_a_copy_lands_its_release_pair_and_never_points_at_it(self, copy):
        [environment], [suite] = _versions(copy)

        assert (environment.hash, environment.hash_kind, environment.origin) == (
            ENVIRONMENT,
            HashKind.RELEASE,
            VersionOrigin.RELEASE,
        )
        assert (environment.archive_object_key, environment.archive_layout) == (
            "",
            ArchiveLayout.RELEASE,
        )
        assert environment.documents == {}
        assert (suite.hash, suite.hash_kind, suite.scenario_count) == (
            SUITE,
            HashKind.RELEASE,
            20,
        )
        assert suite.authored_against_id == environment.id
        members = HarnessSuiteMember.no_workspace_objects.filter(suite_version=suite)
        rows = dict(
            HostedHarnessScenario.no_workspace_objects.filter(job=copy).values_list(
                "scenario_key", "id"
            )
        )
        assert {member.scenario_key: member.scenario_id for member in members} == rows
        assert all(member.content["name"] for member in members)
        assert default_pair(copy) == (environment, suite)
        assert _no_pointers(copy)
        assert not is_versioned(copy)
        assert not drafts_apply(copy)

    def test_a_published_change_lands_a_child_suite_version(
        self, copy, archives, tmp_path, monkeypatch
    ):
        [_], [parent] = _versions(copy)

        digest = _publish(copy, archives, tmp_path, monkeypatch, KEYS[:15])

        child = HarnessSuiteVersion.no_workspace_objects.get(job=copy, hash=digest)
        assert child.parent_id == parent.id
        assert (child.version_number, child.scenario_count) == (2, 15)
        assert sorted(
            HarnessSuiteMember.no_workspace_objects.filter(
                suite_version=child
            ).values_list("scenario_key", flat=True)
        ) == sorted(KEYS[:15])
        assert default_pair(copy).suite.id == child.id
        # One environment release: a change touches only the suite.
        assert len(_versions(copy)[0]) == 1
        assert _no_pointers(copy)
        assert not is_versioned(copy)
        assert not drafts_apply(copy)

    def test_a_revert_reuses_its_version_and_its_lock(
        self, auth_client, copy, archives, tmp_path, monkeypatch
    ):
        assert _lock(auth_client, copy).status_code == 200
        [_], [first] = _versions(copy)
        _publish(copy, archives, tmp_path, monkeypatch, KEYS[:15])
        # Back to the first suite release: its dropped scenarios come back.
        copy.payload["metadata"]["release_composition"]["suite"]["digest"] = SUITE
        copy.save(update_fields=["payload"])
        HostedHarnessScenario.all_objects.filter(job=copy).update(
            deleted=False, deleted_at=None
        )

        landed = land_release_pair(copy)

        assert (landed.suite.id, landed.landed) == (first.id, False)
        assert _preview(auth_client, copy)["refusal"]["code"] == (
            "version_already_locked"
        )


class TestLock:
    def test_a_copy_locks_with_a_split_of_its_own(self, auth_client, copy):
        preview = _preview(auth_client, copy)
        environment, suite = default_pair(copy)

        response = _lock(auth_client, copy, preview)

        assert preview["can_lock"], preview
        assert (preview["environment_version_id"], preview["suite_version_id"]) == (
            str(environment.id),
            str(suite.id),
        )
        assert (preview["train"], preview["test"]) == (14, 6)
        assert response.status_code == 200, response.content
        locked = HarnessLockedVersion.no_workspace_objects.get(environment=copy)
        assert (locked.environment_version_id, locked.suite_version_id) == (
            environment.id,
            suite.id,
        )
        assert sorted(_splits(copy).values()) == ["test"] * 6 + ["train"] * 14
        assert _no_pointers(copy)

    def test_a_copy_reads_proved(self, auth_client, copy):
        # The sealer proved every scenario of the suite release against its environment.
        assert _preview(auth_client, copy)["proved"] is True

    def test_the_preview_reads_no_object_storage(
        self, auth_client, copy, monkeypatch, settings
    ):
        from tfc.utils import storage_client

        settings.HARNESS_ACTORS_ENABLED = True

        def refuse(*_args, **_kwargs):
            raise AssertionError("the preview read object storage")

        class _NoStorage:
            def __getattr__(self, _name):
                return refuse

        monkeypatch.setattr(releases, "_download", refuse)
        monkeypatch.setattr(storage_client, "_client", _NoStorage())

        assert _preview(auth_client, copy)["can_lock"] is True

    def test_unscorable_scenarios_are_out_of_the_roster_and_the_split_runs(
        self, auth_client, copy
    ):
        held = copy.payload["metadata"]["release_composition"]
        held["alignment"] = {
            "unscorable": [{"scenario_key": key, "reason": "x"} for key in KEYS[:3]]
        }
        copy.save(update_fields=["payload"])

        assert _lock(auth_client, copy).status_code == 200
        train, _ = _split_run(copy, "train")
        test, _ = _split_run(copy, "test")

        assert set(_splits(copy)) == set(KEYS[3:])
        played = set(
            HostedHarnessExecution.no_workspace_objects.filter(
                job__in=[train, test]
            ).values_list("source_scenario__scenario_key", flat=True)
        )
        assert played == set(KEYS[3:])

    def test_move_default_refuses_a_copy(self, auth_client, copy):
        [_], [suite] = _versions(copy)

        response = auth_client.post(
            f"{BASE}/{copy.id}/versions/suite/{suite.id}/default/",
            {"expected_default_id": None},
            format="json",
        )

        assert response.status_code == 422, response.content
        assert response.json()["error"] == "version_not_pickable"
        # The copy's own refusal, not the one a job without pointers would get.
        assert response.json()["message"] == (
            "An environment started from a prebuilt one picks its default itself;"
            " to change it, change its scenarios in its chat."
        )
        assert _no_pointers(copy)

    def test_history_offers_no_roll_back_of_a_release_backed_version(
        self, auth_client, copy, archives, tmp_path, monkeypatch
    ):
        listed = auth_client.get(f"{BASE}/{copy.id}/versions/").json()

        # The active release default is accepted by run / run-plan, so it is
        # pickable; superseded release versions are not pickable.
        assert [one["pickable"] for one in listed["environment"]] == [True]
        assert [one["pickable"] for one in listed["suite"]] == [True]

        original_binding = copy.payload["metadata"]["release_composition"].get(
            "binding"
        )
        _publish(copy, archives, tmp_path, monkeypatch, KEYS[:-1])
        copy.refresh_from_db()
        if original_binding is None:
            copy.payload["metadata"]["release_composition"].pop("binding", None)
        else:
            copy.payload["metadata"]["release_composition"]["binding"] = (
                original_binding
            )
        copy.save(update_fields=["payload"])
        listed_after = auth_client.get(f"{BASE}/{copy.id}/versions/").json()
        assert [
            (one["is_default"], one["pickable"]) for one in listed_after["suite"]
        ] == [
            (True, True),
            (False, False),
        ]

    def test_prebuilt_run_plan_and_run_record_report_release_default_versions_without_polluting_pinned_fks(
        self, auth_client, copy
    ):
        from simulate.selectors import agent_fix as agent_fix_selectors
        from simulate.selectors.harness_scenario_runs import (
            recent_runs_by_scenario,
        )
        from simulate.services.hosted_harness import job_pins

        pair = default_pair(copy)
        assert pair is not None

        for params in (
            {},
            {
                "environment_version_id": str(pair.environment.id),
                "suite_version_id": str(pair.suite.id),
            },
        ):
            plan = auth_client.get(f"{BASE}/{copy.id}/run-plan/", params)
            assert plan.status_code == 200, plan.content
            versions = plan.json()["versions"]
            assert versions["environment"]["id"] == str(pair.environment.id)
            assert versions["suite"]["id"] == str(pair.suite.id)
            assert versions["split"] is None
            assert versions["locked_version"] is None

        run, created = create_selected_harness_run(
            copy,
            scenario_keys=KEYS[:2],
            trials=1,
            idempotency_key="prebuilt-default-versions",
            picks=VersionPicks(
                environment_version_id=str(pair.environment.id),
                suite_version_id=str(pair.suite.id),
            ),
        )
        assert created
        # Prebuilt runs keep pinned FK columns unset so version-pinned selectors
        # (agent_fix, harness_scenario_runs) never treat them as pinned/assembled.
        assert run.environment_version_id is None
        assert run.suite_version_id is None
        assert job_pins(copy, run) is None

        created_versions = created_run(copy, run)["versions"]
        assert created_versions["environment"]["id"] == str(pair.environment.id)
        assert created_versions["suite"]["id"] == str(pair.suite.id)

        labels = run_version_labels([run.test_execution_id])[
            str(run.test_execution_id)
        ]
        assert labels["environment_version"]["id"] == str(pair.environment.id)
        assert labels["suite_version"]["id"] == str(pair.suite.id)

        # Selector safety: harness_scenario_runs does not mark prebuilt runs stale
        # or error when reading them.
        recent = recent_runs_by_scenario(copy, KEYS[:2])
        assert set(recent.keys()) == set(KEYS[:2])
        for entries in recent.values():
            for entry in entries:
                assert entry.stale is False

        # Selector safety: agent_fix still treats unpinned prebuilt runs consistently
        # (source_run.suite_version_id is None).
        blocker = agent_fix_selectors.variations_blocker(run)
        assert blocker is not None
        assert _no_pointers(copy)

    def test_version_reads_answer_for_release_backed_versions(self, auth_client, copy):
        [environment], [suite] = _versions(copy)

        listed = auth_client.get(f"{BASE}/{copy.id}/versions/")
        reads = [
            f"versions/suite/{suite.id}/members/",
            f"versions/suite/{suite.id}/diff/",
            f"versions/environment/{environment.id}/diff/",
            f"versions/environment/{environment.id}/source-changes/",
        ]

        assert listed.status_code == 200, listed.content
        assert [(one["id"], one["is_default"]) for one in listed.json()["suite"]] == [
            (str(suite.id), True)
        ]
        assert [
            (one["id"], one["is_default"]) for one in listed.json()["environment"]
        ] == [(str(environment.id), True)]
        for path in reads:
            response = auth_client.get(f"{BASE}/{copy.id}/{path}")
            assert response.status_code == 200, (path, response.content)
        assert len(auth_client.get(f"{BASE}/{copy.id}/{reads[0]}").json()) == len(KEYS)


class TestSplitRuns:
    def test_reviewed_release_version_ids_run_the_locked_pair(self, auth_client, copy):
        assert _lock(auth_client, copy).status_code == 200
        pair = default_pair(copy)
        run, created = create_selected_harness_run(
            copy,
            scenario_keys=[],
            trials=1,
            idempotency_key="reviewed-release-pair",
            split="test",
            picks=VersionPicks(
                environment_version_id=str(pair.environment.id),
                suite_version_id=str(pair.suite.id),
            ),
        )
        assert created
        assert run.locked_version.suite_version_id == pair.suite.id
        assert (
            run.payload["metadata"]["run_manifest"]["suite"]["digest"]
            == pair.suite.hash
        )
        assert _no_pointers(copy)

    @pytest.mark.parametrize("piece", ["agent", "environment", "suite"])
    def test_mismatched_release_version_ids_are_refused(self, auth_client, copy, piece):
        assert _lock(auth_client, copy).status_code == 200
        with pytest.raises(HostedHarnessError) as refused:
            create_selected_harness_run(
                copy,
                scenario_keys=[],
                trials=1,
                idempotency_key=f"stale-release-{piece}",
                split="test",
                picks=VersionPicks(**{f"{piece}_version_id": str(uuid.uuid4())}),
            )
        assert refused.value.code == "version_not_pickable"
        assert refused.value.details["piece"] == piece

    def test_a_split_run_records_its_lock_and_plays_the_locked_suite(
        self, auth_client, copy
    ):
        assert _lock(auth_client, copy).status_code == 200
        locked = HarnessLockedVersion.no_workspace_objects.get(environment=copy)

        run, created = _split_run(copy, "test")

        assert created
        assert (run.split, run.locked_version_id) == ("test", locked.id)
        assert (run.environment_version_id, run.suite_version_id) == (None, None)
        manifest = run.payload["metadata"]["run_manifest"]
        assert manifest["suite"]["digest"] == locked.suite_version.hash
        label = run_version_labels([run.test_execution_id])[str(run.test_execution_id)]
        assert (label["split"], label["locked_version"]["id"]) == (
            "test",
            str(locked.id),
        )
        assert _no_pointers(copy)

    def test_the_run_plan_and_the_created_run_show_the_split_and_its_lock(
        self, auth_client, copy
    ):
        assert _lock(auth_client, copy).status_code == 200
        locked = HarnessLockedVersion.no_workspace_objects.get(environment=copy)

        plan = auth_client.get(f"{BASE}/{copy.id}/run-plan/", {"split": "test"})
        run, _ = _split_run(copy, "test")

        assert plan.status_code == 200, plan.content
        for versions in (plan.json()["versions"], created_run(copy, run)["versions"]):
            assert versions["split"] == "test"
            assert versions["locked_version"]["id"] == str(locked.id)
            assert versions["suite"] is None

    def test_a_published_change_needs_a_new_lock_and_a_repeat_replays(
        self, auth_client, copy, archives, tmp_path, monkeypatch
    ):
        assert _lock(auth_client, copy).status_code == 200
        first, _ = _split_run(copy, "test", key="repeat")
        dropped = next(key for key, split in _splits(copy).items() if split == "test")

        # The change drops a scenario the repeat's lock runs.
        _publish(
            copy, archives, tmp_path, monkeypatch, [k for k in KEYS if k != dropped]
        )
        with pytest.raises(HostedHarnessError) as refused:
            _split_run(copy, "test")
        repeat, created = _split_run(copy, "test", key="repeat")

        # The new suite release isn't locked, so no split of it runs.
        assert refused.value.code == "split_needs_locked_version"
        assert (repeat.id, created) == (first.id, False)

    def test_a_relock_after_growth_moves_no_locked_scenario(
        self, auth_client, organization, copy, archives
    ):
        assert _lock(auth_client, copy).status_code == 200
        before = _splits(copy)
        assert (
            auth_client.post(
                f"{BASE}/{copy.id}/versions/unlock/",
                {
                    "locked_version_id": str(
                        HarnessLockedVersion.no_workspace_objects.get(
                            environment=copy
                        ).id
                    )
                },
                format="json",
            ).status_code
            == 200
        )
        # A child suite release with 10 custom scenarios, landed as a publish lands it.
        grown = KEYS + [f"c{index}" for index in range(10)]
        parent = HarnessSuiteRelease.no_workspace_objects.get(digest=SUITE)
        child = compositions._suite(
            archives, parent.environment, grown, letter="c", parent=parent
        )
        for number, key in enumerate(grown[20:], start=21):
            HostedHarnessScenario.no_workspace_objects.create(
                job=copy, scenario_key=key, number=number, name=key
            )
        copy.payload["metadata"]["release_composition"]["suite"]["digest"] = (
            child.digest
        )
        copy.save(update_fields=["payload"])
        land_release_pair(copy, parent_suite_digest=SUITE)

        assert _lock(auth_client, copy).status_code == 200
        after = _splits(copy)

        assert {key: after[key] for key in before} == before
        assert len(after) == 30


class TestNotIndexed:
    @pytest.fixture
    def bare(self, copy):
        """A copy an older pod made: no release-backed versions."""
        HarnessSuiteMember.no_workspace_objects.filter(suite_version__job=copy).delete()
        HarnessSuiteVersion.no_workspace_objects.filter(job=copy).delete()
        HarnessEnvironmentVersion.no_workspace_objects.filter(job=copy).delete()
        return copy

    def test_it_is_refused_and_locks_after_the_backfill_runs(self, auth_client, bare):
        preview = _preview(auth_client, bare)
        refused = _lock(auth_client, bare)

        call_command("harness_versions_backfill", "--releases", "--job", str(bare.id))

        assert (preview["can_lock"], preview["refusal"]) == (
            False,
            {"code": "lock_not_ready", "message": NOT_READY},
        )
        assert (preview["environment_version_id"], preview["suite_version_id"]) == (
            None,
            None,
        )
        assert refused.status_code == 409
        assert (refused.json()["error"], refused.json()["message"]) == (
            "lock_not_ready",
            NOT_READY,
        )
        assert _lock(auth_client, bare).status_code == 200
        assert _no_pointers(bare)

    def test_the_backfill_is_idempotent(self, bare):
        first = list(backfill_release_versions([bare.id]))
        again = list(backfill_release_versions([bare.id]))

        assert [one.outcome for one in first] == ["landed"]
        assert [one.outcome for one in again] == ["present"]
        assert [len(one) for one in _versions(bare)] == [1, 1]

    def test_a_named_id_that_is_no_live_copy_is_reported_and_fails_the_command(
        self, bare
    ):
        missing = uuid.uuid4()
        # An environment that was never a copy.
        del bare.payload["metadata"]["release_composition"]
        HostedHarnessJob.no_workspace_objects.filter(id=bare.id).update(
            payload=bare.payload
        )

        results = list(backfill_release_versions([missing, bare.id, missing]))
        with pytest.raises(CommandError, match="2 environment"):
            call_command(
                "harness_versions_backfill",
                "--releases",
                "--job",
                str(missing),
                "--job",
                str(bare.id),
            )

        assert [(one.job_id, one.outcome) for one in results] == [
            (str(missing), "not_found"),
            (str(bare.id), "not_composition"),
        ]
        assert [len(one) for one in _versions(bare)] == [0, 0]

    def test_a_failed_copy_is_not_read_and_an_unnumbered_one_is_left_on_purpose(
        self, bare, organization, workspace, archives
    ):
        failed = compositions._hosted(
            organization,
            workspace,
            compositions._suite(
                archives,
                compositions._environment(organization, letter="g"),
                ["y"],
                letter="d",
            ),
            key="failed",
        )
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version__job=failed
        ).delete()
        HarnessSuiteVersion.no_workspace_objects.filter(job=failed).delete()
        HarnessEnvironmentVersion.no_workspace_objects.filter(job=failed).delete()
        # Its creation failed after the job row was saved: no scenario rows.
        HostedHarnessScenario.no_workspace_objects.filter(job=failed).update(
            deleted=True
        )
        HostedHarnessJob.no_workspace_objects.filter(id=failed.id).update(
            state=HostedHarnessJob.State.FAILED
        )
        # Rows from before scenarios were numbered.
        HostedHarnessScenario.no_workspace_objects.filter(job=bare).update(number=None)

        results = list(backfill_release_versions([bare.id, failed.id]))
        call_command("harness_versions_backfill", "--releases")

        # Named, the failed copy is reported, not read.
        assert [(one.job_id, one.outcome) for one in results] == [
            (str(bare.id), "unnumbered"),
            (str(failed.id), "not_completed"),
        ]
        assert [len(one) for one in _versions(bare)] == [0, 0]

    def test_the_migration_lands_one_pair_per_copy_and_skips_a_malformed_one(
        self, bare, organization, workspace, archives, caplog, monkeypatch
    ):
        from importlib import import_module

        from simulate.services.harness_versioning import release_versions

        migration = import_module("simulate.migrations.0139_release_backed_versions")

        broken = compositions._hosted(
            organization,
            workspace,
            compositions._suite(
                archives,
                compositions._environment(organization, letter="f"),
                ["x"],
                letter="b",
            ),
            key="broken",
        )
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version__job=broken
        ).delete()
        HarnessSuiteVersion.no_workspace_objects.filter(job=broken).delete()
        HarnessEnvironmentVersion.no_workspace_objects.filter(job=broken).delete()
        broken.payload["metadata"]["release_composition"]["suite"] = {}
        broken.save(update_fields=["payload"])
        apps = (
            MigrationExecutor(connection)
            .loader.project_state(("simulate", "0139_release_backed_versions"))
            .apps
        )

        def changed(*args, **kwargs):
            raise AssertionError("the migration called live service code")

        # Its fill is frozen: whatever the live one becomes, the migration lands the same.
        monkeypatch.setattr(release_versions, "land_release_pair", changed)
        monkeypatch.setattr(release_versions, "backfill_release_versions", changed)
        # caplog, not structlog's capture_logs: building the test database ran this
        # migration, which cached its logger before any capture could hook it.
        caplog.clear()
        migration.index_releases(apps, None)
        first = [
            (
                record.levelname,
                "harness_release_versions_index_job_failed" in record.getMessage(),
                "harness_release_versions_index_failed" in record.getMessage(),
                bool(record.exc_info) or "Traceback" in record.getMessage(),
            )
            for record in caplog.records
            if record.name == migration.__name__
        ]
        migration.index_releases(apps, None)

        # A failed copy is an error with its stack in the deploy log, then the summary.
        assert first == [("ERROR", True, False, True), ("ERROR", False, True, False)]
        assert [len(one) for one in _versions(bare)] == [1, 1]
        assert default_pair(bare) is not None
        assert [len(one) for one in _versions(broken)] == [0, 0]
        assert _no_pointers(bare) and _no_pointers(broken)
