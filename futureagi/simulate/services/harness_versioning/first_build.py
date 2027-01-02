from __future__ import annotations

import copy
import logging
from typing import Any, NamedTuple

from django.db import transaction
from django.utils import timezone

from simulate.models import (
    AgentVersion,
    HarnessAgentVersionRuntime,
    HarnessNudge,
    HostedHarnessJob,
)
from simulate.services.harness_versioning import nudges
from simulate.services.hosted_harness import HostedHarnessError

logger = logging.getLogger(__name__)

State = HarnessNudge.State
Target = HarnessNudge.Target

FIRST_BUILD_KEY = "first_build"
REUSE_KEY = "reuse"
BASE_KEY = "first_build_base_agent_version_id"
UNREAD_KEY = "first_build_unread_agent_version_id"
CHECKING = "checking"
KEEP = "keep"
START_OVER = "start_over"
VERSION_NOT_READ = "version_not_read"
_STOPPED = (HostedHarnessJob.State.FAILED, HostedHarnessJob.State.CANCELED)
_LATER_STEPS = ("world", "scenarios", "validation", "checks")


class Rebased(NamedTuple):
    start_over: bool
    redesigned: bool
    orphan_key: str | None


def never_built_failed(job: HostedHarnessJob | None) -> bool:
    from simulate.services.harness_build_checkpoint import (
        parked_build_attempt_stopping,
    )
    from simulate.services.harness_build_retry import retryable
    from simulate.services.hosted_harness import DELETE_CANCEL_REASON

    if (
        job is None
        or job.environment_id is not None
        or job.test_execution_id is not None
        or job.environment_version_id is not None
        or job.agent_version_id is None
        or job.state not in _STOPPED
        or job.deleted
        or job.cancel_reason == DELETE_CANCEL_REASON
    ):
        return False
    metadata = (job.payload or {}).get("metadata") or {}
    if (
        metadata.get("benchmark_job")
        or metadata.get("env_hub_job")
        or metadata.get("design")
    ):
        return False
    return retryable(job) and not parked_build_attempt_stopping(job)


def _version(version_id: Any) -> AgentVersion | None:
    if not version_id:
        return None
    return AgentVersion._base_manager.filter(id=version_id).first()


def build_base(job: HostedHarnessJob) -> AgentVersion | None:
    from simulate.services.harness_design_review import stored_review
    from simulate.services.hosted_harness import frozen_build_pin

    review = stored_review(job) or {}
    metadata = (job.payload or {}).get("metadata") or {}
    for named in (review.get("agent_version_id"), metadata.get(BASE_KEY)):
        version = _version(named)
        if version is not None:
            return version
    return frozen_build_pin(job) or job.agent_version


def newest_offer(
    environment: HostedHarnessJob, base: AgentVersion
) -> AgentVersion | None:
    from simulate.services.harness_agent_versions import (
        lineage_version_ids,
        takes_values_back,
    )
    from simulate.services.hosted_harness import agent_version_pickable

    allowed = lineage_version_ids(environment, base.agent_definition_id)
    for runtime in (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition_id=base.agent_definition_id,
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
            agent_version__version_number__gt=base.version_number or 0,
            agent_version__deleted=False,
        )
        .select_related("agent_version")
        .defer("credential_blob")
        .order_by("-agent_version__version_number")
    ):
        version_id = runtime.agent_version_id
        if allowed is not None and str(version_id) not in allowed:
            continue
        if not agent_version_pickable(environment, version_id):
            continue
        if takes_values_back(environment, runtime.agent_version):
            continue
        return runtime.agent_version
    return None


def _steps_again(point: str, *, redesign: bool) -> list[str]:
    if point == "start":
        return ["reading", *(["design"] if redesign else []), *_LATER_STEPS]
    return list(_LATER_STEPS[_LATER_STEPS.index(point) :])


def _start_over(reason: str, *, redesign: bool) -> dict[str, Any]:
    return {
        "status": START_OVER,
        "runs_again_from": "start",
        "steps_again": _steps_again("start", redesign=redesign),
        "reason": reason,
    }


def _documents_fit(base: AgentVersion, new: AgentVersion) -> str:
    from simulate.services.agent_compatibility import (
        UNMEASURED,
        compare_documents,
        stored_document,
    )

    previous, current = stored_document(base), stored_document(new)
    if previous is None or current is None:
        return UNMEASURED
    return str(compare_documents(previous, current)["status"])


def _design_contract(
    review: dict[str, Any], base: AgentVersion
) -> dict[str, Any] | None:
    from simulate.services.agent_contracts import read_contract, stored_read_contract

    key = str(review.get("reviewed_contract_key") or "")
    contract = read_contract(key) if key else None
    return contract if contract is not None else stored_read_contract(base.id)


def _reading_fit(review: dict[str, Any], base: AgentVersion, contract: Any) -> str:
    from simulate.services.agent_compatibility import CLEAN, compare_contracts
    from simulate.services.agent_contracts import reading_digest

    if review.get("source_reading") and reading_digest(contract) == review.get(
        "source_reading"
    ):
        return "same_reading"
    before = _design_contract(review, base)
    if before is None:
        return "design_unreadable"
    status = str(compare_contracts(before, contract)["status"])
    return "no_tool_or_rule_change" if status == CLEAN else status


def decide_reuse(
    environment: HostedHarnessJob,
    base: AgentVersion,
    new: AgentVersion,
    *,
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from simulate.services.agent_compatibility import CLEAN
    from simulate.services.agent_contracts import stored_read_contract
    from simulate.services.harness_agent_versions import _side_row
    from simulate.services.harness_build_retry import resume_point
    from simulate.services.harness_design_review import (
        READING_FAILED,
        review_applies,
        stored_review,
    )

    review = stored_review(environment)
    reviewed = review is not None and review_applies(
        _side_row(new.id), environment.payload
    )
    if review is not None and review.get("status") == READING_FAILED:
        return _start_over("reading_failed", redesign=reviewed)
    if reviewed:
        assert review is not None
        contract = stored_read_contract(new.id)
        if contract is None:
            if (previous or {}).get("reason") == VERSION_NOT_READ:
                return dict(previous or {})
            return {
                "status": CHECKING,
                "runs_again_from": None,
                "steps_again": [],
                "reason": "reading_version",
            }
        reason = _reading_fit(review, base, contract)
        kept = reason in ("same_reading", "no_tool_or_rule_change")
    else:
        fit = _documents_fit(base, new)
        kept = fit == CLEAN
        reason = "no_tool_or_rule_change" if kept else fit
    if not kept:
        return _start_over(reason, redesign=reviewed)
    point = resume_point(environment)
    if point == "start":
        return _start_over("nothing_kept", redesign=reviewed)
    return {
        "status": KEEP,
        "runs_again_from": point,
        "steps_again": _steps_again(point, redesign=reviewed),
        "reason": reason,
    }


def _compatibility(base: AgentVersion, new: AgentVersion) -> dict[str, Any]:
    from simulate.services.agent_compatibility import (
        UNMEASURED,
        compare_documents,
        stored_document,
    )

    try:
        previous, current = stored_document(base), stored_document(new)
    except Exception as exc:  # noqa: BLE001 - a reason on the card, never a retry
        logger.warning(
            "harness_first_build_compatibility_failed version=%s error=%s",
            new.id,
            type(exc).__name__,
        )
        return {"status": UNMEASURED, "reason": "compatibility_error", "base": None}
    if previous is None or current is None:
        return {
            "status": UNMEASURED,
            "reason": "base_not_read" if previous is None else "version_not_read",
            "base": str(base.id),
        }
    return {**compare_documents(previous, current), "base": str(base.id)}


def _cards(environment: HostedHarnessJob) -> Any:
    return HarnessNudge.no_workspace_objects.filter(
        job=environment,
        target=Target.ENVIRONMENT,
        facts__first_build=True,
    )


def _schedule_reading(version_id: Any) -> None:
    from simulate.services.agent_versions import _start_contract_reading

    version = str(version_id)
    transaction.on_commit(lambda: _start_contract_reading(version), robust=True)


def offer_first_build(environment_id: Any) -> HarnessNudge | None:
    environment = nudges._head(environment_id)
    if not nudges.nudges_enabled() or not never_built_failed(environment):
        return None
    assert environment is not None
    base = build_base(environment)
    new = newest_offer(environment, base) if base is not None else None
    if base is None or new is None:
        return None
    if (
        _cards(environment)
        .filter(
            trigger_agent_version_id=new.id,
            base_agent_version_id=base.id,
            state__in=(State.ANSWERED_NO, State.APPLIED),
        )
        .exists()
    ):
        return None
    open_card: HarnessNudge | None = (
        _cards(environment)
        .filter(
            state=State.PENDING,
            trigger_agent_version_id=new.id,
            base_agent_version_id=base.id,
        )
        .first()
    )
    previous = (open_card.facts or {}).get(REUSE_KEY) if open_card else None
    if (
        open_card is not None
        and (previous or {}).get("status") not in (None, CHECKING)
        and (previous or {}).get("reason") != VERSION_NOT_READ
    ):
        return open_card
    reuse = decide_reuse(environment, base, new, previous=previous)
    facts: dict[str, Any] = {}
    if open_card is None:
        facts = nudges.diff_facts(environment, base, new)
        if nudges.facts_empty(facts):
            return None
        facts["compatibility"] = _compatibility(base, new)
    with transaction.atomic():
        locked = nudges._head(environment_id, lock=True)
        if not never_built_failed(locked):
            return None
        assert locked is not None
        if open_card is not None:
            card = (
                HarnessNudge.no_workspace_objects.select_for_update()
                .filter(id=open_card.id, state=State.PENDING)
                .first()
            )
            if card is None:
                return None
            card.facts = {**(card.facts or {}), REUSE_KEY: reuse}
            card.save(update_fields=["facts", "updated_at"])
        else:
            card = nudges.upsert_nudge(
                locked,
                Target.ENVIRONMENT,
                facts={
                    **facts,
                    "agent_default_moved": locked.agent_version_id == new.id,
                    FIRST_BUILD_KEY: True,
                    REUSE_KEY: reuse,
                },
                trigger_agent_version_id=new.id,
                base_agent_version_id=base.id,
            )
        if reuse["status"] == CHECKING:
            _schedule_reading(new.id)
    logger.info(
        "harness_first_build_offer environment=%s trigger=%s reuse=%s",
        environment_id,
        new.id,
        reuse["status"],
    )
    return card


def close_stale_cards(environment_id: Any) -> list[str]:
    with transaction.atomic():
        locked = nudges._head(environment_id, lock=True)
        if locked is None or never_built_failed(locked):
            return []
        return nudges._close(_cards(locked).filter(state=State.PENDING), State.REPLACED)


def after_version_read(version_id: Any, *, read: bool) -> None:
    from simulate.services.harness_agent_versions import _side_row
    from simulate.services.harness_design_review import review_applies

    waiting = list(
        HarnessNudge.no_workspace_objects.filter(
            trigger_agent_version_id=version_id,
            target=Target.ENVIRONMENT,
            state=State.PENDING,
            facts__first_build=True,
            facts__reuse__status=CHECKING,
        ).values_list("id", "job_id")
    )
    if not read:
        _mark_unread(version_id)
    for card_id, environment_id in waiting:
        if read:
            nudges.schedule_reconcile(environment_id)
            continue
        with transaction.atomic():
            card = (
                HarnessNudge.no_workspace_objects.select_for_update()
                .filter(id=card_id, state=State.PENDING)
                .first()
            )
            if card is None:
                continue
            card.facts = {
                **(card.facts or {}),
                REUSE_KEY: _start_over(
                    VERSION_NOT_READ,
                    redesign=review_applies(_side_row(version_id)),
                ),
            }
            card.save(update_fields=["facts", "updated_at"])


def _mark_unread(version_id: Any) -> None:
    from simulate.services.hosted_harness import BUILD_PIN_KEY

    heads = HostedHarnessJob.no_workspace_objects.filter(
        environment__isnull=True,
        test_execution__isnull=True,
        environment_version__isnull=True,
        state__in=_STOPPED,
        **{
            f"payload__metadata__{BUILD_PIN_KEY}": str(version_id),
            "payload__metadata__has_key": BASE_KEY,
        },
    ).values_list("id", flat=True)
    for head_id in list(heads):
        with transaction.atomic():
            locked = nudges._head(head_id, lock=True)
            moved = moved_build(locked)
            if moved is None or str(moved[1].id) != str(version_id):
                continue
            assert locked is not None
            metadata = dict((locked.payload or {}).get("metadata") or {})
            metadata[UNREAD_KEY] = str(version_id)
            locked.payload = {**(locked.payload or {}), "metadata": metadata}
            locked.save(update_fields=["payload", "updated_at"])


def move_first_build(
    locked: HostedHarnessJob, version: AgentVersion, *, user: Any, answered: bool
) -> None:
    from simulate.services.harness_agent_versions import (
        _side_row,
        apply_agent_version,
        hand_move,
        own_credential_set,
    )
    from simulate.services.harness_design_review import move_build_to
    from simulate.services.harness_versioning.versions import move_agent
    from simulate.services.hosted_harness import BUILD_PIN_KEY

    base = build_base(locked)
    if locked.agent_version_id != version.id:
        move_agent(locked, version, moved=hand_move(user, version.id))
    runtime = _side_row(version.id)
    if runtime is not None:
        move_build_to(locked, runtime)
    payload = copy.deepcopy(locked.payload or {})
    if runtime is not None and own_credential_set(runtime):
        apply_agent_version(payload, runtime, environment_id=locked.id)
    metadata = dict(payload.get("metadata") or {})
    metadata[BUILD_PIN_KEY] = str(version.id)
    if answered or base is None or base.id == version.id:
        metadata.pop(BASE_KEY, None)
        metadata.pop(UNREAD_KEY, None)
    else:
        metadata.setdefault(BASE_KEY, str(base.id))
    payload["metadata"] = metadata
    locked.payload = payload
    locked.save(update_fields=["payload", "updated_at"])


def follow_default(locked: HostedHarnessJob, *, user: Any) -> None:
    from simulate.services.hosted_harness import frozen_build_pin

    version = locked.agent_version
    pinned = frozen_build_pin(locked)
    if version is None or (pinned is not None and pinned.id == version.id):
        return
    move_first_build(locked, version, user=user, answered=False)
    nudges.schedule_reconcile(locked.id)
    logger.info(
        "harness_first_build_pin_moved environment=%s to=%s", locked.id, version.id
    )


def is_first_build_card(nudge: HarnessNudge | None) -> bool:
    return nudge is not None and bool((nudge.facts or {}).get(FIRST_BUILD_KEY))


def _not_stopped() -> HostedHarnessError:
    return HostedHarnessError(
        "first_build_not_stopped",
        "This build isn't stopped any more; refresh to see where it is",
        status_code=409,
    )


def _still_checking(label: str) -> HostedHarnessError:
    return HostedHarnessError(
        "first_build_still_checking",
        f"Still checking what {label} changes; try again in a moment",
        status_code=409,
    )


def _forget_frozen_build(locked: HostedHarnessJob) -> None:
    metadata = dict((locked.payload or {}).get("metadata") or {})
    removed = [
        metadata.pop(key, None)
        for key in ("authoring_object_key", "authoring_revision")
    ]
    if not any(removed):
        return
    locked.payload = {**(locked.payload or {}), "metadata": metadata}
    locked.save(update_fields=["payload", "updated_at"])


def _label(version: AgentVersion) -> str:
    from simulate.services.harness_versioning import read as reads

    return reads._agent_label(version.version_name, version.version_number) or (
        "the newer version"
    )


def _settle(locked: HostedHarnessJob) -> None:
    metadata = dict((locked.payload or {}).get("metadata") or {})
    removed = [metadata.pop(key, None) for key in (BASE_KEY, UNREAD_KEY)]
    if not any(removed):
        return
    locked.payload = {**(locked.payload or {}), "metadata": metadata}
    locked.save(update_fields=["payload", "updated_at"])


def rebase_on(
    locked: HostedHarnessJob,
    version: AgentVersion,
    *,
    reuse: dict[str, Any],
    request: Any,
) -> Rebased:
    from simulate.services.connected_agent_config import refuse_unready_pin
    from simulate.services.harness_agent_versions import _side_row
    from simulate.services.harness_build_retry import (
        _prepare_resume_metadata,
        _read_sources_again,
    )
    from simulate.services.harness_design_review import (
        carry_design_to,
        read_design_again,
        review_applies,
        stored_review,
    )

    runtime = _side_row(version.id)
    _settle(locked)
    if reuse.get("status") == KEEP:
        if runtime is not None:
            carry_design_to(locked, runtime)
        return Rebased(start_over=False, redesigned=False, orphan_key=None)
    redesign = (
        runtime is not None
        and stored_review(locked) is not None
        and review_applies(runtime, locked.payload)
    )
    if redesign:
        refuse_unready_pin(locked)
    _forget_frozen_build(locked)
    payload, orphan_key = _prepare_resume_metadata(
        locked, point="start", start_over=True
    )
    locked.payload = payload
    locked.save(update_fields=["payload", "updated_at"])
    if runtime is None or not redesign:
        return Rebased(start_over=True, redesigned=False, orphan_key=orphan_key)
    read_design_again(locked, runtime)
    _read_sources_again(request, locked)
    return Rebased(start_over=True, redesigned=True, orphan_key=orphan_key)


def moved_build(
    job: HostedHarnessJob | None,
) -> tuple[AgentVersion, AgentVersion] | None:
    from simulate.services.hosted_harness import frozen_build_pin

    if job is None or not never_built_failed(job):
        return None
    moved_from = ((job.payload or {}).get("metadata") or {}).get(BASE_KEY)
    pinned = frozen_build_pin(job)
    if not moved_from or pinned is None or str(pinned.id) == str(moved_from):
        return None
    base = build_base(job)
    if base is None or base.id == pinned.id:
        return None
    return base, pinned


def _plain_reuse(
    locked: HostedHarnessJob,
    base: AgentVersion,
    pinned: AgentVersion,
    *,
    start_over: bool,
) -> dict[str, Any]:
    from simulate.services.harness_agent_versions import _side_row
    from simulate.services.harness_design_review import review_applies, stored_review

    redesign = review_applies(_side_row(pinned.id), locked.payload)
    if start_over:
        return _start_over(
            "asked", redesign=redesign and stored_review(locked) is not None
        )
    unread = ((locked.payload or {}).get("metadata") or {}).get(UNREAD_KEY)
    previous = (
        _start_over(VERSION_NOT_READ, redesign=redesign)
        if str(unread or "") == str(pinned.id)
        else None
    )
    return decide_reuse(locked, base, pinned, previous=previous)


def rebase_moved_build(
    job: HostedHarnessJob, *, request: Any, start_over: bool
) -> Rebased | None:
    from simulate.services.agent_versions import _start_contract_reading
    from simulate.services.harness_releases import _remove

    if moved_build(job) is None:
        return None
    checking: AgentVersion | None = None
    rebased: Rebased | None = None
    with transaction.atomic():
        locked = nudges._head(job.id, lock=True)
        moved = moved_build(locked)
        if moved is None:
            return None
        assert locked is not None
        base, pinned = moved
        reuse = _plain_reuse(locked, base, pinned, start_over=start_over)
        if reuse["status"] == CHECKING:
            checking = pinned
        else:
            rebased = rebase_on(locked, pinned, reuse=reuse, request=request)
            nudges._close(_cards(locked).filter(state=State.PENDING), State.REPLACED)
    if checking is not None:
        _start_contract_reading(str(checking.id))
        raise _still_checking(_label(checking))
    assert rebased is not None
    if rebased.orphan_key:
        _remove(rebased.orphan_key)
    logger.info(
        "harness_first_build_rebased environment=%s to=%s start_over=%s redesigned=%s",
        job.id,
        pinned.id,
        rebased.start_over,
        rebased.redesigned,
    )
    return rebased


def _lock_card(locked: HostedHarnessJob, nudge_id: Any) -> HarnessNudge:
    card = (
        HarnessNudge.no_workspace_objects.select_for_update()
        .filter(job=locked, id=nudge_id)
        .first()
    )
    if card is None or not is_first_build_card(card):
        raise nudges.nudge_not_found()
    if card.state != State.PENDING:
        raise nudges._closed(card)
    return card


def answer_first_build(
    environment: HostedHarnessJob, nudge_id: Any, *, user: Any, request: Any
) -> HarnessNudge:
    from simulate.services.harness_agent_versions import (
        _side_row,
        browser_gate,
    )
    from simulate.services.harness_build_retry import (
        _refuse_while_workflow_exits,
        retry_failed_build,
    )
    from simulate.services.harness_releases import _remove
    from simulate.services.harness_usage import require_harness_authoring
    from simulate.services.hosted_harness import agent_version_pickable
    from simulate.services.hosted_harness_ingress import _public_base_url

    require_harness_authoring(str(environment.organization_id))
    head = nudges._head(environment.id)
    if head is None:
        raise nudges.nudge_not_found()
    _refuse_while_workflow_exits(head)
    with transaction.atomic():
        locked = nudges._head(environment.id, lock=True)
        assert locked is not None
        card = _lock_card(locked, nudge_id)
        if not never_built_failed(locked):
            raise _not_stopped()
        version = card.trigger_agent_version
        label = nudges._trigger_label(card) or "the newer version"
        reuse = dict((card.facts or {}).get(REUSE_KEY) or {})
        if reuse.get("status") == CHECKING:
            raise _still_checking(label)
        if version is None or not agent_version_pickable(locked, version.id):
            raise HostedHarnessError(
                "version_not_pickable",
                "This agent version can't be used for this build any more",
                status_code=409,
                details={"piece": "agent"},
            )
        browser_gate(_side_row(version.id), payload=locked.payload)
        move_first_build(locked, version, user=user, answered=True)
        rebased = rebase_on(locked, version, reuse=reuse, request=request)
    if rebased.orphan_key:
        _remove(rebased.orphan_key)
    point = "start"
    if not rebased.redesigned:
        _, point = retry_failed_build(
            locked,
            user=user,
            base_url=_public_base_url(request),
            request=request,
            start_over=rebased.start_over,
        )
    with transaction.atomic():
        nudges._head(environment.id, lock=True)
        applied: HarnessNudge | None = (
            HarnessNudge.no_workspace_objects.select_for_update()
            .filter(id=card.id)
            .first()
        )
        if applied is not None and applied.state == State.PENDING:
            now = timezone.now()
            applied.state = State.APPLIED
            applied.answered_by = user
            applied.answered_at = now
            applied.closed_at = now
            applied.summary = {
                FIRST_BUILD_KEY: True,
                "runs_again_from": point,
                "reuse": reuse.get("status"),
            }
            applied.save(
                update_fields=[
                    "state",
                    "answered_by",
                    "answered_at",
                    "closed_at",
                    "summary",
                    "updated_at",
                ]
            )
    logger.info(
        "harness_first_build_answered environment=%s nudge=%s reuse=%s from=%s",
        environment.id,
        nudge_id,
        reuse.get("status"),
        point,
    )
    return applied or card
