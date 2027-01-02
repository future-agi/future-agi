"""Generate a suite draft from one accepted Environment source snapshot."""

import base64
import json
import re

from django.conf import settings
from django.db import transaction
from django.db.models import F
from minio.error import S3Error
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.exceptions import TemporalError

from simulate.models import (
    HarnessSourceReview,
    HostedHarnessJob,
)
from simulate.models import (
    HarnessSourceScenarioGeneration as Generation,
)
from simulate.services import harness_sources as sources
from simulate.services.harness_source_writer import (
    MISSING_SNAPSHOT,
    missing_snapshot_error,
)
from simulate.services.harness_versioning import archives, assembly, drafts, versions
from simulate.services.hosted_harness import HostedHarnessError, default_pair_unsealed
from simulate.utils.websocket_notifications import (
    EnvironmentUpdateResource,
    schedule_environment_update,
)


def _notify_generation_state(review: HarnessSourceReview, state: str) -> None:
    schedule_environment_update(
        organization_id=review.organization_id,
        workspace_id=review.workspace_id,
        resource=EnvironmentUpdateResource.SOURCE_GENERATION,
        environment_id=review.owner_id,
        review_id=review.id,
        state=state,
    )


def _conflict():
    return HostedHarnessError(
        "source_generation_stale",
        "The Environment or suite changed. Review the current version before generating scenarios.",
        status_code=409,
    )


_UNSEALED = "source_generation_unsealed"
_UNSEALED_MESSAGE = (
    "The generated scenarios could not be sealed against this Environment."
)
UNSAVED_SCENARIO_EDITS = "source_import_unsaved_scenario_edits"
DEFAULT_UNSEALED = "source_import_default_unsealed"
# Recorded on a generation refused for unsaved scenario edits, before any paid call.
BEFORE_GENERATION = "failed_before_generation"


def _unsealed():
    return HostedHarnessError(_UNSEALED, _UNSEALED_MESSAGE, status_code=422)


class _UnsealedSuiteEdits(HostedHarnessError):
    """``source_generation_unsealed`` for a suite draft no reseal sealed, raised
    before the paid generation runs."""

    def __init__(self):
        super().__init__(_UNSEALED, _UNSEALED_MESSAGE, status_code=422)


def refused_before_generation(row) -> bool:
    """A generation (its ``state``, ``error`` and ``result``) that failed on unsaved
    scenario edits before any paid call. The same code recorded after the paid call, or
    a later failure of the same job, is not one."""
    return (
        row["state"] == Generation.State.FAILED
        and row["error"] == _UNSEALED
        and (row["result"] or {}).get(BEFORE_GENERATION) is True
    )


def summary(job) -> dict:
    return {
        "id": str(job.id),
        "review_id": str(job.review_id),
        "state": job.state,
        "source_digest": job.source_digest,
        "generated_scenarios": job.result.get("generated_scenarios", []),
        "suite_draft": job.result.get("suite_draft"),
        "error": job.error or None,
        # Save of the scenario edits is not held for it (``require_source_scenario_pair``).
        BEFORE_GENERATION: refused_before_generation(
            {"state": job.state, "error": job.error, "result": job.result}
        ),
    }


_DISPATCH_ERROR = "source_generation_dispatch_failed"
# ALK's judge verdict cache (fi.alk.harness.grounding.POLICY_CHECKS), kept at the suite root.
POLICY_CHECKS = ".futureagi-policy-checks.json"


def dispatch(identifier, *, attempt=None):
    from simulate.tasks.environment_source_imports import (
        generate_environment_source_scenarios,
    )

    try:
        generate_environment_source_scenarios.apply_async(
            args=[str(identifier)],
            task_id=f"environment-source-scenarios-{identifier}"
            + (f"-{attempt}" if attempt else ""),
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            dispatch_timeout_seconds=30,
        )
    except (OSError, RuntimeError, TemporalError):
        failed = Generation.objects.filter(
            pk=identifier, state=Generation.State.QUEUED
        ).update(state=Generation.State.FAILED, error=_DISPATCH_ERROR)
        if failed:
            row = (
                Generation.objects.select_related("review")
                .filter(pk=identifier)
                .first()
            )
            if row is not None:
                _notify_generation_state(row.review, Generation.State.FAILED)
        return False
    return True


_SKIPPED_MESSAGE = (
    "No approved source is visible to the tested agent, so scenario generation "
    "was skipped."
)
MAX_MANUAL_RETRIES = 3
MAX_GENERATIONS_PER_ENVIRONMENT = 10


def max_manual_retries() -> int:
    return int(
        getattr(settings, "HARNESS_SOURCE_GENERATION_MAX_RETRIES", MAX_MANUAL_RETRIES)
    )


def max_generations_per_environment() -> int:
    return int(
        getattr(
            settings,
            "HARNESS_SOURCE_MAX_GENERATIONS_PER_ENVIRONMENT",
            MAX_GENERATIONS_PER_ENVIRONMENT,
        )
    )


def decision_choices(decisions: dict | None) -> dict[str, dict]:
    if not isinstance(decisions, dict):
        return {}
    return {
        decision["source_id"]: decision
        for key in ("record_reviews", "policy_reviews", "reference_reviews")
        for decision in decisions.get(key, [])
        if isinstance(decision, dict) and "source_id" in decision
    }


def resolved_source_visibility(source: dict, decision: dict) -> str | None:
    audience = decision.get("audience")
    if "audience" in decision and isinstance(audience, dict):
        return "agent_visible" if audience.get("tested_agent") else "evaluator_only"
    visibility = source.get("visibility")
    return visibility if isinstance(visibility, str) else None


def acceptance_generates_scenarios(
    preview: dict | None, decisions: dict | None
) -> bool:
    preview_sources = (preview or {}).get("sources") or []
    if not preview_sources:
        return True
    choices = decision_choices(decisions)
    visibility: set[str | None] = set()
    for source in preview_sources:
        source_id = (source.get("pin") or {}).get("source_id")
        decision = choices.get(source_id, {}) if isinstance(source_id, str) else {}
        visibility.add(resolved_source_visibility(source, decision))
    return visibility != {"evaluator_only"}


def require_environment_generation_capacity(
    owner, *, exclude_review_id=None, include_accepting: bool = True
) -> None:
    limit = max_generations_per_environment()
    existing = Generation.objects.filter(review__owner=owner).count()
    in_flight = 0
    if include_accepting:
        accepting = HarnessSourceReview.objects.filter(
            owner=owner,
            owner_kind=HarnessSourceReview.Owner.ENVIRONMENT,
            state=HarnessSourceReview.State.ACCEPTING,
        )
        if exclude_review_id is not None:
            accepting = accepting.exclude(pk=exclude_review_id)
        for review in accepting.only("preview", "acceptance"):
            pending_decisions = (review.acceptance or {}).get("decisions")
            if acceptance_generates_scenarios(review.preview, pending_decisions):
                in_flight += 1
    total = existing + in_flight
    if total >= limit:
        raise HostedHarnessError(
            "source_generation_limit_exceeded",
            f"This environment has reached the maximum of {limit} source scenario generations.",
            status_code=429,
            details={"count": total, "limit": limit},
        )


def _nothing_visible_to_agent(row) -> bool:
    """Every source of the accepted review is evaluator-only, as its acceptance
    recorded. Generation builds cases only from what the tested agent sees."""
    visibility = {
        source.get("visibility") for source in (row.preview or {}).get("sources", [])
    }
    return visibility == {"evaluator_only"}


def reserve(row, user, *, refuse_unsaved_edits=False):
    """Queue the review's generation once. With ``refuse_unsaved_edits`` (a repeated
    accept), queueing it again is refused for unsaved scenario edits, as an import is.

    Nothing is queued, and ``None`` returned, when the tested agent sees none of the
    review's sources: the import still stands with its evaluator-only facts.
    """
    if _nothing_visible_to_agent(row):
        return None
    if refuse_unsaved_edits:
        held = Generation.objects.filter(review=row).first()
        if held is None or (
            held.state == Generation.State.FAILED and held.error == _DISPATCH_ERROR
        ):
            from simulate.services.harness_usage import require_harness_authoring

            require_no_unsaved_scenario_edits(row.owner)
            if held is None:
                require_environment_generation_capacity(
                    row.owner, include_accepting=False
                )
            require_harness_authoring(str(row.owner.organization_id))
    _snapshot, receipt = sources.read_accepted_snapshot(
        row.owner, row.accepted_artifact_digest
    )
    if not refuse_unsaved_edits and not Generation.objects.filter(review=row).exists():
        require_environment_generation_capacity(row.owner, include_accepting=False)
    basis = {
        **_basis(row.owner),
        "environment_version_id": row.basis["environment_version_id"],
        "suite_version_id": row.basis["suite_version_id"],
        "environment": row.receipt["draft"],
        "suite": row.basis["suite_draft"],
    }
    job, _ = Generation.objects.get_or_create(
        review=row,
        defaults={
            "reviewer": user,
            "requested_count": max(1, min(row.owner.scenario_count, 100)),
            "source_digest": receipt["snapshot_digest"],
            "basis": basis,
        },
    )
    if job.state == Generation.State.FAILED and job.error == _DISPATCH_ERROR:
        if Generation.objects.filter(
            pk=job.pk, state=job.state, error=_DISPATCH_ERROR
        ).update(state=Generation.State.QUEUED, error=""):
            _notify_generation_state(row, Generation.State.QUEUED)
        job.refresh_from_db()
    if job.state == Generation.State.QUEUED:
        transaction.on_commit(lambda: dispatch(job.id))
    return job


def state_for_request(request, review_id, *, retry=False):
    from simulate.services.harness_source_reviews import _find, require_source_scope

    row = _find(review_id, require_source_scope(request, write=retry))
    if (
        row.owner_kind != HarnessSourceReview.Owner.ENVIRONMENT
        or row.state != HarnessSourceReview.State.ACCEPTED
    ):
        raise _conflict()
    item = Generation.objects.filter(review=row).first()
    if item is None:
        message = "No scenario generation has been started."
        raise HostedHarnessError(
            "source_generation_not_found",
            _SKIPPED_MESSAGE if _nothing_visible_to_agent(row) else message,
            status_code=404,
        )
    if retry:
        from uuid import uuid4

        with transaction.atomic():
            item = Generation.objects.select_for_update().get(pk=item.pk)
            if item.state == Generation.State.STALE:
                raise _conflict()
            if item.state == Generation.State.FAILED:
                if item.error == MISSING_SNAPSHOT:
                    raise missing_snapshot_error()
                if _basis(row.owner) != item.basis:
                    raise _conflict()
                # Refused as an import is, so the retry is not queued only to fail.
                require_no_unsaved_scenario_edits(row.owner)
                limit = max_manual_retries()
                if item.manual_retries >= limit:
                    raise HostedHarnessError(
                        "source_generation_retry_limit_exceeded",
                        f"Scenario generation has reached the maximum of {limit} retries.",
                        status_code=429,
                        details={"retries": item.manual_retries, "limit": limit},
                    )
                from simulate.services.harness_usage import require_harness_authoring

                require_harness_authoring(str(row.organization_id))
                item.state = Generation.State.QUEUED
                item.error = ""
                item.result = {}
                item.manual_retries += 1
                item.save(update_fields=["state", "error", "result", "manual_retries"])
                transaction.on_commit(lambda: dispatch(item.id, attempt=uuid4().hex))
        item.refresh_from_db()
    return summary(item)


def _basis(head):
    refs = drafts.draft_refs(head)
    return {
        "agent_version_id": str(head.agent_version_id)
        if head.agent_version_id
        else None,
        "authoring_key": ((head.payload or {}).get("metadata") or {}).get(
            "authoring_object_key"
        ),
        "environment_version_id": str(head.environment_version_id),
        "suite_version_id": str(head.suite_version_id),
        "environment": sources._ref_value(refs["environment"]),
        "suite": sources._ref_value(refs["suite"]),
    }


def _read_accepted_snapshot(generation, owner):
    review = generation.review
    raw, receipt = sources.read_accepted_snapshot(
        owner, review.accepted_artifact_digest
    )
    if receipt["review_id"] != str(review.id) or (
        generation.source_digest
        and receipt["snapshot_digest"] != generation.source_digest
    ):
        raise _conflict()
    return json.loads(raw), receipt


def _generate(generation, owner):
    snapshot, receipt = _read_accepted_snapshot(generation, owner)
    task = (
        (owner.payload.get("metadata") or {}).get("agent_name")
        or owner.name
        or "the connected agent"
    )
    result = sources._alk_result(
        sources.execute_source_request(
            {
                "version": sources.REQUEST_VERSION,
                "operation": "generate_scenarios",
                "snapshot": snapshot,
                "environment_requirements": {"task": f"Test the behavior of {task}"},
                "requested_count": generation.requested_count,
                "distinct_source_cases": True,
            }
        )
    )
    if (result.get("snapshot_id"), result.get("snapshot_digest")) != (
        receipt["snapshot_id"],
        receipt["snapshot_digest"],
    ):
        raise _conflict()
    if not isinstance(result.get("scenarios"), list):
        raise HostedHarnessError(
            "source_generation_invalid",
            "The scenario processor returned an invalid result.",
            status_code=422,
        )
    result["source_task"] = f"Test the behavior of {task}"
    return result, {item["source_id"] for item in receipt["bindings"]}, snapshot


def _suite_seals(owner, *, after_import=False):
    """The suite draft and the bundles a reseal recorded for exactly its files.

    No suite draft is ``(None, None, [])``. A suite draft no reseal sealed (a
    Scenarios-tab edit) has an empty list: there is no bundle to extend.

    ``after_import`` counts only the suite draft's own bundle: accepting an Environment
    import rewrites the Environment draft from an archive with no sealed bundle, so a
    bundle held there is gone by the time the generation reads these seals.
    """
    suite = drafts.fresh_draft(owner, "suite")
    if suite is None:
        return None, None, []
    environment = drafts.fresh_draft(owner, "environment") or owner.environment_version
    kept = [
        sealed
        for draft in ((suite,) if after_import else (suite, environment))
        if draft is not None
        and (sealed := (draft.documents or {}).get("workspace_sealed") or {}).get(
            "resealed"
        )
        and sealed.get("suite_hash") == suite.hash
    ]
    return suite, environment, kept


def has_unsaved_scenario_edits(owner) -> bool:
    """A suite draft no reseal sealed, so the generation of an import accepted now
    would have no bundle to write into."""
    suite, _environment, kept = _suite_seals(owner, after_import=True)
    return suite is not None and not kept


def require_no_unsaved_scenario_edits(owner) -> None:
    """Refuse a source import up front, before any job or paid call, while the suite
    has edits ``_suite_bundle`` would refuse to generate into."""
    if has_unsaved_scenario_edits(owner):
        raise HostedHarnessError(
            UNSAVED_SCENARIO_EDITS,
            "Save or discard your scenario edits before importing a source.",
            status_code=409,
        )
    # A Save of scenario edits no reseal sealed leaves the saved pair with no bundle
    # to extend, so generation could only fail after its paid calls.
    if drafts.fresh_draft(owner, "suite") is None and default_pair_unsealed(owner):
        raise HostedHarnessError(
            DEFAULT_UNSEALED,
            "The saved suite has no sealed bundle to add generated scenarios to, "
            "so this source cannot be imported yet.",
            status_code=409,
        )


def _suite_bundle(owner):
    """The sealed bundle of the suite generation writes into: ``None`` for the default
    pair's own bundle when there is no suite draft, else the bundle a reseal recorded
    for exactly the suite draft's files.

    A suite draft no reseal sealed (a Scenarios-tab edit) has no bundle to extend, so it
    is refused here, before the paid generation and writer run. An import is refused for
    this up front (``require_no_unsaved_scenario_edits``); this check stays as the
    backstop for drafts that changed between that check and the generation.
    """
    suite, environment, kept = _suite_seals(owner)
    if suite is None:
        # The saved default pair's bundle, checked as ``_seal`` will check it, so a
        # pair saved without one fails before the paid generation, not after it.
        default = drafts._default_authoring(owner)
        if default is None or assembly.manifest_facts(default.sealed)[0] is None:
            raise _UnsealedSuiteEdits()
        return None
    if not kept:
        raise _UnsealedSuiteEdits()
    # Sealed for this very pair first, as the chat workspace picks its bundle.
    environment_hash = getattr(environment, "hash", None)
    kept.sort(key=lambda one: one.get("environment_hash") != environment_hash)
    try:
        body = archives.get_archive(str(kept[0].get("key") or ""))
    except S3Error:
        raise _unsealed() from None
    if archives.sha256_hex(body) != kept[0].get("sha256"):
        raise _unsealed()
    try:
        bundle = archives.read_archive(body)
    except HostedHarnessError:
        raise _unsealed() from None
    default = drafts._default_authoring(owner)
    digest, agent_source = assembly.manifest_facts(bundle)
    if (
        default is None
        or digest is None
        # Resealed from the default's bundle, so for the same agent.
        or agent_source != assembly.manifest_facts(default.sealed)[1]
    ):
        raise _unsealed()
    return bundle


def _seal(
    owner,
    environment,
    suite,
    *,
    snapshot,
    result,
    schema_digest,
    generated_keys,
    requested_count,
    bundle=None,
    verdicts=None,
):
    default = drafts._default_authoring(owner)
    if default is None:
        raise _unsealed()
    # The suite draft's own bundle when there is one: the default's lacks its changes.
    sealed = default.sealed if bundle is None else bundle
    previous_digest, agent_source = assembly.manifest_facts(sealed)
    base_has_certificate = (
        assembly.CERTIFICATE in default.sealed or assembly.CERTIFICATE in sealed
    )
    if (
        not schema_digest
        or previous_digest is None
        # A draft's bundle was resealed from the default's, for the same agent.
        or agent_source != assembly.manifest_facts(default.sealed)[1]
    ):
        raise _unsealed()
    tree = archives.compose(environment, suite, sealed)
    if verdicts:
        # The writer's judge verdicts: the reseal has no model to ask again.
        tree[POLICY_CHECKS] = verdicts
    if sum(map(len, tree.values())) > archives.MAX_ARCHIVE_INFLATED_BYTES:
        raise _unsealed()
    pin = {
        "id": result["snapshot_id"],
        "digest": result["snapshot_digest"],
        "schema_digest": schema_digest,
    }
    response = sources._alk_result(
        sources.execute_source_request(
            {
                "version": sources.REQUEST_VERSION,
                "operation": "reseal_scenarios",
                "mode": "existing_environment",
                "generated_scenario_keys": generated_keys,
                "distinct_case_budget": requested_count,
                "writer_proved": True,
                "source_task": result["source_task"],
                "schema_digest": schema_digest,
                "snapshot": snapshot,
                "authoring_archive_base64": base64.b64encode(
                    archives.pack_archive(tree)
                ).decode("ascii"),
            }
        )
    )
    try:
        output = archives.read_archive(
            base64.b64decode(response["authoring_archive_base64"], validate=True)
        )
    except (KeyError, TypeError, ValueError):
        raise _unsealed() from None
    output.pop(POLICY_CHECKS, None)
    split = archives.split_authoring(output)
    digest, resealed_agent_source = assembly.manifest_facts(split.sealed)
    metadata = drafts._sealed_metadata(split) if digest else {}
    if (
        {k: v for k, v in split.environment.items() if k != "reviewed-source.json"}
        != {k: v for k, v in environment.items() if k != "reviewed-source.json"}
        or split.environment.get("reviewed-source.json") != sources._canonical(pin)
        or split.suite != suite
        or not digest
        or digest == previous_digest
        or digest != response.get("bundle_digest")
        or resealed_agent_source != agent_source
        or (base_has_certificate and not assembly.certifies_bundle(split.sealed))
        or response.get("reviewed_source") != pin
        or metadata.get("reviewed_source") != pin
        or split.sealed.get("environment-bundle/reviewed-source.json")
        != sources._canonical(pin)
        or not drafts.stamp_matches(metadata.get("sealed_from"), output)
    ):
        raise _unsealed()
    return archives.pack_archive(output), digest


def _serialize_writer_output(raw_patch_archive: bytes, result: dict) -> dict:
    return {
        "patch_archive_base64": base64.b64encode(raw_patch_archive).decode("ascii"),
        "result": {
            "snapshot_id": result["snapshot_id"],
            "snapshot_digest": result["snapshot_digest"],
            "source_task": result["source_task"],
            "scenarios": [
                {"source_case": scenario["source_case"]}
                for scenario in result["scenarios"]
            ],
        },
    }


def _load_saved_writer_output(generation, owner):
    saved = generation.writer_output
    if not isinstance(saved, dict):
        return None
    archive_b64 = saved.get("patch_archive_base64")
    result = saved.get("result")
    if not isinstance(archive_b64, str) or not isinstance(result, dict):
        return None
    snapshot, receipt = _read_accepted_snapshot(generation, owner)
    if (
        (result.get("snapshot_id"), result.get("snapshot_digest"))
        != (receipt["snapshot_id"], receipt["snapshot_digest"])
        or not isinstance(result.get("scenarios"), list)
        or not isinstance(result.get("source_task"), str)
    ):
        raise _conflict()
    try:
        patch = archives.read_archive(base64.b64decode(archive_b64, validate=True))
    except (TypeError, ValueError, HostedHarnessError):
        return None
    approved = {item["source_id"] for item in receipt["bindings"]}
    return result, approved, snapshot, patch


def _run_writer(generation, owner, files, pin, cases):
    from simulate.services.harness_source_writer import author_additions
    from simulate.services.harness_usage import record_source_generation_usage

    Generation.objects.filter(pk=generation.pk).update(
        writer_attempts=F("writer_attempts") + 1
    )
    generation.refresh_from_db(fields=["writer_attempts"])
    attempt_index = generation.writer_attempts
    spend_out: dict[str, object] = {}
    returned = False
    try:
        patch = author_additions(owner, files, pin, cases, spend_out=spend_out)
        returned = True
        return patch
    finally:
        if bool(spend_out.get("executed")) or returned:
            raw_spend = spend_out.get("spend")
            record_source_generation_usage(
                generation,
                owner,
                attempt_index=attempt_index,
                spend=raw_spend if isinstance(raw_spend, dict) else None,
                model=str(spend_out.get("model") or ""),
                executed=True,
            )


def _prepare(
    generation,
    owner,
    result,
    approved_ids,
    snapshot,
    *,
    bundle=None,
    saved_patch=None,
):
    sides = drafts.edit_sides(owner)
    files = sides["suite"]
    existing = versions.suite_documents(files)

    cases = {r["source_case"]["id"]: r["source_case"] for r in result["scenarios"]}
    if not 1 <= len(cases) == len(result["scenarios"]) <= generation.requested_count:
        raise _unsealed()
    schema_digest = generation.review.basis["schema_digest"]
    pin = {
        "id": result["snapshot_id"],
        "digest": result["snapshot_digest"],
        "schema_digest": schema_digest,
    }
    raw_patch_archive: bytes | None = None
    if saved_patch is None:
        patch = _run_writer(
            generation, owner, {**sides["environment"], **files}, pin, cases.values()
        )
        raw_patch_archive = archives.pack_archive(patch)
    else:
        patch = dict(saved_patch)
    verdicts = patch.pop(POLICY_CHECKS, None)
    try:
        goals = patch.pop("added-sub-goals.json", None)
        generated = _merge_additions(files, existing, patch, cases, approved_ids)
        if goals:
            catalogue = json.loads(sides["environment"]["sub_goals.json"])
            known = {goal["name"] for goal in catalogue["sub_goals"]}
            used = {g for row in existing for g in row.get("sub_goals", [])}
            for goal in json.loads(goals):
                if goal["name"] in known or goal["name"] not in used:
                    raise _unsealed()
                known.add(goal["name"])
                catalogue["sub_goals"].append(goal)
            sides["environment"]["sub_goals.json"] = sources._canonical(catalogue)
    except (KeyError, AttributeError, TypeError, ValueError):
        raise _unsealed() from None
    if raw_patch_archive is not None:
        # Persist validated writer output before reseal so transient reseal failures skip the writer on retry.
        serialized = _serialize_writer_output(raw_patch_archive, result)
        Generation.objects.filter(
            pk=generation.pk, state=Generation.State.RUNNING
        ).update(writer_output=serialized)
        generation.writer_output = serialized
    archive, digest = _seal(
        owner,
        sides["environment"],
        files,
        snapshot=snapshot,
        result=result,
        schema_digest=generation.review.basis["schema_digest"],
        generated_keys=[one["scenario_key"] for one in generated],
        requested_count=generation.requested_count,
        bundle=bundle,
        verdicts=verdicts,
    )
    return archive, digest, generated


def _merge_additions(files, existing, patch, cases, approved_ids):
    from simulate.services.harness_reviewed_builds import _semantic_source_digest

    generated = []
    proofs = json.loads(files.get("proofs.json", b"{}"))
    additions = json.loads(patch.pop("scenarios.json"))
    added_proofs = json.loads(patch.pop("proofs.json"))
    held = {row.get("scenario_key") for row in existing}
    for row in additions:
        key, name = row["scenario_key"], row["name"]
        folder = "scenarios/" + name + "/"
        if (
            not re.fullmatch(r"[a-zA-Z0-9_-]+", name)
            or name.startswith(("source-case-", "source_case_"))
            or key in held
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", key)
            or row["folder"] != folder[:-1]
        ):
            raise _unsealed()
        held.add(key)
        body = json.loads(patch[folder + "scenario.json"])
        if row != {
            **body,
            "steps": len(body.get("solution") or []),
            "folder": folder[:-1],
        }:
            raise _unsealed()
        case = body["fixture"]["reviewed_source"]
        proof = added_proofs.pop(key)
        if (
            cases.pop(case["id"], None) != case
            or any(c["source_id"] not in approved_ids for c in case["citations"])
            or proof.get("reviewed_source_digest")
            != _semantic_source_digest(
                case, body, patch[folder + "setup.py"], patch[folder + "ready.py"]
            )
        ):
            raise _unsealed()
        if folder + "scenario.json" in files or key in proofs:
            raise _unsealed()
        for path in [path for path in patch if path.startswith(folder)]:
            rel = path[len(folder) :]
            if rel not in {
                "setup.py",
                "ready.py",
                "scenario.json",
            } and not re.fullmatch(r"checks/[a-zA-Z0-9_-]+\.py", rel):
                raise _unsealed()
            files[path] = patch.pop(path)
        proofs[key] = proof
        generated.append(
            {"name": name, "scenario_key": key, "citations": case["citations"]}
        )
        existing.append(row)
    if cases or added_proofs or patch:
        raise _unsealed()
    files["proofs.json"] = sources._canonical(proofs)
    files["scenarios.json"] = sources._canonical(existing)
    return generated


@transaction.atomic
def _apply(generation_id, archive, digest, generated):
    generation = (
        Generation.objects.select_for_update(of=("self",))
        .select_related("review")
        .get(pk=generation_id)
    )
    if generation.state == Generation.State.COMPLETED:
        return
    owner = HostedHarnessJob.no_workspace_objects.select_for_update().get(
        pk=generation.review.owner_id
    )
    if owner.deleted or _basis(owner) != generation.basis:
        raise _conflict()
    write = drafts.record_draft(
        owner,
        archive,
        origin="manual",
        user=generation.reviewer,
        expected={
            piece: sources._ref_from(generation.basis[piece])
            for piece in ("environment", "suite")
        },
        pieces={"suite", "environment"},
        # Review changes then reads "From <file>" instead of "By hand" for what generation wrote.
        used_files=[
            {
                "file_id": source["pin"]["source_id"],
                "name": source.get("filename") or "",
                "row": None,
            }
            for source in (generation.review.preview or {}).get("sources", [])
        ],
    )
    if write is None or write.suite is None:
        raise _conflict()
    if not write.suite.documents.get("workspace_sealed", {}).get("resealed"):
        raise _unsealed()
    generation.state = Generation.State.COMPLETED
    generation.error = ""
    generation.writer_output = None
    generation.result = {
        "generated_scenarios": generated,
        "bundle_digest": digest,
        "suite_draft": {"id": str(write.suite.id), "revision": write.suite.revision},
    }
    generation.save(update_fields=["state", "result", "error", "writer_output"])


def process(generation_id, *, retry_available=False) -> dict:
    job = Generation.objects.select_related("review__owner").get(pk=generation_id)
    if job.state not in {Generation.State.QUEUED, Generation.State.RUNNING}:
        return summary(job)
    # A retry starts clean: an earlier attempt's BEFORE_GENERATION mark is not this one's.
    claimed = Generation.objects.filter(
        pk=job.pk, state=Generation.State.QUEUED
    ).update(state=Generation.State.RUNNING, error="", result={})
    if claimed:
        _notify_generation_state(job.review, Generation.State.RUNNING)
    if not claimed:
        job.refresh_from_db()
        if job.state != Generation.State.RUNNING:
            return summary(job)
    try:
        owner = job.review.owner
        if _basis(owner) != job.basis:
            raise _conflict()
        # Before the paid generation: a suite draft with no bundle to seal against fails here.
        bundle = _suite_bundle(owner)
        saved = _load_saved_writer_output(job, owner)
        if saved is None:
            from simulate.services.harness_usage import require_harness_authoring

            require_harness_authoring(str(owner.organization_id))
            result, approved, snapshot = _generate(job, owner)
            archive, digest, generated = _prepare(
                job, owner, result, approved, snapshot, bundle=bundle
            )
        else:
            result, approved, snapshot, saved_patch = saved
            archive, digest, generated = _prepare(
                job,
                owner,
                result,
                approved,
                snapshot,
                bundle=bundle,
                saved_patch=saved_patch,
            )
        _apply(job.id, archive, digest, generated)
    except Exception as exc:
        from simulate.services.harness_usage import usage_limit_error

        limit = usage_limit_error(exc)
        if limit is not None:
            exc = limit
        code = (
            exc.code
            if isinstance(exc, HostedHarnessError)
            else "source_generation_failed"
        )
        retryable = not isinstance(exc, HostedHarnessError) or exc.retryable
        running = Generation.objects.filter(pk=job.pk, state=Generation.State.RUNNING)
        if retryable and retry_available:
            if running.update(state=Generation.State.QUEUED, error=""):
                _notify_generation_state(job.review, Generation.State.QUEUED)
            raise
        state = (
            Generation.State.STALE
            if code in {"source_generation_stale", "draft_changed"}
            else Generation.State.FAILED
        )
        updates: dict[str, object] = {"state": state, "error": code}
        if isinstance(exc, _UnsealedSuiteEdits):
            # Refused before any paid call: Save of the scenario edits is not held for it.
            updates["result"] = {BEFORE_GENERATION: True}
        if not retryable:
            updates["writer_output"] = None
        if running.update(**updates):
            _notify_generation_state(job.review, state)
        if retryable:
            raise
    job.refresh_from_db()
    return summary(job)
