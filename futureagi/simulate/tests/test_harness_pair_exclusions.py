"""Per-pair sealed scenario exclusions from ``excluded-scenarios.json``."""

import json
import uuid
from types import SimpleNamespace

import pytest
from django.core.cache import cache

from simulate.models import (
    HarnessAssembledBundle,
    HarnessEnvironmentVersion,
    HarnessLockedVersion,
    HarnessLockedVersionMember,
)
from simulate.services.harness_verify import ensure_held_back, start_verify
from simulate.services.harness_versioning import archives
from simulate.services.harness_versioning.locked_versions import (
    lock_version,
    select_split,
)
from simulate.services.harness_versioning.pair_exclusions import (
    PairExclusion,
    exclusion_warning,
    pair_exclusions,
    parse_excluded_scenarios,
    refuse_excluded_scenarios,
)
from simulate.services.harness_versioning.run_warnings import preview_run, run_warnings
from simulate.services.hosted_harness import (
    HostedHarnessError,
    VersionPicks,
    all_run_keys,
    create_selected_harness_run,
    resolve_run_pins,
)
from simulate.tests.test_harness_locked_versions import (
    _environment,
    _scenarios,
    _suite,
)
from simulate.tests.test_harness_versioning_backfill import _RealisticStorage

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def storage(monkeypatch):
    from tfc.utils import storage_client

    fake = _RealisticStorage()
    monkeypatch.setattr(storage_client, "_client", fake)
    return fake


def _exclusions_payload(*keys: str) -> bytes:
    return json.dumps(
        {
            "scenarios": [
                {
                    "scenario_key": key,
                    "name": f"Scenario {key}",
                    "checks": ["state_check"],
                    "code": "adopted_state_check_unsupported",
                    "message": f"{key} is excluded: code check unsupported",
                }
                for key in keys
            ]
        }
    ).encode("utf-8")


def _put_bundle(
    environment,
    env_version,
    suite_version,
    *,
    excluded_keys: tuple[str, ...] = (),
    path: str = "environment-bundle/excluded-scenarios.json",
    raw_override: bytes | None = None,
    assembly_key: str | None = None,
) -> HarnessAssembledBundle:
    files: dict[str, bytes] = {
        "environment-bundle/manifest.json": b'{"digest": "sha256:abc"}',
    }
    if raw_override is not None:
        files[path] = raw_override
    elif excluded_keys:
        files[path] = _exclusions_payload(*excluded_keys)
    body = archives.pack_archive(files)
    object_key = archives.sealed_key(environment.organization_id, environment.id, body)
    archives.put_archive(object_key, body)
    return HarnessAssembledBundle.no_workspace_objects.create(
        job=environment,
        organization=environment.organization,
        agent_version=environment.agent_version,
        environment_version=env_version,
        suite_version=suite_version,
        assembly_key=assembly_key or f"sha256:{uuid.uuid4().hex}{uuid.uuid4().hex}",
        state=HarnessAssembledBundle.State.READY,
        bundle_digest=f"sha256:{'a' * 64}",
        object_key=object_key,
        sha256=archives.sha256_hex(body),
        size=len(body),
    )


def _second_env_version(environment) -> HarnessEnvironmentVersion:
    return HarnessEnvironmentVersion.no_workspace_objects.create(
        job=environment,
        organization=environment.organization,
        workspace=environment.workspace,
        version_number=2,
        status="active",
        origin="manual",
        hash=f"sha256:{2:064x}",
        archive_object_key="harness-envs/env-2.tar.gz",
        archive_sha256="0" * 64,
        archive_size=1,
        documents=environment.environment_version.documents,
        parent=environment.environment_version,
    )


class TestArchiveAndParsing:
    def test_split_authoring_keeps_excluded_scenarios_in_sealed(self):
        split = archives.split_authoring(
            {
                "contract.json": b"{}",
                "scenarios.json": b"[]",
                "environment-bundle/excluded-scenarios.json": b'{"scenarios": []}',
                "generic-harness/excluded-scenarios.json": b'{"scenarios": []}',
            }
        )
        assert "environment-bundle/excluded-scenarios.json" in split.sealed
        assert "generic-harness/excluded-scenarios.json" in split.sealed
        assert "generic-harness/excluded-scenarios.json" not in split.environment
        assert "generic-harness/excluded-scenarios.json" not in split.suite

    def test_parse_valid_and_empty_records(self):
        parsed = parse_excluded_scenarios(_exclusions_payload("s0", "s2"))
        assert list(parsed) == ["s0", "s2"]
        assert parsed["s0"].code == "adopted_state_check_unsupported"
        assert parsed["s0"].checks == ("state_check",)
        assert parse_excluded_scenarios(b'{"scenarios": []}') == {}

    @pytest.mark.parametrize(
        "raw",
        [
            b"{not json",
            b"[]",
            b'{"scenarios": "bad"}',
            b'{"scenarios": [123]}',
            b'{"scenarios": [{"scenario_key": ""}]}',
            b'{"scenarios": [{"scenario_key": "s0", "checks": "bad"}]}',
        ],
    )
    def test_parse_malformed_record_raises_422(self, raw):
        with pytest.raises(HostedHarnessError) as exc:
            parse_excluded_scenarios(raw)
        assert exc.value.code == "excluded_scenarios_invalid"
        assert exc.value.status_code == 422

    def test_refuse_and_warning_respect_hidden_keys(self):
        exclusions = {
            "s0": PairExclusion(
                scenario_key="s0", code="adopted_state_check_unsupported"
            ),
            "s1": PairExclusion(
                scenario_key="s1", code="adopted_state_check_unsupported"
            ),
        }
        # Hidden keys are ignored so coding agents do not learn exclusion status.
        refuse_excluded_scenarios(["s0"], exclusions, ignore=("s0",))
        with pytest.raises(HostedHarnessError) as exc:
            refuse_excluded_scenarios(["s0", "s1"], exclusions, ignore=("s0",))
        assert exc.value.code == "scenario_excluded"
        assert exc.value.status_code == 422
        assert exc.value.details["scenario_keys"] == ["s1"]

        warn = exclusion_warning(exclusions, hidden=("s0",))
        assert warn is not None
        assert warn["code"] == "scenarios_excluded"
        assert warn["scenario_keys"] == ["s1"]
        assert exclusion_warning(exclusions, hidden=("s0", "s1")) is None


class TestPerPairScoping:
    def test_exclusions_apply_only_to_pinned_pair_with_record(
        self, user, workspace, storage
    ):
        env = _environment(user, workspace, storage, "pair-scope")
        suite = _suite(env, _scenarios(6))
        env_v1 = env.environment_version
        env_v2 = _second_env_version(env)

        _put_bundle(env, env_v1, suite, excluded_keys=("s0", "s1"))
        _put_bundle(env, env_v2, suite, excluded_keys=())

        pair_one = pair_exclusions(env, environment_version=env_v1, suite_version=suite)
        pair_two = pair_exclusions(env, environment_version=env_v2, suite_version=suite)

        assert set(pair_one) == {"s0", "s1"}
        assert pair_two == {}

        # Run all leaves out s0, s1 on (env_v1, suite) and keeps all 6 on env_v2.
        keys_one = all_run_keys(
            env,
            picks=VersionPicks(
                environment_version_id=env_v1.id, suite_version_id=suite.id
            ),
        )
        keys_two = all_run_keys(
            env,
            picks=VersionPicks(
                environment_version_id=env_v2.id, suite_version_id=suite.id
            ),
        )
        assert keys_one == ["s2", "s3", "s4", "s5"]
        assert keys_two == ["s0", "s1", "s2", "s3", "s4", "s5"]

    def test_corrupt_sealed_exclusions_record_fails_closed_with_422(
        self, user, workspace, storage
    ):
        env = _environment(user, workspace, storage, "pair-corrupt")
        suite = _suite(env, _scenarios(4))
        _put_bundle(env, env.environment_version, suite, raw_override=b"{corrupt")

        with pytest.raises(HostedHarnessError) as exc:
            pair_exclusions(
                env, environment_version=env.environment_version, suite_version=suite
            )
        assert exc.value.code == "excluded_scenarios_invalid"
        assert exc.value.status_code == 422


class TestRunsAndWarnings:
    def test_explicit_pick_refused_with_422_and_run_all_warns(
        self, user, workspace, storage
    ):
        env = _environment(user, workspace, storage, "pair-run-422")
        suite = _suite(env, _scenarios(6))
        _put_bundle(env, env.environment_version, suite, excluded_keys=("s0",))

        with pytest.raises(HostedHarnessError) as run_exc:
            create_selected_harness_run(
                env,
                scenario_keys=["s0", "s1"],
                trials=1,
                idempotency_key="explicit-excluded",
            )
        assert run_exc.value.code == "scenario_excluded"
        assert run_exc.value.status_code == 422
        assert run_exc.value.details["scenario_keys"] == ["s0"]

        with pytest.raises(HostedHarnessError) as preview_exc:
            preview_run(env, scenario_keys=["s0"])
        assert preview_exc.value.code == "scenario_excluded"
        assert preview_exc.value.status_code == 422

        pins = resolve_run_pins(env)
        warnings = run_warnings(env, pins)
        excluded_warnings = [w for w in warnings if w["code"] == "scenarios_excluded"]
        assert len(excluded_warnings) == 1
        assert excluded_warnings[0]["scenario_keys"] == ["s0"]

        # Pairs without exclusions emit no scenarios_excluded warning.
        env_v2 = _second_env_version(env)
        _put_bundle(env, env_v2, suite, excluded_keys=())
        pins_v2 = resolve_run_pins(
            env,
            picks=VersionPicks(
                environment_version_id=env_v2.id, suite_version_id=suite.id
            ),
        )
        warnings_v2 = run_warnings(env, pins_v2)
        assert not any(w["code"] == "scenarios_excluded" for w in warnings_v2)


class TestLocksSplitsAndVerify:
    def test_lock_leaves_out_excluded_scenarios_and_unchanged_without_record(
        self, user, workspace, storage
    ):
        env = _environment(user, workspace, storage, "pair-lock")
        suite = _suite(env, _scenarios(16))
        _put_bundle(env, env.environment_version, suite, excluded_keys=("s0", "s1"))

        lock_version(
            env,
            environment_version_id=env.environment_version_id,
            suite_version_id=suite.id,
            user=user,
        )
        locked_version = HarnessLockedVersion.no_workspace_objects.get(
            environment=env,
            environment_version=env.environment_version,
            suite_version=suite,
        )
        member_keys = set(
            HarnessLockedVersionMember.no_workspace_objects.filter(
                locked_version=locked_version
            ).values_list("scenario__scenario_key", flat=True)
        )
        assert "s0" not in member_keys
        assert "s1" not in member_keys
        assert len(member_keys) == 14

    def test_split_run_leaves_out_excluded_and_refuses_explicit_pick_422(
        self, user, workspace, storage
    ):
        env = _environment(user, workspace, storage, "pair-split")
        suite = _suite(env, _scenarios(16))
        # Lock before exclusions exist so every scenario is in the lock's roster.
        lock_version(
            env,
            environment_version_id=env.environment_version_id,
            suite_version_id=suite.id,
            user=user,
        )
        locked_version = HarnessLockedVersion.no_workspace_objects.get(
            environment=env,
            environment_version=env.environment_version,
            suite_version=suite,
        )
        train_keys = sorted(
            HarnessLockedVersionMember.no_workspace_objects.filter(
                locked_version=locked_version, split="train"
            ).values_list("scenario__scenario_key", flat=True)
        )
        target = train_keys[0]
        _put_bundle(env, env.environment_version, suite, excluded_keys=(target,))

        pins = resolve_run_pins(env)
        selection = select_split(env, pins, "train", None)
        assert target not in selection.scenario_keys
        assert set(selection.scenario_keys) == set(train_keys) - {target}

        with pytest.raises(HostedHarnessError) as exc:
            select_split(env, pins, "train", [target])
        assert exc.value.code == "scenario_excluded"
        assert exc.value.status_code == 422

    def test_verify_leaves_out_excluded_scenarios(
        self, user, workspace, storage, monkeypatch
    ):
        env = _environment(user, workspace, storage, "pair-verify")
        suite = _suite(env, _scenarios(9))
        # Pick held-back cases first, then exclude one of them for the sealed pair.
        initial = ensure_held_back(env)
        assert initial is not None
        assert len(initial.scenario_keys) >= 2
        excluded_key = initial.scenario_keys[0]
        _put_bundle(env, env.environment_version, suite, excluded_keys=(excluded_key,))

        captured: dict[str, list[str]] = {}

        def fake_create_run(environment, *, scenario_keys, **kwargs):
            captured["scenario_keys"] = list(scenario_keys)
            return SimpleNamespace(
                id=uuid.uuid4(),
                payload={"metadata": {}, "retry": {}},
                save=lambda **kw: None,
            ), False

        monkeypatch.setattr(
            "simulate.services.harness_verify.require_harness_call_usage",
            lambda *args, **kwargs: None,
        )
        monkeypatch.setattr(
            "simulate.services.harness_verify.create_selected_harness_run",
            fake_create_run,
        )

        start_verify(env, agent_version_id=env.agent_version_id, trials=1)
        assert excluded_key not in captured["scenario_keys"]
        assert set(captured["scenario_keys"]) == set(initial.scenario_keys) - {
            excluded_key
        }
