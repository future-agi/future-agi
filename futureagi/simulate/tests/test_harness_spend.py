"""The harness's own cost, as the platform records it from the guest's ledger."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from simulate.models import HostedHarnessJob
from simulate.services.hosted_harness import create_hosted_job
from simulate.services.hosted_harness_gateway import _record_harness_spend
from simulate.services.hosted_sandbox import SandboxNotFoundError
from simulate.tests.sandbox_reads import Oversized, reading_exec
from simulate.tests.test_hosted_harness_channels import _payload

_CLI_LEDGER = b'{"total_usd": 0.42, "unpriced_turns": 0, "stages": []}'


def _job(organization, metadata=None):
    job, _ = create_hosted_job(
        organization,
        _payload(metadata=metadata or {}),
        idempotency_key="harness-spend",
    )
    return job


def _row(job):
    # The base manager, so a test that patches the named manager's `get` still reads the table.
    return HostedHarnessJob._base_manager.get(id=job.id)


def _spend(job):
    return ((_row(job).payload or {}).get("metadata") or {}).get("harness_spend")


@pytest.mark.django_db
def test_the_total_and_its_stages_land_on_the_job(organization):
    job = _job(organization)
    _record_harness_spend(
        job,
        cli={
            "total_usd": 0.8123,
            "unpriced_turns": 2,
            "stages": [{"stage": "understand-agent", "usd": 0.8123, "turns": 9}],
        },
    )

    assert _spend(job)["total_usd"] == 0.8123
    assert _spend(job)["unpriced_turns"] == 2
    assert _spend(job)["attempts"]["1"]["stages"] == [
        {"stage": "understand-agent", "usd": 0.8123, "turns": 9}
    ]
    # The caller's own object sees what was written.
    assert job.payload == _row(job).payload


@pytest.mark.django_db
def test_a_later_read_never_lowers_the_bill(organization):
    """A half-written or reset ledger must not erase what a previous poll already saw."""
    job = _job(
        organization,
        {
            "harness_spend": {
                "total_usd": 1.5,
                "unpriced_turns": 0,
                "attempts": {
                    "1": {"total_usd": 1.5, "unpriced_turns": 0, "stages": []}
                },
            }
        },
    )
    before = _row(job)
    _record_harness_spend(job, cli={"total_usd": 0.2, "stages": []})

    after = _row(job)
    assert _spend(job)["total_usd"] == 1.5
    assert (after.payload, after.updated_at) == (before.payload, before.updated_at)


@pytest.mark.django_db
def test_a_growing_total_replaces_the_earlier_one(organization):
    job = _job(
        organization,
        {
            "harness_spend": {
                "total_usd": 0.5,
                "unpriced_turns": 0,
                "attempts": {
                    "1": {"total_usd": 0.5, "unpriced_turns": 0, "stages": []}
                },
            }
        },
    )
    _record_harness_spend(
        job, cli={"total_usd": 0.9, "stages": [{"stage": "x", "usd": 0.9}]}
    )

    assert _spend(job)["total_usd"] == 0.9


@pytest.mark.django_db
def test_nothing_readable_is_left_alone(organization):
    """An absent ledger is the ordinary case early in a run, not an error."""
    job = _job(organization)
    before = _row(job)
    for unreadable in (None, "", [], {"total_usd": "not a number"}):
        _record_harness_spend(job, cli=unreadable, builder=unreadable)
        after = _row(job)
        assert _spend(job) is None
        assert (after.payload, after.updated_at) == (before.payload, before.updated_at)


@pytest.mark.django_db
def test_a_dying_sandbox_is_read_before_it_is_deleted(organization, monkeypatch):
    """The pull has to happen while the sandbox still exists, whatever ended the attempt."""
    from simulate.services import hosted_harness_gateway as gateway

    job = _job(organization)
    read = []
    files = {"/work/authoring/cost.json": _CLI_LEDGER}

    class _Sandbox:
        process = SimpleNamespace(exec=reading_exec(files, reads=read))

    class _Attempt:
        id = "attempt-1"
        job_id = "job-1"
        attempt_number = 1

    monkeypatch.setattr(
        gateway.HostedHarnessJob.no_workspace_objects, "get", lambda **_: job
    )
    gateway._read_harness_spend(_Attempt(), _Sandbox())

    # Both ledgers are read: the build CLI's and the builder chat's.
    assert [one.path for one in read] == [
        "/work/authoring/cost.json",
        "/work/builder-cost.json",
    ]
    assert _spend(job)["total_usd"] == 0.42


def test_a_sandbox_that_cannot_be_read_never_blocks_its_own_deletion(monkeypatch):
    """A leaked sandbox costs more than the figure it was holding."""
    from simulate.services import hosted_harness_gateway as gateway

    def _gone(command, **kwargs):
        raise RuntimeError("sandbox gone")

    class _Sandbox:
        process = SimpleNamespace(exec=_gone)

    class _Attempt:
        id = "attempt-2"
        job_id = "job-2"
        attempt_number = 1

    gateway._read_harness_spend(_Attempt(), _Sandbox())


@pytest.mark.django_db
def test_a_retry_adds_to_the_bill_instead_of_replacing_it(organization):
    """A retry's ledger starts at zero, so attempts are summed rather than replaced."""
    job = _job(organization)
    _record_harness_spend(
        job, 1, cli={"total_usd": 1.2, "unpriced_turns": 1, "stages": []}
    )
    _record_harness_spend(
        job, 2, cli={"total_usd": 0.8, "unpriced_turns": 0, "stages": []}
    )

    spend = _spend(job)
    assert spend["total_usd"] == 2.0
    assert spend["unpriced_turns"] == 1
    assert sorted(spend["attempts"]) == ["1", "2"]


@pytest.mark.django_db
def test_one_attempt_growing_does_not_disturb_another(organization):
    job = _job(organization)
    _record_harness_spend(job, 1, cli={"total_usd": 1.0, "stages": []})
    _record_harness_spend(job, 2, cli={"total_usd": 0.3, "stages": []})
    _record_harness_spend(job, 2, cli={"total_usd": 0.9, "stages": []})

    spend = _spend(job)
    assert spend["attempts"]["1"]["total_usd"] == 1.0
    assert spend["attempts"]["2"]["total_usd"] == 0.9
    assert spend["total_usd"] == 1.9


@pytest.mark.django_db
def test_the_ledger_is_read_before_the_only_delete_that_exists(monkeypatch):
    """Pins the ordering, so a reordered or second deletion path fails here."""
    from simulate.services import hosted_harness_gateway as gateway

    reads = []
    process = SimpleNamespace(exec=reading_exec({}, reads=reads))
    sandbox = SimpleNamespace(process=process)
    deleted = []

    class _Client:
        name = "test-provider"

        def get(self, ref, **kwargs):
            return sandbox

        def delete(self, actual, **kwargs):
            assert actual is sandbox
            deleted.append(len(reads))
            return True

    class _Attempt:
        id = "attempt-3"
        job_id = "job-3"
        attempt_number = 1
        state = gateway.HostedHarnessAttempt.State.CLEANING_UP
        provider_ref = "ref-3"
        # Cleanup only captures diagnostics when a real attempt has not already
        # finalized them. This lightweight test double exercises spend/delete
        # ordering, so model the normal terminal-poll path explicitly.
        diagnostics_final = True

    class _Job:
        current_attempt_number = 1

    monkeypatch.setattr(gateway, "record_cleanup", lambda *a, **k: _Job())
    monkeypatch.setattr(
        "simulate.services.harness_versioning.assembly.release_certify_claim_best_effort",
        lambda *a, **k: False,
    )
    monkeypatch.setattr(
        "simulate.services.harness_usage.record_sandbox_runtime",
        lambda *args, **kwargs: None,
    )

    driver = gateway.HostedHarnessGateway.__new__(gateway.HostedHarnessGateway)
    driver.client = _Client()
    monkeypatch.setattr(driver, "_cleanup_conversation_runtime", lambda job: None)
    driver._delete_and_record(_Attempt())

    assert [(read.kind, read.path, read.count) for read in reads] == [
        ("head", "/work/authoring/cost.json", gateway._GUEST_RECORD_MAX_BYTES + 1),
        ("head", "/work/builder-cost.json", gateway._GUEST_RECORD_MAX_BYTES + 1),
        ("head", "/work/usage.json", gateway._USAGE_JOURNAL_MAX_BYTES + 1),
    ]
    assert deleted == [len(reads)]


_CLI_STAGE = {"stage": "build", "usd": 0.10, "tokens_out": 100, "models": ["m"]}
_CHAT_STAGE = {"stage": "builder", "usd": 0.05, "tokens_out": 50, "models": ["m"]}


def _ledger(total, *stages):
    return {"total_usd": total, "unpriced_turns": 0, "stages": list(stages)}


@pytest.mark.parametrize(
    "cli_now, want_total",
    [
        # The CLI grew past the old combined figure: its growth and the chat's stages both stay.
        (0.17, 0.22),
        # The CLI grew, but not past the old combined figure: its growth is still kept.
        (0.12, 0.17),
    ],
)
@pytest.mark.django_db
def test_a_failed_read_keeps_that_ledgers_last_snapshot(
    organization, cli_now, want_total
):
    """One ledger read failing must not drop it, nor hold back the other ledger's growth."""
    job = _job(organization)
    _record_harness_spend(
        job, 1, cli=_ledger(0.10, _CLI_STAGE), builder=_ledger(0.05, _CHAT_STAGE)
    )

    grown = {**_CLI_STAGE, "usd": cli_now}
    _record_harness_spend(job, 1, cli=_ledger(cli_now, grown), builder=None)

    attempt = _spend(job)["attempts"]["1"]
    assert attempt["total_usd"] == want_total
    assert attempt["stages"] == [grown, _CHAT_STAGE]
    assert attempt["sources"]["builder"]["total_usd"] == 0.05
    assert _spend(job)["total_usd"] == want_total


@pytest.mark.django_db
def test_a_reset_ledger_never_lowers_its_own_snapshot(organization):
    """A chat process restarting in the same sandbox starts its ledger at zero;
    the earlier ledger is archived so total spend never drops and new spend accumulates."""
    job = _job(organization)
    _record_harness_spend(
        job, 1, cli=_ledger(0.10, _CLI_STAGE), builder=_ledger(0.05, _CHAT_STAGE)
    )
    _record_harness_spend(job, 1, builder=_ledger(0.01, {**_CHAT_STAGE, "usd": 0.01}))

    attempt = _spend(job)["attempts"]["1"]
    assert attempt["completed_sources"]["builder"][0]["total_usd"] == 0.05
    assert attempt["sources"]["builder"]["total_usd"] == 0.01
    assert attempt["total_usd"] == 0.16


@pytest.mark.parametrize(
    "bad_stages",
    [[None], [1], [{"stage": ["build"]}]],
    ids=["null stage", "non-dict stage", "unhashable stage name"],
)
@pytest.mark.django_db
def test_a_malformed_ledger_never_replaces_its_last_snapshot(organization, bad_stages):
    """A read the combine cannot use must neither lower the attempt nor become the snapshot."""
    job = _job(organization)
    cli = _ledger(1.0, {"stage": "a", "usd": 1.0})
    _record_harness_spend(
        job, 1, cli=cli, builder=_ledger(2.0, {"stage": "b", "usd": 2.0})
    )

    _record_harness_spend(job, 1, cli=cli, builder=_ledger(3.0, *bad_stages))

    attempt = _spend(job)["attempts"]["1"]
    assert attempt["total_usd"] == 3.0
    assert attempt["sources"]["builder"]["total_usd"] == 2.0
    assert _spend(job)["total_usd"] == 3.0


@pytest.mark.django_db
def test_a_well_formed_later_read_still_replaces_the_snapshot(organization):
    job = _job(organization)
    cli = _ledger(1.0, {"stage": "a", "usd": 1.0})
    _record_harness_spend(
        job, 1, cli=cli, builder=_ledger(2.0, {"stage": "b", "usd": 2.0})
    )

    _record_harness_spend(
        job, 1, cli=cli, builder=_ledger(3.0, {"stage": "b", "usd": 3.0})
    )

    attempt = _spend(job)["attempts"]["1"]
    assert attempt["total_usd"] == 4.0
    assert attempt["sources"]["builder"]["total_usd"] == 3.0


def _read_at_cleanup(job, monkeypatch, builder, reads=None):
    """Run the cleanup read with a good CLI ledger and the builder ledger given; with
    ``None`` the sandbox holds no builder ledger."""
    from simulate.services import hosted_harness_gateway as gateway

    files = {"/work/authoring/cost.json": _CLI_LEDGER}
    if builder is not None:
        files["/work/builder-cost.json"] = builder

    class _Sandbox:
        process = SimpleNamespace(exec=reading_exec(files, reads=reads))

    class _Attempt:
        id = "attempt-7"
        job_id = "job-7"
        attempt_number = 1

    monkeypatch.setattr(
        gateway.HostedHarnessJob.no_workspace_objects, "get", lambda **_: job
    )
    gateway._read_harness_spend(_Attempt(), _Sandbox())


@pytest.mark.parametrize(
    "builder",
    [None, SandboxNotFoundError("gone")],
    ids=["missing", "sandbox gone"],
)
@pytest.mark.django_db
def test_a_missing_builder_ledger_is_quiet(organization, monkeypatch, caplog, builder):
    """An attempt with no builder chat has no builder ledger: that is not an error."""
    job = _job(organization)
    with caplog.at_level("DEBUG", logger="simulate.hosted_harness_gateway"):
        _read_at_cleanup(job, monkeypatch, builder)

    assert [r for r in caplog.records if r.levelname in ("ERROR", "CRITICAL")] == []
    assert _spend(job)["total_usd"] == 0.42


@pytest.mark.parametrize(
    "builder",
    [
        TimeoutError("read timed out"),
        b"{not json",
        b"[1, 2]",
        Oversized(200 * 1024 * 1024),
    ],
    ids=["read fails", "not JSON", "not an object", "too large"],
)
@pytest.mark.django_db
def test_an_unreadable_builder_ledger_is_logged_with_its_path(
    organization, monkeypatch, caplog, builder
):
    """The sandbox is deleted next, so a ledger it fails to give up must leave a trace."""
    job = _job(organization)
    with caplog.at_level("ERROR", logger="simulate.hosted_harness_gateway"):
        _read_at_cleanup(job, monkeypatch, builder)

    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1
    assert "path=/work/builder-cost.json" in errors[0].getMessage()
    assert "attempt=attempt-7" in errors[0].getMessage()
    # The CLI's ledger, read fine, is still recorded.
    assert _spend(job)["total_usd"] == 0.42


@pytest.mark.django_db
@pytest.mark.parametrize("source", ["cli", "builder"])
@pytest.mark.parametrize(
    "bad_stages", [[], [{"stage": "bad", "models": ["unpriced-model"], "tokens_in": 1}]]
)
def test_guest_total_cannot_erase_billable_authoring(
    organization, monkeypatch, source, bad_stages
):
    from simulate.services import harness_usage

    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    job = _job(organization)
    stage = {
        "stage": "build",
        "models": ["gemini-3.7-flash"],
        "tokens_in": 1000,
        "tokens_out": 1000,
    }
    _record_harness_spend(job, **{source: _ledger(1, stage)})
    _record_harness_spend(job, **{source: _ledger(1000000, *bad_stages)})
    # The forged total has fewer stage tokens, so it reads as a restarted process: the
    # billable snapshot is archived and still billed, never replaced.
    kept = _spend(job)["attempts"]["1"]
    assert stage in kept["stages"]
    assert kept["completed_sources"][source][0]["stages"] == [stage]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "bad_stage",
    [
        None,
        {"stage": "bad", "tokens_in": -1},
        {"stage": "bad", "models": ["unpriced-model"], "tokens_in": 1},
    ],
)
def test_cleanup_bills_valid_siblings_and_replays_same_events(
    organization, monkeypatch, django_capture_on_commit_callbacks, bad_stage
):
    from django.utils import timezone

    from ee.usage.services import emitter
    from simulate.services import harness_usage
    from simulate.services.hosted_harness import register_attempt

    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    events = []
    monkeypatch.setattr(emitter, "emit", events.append)
    job = _job(organization)
    attempt = register_attempt(
        job.id, endpoint_base_url="https://platform.example"
    ).attempt
    stage = {
        "stage": "build",
        "models": ["gemini-3.7-flash"],
        "tokens_in": 1000,
        "tokens_out": 1000,
    }
    _record_harness_spend(job, cli=_ledger(1, stage, bad_stage))
    attempt.cleanup_verified_at = timezone.now()
    attempt.save(update_fields=["cleanup_verified_at"])
    with django_capture_on_commit_callbacks(execute=True):
        harness_usage.replay_harness_usage(attempt)
    attempt.refresh_from_db()
    assert [
        record["stage"] for record in attempt.authoring_usage_report["records"]
    ] == ["build"]
    first = [event for event in events if event.event_type == "harness_authoring"]
    assert len(first) == 1
    assert first[0].properties["input_tokens"] == 1000
    with django_capture_on_commit_callbacks(execute=True):
        harness_usage.replay_harness_usage(attempt)
    billed = [event for event in events if event.event_type == "harness_authoring"]
    assert len(billed) == 2
    assert billed[0].event_id == billed[1].event_id


@pytest.mark.django_db
@pytest.mark.parametrize("ledger_path", ["authoring/cost.json", "builder-cost.json"])
def test_overwritten_spend_file_keeps_charge_through_cleanup(
    organization, monkeypatch, tmp_path, django_capture_on_commit_callbacks, ledger_path
):
    """Poll real files, overwrite the guest report, then run cleanup and its seal."""
    import json
    from types import SimpleNamespace

    from ee.usage.services import emitter
    from simulate.models import HostedHarnessCleanupReceipt
    from simulate.services import harness_usage
    from simulate.services.hosted_harness import record_cleanup, register_attempt
    from simulate.services.hosted_harness_gateway import _read_harness_spend
    from simulate.tasks.hosted_harness_usage import seal_hosted_harness_usage

    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    events = []
    monkeypatch.setattr(emitter, "emit", events.append)
    monkeypatch.setattr(
        seal_hosted_harness_usage,
        "apply_async",
        lambda args, **_: seal_hosted_harness_usage._original_func(*args),
    )
    job = _job(organization)
    attempt = register_attempt(
        job.id, endpoint_base_url="https://platform.example"
    ).attempt
    remote = f"/work/{ledger_path}"
    files = {}
    stage = {
        "stage": "build",
        "models": ["gemini-3.7-flash"],
        "tokens_in": 1000,
        "tokens_out": 1000,
    }
    files[remote] = json.dumps(_ledger(1, stage)).encode()
    # Ledgers are read with bounded reads through the provider's exec.
    sandbox = SimpleNamespace(process=SimpleNamespace(exec=reading_exec(files)))
    _read_harness_spend(attempt, sandbox)
    files[remote] = json.dumps(_ledger(1e12)).encode()
    _read_harness_spend(attempt, sandbox)
    with django_capture_on_commit_callbacks(execute=True):
        record_cleanup(attempt.id, provider_ref="", verified_absent=True)
    attempt.refresh_from_db()
    records = attempt.authoring_usage_report["records"]
    assert len(records) == 1
    assert records[0]["tokens_in"] == 1000
    assert records[0]["credits"] > 0
    first = [event for event in events if event.event_type == "harness_authoring"]
    assert len(first) == 1
    receipt = HostedHarnessCleanupReceipt.no_workspace_objects.get(attempt=attempt)
    assert receipt.details["usage_sealed_at"]
    with django_capture_on_commit_callbacks(execute=True):
        seal_hosted_harness_usage._original_func(str(attempt.id))
    again = [event for event in events if event.event_type == "harness_authoring"]
    assert len(again) == 2
    assert first[0].event_id == again[1].event_id


@pytest.mark.django_db
def test_combined_stage_collisions_and_duplicates_keep_each_sources_bill(
    organization, monkeypatch
):
    from simulate.services import harness_usage

    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    job = _job(organization)
    stage = {"stage": "build", "models": ["gemini-3.7-flash"], "tokens_in": 1000}
    _record_harness_spend(
        job,
        cli=_ledger(1, stage, {**stage, "stage": "chat:build"}),
        builder=_ledger(1, {**stage, "stage": " build "}, {**stage, "tokens_in": 2000}),
    )
    kept = _spend(job)["attempts"]["1"]
    records, errors = harness_usage.priced_authoring_records(kept)
    assert {r["stage"]: r["tokens_in"] for r in records} == {
        "build": 1000,
        "chat:build": 1000,
        "chat:chat:build": 2000,
    }
    assert errors == [{"index": 3, "code": "authoring_stage_repeated"}]
    _record_harness_spend(
        job, cli=_ledger(1e12), builder=_ledger(0.1, {**stage, "tokens_in": 3000})
    )
    now = _spend(job)["attempts"]["1"]
    # The CLI's forged total with no stages is a restart: its billable ledger is archived.
    assert now["completed_sources"]["cli"] == [kept["sources"]["cli"]]
    assert now["sources"]["builder"]["stages"][0]["tokens_in"] == 3000


@pytest.mark.django_db
@pytest.mark.parametrize("total", [float("nan"), float("inf"), -1])
def test_nonfinite_or_negative_totals_do_not_poison_persisted_spend(
    organization, total
):
    job = _job(organization)
    _record_harness_spend(job, cli=_ledger(1, _CLI_STAGE))
    _record_harness_spend(job, cli=_ledger(total))
    assert _spend(job)["total_usd"] == 1


@pytest.mark.django_db
def test_an_oversized_ledger_is_never_read_past_its_limit(organization, monkeypatch):
    """The guest can grow its ledger without bound; cleanup reads at most the limit."""
    from simulate.services.hosted_harness_gateway import _GUEST_RECORD_MAX_BYTES

    job = _job(organization)
    reads = []

    _read_at_cleanup(job, monkeypatch, Oversized(200 * 1024 * 1024), reads)

    assert [(one.kind, one.path) for one in reads] == [
        ("head", "/work/authoring/cost.json"),
        ("head", "/work/builder-cost.json"),
    ]
    assert all(one.count == _GUEST_RECORD_MAX_BYTES + 1 for one in reads)
    assert _spend(job)["total_usd"] == 0.42


@pytest.mark.django_db
def test_cleanup_conversation_runtime_reads_spend_before_deleting_chat_only_sandbox(
    organization, monkeypatch
):
    from simulate.models import (
        HostedHarnessConversation,
        HostedHarnessConversationLease,
    )
    from simulate.services import hosted_harness_gateway as gateway

    job = _job(organization)
    conversation = HostedHarnessConversation.no_workspace_objects.get(job=job)
    lease = HostedHarnessConversationLease.no_workspace_objects.create(
        conversation=conversation,
        provider_ref="sbx-chat-cleanup",
        control_only=True,
        state=HostedHarnessConversationLease.State.ACTIVE,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=timezone.now() + timedelta(minutes=10),
    )
    events: list[str] = []
    builder_ledger = (
        b'{"total_usd": 0.37, "unpriced_turns": 0, '
        b'"stages": [{"stage": "builder", "usd": 0.37, "turns": 2}]}'
    )
    raw_exec = reading_exec({"/work/builder-cost.json": builder_ledger})

    def tracked_exec(*args, **kwargs):
        events.append("exec")
        return raw_exec(*args, **kwargs)

    sandbox = SimpleNamespace(
        id="sbx-chat-cleanup", process=SimpleNamespace(exec=tracked_exec)
    )

    class _Client:
        name = "fake"

        def get(self, ref, request_timeout=None):
            assert ref == "sbx-chat-cleanup"
            return sandbox

        def delete(self, sbx, timeout=120, wait=True):
            assert sbx is sandbox
            events.append("delete")
            return True

    monkeypatch.setattr(gateway, "release_slot_by_provider_ref", lambda *a, **kw: None)
    gw = object.__new__(gateway.HostedHarnessGateway)
    gw.client = _Client()

    gw._cleanup_conversation_runtime(job)

    assert "exec" in events
    assert events[-1] == "delete"
    spend = _spend(job)
    assert spend["total_usd"] == 0.0
    assert spend["attempts"] == {}
    assert spend["chat_sandbox_ledgers"]["sbx-chat-cleanup"]["total_usd"] == 0.37
    lease.refresh_from_db()
    assert lease.state == HostedHarnessConversationLease.State.EXPIRED


@pytest.mark.django_db
def test_delete_chat_sandbox_reads_spend_before_deleting_retired_sandbox(
    organization, monkeypatch
):
    from simulate.models import HostedHarnessConversation
    from simulate.services import hosted_harness_gateway as gateway

    job = _job(organization)
    conversation = HostedHarnessConversation.no_workspace_objects.get(job=job)
    events: list[str] = []
    builder_ledger = (
        b'{"total_usd": 0.19, "unpriced_turns": 0, '
        b'"stages": [{"stage": "builder", "usd": 0.19, "turns": 1}]}'
    )
    raw_exec = reading_exec({"/work/builder-cost.json": builder_ledger})

    def tracked_exec(*args, **kwargs):
        events.append("exec")
        return raw_exec(*args, **kwargs)

    sandbox = SimpleNamespace(
        id="sbx-chat-retire", process=SimpleNamespace(exec=tracked_exec)
    )

    class _Client:
        name = "fake"

        def get(self, ref, request_timeout=None):
            assert ref == "sbx-chat-retire"
            return sandbox

        def delete(self, sbx, timeout=120, wait=True):
            assert sbx is sandbox
            events.append("delete")
            return True

    monkeypatch.setattr(gateway, "release_slot_by_provider_ref", lambda *a, **kw: None)
    gw = object.__new__(gateway.HostedHarnessGateway)
    gw.client = _Client()

    deleted = gw._delete_chat_sandbox(
        "sbx-chat-retire", conversation.id, revoke_key=False
    )

    assert deleted is True
    assert "exec" in events
    assert events[-1] == "delete"
    spend = _spend(job)
    assert spend["total_usd"] == 0.0
    assert spend["attempts"] == {}
    assert spend["chat_sandbox_ledgers"]["sbx-chat-retire"]["total_usd"] == 0.19


@pytest.mark.django_db
def test_chat_sandbox_spend_is_isolated_from_attempt_spend_and_preserved_across_polls(
    organization, monkeypatch
):
    from simulate.models import HostedHarnessConversation
    from simulate.services import hosted_harness_gateway as gateway

    job = _job(organization)
    conversation = HostedHarnessConversation.no_workspace_objects.get(job=job)

    # Attempt sandbox poll S = 0.60
    gateway._record_harness_spend(
        job,
        1,
        builder={
            "total_usd": 0.60,
            "unpriced_turns": 0,
            "stages": [{"stage": "builder", "usd": 0.60, "turns": 2}],
        },
    )
    assert _spend(job)["total_usd"] == 0.60

    # Chat-only sandbox read C = 0.25 (< S) goes to non-billed chat_sandbox_ledgers
    # without altering billed attempt totals or archiving S.
    chat_ledger = (
        b'{"total_usd": 0.25, "unpriced_turns": 0, '
        b'"stages": [{"stage": "builder", "usd": 0.25, "turns": 1}]}'
    )
    sandbox = SimpleNamespace(
        id="sbx-chat-overlap",
        process=SimpleNamespace(
            exec=reading_exec({"/work/builder-cost.json": chat_ledger})
        ),
    )

    class _Client:
        name = "fake"

        def get(self, ref, request_timeout=None):
            return sandbox

        def delete(self, sbx, timeout=120, wait=True):
            return True

    monkeypatch.setattr(gateway, "release_slot_by_provider_ref", lambda *a, **kw: None)
    gw = object.__new__(gateway.HostedHarnessGateway)
    gw.client = _Client()

    assert gw._delete_chat_sandbox(
        "sbx-chat-overlap", conversation.id, revoke_key=False
    )
    spend = _spend(job)
    assert spend["total_usd"] == 0.60
    assert spend["attempts"]["1"]["sources"]["builder"]["total_usd"] == 0.60
    assert spend["chat_sandbox_ledgers"]["sbx-chat-overlap"]["total_usd"] == 0.25

    # Next attempt sandbox poll S' = 0.90 updates attempt 1 without dropping chat_sandbox_ledgers.
    gateway._record_harness_spend(
        job,
        1,
        builder={
            "total_usd": 0.90,
            "unpriced_turns": 0,
            "stages": [{"stage": "builder", "usd": 0.90, "turns": 3}],
        },
    )
    spend = _spend(job)
    assert spend["total_usd"] == 0.90
    assert "completed_sources" not in spend["attempts"]["1"]
    assert spend["chat_sandbox_ledgers"]["sbx-chat-overlap"]["total_usd"] == 0.25


@pytest.mark.django_db
def test_repeated_read_of_same_chat_sandbox_is_idempotent_across_attempts(organization):
    from simulate.models import HostedHarnessConversation
    from simulate.services import hosted_harness_gateway as gateway
    from simulate.services.hosted_harness import register_attempt

    job = _job(organization)
    conversation = HostedHarnessConversation.no_workspace_objects.get(job=job)
    register_attempt(job.id, endpoint_base_url="https://platform.example")
    chat_ledger = (
        b'{"total_usd": 0.44, "unpriced_turns": 0, '
        b'"stages": [{"stage": "builder", "usd": 0.44, "turns": 2}]}'
    )
    sandbox = SimpleNamespace(
        id="sbx-chat-idem",
        process=SimpleNamespace(
            exec=reading_exec({"/work/builder-cost.json": chat_ledger})
        ),
    )

    gateway.HostedHarnessGateway._read_chat_sandbox_spend(
        conversation.id, sandbox, provider_ref="sbx-chat-idem"
    )
    # A retry creates attempt 2; re-reading the same chat sandbox must stay idempotent.
    register_attempt(job.id, endpoint_base_url="https://platform.example")
    gateway.HostedHarnessGateway._read_chat_sandbox_spend(
        conversation.id, sandbox, provider_ref="sbx-chat-idem"
    )
    spend = _spend(job)
    assert spend["total_usd"] == 0.0
    assert spend["attempts"] == {}
    assert list(spend["chat_sandbox_ledgers"]) == ["sbx-chat-idem"]
    assert spend["chat_sandbox_ledgers"]["sbx-chat-idem"]["total_usd"] == 0.44


@pytest.mark.django_db
def test_chat_only_sandbox_spend_does_not_double_bill_builder_turn_usage(
    organization, monkeypatch
):
    from simulate.models import (
        HostedHarnessBuilderTurnUsage,
        HostedHarnessConversation,
    )
    from simulate.services import harness_usage
    from simulate.services import hosted_harness_gateway as gateway
    from simulate.services.hosted_harness import register_attempt
    from simulate.services.hosted_harness_conversation import enqueue_message

    job = _job(organization)
    conversation = HostedHarnessConversation.no_workspace_objects.get(job=job)
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    attempt = capability.attempt

    # Chat turn is already billed per turn via HostedHarnessBuilderTurnUsage.
    _, command, _ = enqueue_message(
        job, content="adjust scenario", client_request_id="chat-turn-1"
    )
    HostedHarnessBuilderTurnUsage.no_workspace_objects.create(
        job=job,
        organization=organization,
        command_message=command,
        usage={"tokens_in": 1_000_000, "tokens_out": 100_000},
        report={
            "schema_version": "futureagi.harness-authoring-usage.v1",
            "records": [{"stage": "builder-turn", "credits": 12.5}],
        },
    )

    chat_ledger = (
        b'{"total_usd": 0.37, "unpriced_turns": 0, '
        b'"stages": [{"stage": "builder", "models": ["gemini-3.7-flash"], '
        b'"tokens_in": 1000000, "tokens_out": 100000, "usd": 0.37, "turns": 1}]}'
    )
    sandbox = SimpleNamespace(
        id="sbx-chat-billed",
        process=SimpleNamespace(
            exec=reading_exec({"/work/builder-cost.json": chat_ledger})
        ),
    )

    class _Client:
        name = "fake"

        def get(self, ref, request_timeout=None):
            return sandbox

        def delete(self, sbx, timeout=120, wait=True):
            return True

    monkeypatch.setattr(gateway, "release_slot_by_provider_ref", lambda *a, **kw: None)
    gw = object.__new__(gateway.HostedHarnessGateway)
    gw.client = _Client()

    assert gw._delete_chat_sandbox("sbx-chat-billed", conversation.id, revoke_key=False)

    job.refresh_from_db()
    spend = _spend(job)
    assert spend["chat_sandbox_ledgers"]["sbx-chat-billed"]["total_usd"] == 0.37
    assert spend["total_usd"] == 0.0
    assert spend["attempts"] == {}

    # Finalizing attempt authoring usage must not bill the chat-only ledger again.
    harness_usage.record_harness_authoring_usage(
        attempt, spend["attempts"].get(str(attempt.attempt_number)) or {}
    )
    attempt.refresh_from_db()
    assert attempt.authoring_usage_report is None

    # Job consumption reflects only the per-turn HostedHarnessBuilderTurnUsage total.
    consumption = harness_usage.harness_consumption(job)
    assert consumption is not None
    assert consumption["ai_credits"] == 12.5


@pytest.mark.django_db
def test_delete_chat_sandbox_still_deletes_when_spend_read_raises(
    organization, monkeypatch
):
    from simulate.models import HostedHarnessConversation
    from simulate.services import hosted_harness_gateway as gateway

    job = _job(organization)
    conversation = HostedHarnessConversation.no_workspace_objects.get(job=job)
    deleted_refs: list[str] = []

    sandbox = SimpleNamespace(id="sbx-chat-err", process=SimpleNamespace())

    class _Client:
        name = "fake"

        def get(self, ref, request_timeout=None):
            return sandbox

        def delete(self, sbx, timeout=120, wait=True):
            deleted_refs.append(sbx.id)
            return True

    def boom(*_args, **_kwargs):
        raise RuntimeError("unexpected ledger read failure")

    # Monkeypatch _read_ledger directly so _read_chat_sandbox_spend's outer try/except
    # is exercised (fails if the outer guard is removed).
    monkeypatch.setattr(gateway, "_read_ledger", boom)
    monkeypatch.setattr(gateway, "release_slot_by_provider_ref", lambda *a, **kw: None)
    gw = object.__new__(gateway.HostedHarnessGateway)
    gw.client = _Client()

    assert gw._delete_chat_sandbox("sbx-chat-err", conversation.id, revoke_key=False)
    assert deleted_refs == ["sbx-chat-err"]


def test_snapshot_regressed_detects_equal_dollar_reset_on_unpriced_turns_and_tokens():
    from simulate.services.hosted_harness_gateway import _snapshot_regressed

    kept_unpriced = {
        "total_usd": 0.0,
        "unpriced_turns": 2,
        "stages": [
            {
                "stage": "build",
                "tokens_in": 400,
                "tokens_out": 120,
                "tokens_cached": 50,
                "usd": 0.0,
                "turns": 2,
            }
        ],
    }
    reset_unpriced = {
        "total_usd": 0.0,
        "unpriced_turns": 0,
        "stages": [
            {
                "stage": "build",
                "tokens_in": 500,
                "tokens_out": 150,
                "tokens_cached": 60,
                "usd": 0.0,
                "turns": 2,
            }
        ],
    }
    assert _snapshot_regressed(reset_unpriced, kept_unpriced) is True

    same_read = {
        "total_usd": 0.0,
        "unpriced_turns": 2,
        "stages": [
            {
                "stage": "build",
                "tokens_in": 400,
                "tokens_out": 120,
                "tokens_cached": 50,
                "usd": 0.0,
                "turns": 2,
            }
        ],
    }
    assert _snapshot_regressed(same_read, kept_unpriced) is False

    grown_read = {
        "total_usd": 0.0,
        "unpriced_turns": 3,
        "stages": [
            {
                "stage": "build",
                "tokens_in": 600,
                "tokens_out": 200,
                "tokens_cached": 50,
                "usd": 0.0,
                "turns": 3,
            }
        ],
    }
    assert _snapshot_regressed(grown_read, kept_unpriced) is False


@pytest.mark.parametrize(
    ("counter", "lower_value"),
    [
        ("tokens_in", 100),
        ("tokens_out", 40),
        ("tokens_cached", 10),
    ],
)
def test_snapshot_regressed_detects_equal_dollar_token_counter_drop(
    counter, lower_value
):
    from simulate.services.hosted_harness_gateway import _snapshot_regressed

    kept = {
        "total_usd": 0.5,
        "unpriced_turns": 2,
        "stages": [
            {
                "stage": "build",
                "tokens_in": 400,
                "tokens_out": 120,
                "tokens_cached": 50,
                "usd": 0.5,
                "turns": 2,
            }
        ],
    }
    regressed_stage = {**kept["stages"][0], counter: lower_value}
    regressed = {**kept, "stages": [regressed_stage]}
    assert _snapshot_regressed(regressed, kept) is True


@pytest.mark.django_db
def test_record_harness_spend_archives_equal_total_resets(organization):
    # (a) Equal $0 total with unpriced_turns 2 -> 0 and the same non-empty stage
    # list (even with higher tokens on the second read) archives prior snapshot.
    job_unpriced = _job(organization)
    first_unpriced = {
        "total_usd": 0.0,
        "unpriced_turns": 2,
        "stages": [
            {
                "stage": "understand-agent",
                "tokens_in": 400,
                "tokens_out": 120,
                "tokens_cached": 0,
                "usd": 0.0,
                "turns": 2,
            }
        ],
    }
    second_unpriced = {
        "total_usd": 0.0,
        "unpriced_turns": 0,
        "stages": [
            {
                "stage": "understand-agent",
                "tokens_in": 600,
                "tokens_out": 180,
                "tokens_cached": 20,
                "usd": 0.0,
                "turns": 2,
            }
        ],
    }
    _record_harness_spend(job_unpriced, cli=first_unpriced)
    _record_harness_spend(job_unpriced, cli=second_unpriced)
    spend_unpriced = _spend(job_unpriced)
    assert spend_unpriced["total_usd"] == 0.0
    assert spend_unpriced["unpriced_turns"] == 2
    assert spend_unpriced["attempts"]["1"]["completed_sources"]["cli"] == [
        first_unpriced
    ]

    # (b) Equal $0.50 total with tokens_in drop archives prior snapshot and sums totals.
    job_tokens, _ = create_hosted_job(
        organization,
        _payload(metadata={}),
        idempotency_key="harness-spend-tokens-drop",
    )
    first_tokens = {
        "total_usd": 0.5,
        "unpriced_turns": 0,
        "stages": [
            {
                "stage": "understand-agent",
                "tokens_in": 500,
                "tokens_out": 100,
                "tokens_cached": 0,
                "usd": 0.5,
                "turns": 3,
            }
        ],
    }
    second_tokens = {
        "total_usd": 0.5,
        "unpriced_turns": 0,
        "stages": [
            {
                "stage": "understand-agent",
                "tokens_in": 100,
                "tokens_out": 100,
                "tokens_cached": 0,
                "usd": 0.5,
                "turns": 3,
            }
        ],
    }
    _record_harness_spend(job_tokens, cli=first_tokens)
    _record_harness_spend(job_tokens, cli=second_tokens)
    spend_tokens = _spend(job_tokens)
    assert spend_tokens["total_usd"] == 1.0
    assert spend_tokens["attempts"]["1"]["completed_sources"]["cli"] == [first_tokens]
    assert spend_tokens["attempts"]["1"]["stages"] == [
        {
            "stage": "understand-agent",
            "tokens_in": 500,
            "tokens_out": 100,
            "tokens_cached": 0,
            "usd": 0.5,
            "turns": 3,
        },
        {
            "stage": "understand-agent#r1",
            "tokens_in": 100,
            "tokens_out": 100,
            "tokens_cached": 0,
            "usd": 0.5,
            "turns": 3,
        },
    ]

    # (c) Isolated missing-stage-only case (same total_usd and same unpriced_turns).
    job_missing, _ = create_hosted_job(
        organization,
        _payload(metadata={}),
        idempotency_key="harness-spend-missing-stage",
    )
    first_missing = {
        "total_usd": 0.5,
        "unpriced_turns": 0,
        "stages": [
            {
                "stage": "understand-agent",
                "tokens_in": 300,
                "tokens_out": 80,
                "tokens_cached": 0,
                "usd": 0.5,
                "turns": 2,
            }
        ],
    }
    second_missing = {
        "total_usd": 0.5,
        "unpriced_turns": 0,
        "stages": [
            {
                "stage": "generate-world",
                "tokens_in": 300,
                "tokens_out": 80,
                "tokens_cached": 0,
                "usd": 0.5,
                "turns": 2,
            }
        ],
    }
    _record_harness_spend(job_missing, cli=first_missing)
    _record_harness_spend(job_missing, cli=second_missing)
    spend_missing = _spend(job_missing)
    assert spend_missing["total_usd"] == 1.0
    assert spend_missing["attempts"]["1"]["completed_sources"]["cli"] == [first_missing]


def test_snapshot_regressed_handles_overflow_int_without_raising():
    """Oversized integer stage counters must not raise OverflowError on float()."""
    from simulate.services.hosted_harness_gateway import _snapshot_regressed

    kept = {
        "total_usd": 0.5,
        "unpriced_turns": 0,
        "stages": [
            {
                "stage": "understand-agent",
                "tokens_in": 100,
                "tokens_out": 50,
                "tokens_cached": 0,
                "usd": 0.5,
                "turns": 1,
            }
        ],
    }
    fresh_huge = {
        "total_usd": 0.5,
        "unpriced_turns": 0,
        "stages": [
            {
                "stage": "understand-agent",
                "tokens_in": 10**400,
                "tokens_out": 50,
                "tokens_cached": 0,
                "usd": 0.5,
                "turns": 1,
            }
        ],
    }
    assert _snapshot_regressed(fresh_huge, kept) is False
