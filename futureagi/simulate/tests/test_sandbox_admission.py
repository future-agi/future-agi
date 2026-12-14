from __future__ import annotations

import ast
import uuid
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models import Organization
from simulate.models import HostedHarnessAttempt, HostedHarnessJob, SandboxSlot
from simulate.services import sandbox_admission, sandbox_alerts, sandbox_limits
from simulate.services.hosted_harness import (
    create_hosted_job,
    request_cancellation,
)
from simulate.services.hosted_sandbox import SandboxCapacityError
from simulate.tests.hosted_job_payloads import hosted_job_payload


@pytest.fixture(autouse=True)
def _reset_sandbox_admission_cache():
    sandbox_admission.clear_provider_cooldown()
    sandbox_alerts.clear_alert_dedupe_state()
    yield
    sandbox_admission.clear_provider_cooldown()
    sandbox_alerts.clear_alert_dedupe_state()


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


class _FakeLimitResolver:
    def __init__(self, limit=None, boom=False):
        self.limit = limit
        self.boom = boom

    def get_org_hosted_job_limit(self, _org_id):
        if self.boom:
            raise RuntimeError("billing down")
        return self.limit


@pytest.fixture
def plan_limit(settings, monkeypatch):
    """A licensed install whose plan lookup answers what the test sets."""
    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 50
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5
    settings.HOSTED_SANDBOX_ORG_LIMIT_OVERRIDES = {}
    monkeypatch.setattr(sandbox_limits, "is_oss", lambda: False)
    resolver = _FakeLimitResolver()
    previous = sandbox_limits.get_org_job_limit_resolver()
    sandbox_limits.register_org_job_limit_resolver(resolver)
    yield resolver
    sandbox_limits.register_org_job_limit_resolver(previous)


@pytest.mark.parametrize(
    "from_plan,expected",
    [(12, 12), (80, 50), (-1, 50), (None, 5)],
    ids=["value", "capped-at-platform", "unlimited", "not-configured"],
)
def test_org_limit_follows_the_plan_limit(plan_limit, from_plan, expected):
    plan_limit.limit = from_plan
    assert sandbox_limits.resolve_org_hosted_job_limit(uuid.uuid4()) == expected


def test_a_plan_limit_of_zero_disables_hosted_jobs(plan_limit):
    plan_limit.limit = 0
    with pytest.raises(sandbox_limits.OrgSandboxLimitDisabled):
        sandbox_limits.resolve_org_hosted_job_limit(uuid.uuid4())


def test_a_changed_plan_limit_is_not_held_in_a_second_cache(plan_limit):
    org_id = uuid.uuid4()
    plan_limit.limit = 3
    assert sandbox_limits.resolve_org_hosted_job_limit(org_id) == 3
    plan_limit.limit = 7
    assert sandbox_limits.resolve_org_hosted_job_limit(org_id) == 7


@pytest.mark.parametrize("default,expected", [(5, 2), (1, 1)])
def test_a_failed_plan_lookup_falls_to_the_floor(
    plan_limit, settings, default, expected
):
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = default
    plan_limit.boom = True
    assert sandbox_limits.resolve_org_hosted_job_limit(uuid.uuid4()) == expected


def test_the_env_org_override_beats_the_plan_limit(plan_limit, settings):
    org_id = uuid.uuid4()
    plan_limit.limit = 3
    settings.HOSTED_SANDBOX_ORG_LIMIT_OVERRIDES = {str(org_id): 12}
    assert sandbox_limits.resolve_org_hosted_job_limit(org_id) == 12

    settings.HOSTED_SANDBOX_ORG_LIMIT_OVERRIDES = {str(org_id): 0}
    with pytest.raises(sandbox_limits.OrgSandboxLimitDisabled):
        sandbox_limits.resolve_org_hosted_job_limit(org_id)


def test_oss_never_asks_for_a_plan_limit(plan_limit, monkeypatch):
    monkeypatch.setattr(sandbox_limits, "is_oss", lambda: True)
    plan_limit.boom = True
    assert sandbox_limits.resolve_org_hosted_job_limit(uuid.uuid4()) == 5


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
    settings.AGENT_FIX_MAX_QUEUED_SECONDS = 3600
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
        abort_event=None,
        cancel_event=None,
    ):
        del endpoint_base_url, supports_capacity_deferral, abort_event, cancel_event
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


@pytest.mark.django_db
def test_durable_50_job_queue_survives_outage_and_worker_restart(settings):
    from django.core.cache import cache

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 2
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 10
    sandbox_admission.clear_provider_cooldown()

    orgs = [_make_org(f"durable-org-{i}") for i in range(5)]
    blockers = [_make_job(orgs[0]), _make_job(orgs[1])]
    for b in blockers:
        assert sandbox_admission.try_acquire_hosted_job_slot(str(b.id)).admitted

    base = timezone.now() - timedelta(minutes=30)
    waiting_jobs: list[HostedHarnessJob] = []
    for idx in range(50):
        j = _make_job(orgs[idx % 5])
        dec = sandbox_admission.try_acquire_hosted_job_slot(str(j.id))
        assert not dec.admitted
        SandboxSlot.no_workspace_objects.filter(
            kind=SandboxSlot.Kind.HOSTED_JOB,
            owner_id=str(j.id),
            state=SandboxSlot.State.WAITING,
        ).update(enqueued_at=base + timedelta(seconds=idx))
        waiting_jobs.append(j)

    before = sandbox_admission.batch_capacity_queue_summaries(
        [j.id for j in waiting_jobs]
    )
    assert len(before) == 50
    expected_positions = {jid: info["position"] for jid, info in before.items()}

    # Simulate a 20-minute worker/pod outage + full in-memory & Redis cache wipe.
    stale_hb = timezone.now() - timedelta(minutes=20)
    SandboxSlot.no_workspace_objects.filter(
        kind=SandboxSlot.Kind.HOSTED_JOB,
        state=SandboxSlot.State.WAITING,
    ).update(wait_heartbeat_at=stale_hb)
    cache.clear()
    with patch("simulate.tasks.harness_agent_versions.schedule_design_reading"):
        sandbox_admission.reconcile_sandbox_slots()

    after = sandbox_admission.batch_capacity_queue_summaries(
        [j.id for j in waiting_jobs]
    )
    assert len(after) == 50
    assert {jid: info["position"] for jid, info in after.items()} == expected_positions

    # Release blockers and verify all 50 waiting jobs drain cleanly with 0 drops
    # in the exact fair ordering.
    for b in blockers:
        SandboxSlot.no_workspace_objects.filter(
            kind=SandboxSlot.Kind.HOSTED_JOB, owner_id=str(b.id)
        ).update(
            state=SandboxSlot.State.RELEASED,
            released_at=timezone.now(),
            release_reason="done",
        )
    post_release = sandbox_admission.batch_capacity_queue_summaries(
        [j.id for j in waiting_jobs]
    )
    assert len(post_release) == 50
    expected_drain_order = [str(j.id) for j in waiting_jobs]
    drained: list[str] = []
    remaining = list(expected_drain_order)
    while remaining:
        progressed = False
        for jid in list(remaining):
            dec = sandbox_admission.try_acquire_hosted_job_slot(jid)
            if dec.admitted:
                drained.append(jid)
                remaining.remove(jid)
                sandbox_admission.release_slot(dec.slot_id, reason="done")
                progressed = True
                break
        assert progressed, f"Queue stalled with {len(remaining)} jobs left"
    assert drained == expected_drain_order


@pytest.mark.django_db
def test_max_wait_exceeded_notice_deduped_alert_and_timestamp_preservation(settings):
    from django.core.cache import cache

    from simulate.services import sandbox_alerts
    from simulate.services.harness_provider import serialize_job

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 1
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 10
    settings.HOSTED_SANDBOX_MAX_WAIT_SECONDS = 300
    settings.HOSTED_SANDBOX_ALERT_QUEUE_LENGTH = 50
    settings.HOSTED_SANDBOX_ALERT_OLDEST_WAIT_SECONDS = 3600
    sandbox_admission.clear_provider_cooldown()
    sandbox_alerts.clear_alert_dedupe_state()

    org = _make_org("Secret Customer Org Name")
    blocker = _make_job(org)
    assert sandbox_admission.try_acquire_hosted_job_slot(str(blocker.id)).admitted

    now = timezone.now()
    old_job = _make_job(org)
    fresh_job = _make_job(org)
    assert not sandbox_admission.try_acquire_hosted_job_slot(str(old_job.id)).admitted
    assert not sandbox_admission.try_acquire_hosted_job_slot(str(fresh_job.id)).admitted

    orig_enqueued = now - timedelta(seconds=305)
    SandboxSlot.no_workspace_objects.filter(
        kind=SandboxSlot.Kind.HOSTED_JOB, owner_id=str(old_job.id)
    ).update(enqueued_at=orig_enqueued)
    SandboxSlot.no_workspace_objects.filter(
        kind=SandboxSlot.Kind.HOSTED_JOB, owner_id=str(fresh_job.id)
    ).update(enqueued_at=now - timedelta(seconds=290))

    summaries = sandbox_admission.batch_capacity_queue_summaries(
        [old_job.id, fresh_job.id]
    )
    assert summaries[str(old_job.id)]["max_wait_seconds"] == 300
    assert summaries[str(old_job.id)]["wait_exceeded"] is True
    assert summaries[str(fresh_job.id)]["max_wait_seconds"] == 300
    assert summaries[str(fresh_job.id)]["wait_exceeded"] is False

    old_job.refresh_from_db()
    serialized = serialize_job(old_job)
    assert serialized["status"]["capacity_queue"]["max_wait_seconds"] == 300
    assert serialized["status"]["capacity_queue"]["wait_exceeded"] is True

    from structlog.testing import capture_logs

    slack_messages: list[str] = []
    with (
        capture_logs() as cap_logs,
        patch(
            "simulate.services.sandbox_alerts.send_critical_slack_notification",
            side_effect=lambda msg, **_kw: slack_messages.append(msg) or True,
        ),
        patch("simulate.tasks.harness_agent_versions.schedule_design_reading"),
    ):
        stats1 = sandbox_admission.reconcile_sandbox_slots()
        cache.clear()
        stats2 = sandbox_admission.reconcile_sandbox_slots()

    assert stats1["alerts_max_wait"] == 1
    assert stats2["alerts_max_wait"] == 0
    assert len(slack_messages) == 1
    assert "Secret Customer Org Name" not in slack_messages[0]
    max_wait_events = [
        e
        for e in cap_logs
        if e.get("event") == "sandbox_capacity_job_max_wait_exceeded"
    ]
    assert len(max_wait_events) == 1
    for entry in cap_logs:
        assert "Secret Customer Org Name" not in str(entry)
    old_job.refresh_from_db()
    assert old_job.state == HostedHarnessJob.State.WAITING_FOR_CAPACITY
    slot = SandboxSlot.no_workspace_objects.get(
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(old_job.id),
        state=SandboxSlot.State.WAITING,
    )
    assert slot.max_wait_alerted_at is not None
    alerted_ts = slot.max_wait_alerted_at

    # Existing WAITING row: defer_slot_for_rate_limit(None, job=old_job) preserves
    # original enqueued_at & max_wait_alerted_at (never overwrites).
    sandbox_admission.defer_slot_for_rate_limit(
        None, job=old_job, retry_after_seconds=2.0
    )
    slot.refresh_from_db()
    assert slot.enqueued_at == orig_enqueued
    assert slot.max_wait_alerted_at == alerted_ts

    # Replacement WAITING row after unverified_sandbox_id 429 preserves both timestamps.
    sandbox_admission.activate_slot(
        slot.id,
        provider_ref="sbx-unverified-429",
        ttl_seconds=600,
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(old_job.id),
        organization_id=org.id,
    )
    sandbox_admission.defer_slot_for_rate_limit(
        None,
        job=old_job,
        retry_after_seconds=2.0,
        preserve_enqueued_at=orig_enqueued,
        preserve_max_wait_alerted_at=alerted_ts,
    )
    replacement = SandboxSlot.no_workspace_objects.get(
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(old_job.id),
        state=SandboxSlot.State.WAITING,
    )
    assert replacement.enqueued_at == orig_enqueued
    assert replacement.max_wait_alerted_at == alerted_ts
    with (
        patch(
            "simulate.services.sandbox_alerts.send_critical_slack_notification",
            side_effect=lambda msg, **_kw: slack_messages.append(msg) or True,
        ),
        patch("simulate.tasks.harness_agent_versions.schedule_design_reading"),
    ):
        stats3 = sandbox_admission.reconcile_sandbox_slots()
    assert stats3["alerts_max_wait"] == 0


@pytest.mark.django_db
def test_queue_length_and_oldest_wait_alerts_dedupe_reset_batching_and_fault_isolation(
    settings,
):
    from simulate.services import sandbox_alerts
    from simulate.services.hosted_sandbox import SandboxProviderError

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 1
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 20
    settings.HOSTED_SANDBOX_MAX_WAIT_SECONDS = 300
    settings.HOSTED_SANDBOX_ALERT_QUEUE_LENGTH = 3
    settings.HOSTED_SANDBOX_ALERT_OLDEST_WAIT_SECONDS = 120
    settings.HOSTED_SANDBOX_ALERT_COOLDOWN_SECONDS = 600
    sandbox_admission.clear_provider_cooldown()
    sandbox_alerts.clear_alert_dedupe_state()

    org = _make_org("alert-org")
    blocker = _make_job(org)
    assert sandbox_admission.try_acquire_hosted_job_slot(str(blocker.id)).admitted

    now = timezone.now()
    waiters = []
    for i in range(3):
        j = _make_job(org)
        assert not sandbox_admission.try_acquire_hosted_job_slot(str(j.id)).admitted
        SandboxSlot.no_workspace_objects.filter(
            kind=SandboxSlot.Kind.HOSTED_JOB, owner_id=str(j.id)
        ).update(enqueued_at=now - timedelta(seconds=150 - i))
        waiters.append(j)

    from structlog.testing import capture_logs

    sent: list[str] = []
    with (
        capture_logs() as cap_logs,
        patch(
            "simulate.services.sandbox_alerts.send_critical_slack_notification",
            side_effect=lambda msg, **_kw: sent.append(msg) or True,
        ),
        patch("simulate.tasks.harness_agent_versions.schedule_design_reading"),
    ):
        s1 = sandbox_admission.reconcile_sandbox_slots()
        s2 = sandbox_admission.reconcile_sandbox_slots()
    assert s1["alerts_queue_length"] == 1
    assert s1["alerts_oldest_wait"] == 1
    assert s2["alerts_queue_length"] == 0
    assert s2["alerts_oldest_wait"] == 0
    seen_events = {e.get("event") for e in cap_logs}
    assert {
        "sandbox_capacity_queue_length_alert",
        "sandbox_capacity_oldest_wait_alert",
        "sandbox_capacity_queue_snapshot",
    } <= seen_events
    for entry in cap_logs:
        assert "alert-org" not in str(entry)

    # Drain below thresholds -> reconciler clears dedupe keys -> re-breach alerts immediately.
    SandboxSlot.no_workspace_objects.filter(
        kind=SandboxSlot.Kind.HOSTED_JOB, state=SandboxSlot.State.WAITING
    ).update(state=SandboxSlot.State.RELEASED, released_at=now, release_reason="done")
    with (
        patch(
            "simulate.services.sandbox_alerts.send_critical_slack_notification",
            side_effect=lambda msg, **_kw: sent.append(msg) or True,
        ),
        patch("simulate.tasks.harness_agent_versions.schedule_design_reading"),
    ):
        sandbox_admission.reconcile_sandbox_slots()

    # Create 10 jobs all past max_wait_seconds in one tick -> 1 batched Slack alert (not 10).
    for _ in range(10):
        j = _make_job(org)
        assert not sandbox_admission.try_acquire_hosted_job_slot(str(j.id)).admitted
        SandboxSlot.no_workspace_objects.filter(
            kind=SandboxSlot.Kind.HOSTED_JOB, owner_id=str(j.id)
        ).update(enqueued_at=now - timedelta(seconds=400))

    batch_sent: list[str] = []
    with (
        patch(
            "simulate.services.sandbox_alerts.send_critical_slack_notification",
            side_effect=lambda msg, **_kw: batch_sent.append(msg) or True,
        ),
        patch("simulate.tasks.harness_agent_versions.schedule_design_reading"),
    ):
        s3 = sandbox_admission.reconcile_sandbox_slots()
    assert s3["alerts_max_wait"] == 10
    assert s3["alerts_queue_length"] == 1
    assert s3["alerts_oldest_wait"] == 1
    assert len(batch_sent) == 3  # 1 batched max-wait + 1 queue-length + 1 oldest-wait

    # Fault isolation: Slack raising RuntimeError + provider timeout on stale ACTIVE slots
    # must NOT abort reconciliation, and alerts still execute BEFORE provider probes.
    sandbox_alerts.clear_alert_dedupe_state()
    for k in range(4):
        SandboxSlot.no_workspace_objects.create(
            organization=org,
            kind=SandboxSlot.Kind.AGENT_READING,
            owner_id=f"read-timeout-{k}",
            provider_ref=f"sbx-timeout-{k}",
            state=SandboxSlot.State.ACTIVE,
            enqueued_at=now - timedelta(minutes=5),
            acquired_at=now - timedelta(minutes=5),
            worker_heartbeat_at=now - timedelta(minutes=5),
            lease_expires_at=now + timedelta(minutes=10),
        )
    provider_calls = 0

    class _TimeoutProvider:
        def get(self, _ref, *, request_timeout=None):
            nonlocal provider_calls
            del request_timeout
            provider_calls += 1
            raise SandboxProviderError("provider timeout", status_code=504)

    with (
        patch(
            "simulate.services.sandbox_alerts.send_critical_slack_notification",
            side_effect=RuntimeError("slack down"),
        ),
        patch(
            "simulate.services.sandbox_admission._reconcile_provider",
            return_value=_TimeoutProvider(),
        ),
        patch("simulate.tasks.harness_agent_versions.schedule_design_reading"),
    ):
        s4 = sandbox_admission.reconcile_sandbox_slots()
    assert s4["alerts_queue_length"] == 1
    assert provider_calls == 2  # Circuit-breaker aborts after 2 consecutive errors.


@pytest.mark.django_db
def test_dead_acquiring_worker_frees_slot_within_two_minutes_and_released_revival_guard(
    settings,
):
    from tfc.temporal.schedules.simulate import SIMULATE_SCHEDULES

    reconcile_sched = next(
        s for s in SIMULATE_SCHEDULES if s.schedule_id == "reconcile-sandbox-slots"
    )
    assert reconcile_sched.interval_seconds == 30

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 1
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5
    sandbox_admission.clear_provider_cooldown()

    org = _make_org("dead-acq-org")
    job1 = _make_job(org)
    job2 = _make_job(org)

    now = timezone.now()
    dec1 = sandbox_admission.try_acquire_hosted_job_slot(str(job1.id))
    assert dec1.admitted and dec1.slot_id is not None
    slot1 = SandboxSlot.no_workspace_objects.get(id=dec1.slot_id)
    assert slot1.lease_expires_at is not None
    assert (slot1.lease_expires_at - now).total_seconds() <= 80

    dec2 = sandbox_admission.try_acquire_hosted_job_slot(str(job2.id))
    assert not dec2.admitted

    # Simulate dead worker: 80s elapsed (< 2 min) with no heartbeat -> slot1 expires & job2 starts.
    SandboxSlot.no_workspace_objects.filter(id=slot1.id).update(
        lease_expires_at=timezone.now() - timedelta(seconds=5)
    )
    dec2_after = sandbox_admission.try_acquire_hosted_job_slot(str(job2.id))
    assert dec2_after.admitted and dec2_after.slot_id is not None
    slot1.refresh_from_db()
    assert slot1.state == SandboxSlot.State.RELEASED
    assert slot1.release_reason == "lease_expired"

    # RELEASED-revival guard: pre_attempt_retry and canceled must NOT insert ACTIVE fallback;
    # lease_expired still preserves fallback counting.
    for reason in ("pre_attempt_retry", "canceled"):
        revive_slot = SandboxSlot.no_workspace_objects.create(
            organization=org,
            kind=SandboxSlot.Kind.HOSTED_JOB,
            owner_id=str(uuid.uuid4()),
            state=SandboxSlot.State.RELEASED,
            release_reason=reason,
            released_at=timezone.now(),
        )
        ok = sandbox_admission.activate_slot(
            revive_slot.id,
            provider_ref=f"sbx-refused-{reason}",
            ttl_seconds=600,
            kind=SandboxSlot.Kind.HOSTED_JOB,
            owner_id=revive_slot.owner_id,
            organization_id=org.id,
        )
        assert ok is False
        assert not SandboxSlot.no_workspace_objects.filter(
            provider_ref=f"sbx-refused-{reason}", state=SandboxSlot.State.ACTIVE
        ).exists()

    live_job = _make_job(org, state=HostedHarnessJob.State.ADMITTED)
    expired_slot = SandboxSlot.no_workspace_objects.create(
        organization=org,
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(live_job.id),
        state=SandboxSlot.State.RELEASED,
        release_reason="lease_expired",
        released_at=timezone.now(),
    )
    assert (
        sandbox_admission.activate_slot(
            expired_slot.id,
            provider_ref="sbx-allowed-lease-expired",
            ttl_seconds=600,
            kind=SandboxSlot.Kind.HOSTED_JOB,
            owner_id=expired_slot.owner_id,
            organization_id=org.id,
        )
        is True
    )
    assert SandboxSlot.no_workspace_objects.filter(
        provider_ref="sbx-allowed-lease-expired", state=SandboxSlot.State.ACTIVE
    ).exists()


@pytest.mark.django_db(transaction=True)
def test_slot_lease_heartbeat_renews_live_acquiring_slot_and_signals_on_lost(settings):
    import threading
    import time

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 2
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    sandbox_admission.clear_provider_cooldown()

    org = _make_org("hb-live-org")
    job = _make_job(org)
    dec = sandbox_admission.try_acquire_hosted_job_slot(str(job.id))
    assert dec.admitted and dec.slot_id is not None

    initial_exp = timezone.now() + timedelta(seconds=10)
    SandboxSlot.no_workspace_objects.filter(id=dec.slot_id).update(
        lease_expires_at=initial_exp
    )
    lost = threading.Event()
    with sandbox_admission.slot_lease_heartbeat(
        dec.slot_id,
        acquiring=True,
        lease_seconds=75,
        interval_seconds=0.05,
        on_lost=lost.set,
    ):
        time.sleep(0.2)
    slot = SandboxSlot.no_workspace_objects.get(id=dec.slot_id)
    assert slot.lease_expires_at is not None and slot.lease_expires_at > initial_exp
    assert not lost.is_set()

    # Once released out from under the worker, heartbeat triggers on_lost immediately.
    sandbox_admission.release_slot(dec.slot_id, reason="pre_attempt_retry")
    with sandbox_admission.slot_lease_heartbeat(
        dec.slot_id,
        acquiring=True,
        lease_seconds=75,
        interval_seconds=0.05,
        on_lost=lost.set,
    ):
        assert lost.wait(timeout=1.0)


@pytest.mark.django_db
def test_dead_worker_active_agent_reading_reaped_fail_closed_within_two_minutes(
    settings,
):
    from simulate.services.hosted_sandbox import (
        SandboxNotFoundError,
        SandboxProviderError,
    )

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 1
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5
    sandbox_admission.clear_provider_cooldown()

    org = _make_org("dead-read-org")
    now = timezone.now()
    stale_read = SandboxSlot.no_workspace_objects.create(
        organization=org,
        kind=SandboxSlot.Kind.AGENT_READING,
        owner_id="read-dead-1",
        provider_ref="sbx-orphan-read",
        state=SandboxSlot.State.ACTIVE,
        enqueued_at=now - timedelta(minutes=3),
        acquired_at=now - timedelta(minutes=3),
        worker_heartbeat_at=now - timedelta(seconds=95),
        lease_expires_at=now + timedelta(minutes=15),
    )
    waiter = _make_job(org)
    assert not sandbox_admission.try_acquire_hosted_job_slot(str(waiter.id)).admitted

    # 1. Transient delete failure keeps slot ACTIVE (fail-closed, zero E2B double-booking).
    class _FlakyDeleteProvider:
        def get(self, ref, *, request_timeout=None):
            del request_timeout
            return SimpleNamespace(id=ref)

        def delete(self, _sbx, *, timeout, wait):
            assert wait is True
            assert timeout <= 30
            raise SandboxProviderError("temporary delete error", status_code=503)

    with (
        patch(
            "simulate.services.sandbox_admission._reconcile_provider",
            return_value=_FlakyDeleteProvider(),
        ),
        patch("simulate.tasks.harness_agent_versions.schedule_design_reading"),
    ):
        sandbox_admission.reconcile_sandbox_slots()
    stale_read.refresh_from_db()
    assert stale_read.state == SandboxSlot.State.ACTIVE

    # 2. E2B delete() returning False followed by get() -> SandboxNotFoundError confirms gone.
    get_count = 0

    class _E2BFalseThenNotFoundProvider:
        def get(self, ref, *, request_timeout=None):
            nonlocal get_count
            del request_timeout
            get_count += 1
            if get_count == 1:
                return SimpleNamespace(id=ref)
            raise SandboxNotFoundError("already gone")

        def delete(self, _sbx, *, timeout, wait):
            assert wait is True
            del timeout
            return False

    with (
        patch(
            "simulate.services.sandbox_admission._reconcile_provider",
            return_value=_E2BFalseThenNotFoundProvider(),
        ),
        patch("simulate.tasks.harness_agent_versions.schedule_design_reading"),
    ):
        sandbox_admission.reconcile_sandbox_slots()
    stale_read.refresh_from_db()
    assert stale_read.state == SandboxSlot.State.RELEASED
    assert stale_read.release_reason == "dead_worker_reaped"
    assert sandbox_admission.try_acquire_hosted_job_slot(str(waiter.id)).admitted


@pytest.mark.django_db
def test_reconcile_dead_hosted_sandbox_priority_passes_and_live_resumed_protection(
    settings,
):
    from simulate.models import (
        HostedHarnessConversation,
    )
    from simulate.services.hosted_sandbox import (
        SandboxCapacityError,
        SandboxNotFoundError,
    )

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 30
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 30
    sandbox_admission.clear_provider_cooldown()

    org = _make_org("reconcile-priority-org")
    now = timezone.now()

    # Seed 15 healthy idle CHAT slots (10m idle) that MUST NOT starve dead worker/job recovery.
    idle_chat_slots = []
    for i in range(15):
        cj = _make_job(org)
        conv, _ = HostedHarnessConversation.no_workspace_objects.update_or_create(
            job=cj,
            defaults={
                "organization": org,
                "state": HostedHarnessConversation.State.WARM_IDLE,
                "last_activity_at": now - timedelta(minutes=10),
            },
        )
        idle_chat_slots.append(
            SandboxSlot.no_workspace_objects.create(
                organization=org,
                kind=SandboxSlot.Kind.CHAT,
                owner_id=str(conv.id),
                provider_ref=f"sbx-idle-chat-{i}",
                state=SandboxSlot.State.ACTIVE,
                enqueued_at=now - timedelta(minutes=15),
                acquired_at=now - timedelta(minutes=15),
                worker_heartbeat_at=now - timedelta(minutes=10),
                lease_expires_at=now + timedelta(minutes=30),
            )
        )

    # Pass 1 Case A: crashed AGENT_READING (95s stale).
    dead_read = SandboxSlot.no_workspace_objects.create(
        organization=org,
        kind=SandboxSlot.Kind.AGENT_READING,
        owner_id="read-pass1",
        provider_ref="sbx-pass1-read",
        state=SandboxSlot.State.ACTIVE,
        enqueued_at=now - timedelta(minutes=3),
        acquired_at=now - timedelta(minutes=3),
        worker_heartbeat_at=now - timedelta(seconds=95),
        lease_expires_at=now + timedelta(minutes=10),
    )

    # Pass 1 Case B: RETIRED CHAT conversation (NOT nonexistent CLOSED state).
    retired_job = _make_job(org)
    retired_conv, _ = HostedHarnessConversation.no_workspace_objects.update_or_create(
        job=retired_job,
        defaults={
            "organization": org,
            "state": HostedHarnessConversation.State.RETIRED,
            "last_activity_at": now - timedelta(minutes=5),
        },
    )
    retired_chat = SandboxSlot.no_workspace_objects.create(
        organization=org,
        kind=SandboxSlot.Kind.CHAT,
        owner_id=str(retired_conv.id),
        provider_ref="sbx-retired-chat",
        state=SandboxSlot.State.ACTIVE,
        enqueued_at=now - timedelta(minutes=5),
        acquired_at=now - timedelta(minutes=5),
        worker_heartbeat_at=now - timedelta(seconds=95),
        lease_expires_at=now + timedelta(minutes=10),
    )

    # Pass 1 Case B: pre-register_attempt orphan strictly anchored to acquired_at (NOT enqueued_at).
    orphan_job = _make_job(org, state=HostedHarnessJob.State.ADMITTED)
    orphan_slot = SandboxSlot.no_workspace_objects.create(
        organization=org,
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(orphan_job.id),
        provider_ref="sbx-orphan-pre-reg",
        state=SandboxSlot.State.ACTIVE,
        enqueued_at=now - timedelta(minutes=2),
        acquired_at=now - timedelta(seconds=65),
        worker_heartbeat_at=now - timedelta(seconds=65),
        lease_expires_at=now + timedelta(minutes=30),
    )
    fresh_queued_long_job = _make_job(org, state=HostedHarnessJob.State.ADMITTED)
    fresh_acquired_slot = SandboxSlot.no_workspace_objects.create(
        organization=org,
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(fresh_queued_long_job.id),
        provider_ref="sbx-fresh-after-long-wait",
        state=SandboxSlot.State.ACTIVE,
        enqueued_at=now - timedelta(minutes=20),
        acquired_at=now - timedelta(seconds=5),
        worker_heartbeat_at=now - timedelta(seconds=5),
        lease_expires_at=now + timedelta(minutes=30),
    )

    # Pass 1 Case B: terminal job with fresh _delete_and_record() heartbeat MUST NOT be killed.
    cleaning_job = _make_job(
        org,
        state=HostedHarnessJob.State.COMPLETED,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=cleaning_job.id).update(
        terminal_at=now - timedelta(minutes=2)
    )
    HostedHarnessAttempt.no_workspace_objects.create(
        job=cleaning_job,
        attempt_number=1,
        token_hash=uuid.uuid4().hex,
        fence_hash=uuid.uuid4().hex,
        expires_at=now + timedelta(minutes=30),
        state=HostedHarnessAttempt.State.CLEANING_UP,
        provider_ref="sbx-active-cleanup",
    )
    cleaning_slot = SandboxSlot.no_workspace_objects.create(
        organization=org,
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(cleaning_job.id),
        provider_ref="sbx-active-cleanup",
        state=SandboxSlot.State.ACTIVE,
        enqueued_at=now - timedelta(minutes=5),
        acquired_at=now - timedelta(minutes=5),
        worker_heartbeat_at=now - timedelta(seconds=10),
        lease_expires_at=now + timedelta(minutes=30),
    )

    # Pass 2a Case C: dead remote HOSTED_JOB vs live resumed remote HOSTED_JOB.
    dead_job = _make_job(org, state=HostedHarnessJob.State.RUNNING)
    HostedHarnessAttempt.no_workspace_objects.create(
        job=dead_job,
        attempt_number=1,
        token_hash=uuid.uuid4().hex,
        fence_hash=uuid.uuid4().hex,
        expires_at=now + timedelta(minutes=30),
        state=HostedHarnessAttempt.State.RUNNING,
        provider_ref="sbx-dead-hosted",
    )
    dead_hosted_slot = SandboxSlot.no_workspace_objects.create(
        organization=org,
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(dead_job.id),
        provider_ref="sbx-dead-hosted",
        state=SandboxSlot.State.ACTIVE,
        enqueued_at=now - timedelta(minutes=5),
        acquired_at=now - timedelta(minutes=5),
        worker_heartbeat_at=now - timedelta(seconds=95),
        lease_expires_at=now + timedelta(minutes=30),
    )
    live_resumed_job = _make_job(org, state=HostedHarnessJob.State.RUNNING)
    HostedHarnessAttempt.no_workspace_objects.create(
        job=live_resumed_job,
        attempt_number=1,
        token_hash=uuid.uuid4().hex,
        fence_hash=uuid.uuid4().hex,
        expires_at=now + timedelta(minutes=30),
        state=HostedHarnessAttempt.State.RUNNING,
        provider_ref="sbx-live-resumed",
    )
    live_resumed_slot = SandboxSlot.no_workspace_objects.create(
        organization=org,
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(live_resumed_job.id),
        provider_ref="sbx-live-resumed",
        state=SandboxSlot.State.ACTIVE,
        enqueued_at=now - timedelta(minutes=5),
        acquired_at=now - timedelta(minutes=5),
        worker_heartbeat_at=now - timedelta(seconds=95),
        lease_expires_at=now + timedelta(minutes=30),
    )

    deleted_refs: list[str] = []

    class _ProbeProvider:
        def get(self, ref, *, request_timeout=None):
            del request_timeout
            if ref == "sbx-dead-hosted":
                raise SandboxNotFoundError("dead remotely")
            return SimpleNamespace(id=ref)

        def delete(self, sbx, *, timeout, wait):
            assert wait is True
            del timeout
            deleted_refs.append(sbx.id)
            return True

    with (
        patch(
            "simulate.services.sandbox_admission._reconcile_provider",
            return_value=_ProbeProvider(),
        ),
        patch("simulate.tasks.harness_agent_versions.schedule_design_reading"),
    ):
        sandbox_admission.reconcile_sandbox_slots()

    for s in (dead_read, retired_chat, orphan_slot, dead_hosted_slot):
        s.refresh_from_db()
        assert s.state == SandboxSlot.State.RELEASED
    assert set(deleted_refs) >= {
        "sbx-pass1-read",
        "sbx-retired-chat",
        "sbx-orphan-pre-reg",
    }
    assert "sbx-live-resumed" not in deleted_refs
    assert "sbx-fresh-after-long-wait" not in deleted_refs
    assert "sbx-active-cleanup" not in deleted_refs

    for protected in (fresh_acquired_slot, cleaning_slot, live_resumed_slot):
        protected.refresh_from_db()
        assert protected.state == SandboxSlot.State.ACTIVE
    assert live_resumed_slot.worker_heartbeat_at > now - timedelta(seconds=5)

    # 429 circuit-breaker: immediately stops probing remaining slots on SandboxCapacityError.
    probe_attempts = 0

    class _RateLimitedProvider:
        def get(self, _ref, *, request_timeout=None):
            nonlocal probe_attempts
            del request_timeout
            probe_attempts += 1
            raise SandboxCapacityError("429", retry_after_seconds=5.0)

    for s in idle_chat_slots[:4]:
        SandboxSlot.no_workspace_objects.filter(id=s.id).update(
            worker_heartbeat_at=now - timedelta(minutes=10)
        )
    with (
        patch(
            "simulate.services.sandbox_admission._reconcile_provider",
            return_value=_RateLimitedProvider(),
        ),
        patch("simulate.tasks.harness_agent_versions.schedule_design_reading"),
    ):
        sandbox_admission.reconcile_sandbox_slots()
    assert probe_attempts == 1


@pytest.mark.django_db(transaction=True)
def test_recover_or_release_deletes_unattached_active_orphan_outside_db_lock(
    settings,
):
    import asyncio

    from django.db import connection

    from simulate.temporal.activities.hosted_harness_gateway import (
        recover_or_release_hosted_harness_launch,
    )
    from simulate.temporal.types.hosted_harness_gateway import (
        HostedHarnessLaunchRecoveryInput,
    )

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 5
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0

    org = _make_org("recover-orphan-org")
    now = timezone.now()
    for state, ref in (
        (HostedHarnessJob.State.ADMITTED, "sbx-orphan-live"),
        (HostedHarnessJob.State.CANCELED, "sbx-orphan-terminal"),
    ):
        job = _make_job(org, state=state)
        slot = SandboxSlot.no_workspace_objects.create(
            organization=org,
            kind=SandboxSlot.Kind.HOSTED_JOB,
            owner_id=str(job.id),
            provider_ref=ref,
            state=SandboxSlot.State.ACTIVE,
            enqueued_at=now - timedelta(seconds=30),
            acquired_at=now - timedelta(seconds=30),
            lease_expires_at=now + timedelta(minutes=30),
        )
        observed_in_atomic: list[bool] = []
        deleted: list[str] = []

        class _LockCheckProvider:
            def __init__(self, observed: list[bool], deleted_refs: list[str]) -> None:
                self._observed = observed
                self._deleted = deleted_refs

            def get(self, provider_ref, *, request_timeout=None):
                del request_timeout
                self._observed.append(connection.in_atomic_block)
                return SimpleNamespace(id=provider_ref)

            def delete(self, sbx, *, timeout, wait):
                assert wait is True
                del timeout
                self._observed.append(connection.in_atomic_block)
                self._deleted.append(sbx.id)
                return True

        with patch(
            "simulate.services.sandbox_admission._reconcile_provider",
            return_value=_LockCheckProvider(observed_in_atomic, deleted),
        ):
            asyncio.run(
                recover_or_release_hosted_harness_launch(
                    HostedHarnessLaunchRecoveryInput(
                        job_id=str(job.id), slot_id=str(slot.id)
                    )
                )
            )
        assert deleted == [ref]
        assert observed_in_atomic == [False, False]
        slot.refresh_from_db()
        assert slot.state == SandboxSlot.State.RELEASED


@pytest.mark.django_db
def test_activate_slot_refreshes_acquired_at_so_long_launch_is_not_reaped_as_orphan(
    settings,
):
    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 5
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5

    org = _make_org("slow-launch-activate-org")
    job = _make_job(org, state=HostedHarnessJob.State.ADMITTED)
    dec = sandbox_admission.try_acquire_hosted_job_slot(str(job.id))
    assert dec.admitted and dec.slot_id is not None

    # Simulate a heartbeated Phase A + client.create() lasting 90s (> 60s orphan grace).
    aged_at = timezone.now() - timedelta(seconds=90)
    SandboxSlot.no_workspace_objects.filter(id=dec.slot_id).update(
        acquired_at=aged_at,
        lease_expires_at=timezone.now() + timedelta(seconds=60),
    )

    activated = sandbox_admission.activate_slot(
        dec.slot_id,
        provider_ref="sbx-slow-launch-healthy",
        ttl_seconds=1800,
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(job.id),
        organization_id=org.id,
    )
    assert activated is True
    slot = SandboxSlot.no_workspace_objects.get(id=dec.slot_id)
    assert slot.state == SandboxSlot.State.ACTIVE
    assert slot.acquired_at is not None
    assert slot.acquired_at > aged_at + timedelta(seconds=60)

    deleted_refs: list[str] = []

    class _NoDeleteProvider:
        def get(self, provider_ref, *, request_timeout=None):
            del request_timeout
            return SimpleNamespace(id=provider_ref)

        def delete(self, sbx, *, timeout, wait):
            del timeout, wait
            deleted_refs.append(sbx.id)
            return True

    with patch(
        "simulate.services.sandbox_admission._reconcile_provider",
        return_value=_NoDeleteProvider(),
    ):
        stats = sandbox_admission.reconcile_sandbox_slots()

    assert stats["reaped_dead_owners"] == 0
    assert deleted_refs == []
    slot.refresh_from_db()
    assert slot.state == SandboxSlot.State.ACTIVE

    # Defense-in-depth: defer_slot_for_rate_limit(stale_slot_id, job=job2) must NOT
    # overwrite Worker #2's live ACQUIRING slot when stale_slot_id was already RELEASED.
    job2 = _make_job(org, state=HostedHarnessJob.State.ADMITTED)
    dec_w1 = sandbox_admission.try_acquire_hosted_job_slot(str(job2.id))
    assert dec_w1.admitted and dec_w1.slot_id is not None
    SandboxSlot.no_workspace_objects.filter(id=dec_w1.slot_id).update(
        state=SandboxSlot.State.RELEASED,
        release_reason="pre_attempt_retry",
        released_at=timezone.now(),
    )
    dec_w2 = sandbox_admission.try_acquire_hosted_job_slot(str(job2.id))
    assert dec_w2.admitted and dec_w2.slot_id is not None

    sandbox_admission.defer_slot_for_rate_limit(
        dec_w1.slot_id, job=job2, retry_after_seconds=5.0
    )
    slot_w2 = SandboxSlot.no_workspace_objects.get(id=dec_w2.slot_id)
    assert slot_w2.state == SandboxSlot.State.ACQUIRING
    job2.refresh_from_db()
    assert job2.state == HostedHarnessJob.State.ADMITTED


@pytest.mark.django_db(transaction=True)
def test_lease_expired_then_recover_or_release_and_retry_slot_fences_stale_worker(
    settings,
):
    import asyncio
    import threading

    from simulate.services.hosted_harness_gateway import HostedHarnessGateway
    from simulate.temporal.activities.hosted_harness_gateway import (
        recover_or_release_hosted_harness_launch,
    )
    from simulate.temporal.types.hosted_harness_gateway import (
        HostedHarnessLaunchRecoveryInput,
    )

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 5
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5

    org = _make_org("lease-expired-fence-org")

    # 1. Lease expires at 75s before 90s Temporal timeout -> recover_or_release must
    #    fence slot_1 from lease_expired to pre_attempt_retry.
    job1 = _make_job(org, state=HostedHarnessJob.State.ADMITTED)
    dec1 = sandbox_admission.try_acquire_hosted_job_slot(str(job1.id))
    assert dec1.admitted and dec1.slot_id is not None
    past = timezone.now() - timedelta(seconds=10)
    SandboxSlot.no_workspace_objects.filter(id=dec1.slot_id).update(
        lease_expires_at=past
    )
    assert sandbox_admission._expire_stale_leases(timezone.now()) >= 1
    slot1 = SandboxSlot.no_workspace_objects.get(id=dec1.slot_id)
    assert slot1.state == SandboxSlot.State.RELEASED
    assert slot1.release_reason == "lease_expired"

    asyncio.run(
        recover_or_release_hosted_harness_launch(
            HostedHarnessLaunchRecoveryInput(job_id=str(job1.id), slot_id=str(slot1.id))
        )
    )
    slot1.refresh_from_db()
    assert slot1.release_reason == "pre_attempt_retry"

    # 2. Even if slot_1 is still RELEASED (lease_expired) and Retry #2 has already
    #    claimed a WAITING slot_2, stale Worker #1 (with abort_event UNSET) must be
    #    refused by activate_slot, defer_slot_for_rate_limit, _owns_launch_slot, and
    #    _owns_certify_release.
    job2 = _make_job(org, state=HostedHarnessJob.State.ADMITTED)
    dec_a = sandbox_admission.try_acquire_hosted_job_slot(str(job2.id))
    assert dec_a.admitted and dec_a.slot_id is not None
    SandboxSlot.no_workspace_objects.filter(id=dec_a.slot_id).update(
        lease_expires_at=past
    )
    assert sandbox_admission._expire_stale_leases(timezone.now()) >= 1

    slot_b = SandboxSlot.no_workspace_objects.create(
        organization=org,
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(job2.id),
        state=SandboxSlot.State.WAITING,
        wait_reason=SandboxSlot.WaitReason.PLATFORM_CAPACITY,
        enqueued_at=timezone.now(),
    )
    abort_unset = threading.Event()

    assert HostedHarnessGateway._owns_launch_slot(dec_a.slot_id, abort_unset) is False
    assert (
        HostedHarnessGateway._owns_certify_release(dec_a.slot_id, abort_unset) is False
    )
    activated = sandbox_admission.activate_slot(
        dec_a.slot_id,
        provider_ref="sbx-stale-worker1",
        ttl_seconds=600,
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(job2.id),
        organization_id=org.id,
    )
    assert activated is False
    assert not SandboxSlot.no_workspace_objects.filter(
        provider_ref="sbx-stale-worker1", state=SandboxSlot.State.ACTIVE
    ).exists()

    sandbox_admission.defer_slot_for_rate_limit(
        dec_a.slot_id, job=job2, retry_after_seconds=5.0
    )
    slot_b.refresh_from_db()
    assert slot_b.state == SandboxSlot.State.WAITING
    assert slot_b.wait_reason == SandboxSlot.WaitReason.PLATFORM_CAPACITY
    job2.refresh_from_db()
    assert job2.state == HostedHarnessJob.State.ADMITTED


@pytest.mark.django_db
def test_delete_provider_sandbox_confirm_gone_treats_delete_not_found_as_gone():
    from simulate.services.hosted_sandbox import SandboxNotFoundError

    class _RaceDelete404Provider:
        def get(self, provider_ref, *, request_timeout=None):
            del request_timeout
            return SimpleNamespace(id=provider_ref)

        def delete(self, _sbx, *, timeout, wait):
            del timeout, wait
            raise SandboxNotFoundError("already deleted between get and delete")

    provider = _RaceDelete404Provider()
    assert (
        sandbox_admission.delete_provider_sandbox_confirm_gone(provider, "sbx-race-404")
        is True
    )

    org = _make_org("delete-404-reconcile-org")
    now = timezone.now()
    slot = SandboxSlot.no_workspace_objects.create(
        organization=org,
        kind=SandboxSlot.Kind.AGENT_READING,
        owner_id="read-race-404",
        provider_ref="sbx-read-race-404",
        state=SandboxSlot.State.ACTIVE,
        enqueued_at=now - timedelta(minutes=5),
        acquired_at=now - timedelta(minutes=5),
        worker_heartbeat_at=now - timedelta(minutes=5),
        lease_expires_at=now + timedelta(minutes=10),
    )
    with patch(
        "simulate.services.sandbox_admission._reconcile_provider",
        return_value=provider,
    ):
        stats = sandbox_admission.reconcile_sandbox_slots()
    assert stats["reaped_dead_workers"] == 1
    slot.refresh_from_db()
    assert slot.state == SandboxSlot.State.RELEASED
    assert slot.release_reason == "dead_worker_reaped"


@pytest.mark.django_db(transaction=True)
def test_slot_lease_heartbeat_survives_dynamic_slot_rebind_without_firing_on_lost(
    settings,
):
    import threading

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 5
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 5

    org = _make_org("hb-rebind-org")
    slot1 = sandbox_admission.acquire_platform_slot(
        SandboxSlot.Kind.RL_SESSION, "rl-hb-1", organization_id=org.id
    )
    slot2 = sandbox_admission.acquire_platform_slot(
        SandboxSlot.Kind.RL_SESSION, "rl-hb-2", organization_id=org.id
    )
    assert slot1 is not None and slot2 is not None

    slot_ref: dict[str, object] = {"id": slot1.id}
    lost_calls: list[bool] = []
    entered_slot1 = threading.Event()
    allow_slot1_finish = threading.Event()
    renewed_slot2 = threading.Event()
    real_refresh = sandbox_admission.refresh_acquiring_lease

    def _wrapped_refresh(
        slot_id, *, ttl_seconds=sandbox_admission.ACQUIRING_LEASE_SECONDS
    ):
        if str(slot_id) == str(slot1.id):
            entered_slot1.set()
            assert allow_slot1_finish.wait(timeout=5.0)
            return real_refresh(slot_id, ttl_seconds=ttl_seconds)
        ok = real_refresh(slot_id, ttl_seconds=ttl_seconds)
        if ok and str(slot_id) == str(slot2.id):
            renewed_slot2.set()
        return ok

    with (
        patch.object(
            sandbox_admission, "refresh_acquiring_lease", side_effect=_wrapped_refresh
        ),
        sandbox_admission.slot_lease_heartbeat(
            lambda: slot_ref["id"],
            acquiring=True,
            interval_seconds=0.02,
            on_lost=lambda: lost_calls.append(True),
        ),
    ):
        assert entered_slot1.wait(timeout=5.0)
        # Caller clears slot_ref BEFORE releasing slot1 (mirroring 429 retry transition).
        slot_ref["id"] = None
        sandbox_admission.release_slot(slot1.id, reason="rate_limited")
        allow_slot1_finish.set()
        slot_ref["id"] = slot2.id
        assert renewed_slot2.wait(timeout=5.0)

    assert lost_calls == []


@pytest.mark.django_db
def test_reconciler_reaps_unverified_sandbox_orphans_for_agent_fix_and_rl_session():
    from simulate.models import AgentDefinition, AgentFixRun, RlSession

    org = _make_org("orphan-fix-rl-org")
    now = timezone.now()
    stale_at = now - timedelta(minutes=5)

    env_job = _make_job(org, state=HostedHarnessJob.State.COMPLETED)
    agent_def = AgentDefinition.objects.create(
        agent_name="orphan-fix-agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        languages=["en"],
        organization=org,
    )
    agent_ver = agent_def.create_version(description="v1", commit_message="init")

    # 1. Terminal AgentFixRun with sandbox_ref="" and ACTIVE unverified_sandbox_id slot:
    #    Phase 2 must NOT drop it silently; Phase 4 Pass 1 must delete via provider.
    fix_term = AgentFixRun.no_workspace_objects.create(
        organization=org,
        environment=env_job,
        base_agent_version=agent_ver,
        state=AgentFixRun.State.FAILED,
        sandbox_ref="",
        request={},
    )
    slot_fix_term = SandboxSlot.no_workspace_objects.create(
        organization=org,
        kind=SandboxSlot.Kind.AGENT_FIX,
        owner_id=str(fix_term.id),
        provider_ref="sbx-fix-unverified-term",
        state=SandboxSlot.State.ACTIVE,
        enqueued_at=stale_at,
        acquired_at=stale_at,
        worker_heartbeat_at=stale_at,
        lease_expires_at=now + timedelta(hours=1),
    )

    # 2. Active RUNNING AgentFixRun whose retry set sandbox_ref="sbx-fix-real":
    #    orphan slot "sbx-fix-orphan" must be reaped by Pass 1 (not kept alive by Pass 2a).
    fix_live = AgentFixRun.no_workspace_objects.create(
        organization=org,
        environment=env_job,
        base_agent_version=agent_ver,
        state=AgentFixRun.State.RUNNING,
        sandbox_ref="sbx-fix-real",
        request={},
    )
    slot_fix_orphan = SandboxSlot.no_workspace_objects.create(
        organization=org,
        kind=SandboxSlot.Kind.AGENT_FIX,
        owner_id=str(fix_live.id),
        provider_ref="sbx-fix-orphan",
        state=SandboxSlot.State.ACTIVE,
        enqueued_at=stale_at,
        acquired_at=stale_at,
        worker_heartbeat_at=stale_at,
        lease_expires_at=now + timedelta(hours=1),
    )

    # 3. Active READY RlSession whose retry set provider_ref="sbx-rl-real":
    #    orphan slot "sbx-rl-orphan" must be reaped by Pass 1 (not kept alive by Pass 2b).
    rl_live = RlSession.no_workspace_objects.create(
        organization=org,
        state=RlSession.State.READY,
        provider_ref="sbx-rl-real",
        sandbox_token="tok-live",
        last_seen_at=now,
        expires_at=now + timedelta(hours=1),
    )
    slot_rl_orphan = SandboxSlot.no_workspace_objects.create(
        organization=org,
        kind=SandboxSlot.Kind.RL_SESSION,
        owner_id=str(rl_live.id),
        provider_ref="sbx-rl-orphan",
        state=SandboxSlot.State.ACTIVE,
        enqueued_at=stale_at,
        acquired_at=stale_at,
        worker_heartbeat_at=stale_at,
        lease_expires_at=now + timedelta(hours=1),
    )

    # 4. Terminal CLOSED RlSession whose sandbox_deleted_at is already set for "sbx-rl-real",
    #    while mismatched orphan slot "sbx-rl-unverified-term" remains ACTIVE.
    rl_term = RlSession.no_workspace_objects.create(
        organization=org,
        state=RlSession.State.CLOSED,
        provider_ref="sbx-rl-real",
        sandbox_token="tok-term",
        last_seen_at=stale_at,
        expires_at=now + timedelta(hours=1),
        sandbox_deleted_at=stale_at,
    )
    slot_rl_term = SandboxSlot.no_workspace_objects.create(
        organization=org,
        kind=SandboxSlot.Kind.RL_SESSION,
        owner_id=str(rl_term.id),
        provider_ref="sbx-rl-unverified-term",
        state=SandboxSlot.State.ACTIVE,
        enqueued_at=stale_at,
        acquired_at=stale_at,
        worker_heartbeat_at=stale_at,
        lease_expires_at=now + timedelta(hours=1),
    )

    deleted_refs: list[str] = []

    class _TrackingProvider:
        def get(self, provider_ref, *, request_timeout=None):
            del request_timeout
            return SimpleNamespace(id=provider_ref)

        def delete(self, sbx, *, timeout, wait):
            del timeout, wait
            deleted_refs.append(sbx.id)
            return True

    with patch(
        "simulate.services.sandbox_admission._reconcile_provider",
        return_value=_TrackingProvider(),
    ):
        stats = sandbox_admission.reconcile_sandbox_slots()

    assert set(deleted_refs) == {
        "sbx-fix-unverified-term",
        "sbx-fix-orphan",
        "sbx-rl-orphan",
        "sbx-rl-unverified-term",
    }
    assert stats["reaped_dead_owners"] == 4
    for s in (slot_fix_term, slot_fix_orphan, slot_rl_orphan, slot_rl_term):
        s.refresh_from_db()
        assert s.state == SandboxSlot.State.RELEASED
        assert s.release_reason == "dead_owner_reaped"


@pytest.mark.django_db(transaction=True)
def test_record_hosted_harness_launch_failure_and_recover_release_remote_browser_semaphore():
    import asyncio

    from simulate.temporal.activities.hosted_harness_gateway import (
        record_hosted_harness_launch_failure,
        recover_or_release_hosted_harness_launch,
    )
    from simulate.temporal.types.hosted_harness_gateway import (
        HostedHarnessLaunchFailureInput,
        HostedHarnessLaunchRecoveryInput,
    )

    org = _make_org("rb-sem-release-org")
    released_jobs: list[str] = []

    with patch(
        "simulate.services.hosted_harness_gateway._release_remote_browser_semaphore_best_effort",
        side_effect=lambda j: released_jobs.append(str(j.id)),
    ):
        # 1. record_hosted_harness_launch_failure settling a live job to FAILED releases semaphore
        #    and fences an already lease_expired slot to launch_failed.
        job_fail = _make_job(org, state=HostedHarnessJob.State.ADMITTED)
        slot_fail = SandboxSlot.no_workspace_objects.create(
            organization=org,
            kind=SandboxSlot.Kind.HOSTED_JOB,
            owner_id=str(job_fail.id),
            state=SandboxSlot.State.RELEASED,
            release_reason="lease_expired",
            enqueued_at=timezone.now(),
            released_at=timezone.now(),
        )
        asyncio.run(
            record_hosted_harness_launch_failure(
                HostedHarnessLaunchFailureInput(
                    job_id=str(job_fail.id),
                    code="launch_failed",
                    message="retries exhausted",
                    slot_id=str(slot_fail.id),
                )
            )
        )
        assert released_jobs == [str(job_fail.id)]
        slot_fail.refresh_from_db()
        assert slot_fail.release_reason == "launch_failed"

        # 2. recover_or_release on an already-terminal job releases semaphore and fences slot.
        released_jobs.clear()
        job_term = _make_job(org, state=HostedHarnessJob.State.CANCELED)
        slot_term = SandboxSlot.no_workspace_objects.create(
            organization=org,
            kind=SandboxSlot.Kind.HOSTED_JOB,
            owner_id=str(job_term.id),
            state=SandboxSlot.State.RELEASED,
            release_reason="lease_expired",
            enqueued_at=timezone.now(),
            released_at=timezone.now(),
        )
        asyncio.run(
            recover_or_release_hosted_harness_launch(
                HostedHarnessLaunchRecoveryInput(
                    job_id=str(job_term.id), slot_id=str(slot_term.id)
                )
            )
        )
        assert released_jobs == [str(job_term.id)]
        slot_term.refresh_from_db()
        assert slot_term.release_reason == "terminal"

        # 3. recover_or_release on a live job (pre_attempt_retry) must NOT release semaphore.
        released_jobs.clear()
        job_live = _make_job(org, state=HostedHarnessJob.State.ADMITTED)
        asyncio.run(
            recover_or_release_hosted_harness_launch(
                HostedHarnessLaunchRecoveryInput(job_id=str(job_live.id))
            )
        )
        assert released_jobs == []


@pytest.mark.django_db
def test_alert_local_cooldown_dedupes_across_ticks_when_redis_unavailable(settings):
    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 1
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 20
    settings.HOSTED_SANDBOX_ALERT_QUEUE_LENGTH = 2
    settings.HOSTED_SANDBOX_ALERT_OLDEST_WAIT_SECONDS = 60
    settings.HOSTED_SANDBOX_ALERT_COOLDOWN_SECONDS = 600
    sandbox_alerts.clear_alert_dedupe_state()

    org = _make_org("redis-down-alert-org")
    blocker = _make_job(org)
    assert sandbox_admission.try_acquire_hosted_job_slot(str(blocker.id)).admitted
    now = timezone.now()
    for i in range(2):
        j = _make_job(org)
        assert not sandbox_admission.try_acquire_hosted_job_slot(str(j.id)).admitted
        SandboxSlot.no_workspace_objects.filter(
            kind=SandboxSlot.Kind.HOSTED_JOB, owner_id=str(j.id)
        ).update(enqueued_at=now - timedelta(seconds=120 - i))

    sent: list[str] = []
    with (
        patch.object(
            sandbox_alerts.cache, "add", side_effect=ConnectionError("redis down")
        ),
        patch(
            "simulate.services.sandbox_alerts.send_critical_slack_notification",
            side_effect=lambda msg, **_kw: sent.append(msg) or True,
        ),
        patch("simulate.tasks.harness_agent_versions.schedule_design_reading"),
    ):
        s1 = sandbox_admission.reconcile_sandbox_slots()
        s2 = sandbox_admission.reconcile_sandbox_slots()

    assert s1["alerts_queue_length"] == 1
    assert s1["alerts_oldest_wait"] == 1
    assert s2["alerts_queue_length"] == 0
    assert s2["alerts_oldest_wait"] == 0
    assert len(sent) == 2


@pytest.mark.django_db
def test_rl_boot_timeout_raises_typed_boot_timed_out_on_capacity_and_rate_limit(
    monkeypatch,
):
    from unittest.mock import MagicMock

    from simulate.models import RlSession
    from simulate.services import rl_sessions

    org = _make_org("rl-boot-timeout-org")
    fake_playable = MagicMock()
    fake_playable.name = "rl-timeout-env"
    fake_playable.built_lock = None
    fake_playable.lock = SimpleNamespace(
        environment=SimpleNamespace(payload={}, stage_outputs=[])
    )

    def _run_boot_with_provider(provider, *, session_id: str, acquire_none: bool):
        fake_session = MagicMock()
        fake_session.id = session_id
        fake_session.organization_id = org.id
        fake_session.state = RlSession.State.STARTING
        fake_session.provider_ref = ""
        fake_session.created_at = timezone.now()
        fake_session.bearer.return_value = "tok-rl-timeout"

        qs = MagicMock()
        qs.select_related.return_value.get.return_value = fake_session

        monkeypatch.setattr(rl_sessions, "BOOT_SECONDS", 0)
        patches = [
            patch.object(rl_sessions.RlSession, "no_workspace_objects", qs),
            patch.object(
                rl_sessions.Playable, "of_session", return_value=fake_playable
            ),
            patch.object(rl_sessions, "_staged_archives", return_value=[]),
            patch.object(
                rl_sessions.hosted_sandbox,
                "get_sandbox_provider",
                return_value=provider,
            ),
            patch(
                "simulate.services.hosted_harness_gateway._platform_simulator_material",
                return_value={},
            ),
        ]
        if acquire_none:
            patches.append(
                patch.object(
                    sandbox_admission, "acquire_platform_slot", return_value=None
                )
            )
        from contextlib import ExitStack

        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            rl_sessions._boot(session_id)

    provider_cap = MagicMock(max_egress_domains=50, create_timeout_seconds=60)
    with pytest.raises(rl_sessions._BootTimedOut) as cap_exc:
        _run_boot_with_provider(
            provider_cap, session_id=str(uuid.uuid4()), acquire_none=True
        )
    assert cap_exc.value.code == "sandbox_capacity_unavailable"
    assert cap_exc.value.message == "sandbox capacity unavailable during RL boot"
    assert cap_exc.value.status_code == 503
    assert (
        rl_sessions._is_retryable_boot_error(cap_exc.value, has_provider_ref=False)
        is True
    )

    rl_session_id = str(uuid.uuid4())
    provider_429 = MagicMock(max_egress_domains=50, create_timeout_seconds=60)
    provider_429.create.side_effect = SandboxCapacityError(
        "429 rate limited", retry_after_seconds=5.0
    )
    with pytest.raises(rl_sessions._BootTimedOut) as rl_exc:
        _run_boot_with_provider(
            provider_429, session_id=rl_session_id, acquire_none=False
        )
    assert rl_exc.value.code == "sandbox_provider_rate_limited"
    assert rl_exc.value.message == "provider rate limited during RL boot"
    assert rl_exc.value.status_code == 503
    assert (
        rl_sessions._is_retryable_boot_error(rl_exc.value, has_provider_ref=False)
        is True
    )
    slot = SandboxSlot.no_workspace_objects.get(
        kind=SandboxSlot.Kind.RL_SESSION, owner_id=rl_session_id
    )
    assert slot.state == SandboxSlot.State.RELEASED
    assert slot.release_reason == "rate_limited"


@pytest.mark.django_db(transaction=True)
def test_hosted_harness_launch_returns_attempt_when_mark_running_after_submission_false(
    monkeypatch,
):
    from simulate.services import hosted_harness_gateway as gateway_module
    from simulate.services.hosted_harness_gateway import HostedHarnessGateway

    org = _make_org("launch-replaced-org")
    job = _make_job(org)
    decision = sandbox_admission.try_acquire_hosted_job_slot(str(job.id))
    assert decision.admitted and decision.slot_id

    class _FakeFS:
        def __init__(self) -> None:
            self.uploads: dict[str, bytes] = {}

        def upload_file(self, data: bytes, path: str) -> None:
            self.uploads[path] = data

    class _FakeProcess:
        def create_session(self, _session_id: str) -> None:
            return None

        def execute_session_command(self, _session_id: str, _request):
            return SimpleNamespace(cmd_id="cmd-replaced-1", status="running")

        def exec(self, _command: str, timeout: int | None = None, env=None):
            del timeout, env
            return SimpleNamespace(exit_code=0, result="")

    class _FakeProvider:
        name = "e2b"
        runtime_name = "alk-hosted-v1"
        runtime_digest = ""
        max_egress_domains = 20
        create_timeout_seconds = 120
        supports_adjustments = True

        def __init__(self) -> None:
            self.sandbox = SimpleNamespace(
                id="sbx-replaced-1",
                fs=_FakeFS(),
                process=_FakeProcess(),
            )

        def create(self, _spec, **_kwargs):
            return self.sandbox

        def renew_ttl(self, _sandbox, _ttl_seconds: int) -> None:
            return None

    provider = _FakeProvider()
    monkeypatch.setattr(
        gateway_module, "get_sandbox_provider", lambda *_a, **_kw: provider
    )
    monkeypatch.setattr(
        gateway_module.HostedSourceAcquirer,
        "acquire",
        lambda *_a, **_kw: (b"source-archive", "a" * 64),
    )
    monkeypatch.setattr(gateway_module, "_platform_simulator_material", lambda: {})
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.PlatformSecretResolver.resolve",
        lambda *_a, **_kw: {},
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.resolve_platform_simulator_secrets",
        lambda: {},
    )
    monkeypatch.setattr(
        gateway_module, "_mark_running_after_submission", lambda *_a, **_kw: False
    )

    attempt = HostedHarnessGateway().launch(
        job,
        endpoint_base_url="https://platform.example.com",
        slot_id=decision.slot_id,
    )

    assert isinstance(attempt, HostedHarnessAttempt)
    assert attempt.job_id == job.id
    assert attempt.provider_ref == "sbx-replaced-1"
    slot = SandboxSlot.no_workspace_objects.get(id=decision.slot_id)
    assert slot.state == SandboxSlot.State.ACTIVE
    assert slot.provider_ref == "sbx-replaced-1"


@pytest.mark.django_db(transaction=True)
def test_record_launch_failure_recovery_preserves_active_slot_and_releases_pending_slots(
    settings,
):
    import asyncio

    from simulate.temporal.activities.hosted_harness_gateway import (
        record_hosted_harness_launch_failure,
        recover_or_release_hosted_harness_launch,
    )
    from simulate.temporal.types.hosted_harness_gateway import (
        HostedHarnessLaunchFailureInput,
        HostedHarnessLaunchRecoveryInput,
    )

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 10
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0

    org = _make_org("recover-active-guard-org")
    now = timezone.now()

    # Active slots on deleted, terminal, and non-terminal jobs must stay ACTIVE
    # during launch-failure recovery so the reconciler confirms sandbox deletion first.
    deleted_job = _make_job(org, state=HostedHarnessJob.State.ADMITTED)
    deleted_job.deleted = True
    deleted_job.save(update_fields=["deleted", "updated_at"])

    terminal_job = _make_job(org, state=HostedHarnessJob.State.CANCELED)
    admitted_job = _make_job(org, state=HostedHarnessJob.State.ADMITTED)

    active_cases = [
        (deleted_job, "sbx-live-deleted"),
        (terminal_job, "sbx-live-terminal"),
        (admitted_job, "sbx-live-admitted"),
    ]
    for job, provider_ref in active_cases:
        slot = SandboxSlot.no_workspace_objects.create(
            organization=org,
            kind=SandboxSlot.Kind.HOSTED_JOB,
            owner_id=str(job.id),
            provider_ref=provider_ref,
            state=SandboxSlot.State.ACTIVE,
            enqueued_at=now - timedelta(seconds=30),
            acquired_at=now - timedelta(seconds=30),
            lease_expires_at=now + timedelta(minutes=30),
        )
        asyncio.run(
            record_hosted_harness_launch_failure(
                HostedHarnessLaunchFailureInput(
                    job_id=str(job.id),
                    code="launch_failed",
                    message="launch failed",
                    slot_id=str(slot.id),
                )
            )
        )
        slot.refresh_from_db()
        assert slot.state == SandboxSlot.State.ACTIVE
        assert slot.provider_ref == provider_ref

    # recover_or_release must also leave an ACTIVE slot untouched when an attempt
    # row already exists on a terminal job (reaper/cleanup owns release).
    terminal_with_attempt = _make_job(org, state=HostedHarnessJob.State.FAILED)
    HostedHarnessAttempt.no_workspace_objects.create(
        job=terminal_with_attempt,
        attempt_number=1,
        state=HostedHarnessAttempt.State.FAILED,
        provider_ref="sbx-live-attempt-1",
        expires_at=now + timedelta(minutes=30),
    )
    active_attempt_slot = SandboxSlot.no_workspace_objects.create(
        organization=org,
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(terminal_with_attempt.id),
        provider_ref="sbx-live-attempt-1",
        state=SandboxSlot.State.ACTIVE,
        enqueued_at=now - timedelta(seconds=30),
        acquired_at=now - timedelta(seconds=30),
        lease_expires_at=now + timedelta(minutes=30),
    )
    asyncio.run(
        recover_or_release_hosted_harness_launch(
            HostedHarnessLaunchRecoveryInput(
                job_id=str(terminal_with_attempt.id),
                slot_id=str(active_attempt_slot.id),
            )
        )
    )
    active_attempt_slot.refresh_from_db()
    assert active_attempt_slot.state == SandboxSlot.State.ACTIVE

    # Pending (ACQUIRING / WAITING) slots and expired-lease fences are still released.
    pending_job = _make_job(org, state=HostedHarnessJob.State.ADMITTED)
    acquiring_slot = SandboxSlot.no_workspace_objects.create(
        organization=org,
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(pending_job.id),
        state=SandboxSlot.State.ACQUIRING,
        enqueued_at=now - timedelta(seconds=10),
        acquired_at=now - timedelta(seconds=10),
        lease_expires_at=now + timedelta(seconds=60),
    )
    asyncio.run(
        record_hosted_harness_launch_failure(
            HostedHarnessLaunchFailureInput(
                job_id=str(pending_job.id),
                code="launch_failed",
                message="launch failed",
                slot_id=str(acquiring_slot.id),
            )
        )
    )
    acquiring_slot.refresh_from_db()
    assert acquiring_slot.state == SandboxSlot.State.RELEASED
    assert acquiring_slot.release_reason == "launch_failed"

    expired_job = _make_job(org, state=HostedHarnessJob.State.CANCELED)
    expired_slot = SandboxSlot.no_workspace_objects.create(
        organization=org,
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(expired_job.id),
        state=SandboxSlot.State.RELEASED,
        release_reason="lease_expired",
        enqueued_at=now - timedelta(minutes=5),
        acquired_at=now - timedelta(minutes=5),
        released_at=now - timedelta(minutes=1),
        lease_expires_at=now - timedelta(minutes=1),
    )
    asyncio.run(
        record_hosted_harness_launch_failure(
            HostedHarnessLaunchFailureInput(
                job_id=str(expired_job.id),
                code="launch_failed",
                message="launch failed",
                slot_id=str(expired_slot.id),
            )
        )
    )
    expired_slot.refresh_from_db()
    assert expired_slot.state == SandboxSlot.State.RELEASED
    assert expired_slot.release_reason == "terminal"


@pytest.mark.django_db
def test_reconciler_and_delete_confirm_gone_pass_fail_fast_429_to_provider_get(
    settings,
):
    from simulate.services.hosted_sandbox import SandboxCapacityError
    from simulate.services.sandbox_admission import (
        delete_provider_sandbox_confirm_gone,
    )

    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 5
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0

    class _RateLimitedProbeProvider:
        def __init__(self, *, delete_returns_false: bool = False) -> None:
            self.get_calls: list[tuple[str, bool]] = []
            self._delete_returns_false = delete_returns_false

        def get(
            self,
            provider_ref: str,
            *,
            request_timeout: int | None = None,
            fail_fast_429: bool = False,
        ):
            del request_timeout
            self.get_calls.append((provider_ref, fail_fast_429))
            if self._delete_returns_false and len(self.get_calls) == 1:
                return SimpleNamespace(id=provider_ref)
            raise SandboxCapacityError(
                "429: probe rate limited", status_code=429, retry_after_seconds=2.0
            )

        def delete(self, _sandbox, *, timeout: int, wait: bool) -> bool:
            del timeout, wait
            return not self._delete_returns_false

    # 1. delete_provider_sandbox_confirm_gone passes fail_fast_429=True on initial get.
    spy_initial = _RateLimitedProbeProvider()
    with pytest.raises(SandboxCapacityError):
        delete_provider_sandbox_confirm_gone(spy_initial, "sbx-del-429-a")
    assert spy_initial.get_calls == [("sbx-del-429-a", True)]

    # 2. delete_provider_sandbox_confirm_gone passes fail_fast_429=True on post-delete confirm get.
    spy_confirm = _RateLimitedProbeProvider(delete_returns_false=True)
    with pytest.raises(SandboxCapacityError):
        delete_provider_sandbox_confirm_gone(spy_confirm, "sbx-del-429-b")
    assert spy_confirm.get_calls == [
        ("sbx-del-429-b", True),
        ("sbx-del-429-b", True),
    ]

    # 3. reconcile_sandbox_slots pass2a probe passes fail_fast_429=True and aborts cleanly on 429.
    org = _make_org("reconcile-fail-fast-org")
    now = timezone.now()
    job_a = _make_job(org, state=HostedHarnessJob.State.RUNNING)
    HostedHarnessAttempt.no_workspace_objects.create(
        job=job_a,
        attempt_number=1,
        state=HostedHarnessAttempt.State.RUNNING,
        provider_ref="sbx-probe-429-1",
        expires_at=now + timedelta(minutes=30),
    )
    slot_a = SandboxSlot.no_workspace_objects.create(
        organization=org,
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(job_a.id),
        provider_ref="sbx-probe-429-1",
        state=SandboxSlot.State.ACTIVE,
        enqueued_at=now - timedelta(minutes=10),
        acquired_at=now - timedelta(minutes=10),
        lease_expires_at=now + timedelta(minutes=30),
        worker_heartbeat_at=now - timedelta(minutes=10),
    )
    job_b = _make_job(org, state=HostedHarnessJob.State.RUNNING)
    HostedHarnessAttempt.no_workspace_objects.create(
        job=job_b,
        attempt_number=1,
        state=HostedHarnessAttempt.State.RUNNING,
        provider_ref="sbx-probe-429-2",
        expires_at=now + timedelta(minutes=30),
    )
    SandboxSlot.no_workspace_objects.create(
        organization=org,
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(job_b.id),
        provider_ref="sbx-probe-429-2",
        state=SandboxSlot.State.ACTIVE,
        enqueued_at=now - timedelta(minutes=9),
        acquired_at=now - timedelta(minutes=9),
        lease_expires_at=now + timedelta(minutes=30),
        worker_heartbeat_at=now - timedelta(minutes=9),
    )
    spy_reconcile = _RateLimitedProbeProvider()
    with patch(
        "simulate.services.sandbox_admission._reconcile_provider",
        return_value=spy_reconcile,
    ):
        counts = sandbox_admission.reconcile_sandbox_slots()
    assert counts["reconciled_dead_sandboxes"] == 0
    assert spy_reconcile.get_calls == [("sbx-probe-429-1", True)]
    slot_a.refresh_from_db()
    assert slot_a.state == SandboxSlot.State.ACTIVE
