"""Publish verified ready releases as benchmarks; customized releases stay unlocked.

The lock owns no agent and contains no credentials. Its scorer is the exact sealed
suite (checks, criteria and policy profile), not a mutable workspace eval mapping.
Runtime/evaluator versions remain in each run manifest for comparability checks.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import uuid
from pathlib import Path
from typing import NoReturn

from django.db import connection, transaction
from django.utils import timezone

from simulate.models import (
    HarnessLockedVersion,
    HarnessReleaseLock,
    HarnessSuiteRelease,
)
from simulate.services.hosted_harness import HostedHarnessError, canonical_digest

SCHEMA = "futureagi.ready-release-lock.v1"
CORPUS_SCHEMA = "futureagi.corpus-release-lock.v1"
SPLIT_SCHEMA = "futureagi.ready-splits.v1"


def _refuse(message) -> NoReturn:
    raise HostedHarnessError("release_not_lockable", message, status_code=422)


def _verified_files(record, manifest_name):
    # Recheck stored bytes as well as the DB manifest; backfilling is not an attestation.
    from simulate.services import harness_releases as releases

    files = releases.archive_files(releases._download(record.object_key))
    with tempfile.TemporaryDirectory(prefix="release-lock-") as directory:
        root = Path(directory)
        for name, body in files.items():
            path = Path(name)
            if path.is_absolute() or ".." in path.parts:
                _refuse("The stored release contains an unsafe path.")
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
        manifest = releases._verified(root, manifest_name)
        if manifest != record.manifest or manifest["digest"] != record.digest:
            _refuse("The stored release does not match its registered manifest.")
    return files


def _verified_tasks(suite, files):
    from simulate.services.harness_versioning.locked_versions import Task

    entries = suite.manifest.get("scenarios") or []
    keys = [entry.get("key") for entry in entries]
    if (
        not keys
        or any(not isinstance(key, str) or not key for key in keys)
        or len(set(keys)) != len(keys)
    ):
        _refuse("A locked release needs unique, stable scenario IDs.")
    proof = json.loads(files.get("proofs.json", b"{}"))
    runtime = proof.get("runtime") or {}
    static = proof.get("scenarios") or {}
    if (
        proof.get("environment") != suite.environment.digest
        or proof.get("policy_profile") != suite.manifest.get("policy_profile")
        or runtime.get("engine") != "postgres"
        or set(runtime.get("scenarios") or {}) != set(keys)
        or set(static) != set(keys)
    ):
        _refuse(
            "The release needs PostgreSQL and reference proofs for exactly this suite and policy."
        )
    tasks = []
    for entry in entries:
        key = entry["key"]
        result = runtime["scenarios"][key]
        reference = static[key]
        # ALK's sealed PostgreSQL verdict includes untouched, crashed-call and
        # no-effect negative controls; holds is true only if all reject cheating.
        if (
            result.get("holds") is not True
            or result.get("ready") is not True
            or any(result.get(field) != [] for field in ("failed", "faults", "weak"))
            # Expected permission refusals are valid reference steps; holds and the
            # gates determine whether the scenario achieved its intended outcome.
            or reference.get("holds") is not True
            or any(
                reference.get(field) != [] for field in ("assumed", "broken", "weak")
            )
            or reference.get("judged_only") is not False
            or any(
                (reference.get("gates") or {}).get(gate) is not True
                for gate in ("ready", "solvable", "not_vacuous")
            )
        ):
            _refuse(
                f"Scenario {key} has no complete passing reference and negative-control proof."
            )
        from simulate.services.harness_releases import scenario_document_path

        scenario = json.loads(files[scenario_document_path(entry)])
        tasks.append(
            Task(
                scenario_id=uuid.uuid5(uuid.NAMESPACE_URL, key),
                key=key,
                category=str(scenario.get("use_case") or "").strip().casefold(),
            )
        )
    return tasks


def _lock_corpus_release(suite):
    """Lock a verified system corpus release without materializing a splits map."""
    from simulate.models.harness_versioning import TaskSplit
    from simulate.services import rl_corpora
    from simulate.services.harness_versioning.locked_versions import MIN_TEST_TASKS

    existing = HarnessReleaseLock._base_manager.filter(suite=suite).first()
    if existing:
        return existing

    _verified_files(suite.environment, "release.json")
    files = _verified_files(suite, "suite.json")
    for required_name in ("corpus.json", "blind.json", "proofs.json"):
        if required_name not in files:
            _refuse(f"The stored corpus release is missing {required_name}.")
    try:
        corpus_doc = json.loads(files["corpus.json"])
        blind_raw = json.loads(files["blind.json"])
        proofs_doc = json.loads(files["proofs.json"])
    except ValueError:
        _refuse("The stored corpus release contains invalid JSON.")

    roster, _license_info = rl_corpora.validate_corpus_documents(
        suite_manifest=suite.manifest,
        corpus_doc=corpus_doc,
        blind_raw=blind_raw,
        proofs_doc=proofs_doc,
        environment_digest=suite.environment.digest,
        is_system_release=True,
    )
    counts = roster.counts()
    train_count = counts.get(TaskSplit.TRAIN, 0)
    test_count = counts.get(TaskSplit.TEST, 0)
    if test_count < MIN_TEST_TASKS or (train_count < 1 and not roster.evaluation_only):
        _refuse(
            f"A locked corpus release needs at least {MIN_TEST_TASKS} blind test tasks "
            "and one train task (or evaluation_only=true)."
        )

    corpus_meta = suite.manifest.get("corpus") or {}
    namespace = f"{suite.environment.name}/{suite.name}"
    with transaction.atomic():
        key = int.from_bytes(
            hashlib.sha256(namespace.encode()).digest()[:8], "big", signed=True
        )
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [key])
        suite = HarnessSuiteRelease._base_manager.select_for_update().get(pk=suite.pk)
        existing = HarnessReleaseLock._base_manager.filter(suite=suite).first()
        if existing:
            return existing
        document = {
            "schema_version": CORPUS_SCHEMA,
            "environment": suite.environment.digest,
            "suite": suite.digest,
            "snapshot": corpus_meta["snapshot"],
            "train": train_count,
            "test": test_count,
            "blind_digest": canonical_digest(roster.blind()),
            "evaluation_only": roster.evaluation_only,
            "scorer": {
                "suite": suite.digest,
                "verifier": corpus_meta.get("verifier_id")
                or corpus_meta.get("verifier"),
                "policy_profile": suite.manifest.get("policy_profile") or {},
            },
            "proof_sha256": hashlib.sha256(files["proofs.json"]).hexdigest(),
        }
        return HarnessReleaseLock._base_manager.create(
            suite=suite,
            digest=canonical_digest(document),
            document=document,
            locked_at=timezone.now(),
        )


def lock_release(suite, *, require_declared=False):
    """Operator publication, idempotent and serialized across revisions of a catalogue.

    Only system releases may be published here. A private customized copy must
    pass the existing workspace lock flow, or be explicitly published by an operator.
    """
    from simulate.services import rl_corpora
    from simulate.services.harness_versioning.locked_versions import (
        MIN_TEST_TASKS,
        plan_splits,
    )

    if (
        suite.organization_id is not None
        or suite.environment.organization_id is not None
    ):
        _refuse(
            "Publish this private copy as a system release before locking it for the catalogue."
        )
    if suite.deleted or suite.environment.deleted:
        _refuse("A removed release cannot be published as locked.")
    if rl_corpora.is_corpus_suite(suite):
        return _lock_corpus_release(suite)
    existing = HarnessReleaseLock._base_manager.filter(suite=suite).first()
    if existing:
        if require_declared and existing.document.get("split_schema") != SPLIT_SCHEMA:
            _refuse("This release has no published canonical ALK split declaration.")
        return existing
    _verified_files(suite.environment, "release.json")
    files = _verified_files(suite, "suite.json")
    tasks = _verified_tasks(suite, files)
    split_document = None
    if "splits.json" in files:
        try:
            split_document = json.loads(files["splits.json"])
        except ValueError:
            _refuse("The sealed splits.json is not valid JSON.")
    if require_declared or (
        isinstance(split_document, dict) and "schema_version" in split_document
    ):
        if not isinstance(split_document, dict) or (
            split_document.get("schema_version") != SPLIT_SCHEMA
            or split_document.get("rule") != "futureagi.split.v1"
            or split_document.get("suite") != suite.name
        ):
            _refuse("A new ready release must include its canonical ALK splits.json.")
        history = split_document.get("assignments")
        current = split_document.get("splits")
        if (
            not isinstance(history, dict)
            or not isinstance(current, dict)
            or any(
                not isinstance(key, str) or not key or value not in ("train", "test")
                for key, value in history.items()
            )
            or any(history.get(key) != value for key, value in current.items())
        ):
            _refuse("The canonical ALK split disagrees with its assignment history.")
    namespace = f"{suite.environment.name}/{suite.name}"
    with transaction.atomic():
        # Different releases in a series must not race their initial split assignments.
        key = int.from_bytes(
            hashlib.sha256(namespace.encode()).digest()[:8], "big", signed=True
        )
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [key])
        # Workspace locks may have established the legacy release split first.
        # Both paths hold this row while deciding the authoritative assignments.
        suite = HarnessSuiteRelease._base_manager.select_for_update().get(pk=suite.pk)
        existing = HarnessReleaseLock._base_manager.filter(suite=suite).first()
        if existing:
            if (
                require_declared
                and existing.document.get("split_schema") != SPLIT_SCHEMA
            ):
                _refuse(
                    "This release has no published canonical ALK split declaration."
                )
            return existing
        previous: dict[str, str] = {}
        for record in HarnessReleaseLock._base_manager.filter(
            suite__organization__isnull=True,
            suite__environment__organization__isnull=True,
            suite__environment__name=suite.environment.name,
            suite__name=suite.name,
        ).order_by("locked_at", "id"):
            if record.document.get("schema_version") == CORPUS_SCHEMA:
                continue
            for scenario_key, split in (record.document.get("splits") or {}).items():
                if scenario_key in previous and previous[scenario_key] != split:
                    _refuse("Earlier releases disagree about a scenario's split.")
                previous[scenario_key] = split
        if (
            isinstance(split_document, dict)
            and split_document.get("schema_version") == SPLIT_SCHEMA
        ):
            if any(
                split_document["assignments"].get(key) != split
                for key, split in previous.items()
            ):
                _refuse(
                    "The canonical ALK history removes or changes an earlier published assignment."
                )
        declared = None
        if "splits.json" in files:
            from simulate.services.harness_versioning.ready_splits import suite_splits

            declared = suite_splits(suite.name, suite.manifest, files.get)
        cached = suite.splits
        keys = {task.key for task in tasks}
        for source in (declared, cached):
            if source is not None and (
                not isinstance(source, dict)
                or set(source) != keys
                or any(value not in {"train", "test"} for value in source.values())
            ):
                _refuse("The release split must cover exactly the verified tasks.")
        if declared is not None and cached is not None and declared != cached:
            _refuse(
                "The declared release split differs from its existing workspace baseline."
            )
        inherited = cached if cached is not None else declared
        if inherited is not None:
            if any(
                previous.get(key, split) != split for key, split in inherited.items()
            ):
                _refuse(
                    "The release split changes an assignment from an earlier publication."
                )
            previous.update(inherited)
        assigned = {
            task.scenario_id: previous[task.key]
            for task in tasks
            if task.key in previous
        }
        # Match the legacy ALK-compatible seed for a first, undeclared release.
        plan = plan_splits(tasks, assigned, suite.name)
        if plan.test < MIN_TEST_TASKS or plan.train < 1:
            _refuse(
                f"A locked release needs at least {MIN_TEST_TASKS} test tasks and one train task."
            )
        document = {
            "schema_version": SCHEMA,
            "split_schema": split_document.get("schema_version")
            if isinstance(split_document, dict)
            else None,
            "environment": suite.environment.digest,
            "suite": suite.digest,
            "splits": {task.key: plan.splits[task.scenario_id] for task in tasks},
            "train": plan.train,
            "test": plan.test,
            "scorer": {
                "suite": suite.digest,
                "policy_profile": suite.manifest.get("policy_profile") or {},
            },
            "proof_sha256": hashlib.sha256(files["proofs.json"]).hexdigest(),
        }
        return HarnessReleaseLock._base_manager.create(
            suite=suite,
            digest=canonical_digest(document),
            document=document,
            locked_at=timezone.now(),
        )


def lock_summary(lock):
    if lock is None:
        return None
    return {
        "id": str(lock.id),
        "digest": lock.digest,
        "locked_at": lock.locked_at.isoformat(),
        "train": lock.document["train"],
        "test": lock.document["test"],
        "scorer_digest": canonical_digest(lock.document["scorer"]),
        # Publishing splits is not an implementation of the separate RL endpoint API.
        "rl_access": False,
    }


def inherit_release_lock(job):
    """Auto-lock a completed, unchanged adoption using the manual lock planner.

    Ineligible copies remain usable as previews. Never re-lock a pair the user
    unlocked, and never run this from indexing/backfill or a read path.
    """
    from simulate.services.harness_versioning.locked_versions import lock_version
    from simulate.services.harness_versioning.versions import default_pair

    pair = default_pair(job)
    if pair is None:
        return
    source = HarnessReleaseLock._base_manager.filter(
        suite__digest=pair.suite.hash,
        suite__environment__digest=pair.environment.hash,
        suite__organization__isnull=True,
        suite__environment__organization__isnull=True,
    ).first()
    if (
        source is None
        or HarnessLockedVersion._base_manager.filter(
            environment_version=pair.environment,
            suite_version=pair.suite,
        ).exists()
    ):
        return
    try:
        lock_version(
            job,
            environment_version_id=pair.environment.id,
            suite_version_id=pair.suite.id,
        )
    except HostedHarnessError as exc:
        if exc.code not in {
            "versioning_disabled",
            "lock_not_ready",
            "version_already_locked",
            "lock_too_few_ready_test",
            "lock_too_few_test",
            "lock_too_few_train",
        }:
            raise
        # The ordinary lock preview returns this same eligibility refusal to the UI.
