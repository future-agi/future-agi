from __future__ import annotations

import ast
import uuid
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models import Organization
from simulate.models import HostedHarnessJob, SandboxSlot
from simulate.services import sandbox_admission, sandbox_limits
from simulate.services.hosted_harness import (
    create_hosted_job,
    request_cancellation,
)
from simulate.services.hosted_sandbox import SandboxCapacityError
from simulate.tests.hosted_job_payloads import hosted_job_payload


def _make_org(name: str) -> Organization:
    return Organization.objects.create(name=name)


def _make_job(
    org: Organization,
    *,
    state: str = HostedHarnessJob.State.QUEUED,
    metadata_extra: dict | None = None,
) -> HostedHarnessJob:
    payload = hosted_job_payload()
    if metadata_extra:
        payload.setdefault("metadata", {}).update(metadata_extra)
    job, _ = create_hosted_job(
        org,
        payload,
        idempotency_key=f"test-{uuid.uuid4()}",
    )
    if job.state != state:
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(state=state)
        job.refresh_from_db()
    return job


@pytest.mark.django_db
def test_platform_limit_2x_burst_completes_with_zero_capacity_failures(settings):
    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 4
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 10

    org = _make_org("burst-org")
    jobs = [_make_job(org) for _ in range(8)]

    active_slots: dict[str, str] = {}
    completed: set[str] = set()
    peak_active = 0

    for _round in range(20):
        for job in jobs:
            jid = str(job.id)
            if jid in completed or jid in active_slots:
                continue
            decision = sandbox_admission.try_acquire_hosted_job_slot(jid)
            if decision.admitted:
                assert decision.slot_id is not None
                sandbox_admission.activate_slot(
                    decision.slot_id,
                    provider_ref=f"sbx-{jid}",
                    ttl_seconds=600,
                    kind=SandboxSlot.Kind.HOSTED_JOB,
                    owner_id=jid,
                    organization_id=org.id,
                )
                active_slots[jid] = f"sbx-{jid}"
                peak_active = max(peak_active, len(active_slots))
        assert peak_active <= 4
        if active_slots:
            done_jid, ref = next(iter(active_slots.items()))
            sandbox_admission.release_slot_by_provider_ref(ref, reason="deleted")
            del active_slots[done_jid]
            completed.add(done_jid)
        if len(completed) == len(jobs):
            break

    assert len(completed) == 8
    assert peak_active == 4
    assert (
        SandboxSlot.no_workspace_objects.filter(
            state__in=(
                SandboxSlot.State.WAITING,
                SandboxSlot.State.ACQUIRING,
                SandboxSlot.State.ACTIVE,
            )
        ).count()
        == 0
    )


@pytest.mark.django_db
def test_per_org_cap_and_multi_org_fairness_and_scoped_positions(settings):
    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 6
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 2

    org_a = _make_org("org-a")
    org_b = _make_org("org-b")

    jobs_a = [_make_job(org_a) for _ in range(4)]
    jobs_b = [_make_job(org_b) for _ in range(2)]

    # Org A fills its cap of 2; jobs 3 and 4 wait with org-scoped positions 1, 2.
    assert sandbox_admission.try_acquire_hosted_job_slot(str(jobs_a[0].id)).admitted
    assert sandbox_admission.try_acquire_hosted_job_slot(str(jobs_a[1].id)).admitted

    w3 = sandbox_admission.try_acquire_hosted_job_slot(str(jobs_a[2].id))
    w4 = sandbox_admission.try_acquire_hosted_job_slot(str(jobs_a[3].id))
    assert not w3.admitted and w3.wait_reason == SandboxSlot.WaitReason.ORG_CAPACITY
    assert w3.queue_position == 1
    assert not w4.admitted and w4.wait_reason == SandboxSlot.WaitReason.ORG_CAPACITY
    assert w4.queue_position == 2

    # Org B starts both jobs immediately while Org A's extra jobs wait.
    assert sandbox_admission.try_acquire_hosted_job_slot(str(jobs_b[0].id)).admitted
    assert sandbox_admission.try_acquire_hosted_job_slot(str(jobs_b[1].id)).admitted

    jobs_a[2].refresh_from_db()
    assert jobs_a[2].state == HostedHarnessJob.State.WAITING_FOR_CAPACITY
    summary_a3 = sandbox_admission.get_capacity_queue_summary(jobs_a[2])
    assert summary_a3 is not None
    assert summary_a3["state"] == "waiting_for_capacity"
    assert summary_a3["reason"] == "org_capacity"
    assert summary_a3["position"] == 1


@pytest.mark.django_db
def test_plan_tier_resolver_overrides_and_fail_closed(settings, monkeypatch):
    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 50
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5
    settings.HOSTED_SANDBOX_MAX_JOBS_BY_PLAN = {
        "free": 2,
        "pro": 6,
        "enterprise": 20,
    }
    org = _make_org("plan-org")

    class _FakeResolver:
        def __init__(self, tier=None, boom=False):
            self.tier = tier
            self.boom = boom

        def get_org_plan_tier(self, _org_id):
            if self.boom:
                raise RuntimeError("billing down")
            return self.tier

    monkeypatch.setattr(sandbox_limits, "is_oss", lambda: False)
    try:
        sandbox_limits.clear_plan_tier_cache()
        sandbox_limits.register_org_plan_tier_resolver(_FakeResolver(tier="enterprise"))
        assert sandbox_limits.resolve_org_hosted_job_limit(org.id) == 20

        sandbox_limits.clear_plan_tier_cache()
        sandbox_limits.register_org_plan_tier_resolver(_FakeResolver(boom=True))
        assert sandbox_limits.resolve_org_hosted_job_limit(org.id) == 2

        settings.HOSTED_SANDBOX_ORG_LIMIT_OVERRIDES = {str(org.id): 12}
        assert sandbox_limits.resolve_org_hosted_job_limit(org.id) == 12

        settings.HOSTED_SANDBOX_ORG_LIMIT_OVERRIDES = {str(org.id): 0}
        with pytest.raises(sandbox_limits.OrgSandboxLimitDisabled):
            sandbox_limits.resolve_org_hosted_job_limit(org.id)

        # Under OSS mode the plan resolver is never invoked; defaults and overrides apply.
        monkeypatch.setattr(sandbox_limits, "is_oss", lambda: True)
        settings.HOSTED_SANDBOX_ORG_LIMIT_OVERRIDES = {}
        sandbox_limits.clear_plan_tier_cache()
        sandbox_limits.register_org_plan_tier_resolver(_FakeResolver(boom=True))
        assert sandbox_limits.resolve_org_hosted_job_limit(org.id) == 5
    finally:
        sandbox_limits.register_org_plan_tier_resolver(
            sandbox_limits.NullOrgPlanTierResolver()
        )
        sandbox_limits.clear_plan_tier_cache()


@pytest.mark.django_db
def test_non_hosted_yield_and_fifo_aging(settings):
    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 4
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 4

    org = _make_org("starve-org")
    # Fill 3 non-hosted slots (0 hosted active < P // 2 = 2), leaving 1 free slot.
    for i in range(3):
        slot = sandbox_admission.acquire_platform_slot(
            SandboxSlot.Kind.CHAT, f"chat-{i}", organization_id=org.id
        )
        assert slot is not None

    # Enqueue 1 ready hosted waiter (simulating a polling hosted job).
    waiting_job = _make_job(org, state=HostedHarnessJob.State.WAITING_FOR_CAPACITY)
    now = timezone.now()
    SandboxSlot.no_workspace_objects.create(
        organization=org,
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(waiting_job.id),
        state=SandboxSlot.State.WAITING,
        wait_reason=SandboxSlot.WaitReason.PLATFORM_CAPACITY,
        enqueued_at=now - timedelta(seconds=10),
        wait_heartbeat_at=now,
    )

    # Another non-hosted caller must yield so the hosted waiter can take the free slot.
    blocked = sandbox_admission.acquire_platform_slot(
        SandboxSlot.Kind.CHAT,
        "chat-new",
        organization_id=org.id,
        caller_enqueued_at=now,
    )
    assert blocked is None

    # The waiting hosted job acquires the slot and moves to ADMITTED.
    decision = sandbox_admission.try_acquire_hosted_job_slot(str(waiting_job.id))
    assert decision.admitted
    waiting_job.refresh_from_db()
    assert waiting_job.state == HostedHarnessJob.State.ADMITTED
    assert waiting_job.current_stage == "admitted"


@pytest.mark.django_db
def test_cancel_and_soft_delete_while_waiting_for_capacity(settings):
    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 1
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 2

    org = _make_org("cancel-org")
    job1 = _make_job(org)
    job2 = _make_job(org)
    job3 = _make_job(org)

    assert sandbox_admission.try_acquire_hosted_job_slot(str(job1.id)).admitted
    w2 = sandbox_admission.try_acquire_hosted_job_slot(str(job2.id))
    w3 = sandbox_admission.try_acquire_hosted_job_slot(str(job3.id))
    assert not w2.admitted and w2.queue_position == 1
    assert not w3.admitted and w3.queue_position == 2

    # Window 1 cancel on WAITING_FOR_CAPACITY settles inline to CANCELED & shifts job3 up.
    job2.refresh_from_db()
    canceled = request_cancellation(job2, "user_canceled")
    assert canceled.state == HostedHarnessJob.State.CANCELED
    assert SandboxSlot.no_workspace_objects.filter(
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(job2.id),
        state=SandboxSlot.State.RELEASED,
    ).exists()
    job3.refresh_from_db()
    summary3 = sandbox_admission.get_capacity_queue_summary(job3)
    assert summary3 is not None and summary3["position"] == 1

    # Soft-deleted job must return decision="canceled" cleanly instead of raising DoesNotExist.
    HostedHarnessJob._base_manager.filter(id=job3.id).update(deleted=True)
    res = sandbox_admission.try_acquire_hosted_job_slot(str(job3.id))
    assert res.canceled is True


@pytest.mark.django_db
def test_activate_slot_fallback_insert_on_expired_acquiring_and_reconcile(settings):
    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 2
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    org = _make_org("fallback-org")
    job = _make_job(org)
    decision = sandbox_admission.try_acquire_hosted_job_slot(str(job.id))
    assert decision.admitted and decision.slot_id is not None

    # Simulate reconciler expiring ACQUIRING seconds before provider.create() returns.
    SandboxSlot.no_workspace_objects.filter(id=decision.slot_id).update(
        state=SandboxSlot.State.RELEASED,
        released_at=timezone.now(),
        release_reason="lease_expired",
    )
    sandbox_admission.activate_slot(
        decision.slot_id,
        provider_ref="sbx-late-return",
        ttl_seconds=600,
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(job.id),
        organization_id=org.id,
    )
    assert SandboxSlot.no_workspace_objects.filter(
        provider_ref="sbx-late-return",
        state=SandboxSlot.State.ACTIVE,
    ).exists()


@pytest.mark.django_db
def test_validation_overdue_excludes_waiting_for_capacity():
    from simulate.services.harness_versioning import validation

    org = _make_org("val-org")
    job = _make_job(
        org,
        state=HostedHarnessJob.State.WAITING_FOR_CAPACITY,
        metadata_extra={"certify_only": True},
    )
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        created_at=timezone.now() - timedelta(hours=6)
    )
    job.refresh_from_db()
    assert validation.overdue(job) is False


def test_ast_sandbox_create_callers_use_sandbox_admission():
    services_dir = Path(__file__).resolve().parents[1] / "services"
    allowed_unadmitted_files = {
        services_dir / "hosted_sandbox" / "e2b.py",
        services_dir / "hosted_sandbox" / "daytona.py",
        services_dir / "hosted_sandbox" / "base.py",
    }
    # Legacy unused method kept for fixture compatibility; never invoked in production.
    allowed_unadmitted_funcs = {("hosted_harness_gateway.py", "author")}
    admission_call_names = {
        "acquire_platform_slot",
        "_acquire_slot_inline_for_launch",
        "try_acquire_hosted_job_slot",
        "refresh_acquiring_lease",
        "activate_slot",
        "_boot_slot",
    }

    def _is_sandbox_create(call: ast.Call) -> bool:
        func = call.func
        if not (isinstance(func, ast.Attribute) and func.attr == "create"):
            return False
        val = func.value
        if isinstance(val, ast.Name) and val.id in {"provider", "client"}:
            return True
        if (
            isinstance(val, ast.Attribute)
            and val.attr in {"provider", "client"}
            and isinstance(val.value, ast.Name)
            and val.value.id == "self"
        ):
            return True
        return False

    def _calls_admission(fn_node: ast.AST) -> bool:
        for sub in ast.walk(fn_node):
            if isinstance(sub, ast.Call):
                name = (
                    sub.func.id
                    if isinstance(sub.func, ast.Name)
                    else (
                        sub.func.attr if isinstance(sub.func, ast.Attribute) else None
                    )
                )
                if name in admission_call_names:
                    return True
        return False

    violators: list[str] = []
    for py_file in services_dir.rglob("*.py"):
        if py_file in allowed_unadmitted_files:
            continue
        rel = str(py_file.relative_to(services_dir))
        source = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py_file))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if (rel, node.name) in allowed_unadmitted_funcs:
                continue
            if any(
                isinstance(sub, ast.Call) and _is_sandbox_create(sub)
                for sub in ast.walk(node)
            ):
                if not _calls_admission(node):
                    violators.append(f"{rel}:{node.name}")
    assert violators == []
    assert SandboxCapacityError("429", status_code=429).status_code == 429


@pytest.mark.django_db
def test_retry_wait_capacity_marker_vs_fresh_waiting_job(settings):
    from simulate.services.hosted_harness import _settle_delivered_retry

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 1
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5

    org = _make_org("retry-marker-org")
    blocker = _make_job(org)
    assert sandbox_admission.try_acquire_hosted_job_slot(str(blocker.id)).admitted

    retry_job = _make_job(org, state=HostedHarnessJob.State.RETRY_WAIT)
    HostedHarnessJob.no_workspace_objects.filter(id=retry_job.id).update(
        current_attempt_number=1
    )
    dec = sandbox_admission.try_acquire_hosted_job_slot(str(retry_job.id))
    assert not dec.admitted
    retry_job.refresh_from_db()
    assert retry_job.state == HostedHarnessJob.State.WAITING_FOR_CAPACITY
    assert (
        retry_job.payload["metadata"][sandbox_admission.CAPACITY_WAIT_FROM_KEY]
        == sandbox_admission.CAPACITY_WAIT_FROM_RETRY
    )

    # A WAITING_FOR_CAPACITY job WITHOUT the retry_wait marker (e.g. a rerun)
    # must never be settled by _settle_delivered_retry.
    rerun_job = _make_job(org, state=HostedHarnessJob.State.WAITING_FOR_CAPACITY)
    assert _settle_delivered_retry(rerun_job, None) is None


@pytest.mark.django_db
def test_reconcile_sandbox_slots_cleans_expired_terminal_and_abandoned_slots():
    org = _make_org("reconcile-org")
    now = timezone.now()

    expired_active = SandboxSlot.no_workspace_objects.create(
        organization=org,
        kind=SandboxSlot.Kind.CHAT,
        owner_id="chat-expired",
        state=SandboxSlot.State.ACTIVE,
        provider_ref="sbx-expired",
        enqueued_at=now - timedelta(hours=2),
        acquired_at=now - timedelta(hours=2),
        lease_expires_at=now - timedelta(minutes=1),
    )
    terminal_job = _make_job(org, state=HostedHarnessJob.State.FAILED)
    terminal_acquiring = SandboxSlot.no_workspace_objects.create(
        organization=org,
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(terminal_job.id),
        state=SandboxSlot.State.ACQUIRING,
        enqueued_at=now - timedelta(minutes=2),
        acquired_at=now - timedelta(minutes=2),
        lease_expires_at=now + timedelta(minutes=5),
    )
    abandoned_wait = SandboxSlot.no_workspace_objects.create(
        organization=org,
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(uuid.uuid4()),
        state=SandboxSlot.State.WAITING,
        wait_reason=SandboxSlot.WaitReason.PLATFORM_CAPACITY,
        enqueued_at=now - timedelta(minutes=20),
        wait_heartbeat_at=now - timedelta(minutes=20),
    )

    stats = sandbox_admission.reconcile_sandbox_slots()
    assert stats["expired"] >= 1
    assert stats["reconciled_acquiring"] >= 1
    assert stats["reconciled_waiting"] >= 1

    expired_active.refresh_from_db()
    terminal_acquiring.refresh_from_db()
    abandoned_wait.refresh_from_db()
    assert expired_active.state == SandboxSlot.State.RELEASED
    assert expired_active.release_reason == "lease_expired"
    assert terminal_acquiring.state == SandboxSlot.State.RELEASED
    assert terminal_acquiring.release_reason == "reconciled_terminal"
    assert abandoned_wait.state == SandboxSlot.State.RELEASED
    assert abandoned_wait.release_reason == "canceled"


@pytest.mark.django_db
def test_serialize_job_waiting_precedence_and_batch_summary_zero_n_plus_one(
    settings, django_assert_num_queries
):
    from simulate.services.harness_provider import serialize_job

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 1
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 10

    org = _make_org("batch-org")
    blocker = _make_job(org)
    assert sandbox_admission.try_acquire_hosted_job_slot(str(blocker.id)).admitted

    waiting_jobs = []
    for _ in range(5):
        j = _make_job(org)
        dec = sandbox_admission.try_acquire_hosted_job_slot(str(j.id))
        assert not dec.admitted
        j.refresh_from_db()
        waiting_jobs.append(j)

    serialized = serialize_job(waiting_jobs[0])
    assert serialized["status"]["stage"] == "waiting_for_capacity"
    cq = serialized["status"]["capacity_queue"]
    assert cq["state"] == "waiting_for_capacity"
    assert cq["position"] == 1
    assert cq["reason"] == "platform_capacity"
    assert isinstance(cq["queued_at"], str)

    with django_assert_num_queries(2):
        summaries = sandbox_admission.batch_capacity_queue_summaries(
            [j.id for j in waiting_jobs]
        )
    assert [summaries[str(j.id)]["position"] for j in waiting_jobs] == [1, 2, 3, 4, 5]


@pytest.mark.django_db
def test_non_hosted_callers_share_platform_cap_and_pause_stale_sweeps(settings):
    from types import SimpleNamespace

    from simulate.models import (
        AgentFixRun,
        HostedHarnessConversation,
        HostedHarnessConversationLease,
    )
    from simulate.selectors.agent_fix import queue_deadline
    from simulate.services import (
        agent_reading_sandbox,
        harness_design_review,
        hosted_harness_conversation,
        hosted_harness_gateway,
        rl_test_trials,
    )
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.tasks.harness_agent_versions import read_agent_for_design_review

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 1
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5

    org = _make_org("shared-cap-org")
    blocker = _make_job(org)
    assert sandbox_admission.try_acquire_hosted_job_slot(str(blocker.id)).admitted

    # 1. Chat deferral: STARTING -> EXPIRED (not DEGRADED), WAITING slot created,
    #    and _past_give_up() pauses while fresh WAITING slot exists.
    conv_job = _make_job(org)
    conv, _ = HostedHarnessConversation.no_workspace_objects.get_or_create(
        job=conv_job,
        defaults={
            "organization": org,
            "state": HostedHarnessConversation.State.STARTING,
            "last_activity_at": timezone.now(),
        },
    )
    lease = HostedHarnessConversationLease.no_workspace_objects.create(
        conversation=conv,
        provider_ref="",
        state=HostedHarnessConversationLease.State.STARTING,
        token_hash=uuid.uuid4().hex,
        fence_hash=uuid.uuid4().hex,
        expires_at=timezone.now() + timedelta(minutes=10),
    )
    hosted_harness_gateway.HostedHarnessGateway._defer_chat_start(
        conv.id, lease.fence_hash, organization_id=org.id
    )
    lease.refresh_from_db()
    assert lease.state == HostedHarnessConversationLease.State.EXPIRED
    assert SandboxSlot.no_workspace_objects.filter(
        kind=SandboxSlot.Kind.CHAT,
        owner_id=str(conv.id),
        state=SandboxSlot.State.WAITING,
    ).exists()
    old_msg = SimpleNamespace(
        created_at=timezone.now() - timedelta(minutes=25),
        conversation_id=conv.id,
    )
    assert (
        hosted_harness_conversation._past_give_up(conv, old_msg, lease, timezone.now())
        is False
    )

    # 2. Epoch queue_deadline extends while capacity wait is recorded in engine_notes.
    base_fix = SimpleNamespace(
        id=uuid.uuid4(),
        state=AgentFixRun.State.QUEUED,
        request={
            "target_scenario_keys": ["refund-request"],
            "failing_sub_goals": ["refund_issued"],
            "surfaces": ["prompt"],
            "budget_usd": 5,
            "max_minutes": 15,
        },
        engine_notes={},
        created_at=timezone.now() - timedelta(minutes=25),
    )
    paused_fix = SimpleNamespace(
        id=base_fix.id,
        state=AgentFixRun.State.QUEUED,
        request=base_fix.request,
        engine_notes={
            "capacity_wait_started_at": (
                timezone.now() - timedelta(minutes=20)
            ).isoformat(),
        },
        created_at=base_fix.created_at,
    )
    assert queue_deadline(paused_fix) > queue_deadline(base_fix)

    # 3. Design-review reading: AgentReadingCapacityDeferred skips open_review_after_reading,
    #    returns "capacity_deferred", and fail_stale_reading pauses while fresh WAITING slot exists.
    review_job = _make_job(
        org,
        state=HostedHarnessJob.State.RECEIVED,
        metadata_extra={
            "design_review": {
                "status": harness_design_review.READING,
                "reading_started_at": (
                    timezone.now() - timedelta(minutes=25)
                ).isoformat(),
            }
        },
    )
    sandbox_admission.upsert_waiting_slot(
        SandboxSlot.Kind.AGENT_READING,
        f"design:{review_job.id}:abc123",
        organization_id=org.id,
        wait_reason=SandboxSlot.WaitReason.PLATFORM_CAPACITY,
    )
    with (
        patch("simulate.tasks.harness_agent_versions.close_old_connections"),
        patch(
            "simulate.services.harness_design_review.reading_version_id",
            return_value=str(uuid.uuid4()),
        ),
        patch(
            "simulate.tasks.harness_agent_versions._read_contract",
            side_effect=sandbox_admission.AgentReadingCapacityDeferred(
                retry_after_seconds=30.0
            ),
        ),
        patch(
            "simulate.services.harness_design_review.open_review_after_reading"
        ) as open_review,
    ):
        assert (
            read_agent_for_design_review._original_func(str(review_job.id))
            == "capacity_deferred"
        )
    open_review.assert_not_called()
    review_job.refresh_from_db()
    assert harness_design_review.fail_stale_reading(review_job) is False

    # 4. Agent reading contract task schedules 30s start_delay on AgentReadingCapacityDeferred.
    from simulate.tasks.harness_agent_versions import (
        read_harness_agent_version_contract,
    )

    scheduled_kwargs: list[dict] = []
    with (
        patch("simulate.tasks.harness_agent_versions.close_old_connections"),
        patch(
            "simulate.tasks.harness_agent_versions._read_contract",
            side_effect=sandbox_admission.AgentReadingCapacityDeferred(
                retry_after_seconds=30.0
            ),
        ),
        patch.object(
            read_harness_agent_version_contract,
            "apply_async",
            side_effect=lambda **kw: scheduled_kwargs.append(kw),
        ),
    ):
        assert (
            read_harness_agent_version_contract._original_func(str(uuid.uuid4()))
            == "capacity_deferred"
        )
    assert len(scheduled_kwargs) == 1
    assert scheduled_kwargs[0]["start_delay"] == timedelta(seconds=30)

    # 5. Agent reading _reading_sandbox yields SandboxCapacityDeferred under yield_on_capacity=True.
    fake_provider = SimpleNamespace(create_timeout_seconds=120)
    with (
        patch.object(agent_reading_sandbox, "_provider", return_value=fake_provider),
        patch.object(
            agent_reading_sandbox,
            "_launch_spec",
            return_value=(SimpleNamespace(), {}, {}, 600),
        ),
        agent_reading_sandbox.capacity_wait_mode(yield_on_capacity=True),
        pytest.raises(sandbox_admission.SandboxCapacityDeferred),
    ):
        with agent_reading_sandbox._sandbox(b"", {}, {}):
            pass

    # 6. RL test trials treat sandbox_capacity_full as retriable _Wait, not _PlatformFault.
    with (
        patch(
            "simulate.services.rl_sessions.ensure_booting",
            side_effect=HostedHarnessError(
                "sandbox_capacity_full", "busy", status_code=429, retryable=True
            ),
        ),
        pytest.raises(rl_test_trials._Wait),
    ):
        rl_test_trials._boot(SimpleNamespace(id=uuid.uuid4()))


@pytest.mark.django_db
def test_defer_slot_for_rate_limit_handles_none_slot_and_concurrent_cancel(settings):
    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 5
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5

    org = _make_org("defer-edge-org")
    try:
        # 1. slot_id=None (unverified_sandbox_id activated prior slot) creates WAITING slot.
        job = _make_job(org, state=HostedHarnessJob.State.ADMITTED)
        sandbox_admission.defer_slot_for_rate_limit(
            None, job=job, retry_after_seconds=5.0
        )
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.WAITING_FOR_CAPACITY
        waiting = SandboxSlot.no_workspace_objects.filter(
            kind=SandboxSlot.Kind.HOSTED_JOB,
            owner_id=str(job.id),
            state=SandboxSlot.State.WAITING,
        ).first()
        assert waiting is not None
        assert waiting.wait_reason == SandboxSlot.WaitReason.PROVIDER_RATE_LIMITED
        assert sandbox_admission.get_capacity_queue_summary(job) is not None

        # 2. Concurrent cancel (cancel_requested_at set) releases slot & skips WAITING.
        canceling_job = _make_job(org, state=HostedHarnessJob.State.ADMITTED)
        slot = SandboxSlot.no_workspace_objects.create(
            organization=org,
            kind=SandboxSlot.Kind.HOSTED_JOB,
            owner_id=str(canceling_job.id),
            state=SandboxSlot.State.ACQUIRING,
            enqueued_at=timezone.now(),
            acquired_at=timezone.now(),
            lease_expires_at=timezone.now() + timedelta(minutes=5),
        )
        HostedHarnessJob.no_workspace_objects.filter(id=canceling_job.id).update(
            cancel_requested_at=timezone.now()
        )
        sandbox_admission.defer_slot_for_rate_limit(
            slot.id, job=canceling_job, retry_after_seconds=5.0
        )
        slot.refresh_from_db()
        canceling_job.refresh_from_db()
        assert slot.state == SandboxSlot.State.RELEASED
        assert slot.release_reason == "canceled"
        assert canceling_job.state == HostedHarnessJob.State.ADMITTED
        assert not SandboxSlot.no_workspace_objects.filter(
            kind=SandboxSlot.Kind.HOSTED_JOB,
            owner_id=str(canceling_job.id),
            state=SandboxSlot.State.WAITING,
        ).exists()
    finally:
        sandbox_admission.clear_provider_cooldown()


@pytest.mark.django_db
def test_read_contract_propagates_agent_reading_capacity_deferred_on_final_attempt():
    from types import SimpleNamespace

    from simulate.tasks.harness_agent_versions import (
        DESIGN_READING_ATTEMPTS,
        _read_contract,
        read_agent_for_design_review,
        read_harness_agent_version_contract,
    )

    for info in (
        None,
        SimpleNamespace(attempt=DESIGN_READING_ATTEMPTS, workflow_run_id="wf-final"),
    ):
        with (
            patch(
                "simulate.services.agent_reading_sandbox.read_version_contract",
                side_effect=sandbox_admission.AgentReadingCapacityDeferred(
                    retry_after_seconds=15.0
                ),
            ),
            patch(
                "tfc.logging.temporal.context.try_activity_info",
                return_value=info,
            ),
            pytest.raises(sandbox_admission.AgentReadingCapacityDeferred),
        ):
            _read_contract(str(uuid.uuid4()))

    # Verify both task wrappers handle propagation from real _read_contract on final attempt.
    scheduled_kwargs: list[dict] = []
    with (
        patch("simulate.tasks.harness_agent_versions.close_old_connections"),
        patch(
            "simulate.services.harness_design_review.reading_version_id",
            return_value=str(uuid.uuid4()),
        ),
        patch(
            "simulate.services.agent_reading_sandbox.read_version_contract",
            side_effect=sandbox_admission.AgentReadingCapacityDeferred(
                retry_after_seconds=15.0
            ),
        ),
        patch(
            "tfc.logging.temporal.context.try_activity_info",
            return_value=SimpleNamespace(
                attempt=DESIGN_READING_ATTEMPTS, workflow_run_id="wf-final"
            ),
        ),
        patch(
            "simulate.services.harness_design_review.open_review_after_reading"
        ) as open_review,
        patch.object(
            read_harness_agent_version_contract,
            "apply_async",
            side_effect=lambda **kw: scheduled_kwargs.append(kw),
        ),
    ):
        assert (
            read_agent_for_design_review._original_func(str(uuid.uuid4()))
            == "capacity_deferred"
        )
        open_review.assert_not_called()
        assert (
            read_harness_agent_version_contract._original_func(str(uuid.uuid4()))
            == "capacity_deferred"
        )
    assert len(scheduled_kwargs) == 1
    assert scheduled_kwargs[0]["start_delay"] == timedelta(seconds=30)


@pytest.mark.django_db
def test_launch_inline_slot_and_agent_fix_pre_create_errors_release_acquiring_slot(
    settings,
):
    from types import SimpleNamespace

    from simulate.services import agent_fix_sandbox, hosted_harness_gateway
    from simulate.services.hosted_harness_gateway import LaunchStopped

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 5
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5

    org = _make_org("inline-leak-org")
    job = _make_job(org)

    # 1. Inline-acquired slot in launch(slot_id=None) must be released when LaunchStopped raises.
    gw = object.__new__(hosted_harness_gateway.HostedHarnessGateway)
    gw.client = SimpleNamespace(create_timeout_seconds=120)

    def _fake_launch_with_slot(
        _job,
        *,
        endpoint_base_url,
        slot_id=None,
        supports_capacity_deferral=False,
        slot_state=None,
    ):
        del endpoint_base_url, supports_capacity_deferral
        acquired = gw._acquire_slot_inline_for_launch(
            _job, supports_capacity_deferral=False
        )
        if slot_state is not None:
            slot_state["slot_id"] = acquired
            slot_state["handled"] = False
        raise LaunchStopped()

    with (
        patch.object(gw, "_launch_with_slot", side_effect=_fake_launch_with_slot),
        pytest.raises(LaunchStopped),
    ):
        gw.launch(job, endpoint_base_url="https://platform.example.com", slot_id=None)

    assert not SandboxSlot.no_workspace_objects.filter(
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(job.id),
        state=SandboxSlot.State.ACQUIRING,
    ).exists()
    assert SandboxSlot.no_workspace_objects.filter(
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(job.id),
        state=SandboxSlot.State.RELEASED,
        release_reason="phase_a_exited",
    ).exists()

    # 2. agent_fix_sandbox.launch() builds _launch_spec before acquiring slot and releases
    #    the ACQUIRING slot if _clear_capacity_wait_marker raises.
    fake_fix = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=org.id,
        sandbox_ref="",
        engine_notes={},
        created_at=timezone.now(),
    )
    fake_provider = SimpleNamespace(create_timeout_seconds=120)

    # 2a. _launch_spec raises before slot acquisition -> zero slots created.
    with (
        patch.object(agent_fix_sandbox, "_claim", return_value=(None, True)),
        patch(
            "simulate.services.agent_fix_sandbox.AgentFixRun.no_workspace_objects.get",
            return_value=fake_fix,
        ),
        patch.object(agent_fix_sandbox, "_provider", return_value=fake_provider),
        patch.object(
            agent_fix_sandbox, "_launch_spec", side_effect=RuntimeError("bad spec")
        ),
        pytest.raises(RuntimeError, match="bad spec"),
    ):
        agent_fix_sandbox.launch(str(fake_fix.id))
    assert not SandboxSlot.no_workspace_objects.filter(
        kind=SandboxSlot.Kind.AGENT_FIX, owner_id=str(fake_fix.id)
    ).exists()

    # 2b. _clear_capacity_wait_marker raises after acquire -> ACQUIRING slot released.
    with (
        patch.object(agent_fix_sandbox, "_claim", return_value=(None, True)),
        patch(
            "simulate.services.agent_fix_sandbox.AgentFixRun.no_workspace_objects.get",
            return_value=fake_fix,
        ),
        patch.object(agent_fix_sandbox, "_provider", return_value=fake_provider),
        patch.object(agent_fix_sandbox, "_launch_spec", return_value=SimpleNamespace()),
        patch.object(
            agent_fix_sandbox,
            "_clear_capacity_wait_marker",
            side_effect=RuntimeError("db blip"),
        ),
        pytest.raises(RuntimeError, match="db blip"),
    ):
        agent_fix_sandbox.launch(str(fake_fix.id))
    assert not SandboxSlot.no_workspace_objects.filter(
        kind=SandboxSlot.Kind.AGENT_FIX,
        owner_id=str(fake_fix.id),
        state=SandboxSlot.State.ACQUIRING,
    ).exists()
    assert SandboxSlot.no_workspace_objects.filter(
        kind=SandboxSlot.Kind.AGENT_FIX,
        owner_id=str(fake_fix.id),
        state=SandboxSlot.State.RELEASED,
        release_reason="create_failed",
    ).exists()


@pytest.mark.django_db
def test_reconciler_chat_expired_lease_not_released_and_design_reading_redispatch_gated():
    from simulate.models import (
        HostedHarnessConversation,
        HostedHarnessConversationLease,
    )
    from simulate.services import harness_design_review

    org = _make_org("reconcile-chat-design-org")
    now = timezone.now()

    # 1. ACTIVE CHAT slot whose lease is EXPIRED must NOT be released until RELEASED.
    chat_job = _make_job(org)
    conv, _ = HostedHarnessConversation.no_workspace_objects.get_or_create(
        job=chat_job,
        defaults={
            "organization": org,
            "state": HostedHarnessConversation.State.WARM_IDLE,
            "last_activity_at": now,
        },
    )
    lease = HostedHarnessConversationLease.no_workspace_objects.create(
        conversation=conv,
        provider_ref="sbx-chat-expired-live",
        state=HostedHarnessConversationLease.State.EXPIRED,
        token_hash=uuid.uuid4().hex,
        fence_hash=uuid.uuid4().hex,
        expires_at=now + timedelta(minutes=10),
    )
    chat_slot = SandboxSlot.no_workspace_objects.create(
        organization=org,
        kind=SandboxSlot.Kind.CHAT,
        owner_id=str(conv.id),
        provider_ref="sbx-chat-expired-live",
        state=SandboxSlot.State.ACTIVE,
        enqueued_at=now - timedelta(minutes=5),
        acquired_at=now - timedelta(minutes=5),
        lease_expires_at=now + timedelta(minutes=10),
    )

    # 2. Active waiting design reading (fresh heartbeat, retry_after_at=None) skips RPC;
    #    cleanly deferred design reading (retry_after_at <= now) DOES re-dispatch.
    active_design = _make_job(
        org,
        state=HostedHarnessJob.State.RECEIVED,
        metadata_extra={
            "design_review": {
                "status": harness_design_review.READING,
                "created_at": now.isoformat(),
            }
        },
    )
    deferred_design = _make_job(
        org,
        state=HostedHarnessJob.State.RECEIVED,
        metadata_extra={
            "design_review": {
                "status": harness_design_review.READING,
                "created_at": now.isoformat(),
            }
        },
    )
    sandbox_admission.upsert_waiting_slot(
        SandboxSlot.Kind.AGENT_READING, f"design:{active_design.id}:aaa111"
    )
    deferred_slot = sandbox_admission.upsert_waiting_slot(
        SandboxSlot.Kind.AGENT_READING,
        f"design:{deferred_design.id}:bbb222",
        retry_after_seconds=1.0,
    )
    SandboxSlot.no_workspace_objects.filter(id=deferred_slot.id).update(
        retry_after_at=now - timedelta(seconds=5)
    )

    dispatched: list[str] = []
    with patch(
        "simulate.tasks.harness_agent_versions.schedule_design_reading",
        side_effect=lambda env_id: dispatched.append(str(env_id)),
    ):
        sandbox_admission.reconcile_sandbox_slots()

    chat_slot.refresh_from_db()
    assert chat_slot.state == SandboxSlot.State.ACTIVE
    assert dispatched == [str(deferred_design.id)]

    # Once lease transitions to RELEASED, reconciler releases the ACTIVE CHAT slot.
    HostedHarnessConversationLease.no_workspace_objects.filter(id=lease.id).update(
        state=HostedHarnessConversationLease.State.RELEASED
    )
    with patch("simulate.tasks.harness_agent_versions.schedule_design_reading"):
        sandbox_admission.reconcile_sandbox_slots()
    chat_slot.refresh_from_db()
    assert chat_slot.state == SandboxSlot.State.RELEASED


@pytest.mark.django_db
def test_cancel_view_signals_workflow_when_inline_cancel_confirmed_sandbox_absent():
    from types import SimpleNamespace

    from simulate.services.harness_provider import HostedHarnessProvider

    org = _make_org("cancel-race-org")
    job = _make_job(org, state=HostedHarnessJob.State.QUEUED)

    def _simulate_race_cancel(target_job, reason):
        del reason
        HostedHarnessJob.no_workspace_objects.filter(id=target_job.id).update(
            state=HostedHarnessJob.State.CANCELED,
            cancel_confirmed_by=HostedHarnessJob.CancelConfirmation.SANDBOX_ABSENT,
        )
        target_job.refresh_from_db()
        return target_job

    view = HostedHarnessProvider()
    req = SimpleNamespace(validated_data={"reason": "user_canceled"})
    signaled: list[str] = []
    with (
        patch.object(view, "_job", return_value=job),
        patch(
            "simulate.services.hosted_harness.request_cancellation",
            side_effect=_simulate_race_cancel,
        ),
        patch(
            "simulate.temporal.client.cancel_hosted_harness_gateway_workflow",
            side_effect=lambda jid: signaled.append(jid),
        ),
        patch(
            "simulate.services.harness_provider.serialize_job",
            return_value={"job_id": str(job.id)},
        ),
    ):
        resp = view.cancel(req, str(job.id))

    assert resp.status_code == 200
    assert signaled == [str(job.id)]
