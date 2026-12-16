"""An environment started from a ready one, locked on the ready release's own split: the same
for every organization, through the release-backed versions every such environment has."""

import json
import uuid

import pytest
from django.db import transaction

from accounts.models import Organization
from accounts.models.workspace import Workspace
from simulate.models import (
    HarnessEnvironmentRelease,
    HarnessLockedVersion,
    HarnessSuiteRelease,
    HarnessSuiteVersion,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.services import harness_releases as releases
from simulate.services.agent_fix_runs import locked_test_keys
from simulate.services.harness_versioning.locked_versions import (
    lock_version,
    locked_version_members,
    run_locked_version,
)
from simulate.services.harness_versioning.ready_splits import (
    release_splits,
    suite_splits,
)
from simulate.services.harness_versioning.release_versions import land_release_pair
from simulate.services.harness_versioning.versions import default_pair
from simulate.services.hosted_harness import (
    HostedHarnessError,
    VersionPicks,
    create_selected_harness_run,
)
from simulate.services.run_compare import comparability, run_versions
from simulate.tests.test_harness_compositions import _hosted, _personas, _sha, _targz

pytestmark = pytest.mark.django_db

BASE = "/simulate/api/harness-environments"
GOAL = "resolved"
USE_CASES = ("refunds", "orders", "billing")


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True


@pytest.fixture
def archives(monkeypatch):
    stored = {}
    monkeypatch.setattr(releases, "_download", stored.__getitem__)
    monkeypatch.setattr(releases, "_upload", stored.__setitem__)
    return stored


def _keys(count, prefix="s"):
    return [f"{prefix}{index:02d}" for index in range(count)]


def _scenario(key, *, scorable=True):
    return {
        "name": key,
        "use_case": USE_CASES[int(key[-2:]) % len(USE_CASES)],
        "sub_goals": [GOAL] if scorable else ["not-in-the-catalogue"],
    }


def _files(keys, *, splits=None, unscored=()):
    files = {
        f"scenarios/{key}/scenario.json": json.dumps(
            _scenario(key, scorable=key not in unscored)
        ).encode()
        for key in keys
    }
    files["sub_goals.json"] = json.dumps({"sub_goals": [{"name": GOAL}]}).encode()
    files["proofs.json"] = json.dumps(
        {
            "runtime": {
                "engine": "postgres",
                "scenarios": {key: {"holds": True} for key in keys},
            }
        }
    ).encode()
    if splits is not None:
        files["splits.json"] = json.dumps(
            {"rule": "futureagi.split.v1", "splits": splits}
        ).encode()
    return files


def _entries(keys, origin="base"):
    return [{"key": key, "path": f"scenarios/{key}", "origin": origin} for key in keys]


def _system_environment(**fields):
    with releases._owned_by(None):
        return HarnessEnvironmentRelease.no_workspace_objects.create(
            organization=None, policy={}, **{"tools": [], "manifest": {}, **fields}
        )


@pytest.fixture
def ready(archives):
    """A ready environment: a system release of 30 scenarios, sealed before ALK wrote
    `splits.json`."""
    environment = _system_environment(
        digest=_sha("e"),
        name="retail",
        object_key="releases/ready-env",
        tools=[{"name": "get_order", "description": "", "parameters": {}}],
        manifest={"metadata": {"catalogue": {"title": "Retail returns"}}},
    )
    return _suite(archives, environment, _keys(30), letter="a", organization=None)


def _suite(
    archives,
    environment,
    keys,
    *,
    letter,
    organization,
    parent=None,
    template=None,
    **files,
):
    object_key = f"releases/suite-{letter}"
    archives[object_key] = _targz(_files(keys, **files))
    base = (
        {entry["key"] for entry in (parent or template).manifest["scenarios"]}
        if parent or template
        else set(keys)
    )
    entries = [
        {**entry, "origin": "base" if entry["key"] in base else "custom"}
        for entry in _entries(keys)
    ]
    manifest = {"name": "retail_base", "scenarios": entries}
    if template is not None:
        # A Customize copy is a root of its own that names the suite it was made from.
        manifest["metadata"] = {"template_suite": template.digest}
    # As registration writes them: a system release stays nobody's.
    with releases._owned_by(organization):
        return HarnessSuiteRelease.no_workspace_objects.create(
            organization=organization,
            digest=_sha(letter),
            name="retail_base",
            environment=environment,
            parent=parent,
            object_key=object_key,
            manifest=manifest,
            personas=_personas(keys),
        )


@pytest.fixture
def other(user):
    """A second organization with its own workspace."""
    organization = Organization.objects.create(name="Other Organization")
    workspace = Workspace.no_workspace_objects.create(
        name="Other",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    return organization, workspace


def _pair(environment):
    """The release-backed pair a lock of the environment freezes."""
    pair = default_pair(environment)
    assert pair is not None
    return pair


def _lock(environment):
    environment.refresh_from_db()
    pair = _pair(environment)
    return lock_version(
        environment,
        environment_version_id=pair.environment.id,
        suite_version_id=pair.suite.id,
    )


def _open_lock(environment):
    return HarnessLockedVersion.no_workspace_objects.get(
        environment=environment, unlocked_at__isnull=True
    )


def _roster(environment):
    """The environment's open lock's roster, scenario key to split."""
    keys = dict(
        HostedHarnessScenario.all_objects.filter(job=environment).values_list(
            "id", "scenario_key"
        )
    )
    return {
        keys[scenario_id]: split
        for scenario_id, split in locked_version_members(
            _open_lock(environment).id
        ).items()
    }


def _tests(roster):
    return {key for key, split in roster.items() if split == "test"}


def _with_unscorable(environment, *keys):
    payload = environment.payload
    payload["metadata"]["release_composition"]["alignment"] = {
        "unscorable": [{"scenario_key": key, "reason": "unbound"} for key in keys]
    }
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        payload=payload
    )
    environment.refresh_from_db()
    return environment


def _run_suite(environment, suite):
    """Make ``suite`` the release the environment runs, as a chat edit's publish does,
    with the scenario rows it indexes."""
    payload = environment.payload
    parent = payload["metadata"]["release_composition"]["suite"]["digest"]
    payload["metadata"]["release_composition"]["suite"] = {
        "digest": suite.digest,
        "name": suite.name,
        "object_key": suite.object_key,
    }
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        payload=payload
    )
    for key in [entry["key"] for entry in suite.manifest["scenarios"]]:
        HostedHarnessScenario.no_workspace_objects.get_or_create(
            job=environment,
            scenario_key=key,
            defaults={"number": HostedHarnessScenario.all_objects.count() + 1},
        )
    environment.refresh_from_db()
    with transaction.atomic():
        land_release_pair(environment, parent_suite_digest=parent)
    return environment


def _split_run(environment, split, keys=None, **options):
    run, _ = create_selected_harness_run(
        environment,
        scenario_keys=keys,
        trials=1,
        idempotency_key=f"split-{uuid.uuid4()}",
        split=split,
        **options,
    )
    return run


def _ran(run):
    return set(
        HostedHarnessScenario.all_objects.filter(
            id__in=run.scenario_executions.values_list("source_scenario_id", flat=True)
        ).values_list("scenario_key", flat=True)
    )


class TestARunOfTheRelease:
    def test_the_run_dialog_lists_the_bound_agent_as_its_default(
        self, auth_client, organization, workspace, ready
    ):
        environment = _hosted(organization, workspace, ready)
        environment.refresh_from_db()
        assert environment.agent_version_id is None
        bound = environment.run_test.agent_version_id

        response = auth_client.get(f"{BASE}/{environment.id}/versions/")

        assert response.status_code == 200
        versions = response.json()["agent"]
        assert [v["id"] for v in versions if v["is_default"]] == [str(bound)]
        assert [v["id"] for v in versions if v["pickable"]] == [str(bound)]
        environment.refresh_from_db()
        assert environment.agent_version_id is None

    def test_a_run_with_the_dialogs_picks_of_the_defaults_plays_the_release(
        self, organization, workspace, ready
    ):
        # The run dialog sends back every default it shows: the release-backed pair and
        # the agent version the release is bound to.
        environment = _hosted(organization, workspace, ready)
        environment.refresh_from_db()
        pair = _pair(environment)
        picks = VersionPicks(
            agent_version_id=environment.run_test.agent_version_id,
            environment_version_id=pair.environment.id,
            suite_version_id=pair.suite.id,
        )

        run, _ = create_selected_harness_run(
            environment,
            scenario_keys=_keys(3),
            trials=1,
            idempotency_key="picked",
            picks=picks,
        )

        # Nothing assembled or pinned: the run plays the sealed release, as before.
        metadata = run.payload["metadata"]
        assert metadata["run_manifest"]["suite"] == {"digest": ready.digest}
        assert "version_pins" not in metadata and run.assembled_bundle_id is None

    def test_another_version_cant_be_picked(self, organization, workspace, ready):
        environment = _hosted(organization, workspace, ready)
        environment.refresh_from_db()

        with pytest.raises(HostedHarnessError) as refused:
            create_selected_harness_run(
                environment,
                scenario_keys=_keys(1),
                trials=1,
                idempotency_key="other",
                picks=VersionPicks(suite_version_id=uuid.uuid4()),
            )

        assert refused.value.code == "version_not_pickable"

    def test_readiness_does_not_apply_to_a_release(
        self, auth_client, organization, workspace, ready
    ):
        environment = _hosted(organization, workspace, ready)

        response = auth_client.get(f"{BASE}/{environment.id}/capabilities/")

        assert response.status_code == 404
        assert response.json()["error"] == "readiness_not_applicable"


class TestTheReadySplit:
    def test_a_legacy_lock_keeps_its_split_without_claiming_comparability(
        self, auth_client, organization, workspace, ready, monkeypatch
    ):
        from simulate.services.harness_versioning import locked_versions

        environment = _hosted(organization, workspace, ready)
        # Before shared splits, #5143 planned each environment's own split.
        with monkeypatch.context() as legacy:
            legacy.setattr(locked_versions, "ready_line", lambda job: None)
            _lock(environment)
        old_roster = _roster(environment)
        declared = dict(old_roster)
        trained = next(key for key, split in declared.items() if split == "train")
        tested = next(key for key, split in declared.items() if split == "test")
        declared[trained], declared[tested] = "test", "train"
        HarnessSuiteRelease._base_manager.filter(id=ready.id).update(splits=declared)
        response = auth_client.post(
            f"{BASE}/{environment.id}/versions/unlock/",
            {"locked_version_id": str(_open_lock(environment).id)},
            format="json",
        )
        assert response.status_code == 200, response.content

        preview = auth_client.get(
            f"{BASE}/{environment.id}/versions/lock-preview/"
        ).json()
        assert preview["can_lock"] is True
        assert preview["comparable_with_ready"] is False
        _lock(environment)

        assert _roster(environment) == old_roster
        assert _open_lock(environment).comparable_with_ready is False

    def test_two_organizations_lock_the_same_test_set(
        self, organization, workspace, other, ready
    ):
        mine = _hosted(organization, workspace, ready, key="mine")
        theirs = _hosted(*other, ready, key="theirs")

        _lock(mine)
        _lock(theirs)

        assert _roster(mine) == _roster(theirs)
        assert len(_roster(mine)) == 30
        # The rule's target for 30 scenarios: 30% of them.
        assert len(_tests(_roster(mine))) == 9
        assert _open_lock(mine).ready_release_id == ready.id
        assert _open_lock(mine).comparable_with_ready is True

    def test_without_splits_json_the_split_is_the_rule_alk_would_seal(self, ready):
        expected = suite_splits(
            "retail_base",
            ready.manifest,
            lambda path: _files(_keys(30)).get(path),
        )

        assert release_splits(ready) == expected
        # Kept on the release's row: every later lock reads the same split.
        ready.refresh_from_db()
        assert ready.splits == expected

    def test_a_kept_split_never_moves(self, organization, workspace, ready):
        kept = dict.fromkeys(_keys(30), "train")
        kept.update(dict.fromkeys(_keys(30)[:5], "test"))
        HarnessSuiteRelease.no_workspace_objects.filter(id=ready.id).update(splits=kept)

        environment = _hosted(organization, workspace, ready)
        _lock(environment)

        assert _tests(_roster(environment)) == set(_keys(30)[:5])

    def test_the_declared_splits_json_is_the_split(
        self, organization, workspace, archives
    ):
        environment = _system_environment(
            digest=_sha("f"), name="clinic", object_key="releases/clinic-env"
        )
        declared = dict.fromkeys(_keys(20), "train")
        declared.update(dict.fromkeys(_keys(20)[-6:], "test"))
        suite = _suite(
            archives,
            environment,
            _keys(20),
            letter="b",
            organization=None,
            splits=declared,
        )

        composed = _hosted(organization, workspace, suite)
        _lock(composed)

        assert _roster(composed) == declared

    def test_unscored_ready_scenarios_get_no_split(
        self, organization, workspace, archives
    ):
        environment = _system_environment(
            digest=_sha("f"), name="clinic", object_key="releases/clinic-env"
        )
        suite = _suite(
            archives,
            environment,
            _keys(22),
            letter="b",
            organization=None,
            unscored=_keys(22)[:2],
        )

        composed = _hosted(organization, workspace, suite)
        _lock(composed)

        assert set(_roster(composed)) == set(_keys(22)[2:])


class TestCopiesAndEdits:
    def test_a_customize_copy_keeps_the_ready_split_and_is_a_new_line(
        self, auth_client, organization, workspace, other, ready, archives
    ):
        copy = _suite(
            archives,
            ready.environment,
            [*_keys(30), *_keys(4, prefix="mine")],
            letter="c",
            organization=organization,
            template=ready,
        )
        customized = _hosted(organization, workspace, copy, key="copy")
        plain = _hosted(*other, ready, key="plain")

        preview = auth_client.get(
            f"{BASE}/{customized.id}/versions/lock-preview/"
        ).json()
        _lock(customized)
        _lock(plain)

        roster = _roster(customized)
        assert {key: roster[key] for key in _keys(4, prefix="mine")} == dict.fromkeys(
            _keys(4, prefix="mine"), "train"
        )
        # The ready scenarios keep the ready split.
        assert {key: roster[key] for key in _keys(30)} == _roster(plain)
        # Its own comparison line: never comparable with the ready release's scores.
        assert preview["ready_release"] == {
            "id": str(ready.id),
            "name": "Retail returns",
            "train": 21,
            "test": 9,
        }
        assert preview["comparable_with_ready"] is False
        listed = auth_client.get(f"{BASE}/{customized.id}/versions/").json()
        [item] = listed["locked_versions"]
        assert (item["ready_release"]["id"], item["comparable_with_ready"]) == (
            str(ready.id),
            False,
        )

    def test_scenarios_the_agent_cannot_be_scored_on_move_nothing(
        self, organization, workspace, other, ready
    ):
        plain = _hosted(*other, ready, key="plain")
        _lock(plain)
        tested = sorted(_tests(_roster(plain)))
        trained = sorted(set(_roster(plain)) - set(tested))
        unbound = [tested[0], trained[0]]
        mine = _with_unscorable(
            _hosted(organization, workspace, ready, key="mine"), *unbound
        )

        _lock(mine)

        roster = _roster(mine)
        assert set(unbound).isdisjoint(roster)
        assert roster == {
            key: split for key, split in _roster(plain).items() if key not in unbound
        }

    def test_too_few_scorable_test_scenarios_refuse_with_the_reason(
        self, auth_client, organization, workspace, ready
    ):
        environment = _hosted(organization, workspace, ready)
        tested = sorted(
            key for key, split in release_splits(ready).items() if split == "test"
        )
        environment = _with_unscorable(environment, *tested[:6])

        preview = auth_client.get(
            f"{BASE}/{environment.id}/versions/lock-preview/"
        ).json()

        assert preview["can_lock"] is False
        assert preview["refusal"]["code"] == "lock_too_few_ready_test"
        assert preview["refusal"]["message"].startswith(
            "Only 3 of the ready environment's test scenarios can be scored"
        )
        with pytest.raises(HostedHarnessError):
            _lock(environment)
        assert not HarnessLockedVersion.no_workspace_objects.exists()

    def test_a_chat_edit_makes_a_new_suite_version_the_old_lock_does_not_cover(
        self, auth_client, organization, workspace, ready, archives
    ):
        environment = _hosted(organization, workspace, ready)
        _lock(environment)
        first = _pair(environment).suite.id
        edited = _suite(
            archives,
            ready.environment,
            [*_keys(30), "mine00"],
            letter="d",
            organization=organization,
            parent=ready,
        )

        environment = _run_suite(environment, edited)

        new = HarnessSuiteVersion.no_workspace_objects.get(
            id=_pair(environment).suite.id
        )
        assert (new.version_number, new.parent_id, new.hash) == (
            2,
            first,
            edited.digest,
        )
        preview = auth_client.get(
            f"{BASE}/{environment.id}/versions/lock-preview/"
        ).json()
        # The old lock covers the old suite version only: the new one is unlocked.
        assert (preview["can_lock"], preview["suite_version_id"]) == (
            True,
            str(new.id),
        )
        assert preview["comparable_with_ready"] is False
        with pytest.raises(HostedHarnessError) as refused:
            _split_run(environment, "test")
        assert refused.value.code == "split_needs_locked_version"
        listed = auth_client.get(f"{BASE}/{environment.id}/versions/").json()
        older = next(one for one in listed["suite"] if one["id"] == str(first))
        # Its runs play the current release: an older version is history, not a pick.
        assert (older["is_default"], older["pickable"]) == (False, False)


class TestTheLockApi:
    def test_the_card_previews_locks_and_unlocks_through_the_usual_api(
        self, auth_client, organization, workspace, ready
    ):
        environment = _hosted(organization, workspace, ready)
        environment.refresh_from_db()

        preview = auth_client.get(
            f"{BASE}/{environment.id}/versions/lock-preview/"
        ).json()
        locked = auth_client.post(
            f"{BASE}/{environment.id}/versions/lock/",
            {
                "environment_version_id": preview["environment_version_id"],
                "suite_version_id": preview["suite_version_id"],
            },
            format="json",
        )

        pair = _pair(environment)
        assert preview["environment_version_id"] == str(pair.environment.id)
        assert preview["suite_version_id"] == str(pair.suite.id)
        assert (preview["can_lock"], preview["proved"]) == (True, True)
        assert (preview["train"], preview["test"]) == (21, 9)
        assert preview["comparable_with_ready"] is True
        assert locked.status_code == 200, locked.content
        [item] = locked.json()["locked_versions"]
        # The run dialog finds the lock by the default pair the versions list names.
        assert (item["environment_version_id"], item["suite_version_id"]) == (
            preview["environment_version_id"],
            preview["suite_version_id"],
        )
        assert (item["train"], item["test"]) == (21, 9)
        assert (item["ready_release"]["name"], item["comparable_with_ready"]) == (
            "Retail returns",
            True,
        )
        again = auth_client.get(f"{BASE}/{environment.id}/versions/lock-preview/")
        assert again.json()["refusal"]["code"] == "version_already_locked"

        unlocked = auth_client.post(
            f"{BASE}/{environment.id}/versions/unlock/",
            {"locked_version_id": item["id"]},
            format="json",
        )
        assert unlocked.status_code == 200, unlocked.content
        assert unlocked.json()["locked_versions"][0]["unlocked_at"] is not None

    def test_a_pair_that_moved_on_is_a_conflict(
        self, auth_client, organization, workspace, ready
    ):
        environment = _hosted(organization, workspace, ready)
        environment.refresh_from_db()

        response = auth_client.post(
            f"{BASE}/{environment.id}/versions/lock/",
            {
                "environment_version_id": str(_pair(environment).environment.id),
                "suite_version_id": str(uuid.uuid4()),
            },
            format="json",
        )

        assert response.status_code == 409
        assert response.json()["error"] == "version_conflict"
        assert not HarnessLockedVersion.no_workspace_objects.exists()


class TestAdaptedRunPlan:
    @pytest.mark.parametrize("trials", [1, 3])
    def test_adapted_run_plan_counts_only_the_cases_that_can_run(
        self, auth_client, organization, workspace, ready, archives, trials, mocker
    ):
        from simulate.selectors.run_cost import estimate_run

        estimate = mocker.patch(
            "simulate.selectors.run_cost.estimate_run", wraps=estimate_run
        )
        suite = _suite(
            archives, ready.environment, _keys(100), letter="b", organization=None
        )
        environment = _with_unscorable(
            _hosted(organization, workspace, suite), *_keys(100)[2:]
        )
        response = auth_client.get(
            f"{BASE}/{environment.id}/run-plan/", {"trials": trials}
        )
        assert response.status_code == 200
        plan = response.json()
        assert plan["calls"] == 2 * trials
        assert plan["held_back"] == 98
        assert plan["selection"]["running"] == 2
        assert plan["selection"]["held_back"]["keys"] == _keys(100)[2:]
        assert plan["selection"]["held_back"]["reason_by_key"]["s02"] == "unbound"
        assert plan["scenario_keys"] == ["s00", "s01"]
        assert plan["runnable"] is True
        assert estimate.call_args.kwargs["calls"] == 2 * trials
        run, _ = create_selected_harness_run(
            environment,
            scenario_keys=plan["scenario_keys"],
            trials=trials,
            idempotency_key=f"preview-{trials}",
        )
        assert _ran(run) == set(plan["scenario_keys"])
        assert run.scenario_executions.count() == plan["calls"]

    @pytest.mark.parametrize(
        "query,expected,held",
        [
            ({"scenario_keys": ["s00", "s02"]}, ["s00"], ["s02"]),
            ({"scenario_keys": ["s02"]}, [], ["s02"]),
            ({"scenario_keys": ["s00", "s01"]}, ["s00", "s01"], []),
            ({"exclude_scenario_keys": ["s00", "s02"]}, ["s01"], _keys(30)[3:]),
        ],
    )
    def test_adapted_preview_holds_only_selected_unscorable_cases(
        self, auth_client, organization, workspace, ready, query, expected, held
    ):
        environment = _with_unscorable(
            _hosted(organization, workspace, ready), *_keys(30)[2:]
        )
        response = auth_client.get(
            f"{BASE}/{environment.id}/run-plan/",
            {name: ",".join(keys) for name, keys in query.items()},
        )
        assert response.status_code == 200
        plan = response.json()
        assert plan["scenario_keys"] == expected
        assert plan["calls"] == len(expected)
        assert plan["held_back"] == len(held)
        assert plan["selection"]["held_back"]["keys"] == held
        assert plan["runnable"] == bool(expected)
        assert plan["blocked_code"] == (None if expected else "all_cases_blocked")

    def test_adapted_preview_does_not_disclose_hidden_exclusions(
        self, organization, workspace, ready
    ):
        from simulate.services.harness_versioning.run_warnings import preview_run

        environment = _with_unscorable(
            _hosted(organization, workspace, ready), "s01", "s02"
        )
        plan = preview_run(environment, hidden=("s01",))
        assert "s01" not in json.dumps(plan)
        assert plan["held_back"] == 1
        assert plan["selection"]["requested"] == 29
        assert plan["selection"]["running"] == 28


class TestRunsOfASplit:
    def test_a_split_run_needs_the_lock(self, organization, workspace, ready):
        environment = _hosted(organization, workspace, ready)

        with pytest.raises(HostedHarnessError) as refused:
            _split_run(environment, "test")

        assert refused.value.code == "split_needs_locked_version"

    def test_the_run_plan_of_the_test_split_names_the_ready_test_cases(
        self, auth_client, organization, workspace, ready
    ):
        environment = _with_unscorable(
            _hosted(organization, workspace, ready), *_keys(1)
        )
        _lock(environment)

        plan = auth_client.get(
            f"{BASE}/{environment.id}/run-plan/", {"split": "test"}
        ).json()

        expected = {
            key
            for key, split in release_splits(ready).items()
            if split == "test" and key != "s00"
        }
        assert set(plan["scenario_keys"]) == expected
        assert plan["versions"]["split"] == "test"
        assert plan["versions"]["locked_version"]["id"] == str(
            _open_lock(environment).id
        )

    def test_train_and_test_runs_run_the_ready_split(
        self, organization, workspace, ready
    ):
        environment = _hosted(organization, workspace, ready)
        _lock(environment)
        roster = _roster(environment)

        test = _split_run(environment, "test")
        train = _split_run(environment, "train")

        assert {"test": _ran(test), "train": _ran(train)} == {
            "test": _tests(roster),
            "train": set(roster) - _tests(roster),
        }
        lock = _open_lock(environment)
        for run, split in ((test, "test"), (train, "train")):
            assert (run.split, run.locked_version_id) == (split, lock.id)
            # Still the sealed release: only its split's scenarios are selected.
            manifest = run.payload["metadata"]["run_manifest"]
            assert manifest["suite"] == {"digest": ready.digest}
            assert set(manifest["selection"]["scenario_keys"]) == _ran(run)

    def test_a_train_run_refuses_a_test_scenario(self, organization, workspace, ready):
        environment = _hosted(organization, workspace, ready)
        _lock(environment)
        tested = sorted(_tests(_roster(environment)))

        with pytest.raises(HostedHarnessError) as refused:
            _split_run(environment, "train", [tested[0]])

        assert refused.value.code == "split_scenario_outside"

    def test_runs_compare_only_on_the_same_split(self, organization, workspace, ready):
        environment = _hosted(organization, workspace, ready)
        _lock(environment)
        first, second = _split_run(environment, "test"), _split_run(environment, "test")
        train = _split_run(environment, "train")

        versions = run_versions(
            [run.test_execution_id for run in (first, second, train)]
        )
        one, two, three = (
            versions[str(run.test_execution_id)] for run in (first, second, train)
        )

        assert (one["split"], one["locked_version"]["label"]) == (
            "test",
            _open_lock(environment).label,
        )
        assert comparability(one, two) == {"comparable": True, "reasons": []}
        assert comparability(one, three) == {
            "comparable": False,
            "reasons": ["different_split"],
        }


class TestHeldBackCases:
    def test_a_split_run_holds_back_the_ready_test_split(
        self, organization, workspace, ready
    ):
        environment = _hosted(organization, workspace, ready)
        _lock(environment)

        train = _split_run(environment, "train")

        # What an Epoch from the run keeps out of what it learns from.
        assert locked_test_keys(train) == _tests(_roster(environment))
        assert run_locked_version(train).splits == _roster(environment)
