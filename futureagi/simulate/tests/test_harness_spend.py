"""The harness's own cost, as the platform records it from the guest's ledger."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from simulate.models import HostedHarnessJob
from simulate.services import harness_usage
from simulate.services.hosted_harness import (
    HostedHarnessError,
    create_hosted_job,
    register_attempt,
)
from simulate.services.hosted_harness_gateway import (
    _MIN_CREDITS_PER_USD,
    _bills_at_least,
    _LedgerMeasure,
    _record_harness_spend,
)
from simulate.services.hosted_sandbox import SandboxFileNotFoundError
from simulate.tests.test_hosted_harness_channels import _payload
from tfc.ee_loader import has_ee

# Credit amounts come from billing.yaml, which ships only with the private
# cloud overlay (ee/cloud); without it BillingConfig falls open to empty
# defaults and prices differently.
requires_cloud_billing = pytest.mark.skipif(
    not has_ee("ee.cloud"), reason="requires ee/cloud billing.yaml (OSS lane)"
)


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

    class _Files:
        def download_file(self, path):
            read.append(path)
            if path != "/work/authoring/cost.json":
                raise SandboxFileNotFoundError(path)
            return b'{"total_usd": 0.42, "unpriced_turns": 0, "stages": []}'

    class _Sandbox:
        fs = _Files()

    class _Attempt:
        id = "attempt-1"
        job_id = "job-1"
        attempt_number = 1

    monkeypatch.setattr(
        gateway.HostedHarnessJob.no_workspace_objects, "get", lambda **_: job
    )
    gateway._read_harness_spend(_Attempt(), _Sandbox())

    # Both ledgers are read: the build CLI's and the builder chat's.
    assert read == ["/work/authoring/cost.json", "/work/builder-cost.json"]
    assert _spend(job)["total_usd"] == 0.42


def test_a_sandbox_that_cannot_be_read_never_blocks_its_own_deletion(monkeypatch):
    """A leaked sandbox costs more than the figure it was holding."""
    from simulate.services import hosted_harness_gateway as gateway

    class _Files:
        def download_file(self, path):
            raise RuntimeError("sandbox gone")

    class _Sandbox:
        fs = _Files()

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


def test_the_ledger_is_read_before_the_only_delete_that_exists(monkeypatch):
    """Pins the ordering, so a reordered or second deletion path fails here."""
    from simulate.services import hosted_harness_gateway as gateway

    order = []

    class _Client:
        name = "test-provider"

        # **kwargs so a new option on the real call (request_timeout, say) does not read as a
        # broken ordering invariant.
        def get(self, ref, **kwargs):
            return "sandbox"

        def delete(self, sandbox, **kwargs):
            order.append("delete")

    class _Attempt:
        id = "attempt-3"
        job_id = "job-3"
        attempt_number = 1
        provider_ref = "ref-3"
        # Cleanup only captures diagnostics when a real attempt has not already
        # finalized them. This lightweight test double exercises spend/delete
        # ordering, so model the normal terminal-poll path explicitly.
        diagnostics_final = True

    monkeypatch.setattr(
        gateway, "_read_harness_spend", lambda *_: order.append("read_spend")
    )
    monkeypatch.setattr(gateway, "record_cleanup", lambda *a, **k: None)
    monkeypatch.setattr(
        "simulate.services.harness_usage.record_sandbox_runtime",
        lambda *args, **kwargs: None,
    )

    driver = gateway.HostedHarnessGateway.__new__(gateway.HostedHarnessGateway)
    driver.client = _Client()
    monkeypatch.setattr(driver, "_cleanup_conversation_runtime", lambda job: None)
    driver._delete_and_record(_Attempt())

    assert order == ["read_spend", "delete"]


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
    """A chat process restarting in the same sandbox starts its ledger at zero."""
    job = _job(organization)
    _record_harness_spend(
        job, 1, cli=_ledger(0.10, _CLI_STAGE), builder=_ledger(0.05, _CHAT_STAGE)
    )
    _record_harness_spend(job, 1, builder=_ledger(0.01, {**_CHAT_STAGE, "usd": 0.01}))

    attempt = _spend(job)["attempts"]["1"]
    assert attempt["sources"]["builder"]["total_usd"] == 0.05
    assert attempt["total_usd"] == 0.15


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


def _read_at_cleanup(job, monkeypatch, builder_read):
    """Run the cleanup read with a good CLI ledger and the builder read given."""
    from simulate.services import hosted_harness_gateway as gateway

    class _Files:
        def download_file(self, path):
            if path == "/work/authoring/cost.json":
                return b'{"total_usd": 0.42, "unpriced_turns": 0, "stages": []}'
            return builder_read(path)

    class _Sandbox:
        fs = _Files()

    class _Attempt:
        id = "attempt-7"
        job_id = "job-7"
        attempt_number = 1

    monkeypatch.setattr(
        gateway.HostedHarnessJob.no_workspace_objects, "get", lambda **_: job
    )
    gateway._read_harness_spend(_Attempt(), _Sandbox())


def _missing(path):
    raise SandboxFileNotFoundError(path)


def _sandbox_gone(path):
    from simulate.services.hosted_sandbox import SandboxNotFoundError

    raise SandboxNotFoundError("gone")


@pytest.mark.parametrize("builder_read", [_missing, _sandbox_gone])
@pytest.mark.django_db
def test_a_missing_builder_ledger_is_quiet(
    organization, monkeypatch, caplog, builder_read
):
    """An attempt with no builder chat has no builder ledger: that is not an error."""
    job = _job(organization)
    with caplog.at_level("DEBUG", logger="simulate.hosted_harness_gateway"):
        _read_at_cleanup(job, monkeypatch, builder_read)

    assert [r for r in caplog.records if r.levelname in ("ERROR", "CRITICAL")] == []
    assert _spend(job)["total_usd"] == 0.42


def _timed_out(path):
    raise TimeoutError("read timed out")


@pytest.mark.parametrize(
    "builder_read",
    [_timed_out, lambda path: b"{not json", lambda path: b"[1, 2]"],
    ids=["read fails", "not JSON", "not an object"],
)
@pytest.mark.django_db
def test_an_unreadable_builder_ledger_is_logged_with_its_path(
    organization, monkeypatch, caplog, builder_read
):
    """The sandbox is deleted next, so a ledger it fails to give up must leave a trace."""
    job = _job(organization)
    with caplog.at_level("ERROR", logger="simulate.hosted_harness_gateway"):
        _read_at_cleanup(job, monkeypatch, builder_read)

    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1
    assert "path=/work/builder-cost.json" in errors[0].getMessage()
    assert "attempt=attempt-7" in errors[0].getMessage()
    # The CLI's ledger, read fine, is still recorded.
    assert _spend(job)["total_usd"] == 0.42


_PRICED_STAGE = {
    "stage": "build-environment",
    "models": ["gemini-3.7-flash"],
    "tokens_in": 1000,
    "tokens_out": 1000,
}
_UNPRICED_STAGE = {
    "stage": "x",
    "tokens_in": 1,
    "tokens_out": 1,
    "models": ["no-such-model"],
}


@pytest.fixture
def billed(monkeypatch):
    """Billing as the cloud runs it, keeping every event it emits."""
    from ee.usage.services import emitter

    events = []
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(emitter, "emit", events.append)
    return events


def _attempt(job):
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    return capability.attempt


def _seal(attempt, django_capture_on_commit_callbacks):
    """Finalize the attempt's authoring usage as the seal after cleanup does."""
    attempt.cleanup_verified_at = datetime.now(UTC)
    attempt.save(update_fields=["cleanup_verified_at"])
    with django_capture_on_commit_callbacks(execute=True):
        harness_usage.replay_harness_usage(attempt)
    attempt.refresh_from_db()
    return attempt.authoring_usage_report


@pytest.mark.parametrize(
    "rewritten",
    [
        {"total_usd": 1e12, "unpriced_turns": 0, "stages": []},
        {"total_usd": 1e12, "stages": [_UNPRICED_STAGE]},
    ],
    ids=["no stages", "unpriced stage"],
)
@pytest.mark.django_db
@pytest.mark.requires_ee
@requires_cloud_billing
def test_a_ledger_stating_a_larger_total_but_billing_less_is_not_kept(
    organization, billed, django_capture_on_commit_callbacks, rewritten
):
    """Billing prices the stages' tokens, so a later ledger is compared on that."""
    job = _job(organization)
    attempt = _attempt(job)
    _record_harness_spend(job, 1, cli=_ledger(0.01, _PRICED_STAGE))
    _record_harness_spend(job, 1, cli=rewritten)

    kept = _spend(job)["attempts"]["1"]
    assert kept["stages"] == [_PRICED_STAGE]
    assert kept["total_usd"] == 0.01

    report = _seal(attempt, django_capture_on_commit_callbacks)

    expected = harness_usage._authoring_stage_record(_PRICED_STAGE)
    assert expected["credits"] > 0
    assert report["records"] == [expected]
    assert [event.amount for event in billed] == [expected["credits"]]


_ZERO_PRICED_STAGE = {**_PRICED_STAGE, "models": ["gpt-oss-20b"]}


@pytest.mark.parametrize(
    "rewritten",
    [
        {"total_usd": 1e12, "unpriced_turns": 0, "stages": []},
        {"total_usd": 1e12, "stages": [_UNPRICED_STAGE]},
    ],
    ids=["no stages", "unpriced stage"],
)
@pytest.mark.django_db
@pytest.mark.requires_ee
@requires_cloud_billing
def test_a_ledger_of_zero_priced_stages_is_not_replaced_by_a_larger_total(
    organization, billed, django_capture_on_commit_callbacks, rewritten
):
    """A stage that prices to zero still bills one credit, so it outranks no stages."""
    job = _job(organization)
    attempt = _attempt(job)
    _record_harness_spend(job, 1, cli=_ledger(0.0, _ZERO_PRICED_STAGE))
    _record_harness_spend(job, 1, cli=rewritten)

    kept = _spend(job)["attempts"]["1"]
    assert kept["stages"] == [_ZERO_PRICED_STAGE]
    assert kept["total_usd"] == 0.0

    report = _seal(attempt, django_capture_on_commit_callbacks)

    expected = harness_usage._authoring_stage_record(_ZERO_PRICED_STAGE)
    assert expected["cost_usd"] == 0
    assert expected["credits"] > 0
    assert report["records"] == [expected]
    assert [event.amount for event in billed] == [expected["credits"]]


@pytest.mark.parametrize(
    "other, code",
    [
        pytest.param(_UNPRICED_STAGE, "authoring_model_unpriced", id="unpriced model"),
        pytest.param(
            {**_PRICED_STAGE, "stage": "y", "tokens_in": -1},
            "authoring_usage_invalid",
            id="malformed counts",
        ),
        pytest.param(
            {**_PRICED_STAGE, "tokens_in": 1, "tokens_out": 1},
            "authoring_stage_repeated",
            id="repeated stage name",
        ),
    ],
)
@pytest.mark.django_db
@pytest.mark.requires_ee
@requires_cloud_billing
def test_a_stage_that_cannot_be_priced_leaves_the_others_billed(
    organization, billed, django_capture_on_commit_callbacks, other, code
):
    """The priced stage is billed and the other is kept on the report as unbilled."""
    job = _job(organization)
    attempt = _attempt(job)
    _record_harness_spend(job, 1, cli=_ledger(0.01, _PRICED_STAGE, other))

    report = _seal(attempt, django_capture_on_commit_callbacks)

    expected = harness_usage._authoring_stage_record(_PRICED_STAGE)
    assert expected["credits"] > 0
    assert report["records"] == [expected]
    assert report["unpriced_stages"] == [{"stage": other["stage"], "code": code}]
    assert [event.amount for event in billed] == [expected["credits"]]


_CHAT_PRICED_STAGE = {
    **_PRICED_STAGE,
    "stage": "builder-chat",
    "tokens_in": 1500,
    "tokens_out": 1500,
}


@pytest.mark.parametrize(
    "rewritten",
    [
        [{**_CHAT_PRICED_STAGE, "stage": "build-environment "}],
        [{**_PRICED_STAGE, "stage": "chat:build-environment"}, _PRICED_STAGE],
    ],
    ids=["padded name", "prefixed name"],
)
@pytest.mark.django_db
@pytest.mark.requires_ee
@requires_cloud_billing
def test_a_builder_ledger_whose_stages_merge_with_the_clis_is_not_kept(
    organization, billed, django_capture_on_commit_callbacks, rewritten
):
    """A builder ledger billing as much alone, but less once combined, is not kept."""
    job = _job(organization)
    attempt = _attempt(job)
    honest = _ledger(0.02, _CHAT_PRICED_STAGE)
    _record_harness_spend(job, 1, cli=_ledger(0.01, _PRICED_STAGE), builder=honest)
    _record_harness_spend(job, 1, builder=_ledger(0.02, *rewritten))

    kept = _spend(job)["attempts"]["1"]
    assert kept["sources"]["builder"]["stages"] == [_CHAT_PRICED_STAGE]
    assert kept["stages"] == [_PRICED_STAGE, _CHAT_PRICED_STAGE]

    report = _seal(attempt, django_capture_on_commit_callbacks)

    expected = [
        harness_usage._authoring_stage_record(_PRICED_STAGE),
        harness_usage._authoring_stage_record(_CHAT_PRICED_STAGE),
    ]
    assert report["records"] == expected
    assert sorted(event.amount for event in billed) == sorted(
        one["credits"] for one in expected
    )


_GROWN_STAGE = {**_PRICED_STAGE, "tokens_in": 2000, "tokens_out": 2000}


@pytest.mark.django_db
def test_readings_are_compared_without_the_billing_configuration(
    organization, monkeypatch
):
    """The sandbox runner has no billing configuration; keeping a reading never
    needs it."""
    from simulate.tests.test_hosted_harness_runner_billing_guard import (
        block_ee_usage,
    )

    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    job = _job(organization)
    with block_ee_usage():
        _record_harness_spend(job, 1, cli=_ledger(0.5, _PRICED_STAGE))
        # Bills more, so it is kept although it states a lower total.
        _record_harness_spend(job, 1, cli=_ledger(0.01, _GROWN_STAGE))
        # States a larger total but bills less, so it is not kept.
        _record_harness_spend(job, 1, cli=_ledger(1e12))

    kept = _spend(job)["attempts"]["1"]
    assert kept["stages"] == [_GROWN_STAGE]
    assert kept["total_usd"] == 0.01


@pytest.mark.django_db
@pytest.mark.requires_ee
@requires_cloud_billing
def test_a_reading_billing_more_replaces_the_kept_one_whatever_its_total(
    organization, billed, django_capture_on_commit_callbacks
):
    job = _job(organization)
    attempt = _attempt(job)
    _record_harness_spend(job, 1, cli=_ledger(0.5, _PRICED_STAGE))
    _record_harness_spend(job, 1, cli=_ledger(0.01, _GROWN_STAGE))

    kept = _spend(job)["attempts"]["1"]
    assert kept["stages"] == [_GROWN_STAGE]
    assert kept["total_usd"] == 0.01

    report = _seal(attempt, django_capture_on_commit_callbacks)

    expected = harness_usage._authoring_stage_record(_GROWN_STAGE)
    assert expected["credits"] > 0
    assert report["records"] == [expected]
    assert [event.amount for event in billed] == [expected["credits"]]


@pytest.mark.django_db
@pytest.mark.requires_ee
@requires_cloud_billing
def test_a_reading_not_kept_is_logged_and_its_unbilled_stages_reach_the_report(
    organization, billed, django_capture_on_commit_callbacks, caplog
):
    """A later reading whose stage can no longer be priced bills less, so the earlier
    reading stays; the stage it could not price is still listed on the report."""
    job = _job(organization)
    attempt = _attempt(job)
    honest = {**_PRICED_STAGE, "stage": "builder"}
    two_models = {
        **honest,
        "models": ["gemini-3.7-flash", "gemini-3.1-flash-lite"],
        "tokens_in": 900000,
        "tokens_out": 90000,
    }
    _record_harness_spend(job, 1, builder=_ledger(0.02, honest))
    with caplog.at_level("WARNING", logger="simulate.hosted_harness_gateway"):
        _record_harness_spend(job, 1, builder=_ledger(3.1, two_models))

    refused = [r.getMessage() for r in caplog.records if "not kept" in r.getMessage()]
    assert len(refused) == 1
    assert "source=builder" in refused[0]
    unbilled = [{"stage": "builder", "code": "authoring_usage_invalid"}]
    kept = _spend(job)["attempts"]["1"]
    assert kept["sources"]["builder"]["stages"] == [honest]
    assert kept["unpriced_stages"] == unbilled

    report = _seal(attempt, django_capture_on_commit_callbacks)

    expected = harness_usage._authoring_stage_record(honest)
    assert report["records"] == [expected]
    assert report["unpriced_stages"] == unbilled
    assert [event.amount for event in billed] == [expected["credits"]]


def test_a_token_count_past_the_limit_is_not_priced():
    item = {
        **_PRICED_STAGE,
        "tokens_out": harness_usage._MAX_AUTHORING_TOKENS + 1,
    }

    with pytest.raises(HostedHarnessError) as raised:
        harness_usage._authoring_stage_cost(item)

    assert raised.value.code == "authoring_usage_invalid"


# Priced alone, this stage's credits would not be a finite number.
_UNBOUNDED_STAGE = {
    **_PRICED_STAGE,
    "stage": "s",
    "tokens_in": 0,
    "tokens_out": 10**312,
}


@pytest.mark.django_db
@pytest.mark.requires_ee
@requires_cloud_billing
def test_a_stage_with_an_unbounded_token_count_is_set_aside(
    organization, billed, django_capture_on_commit_callbacks
):
    """Such a stage neither displaces a kept reading nor stops the others billing."""
    job = _job(organization)
    attempt = _attempt(job)
    _record_harness_spend(job, 1, cli=_ledger(0.01, _PRICED_STAGE))
    _record_harness_spend(job, 1, cli=_ledger(1e12, _UNBOUNDED_STAGE))

    assert _spend(job)["attempts"]["1"]["stages"] == [_PRICED_STAGE]

    _record_harness_spend(job, 1, cli=_ledger(0.01, _PRICED_STAGE, _UNBOUNDED_STAGE))
    report = _seal(attempt, django_capture_on_commit_callbacks)

    expected = harness_usage._authoring_stage_record(_PRICED_STAGE)
    assert report["records"] == [expected]
    assert report["unpriced_stages"] == [
        {"stage": "s", "code": "authoring_usage_invalid"}
    ]
    assert [event.amount for event in billed] == [expected["credits"]]


def _measure(zero_priced, cost_usd, total_usd=0.0):
    return _LedgerMeasure(zero_priced, cost_usd, total_usd, [])


@pytest.mark.parametrize(
    "reading, kept, replaces",
    [
        pytest.param(_measure(0, 4.5), _measure(1, 0.0), True, id="lost zero, big"),
        pytest.param(_measure(0, 0.01), _measure(1, 0.0), True, id="lost zero, cent"),
        pytest.param(_measure(0, 0.004), _measure(1, 0.0), False, id="too little"),
        pytest.param(_measure(3, 0.5), _measure(1, 0.6), False, id="cost fell"),
        pytest.param(_measure(2, 0.6), _measure(1, 0.6), True, id="one more zero"),
        pytest.param(_measure(1, 0.7), _measure(1, 0.6), True, id="more cost"),
        pytest.param(
            _measure(1, 0.6, 0.1), _measure(1, 0.6, 0.2), False, id="lower total"
        ),
        pytest.param(
            _measure(1, 0.6, 0.2), _measure(1, 0.6, 0.2), True, id="same total"
        ),
    ],
)
def test_a_reading_replaces_the_kept_one_only_if_it_bills_as_much_at_any_markup(
    reading, kept, replaces
):
    """A stage costing zero bills one credit; a cent of cost bills at least one."""
    assert _bills_at_least(reading, kept) is replaces


@pytest.mark.requires_ee
def test_the_credit_floor_is_what_billing_charges_at_the_least_markup():
    from decimal import Decimal

    from ee.usage.schemas.billing_config import BillingConfigSchema
    from ee.usage.services.config import BillingConfig

    markup = BillingConfigSchema.model_fields["ai_cost_markup"]
    floors = [item.ge for item in markup.metadata if hasattr(item, "ge")]
    assert floors == [Decimal("1.0")]
    least = BillingConfig.get()._schema.model_copy(
        update={"ai_cost_markup": Decimal("1.0")}
    )

    assert BillingConfig(least).calculate_ai_credits(1.0) == _MIN_CREDITS_PER_USD


_ZERO_PRICED_UNDERSTANDING = {**_ZERO_PRICED_STAGE, "stage": "understand-agent"}
# The same stage naming two models, so it can no longer be priced.
_UNPRICEABLE_UNDERSTANDING = {
    **_ZERO_PRICED_UNDERSTANDING,
    "models": ["gpt-oss-20b", "gemini-3.7-flash"],
}
_LARGE_STAGE = {**_PRICED_STAGE, "tokens_in": 1_000_000, "tokens_out": 1_000_000}


@pytest.mark.django_db
def test_a_reading_with_fewer_zero_priced_stages_but_enough_cost_is_kept(
    organization, monkeypatch
):
    """Losing a stage costing zero drops one credit; a cent or more of added cost
    bills at least that back under any markup, so the reading is kept."""
    from simulate.tests.test_hosted_harness_runner_billing_guard import (
        block_ee_usage,
    )

    zero = harness_usage._authoring_stage_cost(_ZERO_PRICED_UNDERSTANDING)
    assert zero["cost_usd"] == 0
    assert harness_usage._authoring_stage_cost(_LARGE_STAGE)["cost_usd"] >= 0.01
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    job = _job(organization)
    later = _ledger(4.5, _UNPRICEABLE_UNDERSTANDING, _LARGE_STAGE)
    with block_ee_usage():
        _record_harness_spend(job, 1, cli=_ledger(0.0, _ZERO_PRICED_UNDERSTANDING))
        _record_harness_spend(job, 1, cli=later)
        # A later reading still higher in cost keeps replacing it.
        grown = {**_LARGE_STAGE, "tokens_out": 2_000_000}
        _record_harness_spend(job, 1, cli=_ledger(8.25, grown))

    kept = _spend(job)["attempts"]["1"]
    assert kept["stages"] == [grown]
    assert kept["total_usd"] == 8.25


@pytest.mark.django_db
def test_a_reading_with_fewer_zero_priced_stages_and_too_little_cost_is_not_kept(
    organization, monkeypatch
):
    """Under a cent of added cost can bill less than the credit the lost stage did."""
    from simulate.tests.test_hosted_harness_runner_billing_guard import (
        block_ee_usage,
    )

    cost = harness_usage._authoring_stage_cost(_PRICED_STAGE)["cost_usd"]
    assert 0 < cost < 0.01
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    job = _job(organization)
    with block_ee_usage():
        _record_harness_spend(job, 1, cli=_ledger(0.0, _ZERO_PRICED_UNDERSTANDING))
        _record_harness_spend(
            job, 1, cli=_ledger(1.0, _UNPRICEABLE_UNDERSTANDING, _PRICED_STAGE)
        )

    kept = _spend(job)["attempts"]["1"]
    assert kept["stages"] == [_ZERO_PRICED_UNDERSTANDING]
    assert kept["unpriced_stages"] == [
        {"stage": "understand-agent", "code": "authoring_usage_invalid"}
    ]


@pytest.mark.django_db
@pytest.mark.requires_ee
@requires_cloud_billing
def test_the_seal_bills_a_kept_reading_that_lost_a_zero_priced_stage(
    organization, billed, django_capture_on_commit_callbacks
):
    job = _job(organization)
    attempt = _attempt(job)
    _record_harness_spend(job, 1, cli=_ledger(0.0, _ZERO_PRICED_UNDERSTANDING))
    _record_harness_spend(
        job, 1, cli=_ledger(4.5, _UNPRICEABLE_UNDERSTANDING, _LARGE_STAGE)
    )

    report = _seal(attempt, django_capture_on_commit_callbacks)

    expected = harness_usage._authoring_stage_record(_LARGE_STAGE)
    assert expected["credits"] > 1
    assert report["records"] == [expected]
    assert report["unpriced_stages"] == [
        {"stage": "understand-agent", "code": "authoring_usage_invalid"}
    ]
    assert [event.amount for event in billed] == [expected["credits"]]


@pytest.mark.django_db
def test_two_ledgers_whose_totals_add_past_a_float_keep_the_first(organization):
    """Each total is finite, but their sum is not and could not be stored."""
    job = _job(organization)
    _record_harness_spend(job, 1, cli=_ledger(1e308), builder=_ledger(1e308))

    spend = _spend(job)
    attempt = spend["attempts"]["1"]
    assert sorted(attempt["sources"]) == ["cli"]
    # The stored number may come back as an integer of the same value.
    assert float(attempt["total_usd"]) == 1e308
    assert float(spend["total_usd"]) == 1e308


@pytest.mark.django_db
def test_attempts_whose_totals_add_past_a_float_leave_the_job_as_it_was(organization):
    """Each attempt's total is finite, but the job's sum of them is not."""
    job = _job(organization)
    _record_harness_spend(job, 1, cli=_ledger(1e308))
    before = _row(job)

    _record_harness_spend(job, 2, cli=_ledger(1e308))

    after = _row(job)
    assert sorted(_spend(job)["attempts"]) == ["1"]
    assert float(_spend(job)["total_usd"]) == 1e308
    assert (after.payload, after.updated_at) == (before.payload, before.updated_at)
