"""Catalogue locks are verified publications, shared splits and private-copy boundaries."""

import json

import pytest

from simulate.models import HarnessLockedVersion, HarnessReleaseLock, HarnessTaskSplit
from simulate.services import harness_releases as releases
from simulate.services.harness_release_locks import lock_release
from simulate.services.harness_versioning.release_versions import land_release_pair
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests import test_harness_compositions as compositions
from simulate.tests.test_ready_environments import _seal

pytestmark = pytest.mark.django_db


@pytest.fixture
def archives(monkeypatch):
    store = {}
    monkeypatch.setattr(releases, "_upload", store.__setitem__)
    monkeypatch.setattr(releases, "_download", store.__getitem__)
    return store


@pytest.fixture
def package(tmp_path, archives):
    def create(
        keys=None,
        mutate=None,
        organization=None,
        splits=None,
        template=None,
        split_document=None,
    ):
        keys = keys if keys is not None else [f"s{i}" for i in range(20)]
        root = tmp_path / str(len(list(tmp_path.iterdir())))
        env = root / "environment"
        env.mkdir(parents=True)
        (env / "tools.json").write_text("[]")
        (env / "policy.json").write_text("{}")
        manifest = _seal(
            env,
            "release.json",
            {"schema_version": releases.ENVIRONMENT_RELEASE_SCHEMA, "name": "retail"},
        )
        suite = root / "suite"
        suite.mkdir()
        for key in keys:
            folder = suite / "scenarios" / key
            folder.mkdir(parents=True)
            (folder / "scenario.json").write_text(
                json.dumps(
                    {"name": key, "use_case": "returns", "sub_goals": ["resolved"]}
                )
            )
        (suite / "sub_goals.json").write_text(
            json.dumps({"sub_goals": [{"name": "resolved"}]})
        )
        if split_document is not None or splits is not None:
            (suite / "splits.json").write_text(
                json.dumps(
                    split_document if split_document is not None else {"splits": splits}
                )
            )
        proof = {
            "environment": manifest["digest"],
            "policy_profile": {},
            "runtime": {
                "engine": "postgres",
                "scenarios": {
                    key: {
                        "holds": True,
                        "ready": True,
                        "failed": [],
                        "faults": [],
                        "weak": [],
                    }
                    for key in keys
                },
            },
            "scenarios": {
                key: {
                    "holds": True,
                    "assumed": [],
                    "broken": [],
                    "refused": [],
                    "weak": [],
                    "judged_only": False,
                    "gates": {"ready": True, "solvable": True, "not_vacuous": True},
                }
                for key in keys
            },
        }
        if mutate:
            mutate(proof)
        (suite / "proofs.json").write_text(json.dumps(proof))
        (suite / "provision.json").write_text(
            json.dumps({"personas": compositions._personas(keys)})
        )
        _seal(
            suite,
            "suite.json",
            {
                "schema_version": releases.SUITE_RELEASE_SCHEMA,
                "name": "retail_base",
                "environment": {"digest": manifest["digest"]},
                "policy_profile": {},
                **(
                    {"metadata": {"template_suite": template.digest}}
                    if template
                    else {}
                ),
                "scenarios": [
                    {"key": key, "path": f"scenarios/{key}", "origin": "base"}
                    for key in keys
                ],
            },
        )
        return releases.register_release(env, suite, organization=organization)

    return create


def test_lock_is_verified_idempotent_and_does_not_expose_hidden_content(
    package, organization
):
    environment, suite = package()
    lock = lock_release(suite)
    assert lock_release(suite).id == lock.id
    assert HarnessReleaseLock.objects.count() == 1
    assert lock.document["train"] + lock.document["test"] == 20
    assert lock.document["test"] >= 4
    assert lock.document["environment"] == environment.digest
    assert lock.document["scorer"]["suite"] == suite.digest
    row = releases.list_releases(organization, releases.ANY_WORKSPACE)[0]["suites"][0]
    assert row["lock"]["digest"] == lock.digest
    assert row["lock"]["rl_access"] is False
    assert "splits" not in row["lock"]
    assert "proof" not in row["lock"]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p["scenarios"]["s0"].update(assumed=["lookup"]),
        lambda p: p["scenarios"]["s0"]["gates"].update(not_vacuous=False),
        lambda p: p["runtime"]["scenarios"]["s0"].update(weak=["no-op"]),
        lambda p: p["runtime"]["scenarios"]["s0"].update(ready=False),
        lambda p: p.update(environment="sha256:" + "0" * 64),
        lambda p: p.update(policy_profile={"parameters": {"threshold": 500}}),
        lambda p: p["scenarios"].pop("s0"),
    ],
)
def test_incomplete_or_mismatched_proofs_never_get_a_lock(package, mutate):
    _, suite = package(mutate=mutate)
    with pytest.raises(HostedHarnessError, match="proof"):
        lock_release(suite)
    assert not HarnessReleaseLock.objects.exists()


def test_tampered_archive_is_refused(package, archives):
    _, suite = package()
    files = releases.archive_files(archives[suite.object_key])
    files["scenarios/s0/scenario.json"] = b'{"name":"tampered"}'
    archives[suite.object_key] = compositions._targz(files)
    with pytest.raises(HostedHarnessError):
        lock_release(suite)
    assert not HarnessReleaseLock.objects.exists()


def test_too_few_tasks_is_not_published(package):
    _, suite = package(keys=["s0", "s1"])
    with pytest.raises(HostedHarnessError, match="test tasks"):
        lock_release(suite)


def test_private_customization_stays_unlocked(package, organization):
    _, source = package()
    lock_release(source)
    _, copy = package(organization=organization)
    with pytest.raises(HostedHarnessError, match="private copy"):
        lock_release(copy)
    rows = releases.list_releases(organization, releases.ANY_WORKSPACE)
    assert (
        len(rows) == 1
    )  # identical published content is deduplicated by the catalogue
    assert not HarnessReleaseLock.objects.filter(suite=copy).exists()


def test_later_releases_keep_existing_splits_even_after_removal(package):
    _, first = package()
    before = lock_release(first).document["splits"]
    _, larger = package(keys=[f"s{i}" for i in range(40)])
    after = lock_release(larger).document["splits"]
    assert all(after[key] == split for key, split in before.items())
    _, smaller = package(keys=[f"s{i}" for i in range(1, 40)])
    lock_release(smaller)
    _, restored = package(keys=[f"s{i}" for i in range(41)])
    assert lock_release(restored).document["splits"]["s0"] == before["s0"]


def test_unchanged_adoption_inherits_source_lock_and_unlock_is_not_reversed(
    package, organization, workspace, settings
):
    settings.HARNESS_VERSIONING_ENABLED = True
    _, suite = package()
    source = lock_release(suite)
    job = compositions._hosted(organization, workspace, suite)
    lock = HarnessLockedVersion.objects.get(environment=job)
    assert lock.source_release_lock_id == source.id
    assert (
        dict(
            HarnessTaskSplit.objects.filter(scenario__job=job).values_list(
                "scenario__scenario_key", "split"
            )
        )
        == source.document["splits"]
    )
    from django.utils import timezone

    lock.unlocked_at = timezone.now()
    lock.save(update_fields=["unlocked_at"])
    land_release_pair(job)
    assert HarnessLockedVersion.objects.filter(environment=job).count() == 1
    lock.refresh_from_db()
    assert lock.unlocked_at is not None


def test_expected_permission_refusal_is_a_valid_passing_reference(package):
    _, suite = package(
        mutate=lambda proof: proof["scenarios"]["s0"].update(
            refused=["verify_order_owner: permission_denied: identity does not match"]
        )
    )

    assert (
        lock_release(suite).document["train"] + lock_release(suite).document["test"]
        == 20
    )


def test_publication_preserves_declared_assignments(package):
    declared = {f"s{i}": "test" if i < 4 else "train" for i in range(20)}
    _, suite = package(splits=declared)
    assert lock_release(suite).document["splits"] == declared


def test_publication_preserves_an_existing_unpublished_workspace_baseline(package):
    from simulate.services.harness_versioning.ready_splits import release_splits

    _, suite = package()
    before = release_splits(suite)
    assert lock_release(suite).document["splits"] == before
    assert release_splits(suite) == before


def test_published_lock_wins_over_a_stale_legacy_split_cache(package):
    from simulate.services.harness_versioning.ready_splits import release_splits

    _, suite = package()
    published = lock_release(suite)
    suite.splits = dict.fromkeys(published.document["splits"], "train")
    suite.save(update_fields=["splits"])
    assert release_splits(suite) == published.document["splits"]


def test_publication_refuses_conflicting_declared_and_legacy_splits(package):
    declared = {f"s{i}": "test" if i < 4 else "train" for i in range(20)}
    _, suite = package(splits=declared)
    suite.splits = {**declared, "s0": "train", "s4": "test"}
    suite.save(update_fields=["splits"])
    with pytest.raises(HostedHarnessError, match="existing workspace baseline"):
        lock_release(suite)
    assert not HarnessReleaseLock.objects.exists()


def test_later_publication_refuses_declared_reassignment(package):
    _, first = package()
    source = lock_release(first)
    changed = dict(source.document["splits"])
    train = next(key for key, split in changed.items() if split == "train")
    test = next(key for key, split in changed.items() if split == "test")
    changed[train], changed[test] = "test", "train"
    _, later = package(splits=changed)
    with pytest.raises(HostedHarnessError, match="earlier publication"):
        lock_release(later)
    assert HarnessReleaseLock.objects.count() == 1


def test_workspace_unlock_and_relock_keep_the_published_baseline(
    package, organization, workspace, auth_client, settings
):
    from simulate.services.harness_versioning.locked_versions import (
        locked_version_members,
    )

    settings.HARNESS_VERSIONING_ENABLED = True
    _, suite = package()
    source = lock_release(suite)
    original_document = source.document
    job = compositions._hosted(organization, workspace, suite)
    inherited = HarnessLockedVersion.objects.get(environment=job)
    assert inherited.ready_release_id == suite.id
    assert inherited.comparable_with_ready is True
    roster = locked_version_members(inherited.id)
    url = f"/simulate/api/harness-environments/{job.id}/versions"
    response = auth_client.post(
        f"{url}/unlock/", {"locked_version_id": str(inherited.id)}, format="json"
    )
    assert response.status_code == 200, response.content
    preview = auth_client.get(f"{url}/lock-preview/").json()
    assert preview["can_lock"] is True, preview
    assert preview["comparable_with_ready"] is True
    response = auth_client.post(
        f"{url}/lock/",
        {
            "environment_version_id": str(inherited.environment_version_id),
            "suite_version_id": str(inherited.suite_version_id),
        },
        format="json",
    )
    assert response.status_code == 200, response.content
    current = HarnessLockedVersion.objects.get(
        environment=job, unlocked_at__isnull=True
    )
    assert current.id != inherited.id
    assert current.source_release_lock_id == source.id
    assert current.comparable_with_ready is True
    assert locked_version_members(current.id) == roster
    inherited.refresh_from_db()
    assert inherited.unlocked_at is not None
    source.refresh_from_db()
    assert source.document == original_document


def test_customized_copy_can_lock_separately_without_changing_the_publication(
    package, organization, workspace, auth_client, settings
):
    from simulate.models import HostedHarnessScenario
    from simulate.services.harness_versioning.locked_versions import (
        locked_version_members,
    )

    settings.HARNESS_VERSIONING_ENABLED = True
    _, original = package()
    source = lock_release(original)
    before = source.document
    _, copy = package(
        keys=[*[f"s{i}" for i in range(20)], "custom"],
        organization=organization,
        template=original,
    )
    job = compositions._hosted(organization, workspace, copy)
    assert not HarnessLockedVersion.objects.filter(environment=job).exists()
    url = f"/simulate/api/harness-environments/{job.id}/versions"
    preview = auth_client.get(f"{url}/lock-preview/").json()
    assert preview["can_lock"] is True, preview
    assert preview["comparable_with_ready"] is False
    response = auth_client.post(
        f"{url}/lock/",
        {key: preview[key] for key in ("environment_version_id", "suite_version_id")},
        format="json",
    )
    assert response.status_code == 200, response.content
    custom_lock = HarnessLockedVersion.objects.get(environment=job)
    assert custom_lock.ready_release_id == original.id
    assert custom_lock.comparable_with_ready is False
    assert custom_lock.source_release_lock_id is None
    members = locked_version_members(custom_lock.id)
    roster = {
        key: members[scenario_id]
        for scenario_id, key in HostedHarnessScenario.all_objects.filter(
            job=job
        ).values_list("id", "scenario_key")
    }
    assert {key: roster[key] for key in before["splits"]} == before["splits"]
    assert roster["custom"] == "train"
    source.refresh_from_db()
    assert source.document == before


def test_an_environment_change_cannot_claim_ready_comparability(
    package, organization, workspace
):
    from simulate.services.harness_versioning.locked_versions import ready_line

    _, suite = package()
    lock_release(suite)
    job = compositions._hosted(organization, workspace, suite)
    job.payload["metadata"]["release_composition"]["environment"][0]["digest"] = (
        "sha256:" + "f" * 64
    )
    line = ready_line(job)
    assert line is not None
    assert line.comparable is False


def test_changed_private_copy_has_no_inherited_lock_and_source_is_unchanged(
    package, organization, workspace
):
    _, original = package()
    source = lock_release(original)
    before = source.document
    _, customized = package(
        keys=[f"s{i}" for i in range(21)], organization=organization
    )
    job = compositions._hosted(organization, workspace, customized)
    assert not HarnessLockedVersion.objects.filter(environment=job).exists()
    source.refresh_from_db()
    assert source.document == before
    assert HarnessReleaseLock.objects.count() == 1


def test_seed_lock_backfills_registered_packages_without_downloading_and_is_repeatable(
    package, tmp_path
):
    from simulate.services import ready_environments as ready

    environment, suite = package()
    pinned = tmp_path / "pinned.json"
    pinned.write_text(
        json.dumps(
            {
                "schema_version": ready.SCHEMA,
                "download_url": "https://example.com/releases/",
                "environments": [
                    {
                        "name": "retail",
                        "archive": "ready-environment-retail.tar.gz",
                        "sha256": "0" * 64,
                        "size": 1,
                        "environment": environment.digest,
                        "suite": suite.digest,
                    }
                ],
            }
        )
    )

    def no_download(*args, **kwargs):
        pytest.fail("An already registered package must use its stored archive")

    for _ in range(2):
        result = ready.seed(pinned, fetch=no_download, lock_releases=True)
        assert result.locked == ["retail"]
        assert result.present == ["retail"]
        assert result.failed == {}
    assert HarnessReleaseLock.objects.count() == 1


def test_partial_agent_fit_keeps_published_assignments_but_runs_only_measurable_tasks(
    package, organization, workspace, settings
):
    from simulate.services.harness_versioning.locked_versions import select_split

    settings.HARNESS_VERSIONING_ENABLED = True
    _, suite = package()
    source = lock_release(suite)
    job = compositions._hosted(organization, workspace, suite)
    blocked = {"s0", "s1", "s2"}
    job.payload["metadata"]["release_composition"]["alignment"] = {
        "unscorable": [
            {"scenario_key": key, "reason": "Tool not paired"} for key in blocked
        ]
    }
    job.save(update_fields=["payload"])
    for split in ("train", "test"):
        selected = select_split(job, None, split, None)
        assert set(selected.scenario_keys) == {
            key
            for key, assignment in source.document["splits"].items()
            if assignment == split and key not in blocked
        }
        assert selected.locked_version.source_release_lock_id == source.id
    assert HarnessTaskSplit.objects.filter(scenario__job=job).count() == 20


def _canonical_document():
    splits = {f"s{i}": "test" if i < 4 else "train" for i in range(20)}
    return {
        "schema_version": "futureagi.ready-splits.v1",
        "rule": "futureagi.split.v1",
        "suite": "retail_base",
        "assignments": splits,
        "splits": splits,
    }


@pytest.mark.parametrize("blocked_split", ["train", "test", "all", "none"])
def test_agent_coverage_cannot_move_cases_between_published_splits(
    package, organization, workspace, settings, blocked_split
):
    from simulate.services.harness_versioning.locked_versions import select_split

    settings.HARNESS_VERSIONING_ENABLED = True
    _, suite = package(split_document=_canonical_document())
    source = lock_release(suite, require_declared=True)
    job = compositions._hosted(organization, workspace, suite)
    before = dict(source.document["splits"])
    blocked = {
        key
        for key, split in before.items()
        if blocked_split == "all" or split == blocked_split
    }
    job.payload["metadata"]["release_composition"]["alignment"] = {
        "unscorable": [
            {"scenario_key": key, "reason": "Required tool unavailable"}
            for key in blocked
        ]
    }
    job.save(update_fields=["payload"])
    for split in ("train", "test"):
        expected = {
            key
            for key, assigned in before.items()
            if assigned == split and key not in blocked
        }
        if expected:
            assert set(select_split(job, None, split, None).scenario_keys) == expected
        else:
            with pytest.raises(HostedHarnessError) as refused:
                select_split(job, None, split, None)
            assert refused.value.code == "split_empty"
    source.refresh_from_db()
    assert source.document["splits"] == before
    assert (
        dict(
            HarnessTaskSplit.objects.filter(scenario__job=job).values_list(
                "scenario__scenario_key", "split"
            )
        )
        == before
    )


def test_new_publication_requires_the_canonical_alk_document(package):
    _, suite = package()
    with pytest.raises(HostedHarnessError, match="canonical ALK splits.json"):
        lock_release(suite, require_declared=True)
    assert not HarnessReleaseLock.objects.exists()


def test_canonical_publication_verifies_history(package):
    document = _canonical_document()
    document["assignments"] = {**document["assignments"], "s0": "train"}
    _, suite = package(split_document=document)
    with pytest.raises(HostedHarnessError, match="assignment history"):
        lock_release(suite, require_declared=True)
    assert not HarnessReleaseLock.objects.exists()


def test_canonical_publication_preserves_retired_assignment_history(package):
    document = _canonical_document()
    _, first = package(split_document=document)
    lock_release(first, require_declared=True)
    document = _canonical_document()
    document["assignments"] = {
        key: value for key, value in document["assignments"].items() if key != "s0"
    }
    document["splits"] = dict(document["assignments"])
    _, next_suite = package(keys=list(document["splits"]), split_document=document)
    with pytest.raises(HostedHarnessError, match="history removes or changes"):
        lock_release(next_suite, require_declared=True)


@pytest.mark.parametrize("canonical", [True, False])
def test_pinned_canonical_release_is_locked_during_seeding_or_reported_failed(
    package, tmp_path, canonical
):
    from simulate.services import ready_environments as ready

    environment, suite = package(
        split_document=_canonical_document() if canonical else None
    )
    pinned = tmp_path / "canonical-pinned.json"
    pinned.write_text(
        json.dumps(
            {
                "schema_version": ready.SCHEMA,
                "download_url": "https://example.com/releases/",
                "environments": [
                    {
                        "name": "retail",
                        "archive": "ready-environment-retail.tar.gz",
                        "sha256": "0" * 64,
                        "size": 1,
                        "environment": environment.digest,
                        "suite": suite.digest,
                        "split_schema": "futureagi.ready-splits.v1",
                    }
                ],
            }
        )
    )
    for _ in range(2):
        result = ready.seed(pinned, lock_releases=True)
        if canonical:
            assert result.locked == ["retail"]
            assert result.failed == {}
        else:
            assert result.locked == []
            assert "canonical ALK splits.json" in result.failed["retail"]
    if canonical:
        lock = HarnessReleaseLock.objects.get()
        assert lock.document["splits"] == _canonical_document()["splits"]
        assert lock.document["split_schema"] == "futureagi.ready-splits.v1"
    else:
        assert not HarnessReleaseLock.objects.exists()


@pytest.mark.parametrize("test_count", [0, 2, 4, 6])
def test_auto_lock_and_manual_relock_have_identical_eligibility(
    package, organization, workspace, settings, test_count
):
    from django.utils import timezone

    from simulate.services.harness_release_locks import inherit_release_lock
    from simulate.services.harness_versioning.locked_versions import lock_preview

    settings.HARNESS_VERSIONING_ENABLED = False
    _, suite = package()
    source = lock_release(suite)
    job = compositions._hosted(organization, workspace, suite)
    assert not HarnessLockedVersion.objects.filter(environment=job).exists()
    test_keys = [
        key for key, split in source.document["splits"].items() if split == "test"
    ]
    assert len(test_keys) == 6
    job.payload["metadata"]["release_composition"]["alignment"] = {
        "unscorable": [
            {"scenario_key": key, "reason": "Missing tool"}
            for key in test_keys[test_count:]
        ]
    }
    job.save(update_fields=["payload"])
    settings.HARNESS_VERSIONING_ENABLED = True
    before = lock_preview(job)
    inherit_release_lock(job)
    lock = HarnessLockedVersion.objects.filter(environment=job).first()
    if test_count < 4:
        assert lock is None
        assert before["refusal"]["code"] == "lock_too_few_ready_test"
        assert before["test"] == test_count
        assert before["ready_release"]["test"] == 6
    else:
        assert lock.test_count == before["test"] == test_count
        assert lock.train_count == before["train"] == 14
        assert lock.comparable_with_ready is (test_count == 6)
        lock.unlocked_at = timezone.now()
        lock.save(update_fields=["unlocked_at"])
        after = lock_preview(job)
        assert (after["train"], after["test"], after["can_lock"]) == (
            14,
            test_count,
            True,
        )
        inherit_release_lock(job)
        assert HarnessLockedVersion.objects.filter(environment=job).count() == 1
        lock.refresh_from_db()
        assert lock.unlocked_at is not None
    source.refresh_from_db()
    assert source.document["test"] == 6


@pytest.mark.parametrize("published", [True, False])
def test_cached_release_split_reads_do_not_lock_or_write(
    package, published, monkeypatch
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from simulate.services.harness_versioning.ready_splits import release_splits

    _, suite = package()
    if published:
        expected = lock_release(suite).document["splits"]
    else:
        expected = {f"s{i}": "test" if i < 6 else "train" for i in range(20)}
        suite.splits = expected
        suite.save(update_fields=["splits"])

    def no_download(_):
        raise AssertionError("Cached preview must not download an archive")

    monkeypatch.setattr(releases, "_download", no_download)
    with CaptureQueriesContext(connection) as queries:
        assert release_splits(suite) == expected
    assert not any(
        "FOR UPDATE" in q["sql"] or q["sql"].startswith(("UPDATE ", "INSERT "))
        for q in queries
    )
