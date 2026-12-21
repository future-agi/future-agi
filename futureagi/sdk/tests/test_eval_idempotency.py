"""POST /sdk/api/v1/new-eval/ honours an Idempotency-Key.

A retried eval POST with the same key never runs, meters or emits usage
twice, for sync single, batched and async requests. The engine and the ledger
are patched (as in test_evaluation_denials) so real Evaluation rows exist and
each run and each cost row is counted.
"""

import copy
import sys
import threading
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.core.cache import cache
from django_redis.exceptions import ConnectionInterrupted

from ee.usage.schemas.events import CheckResult
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.evaluation import Evaluation
from sdk.serializers.contracts import SDKStandaloneEvalV2RequestSerializer
from sdk.tests import test_evaluations as evaluation_fixtures
from sdk.utils import eval_idempotency
from sdk.utils.eval_idempotency import (
    COMPARE_AND_DELETE_LUA,
    IDEMPOTENCY_LEASE_SECONDS,
    IDEMPOTENCY_RELEASE_MARGIN_SECONDS,
    IDEMPOTENCY_RELEASE_WINDOW_SECONDS,
    IDEMPOTENCY_TTL_SECONDS,
    NEW_EVAL_ROUTE,
    EvalIdempotencyClaim,
    compare_and_delete_claim,
    idempotency_cache_key,
    idempotency_key_digest,
    request_body_hash,
)
from tfc.constants.api_calls import APICallStatusChoices

api_key = evaluation_fixtures.api_key
sdk_client = evaluation_fixtures.sdk_client
eval_template = evaluation_fixtures.eval_template
standalone_eval_result = evaluation_fixtures.standalone_eval_result

URL = "/sdk/api/v1/new-eval/"

SINGLE_INPUTS = {"input": "test input", "output": "test output"}
BATCHED_INPUTS = {"input": ["in 1", "in 2"], "output": ["out 1", "out 2"]}

# shape -> (inputs, is_async, Evaluation rows per request)
SHAPES = {
    "single": (SINGLE_INPUTS, False, 1),
    "batched": (BATCHED_INPUTS, False, 2),
    "async": (SINGLE_INPUTS, True, 1),
    "async-batched": (BATCHED_INPUTS, True, 2),
}
SYNC_SHAPES = ["single", "batched"]
ASYNC_SHAPES = ["async", "async-batched"]

ALLOWED = CheckResult(allowed=True)
DENIED = CheckResult(
    allowed=False,
    error_code="PAYMENT_REQUIRED",
    reason="Usage is blocked",
    dimension="credits",
    current_usage=10,
    limit=10,
)


@pytest.fixture(autouse=True)
def clean_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def billing(monkeypatch, standalone_eval_result):
    """Engine, usage pre-check, ledger and usage emitter, each counted."""
    check = MagicMock(return_value=ALLOWED)
    monkeypatch.setitem(
        sys.modules, "ee.usage.services.metering", SimpleNamespace(check_usage=check)
    )

    def new_ledger_row(**kwargs):
        # A fresh PROCESSING row per call, as the real ledger creates.
        return SimpleNamespace(
            status=APICallStatusChoices.PROCESSING.value,
            config="{}",
            save=MagicMock(),
            log_id=str(uuid4()),
            cost=0,
            deducted_cost=0,
        )

    with (
        patch(
            "evaluations.engine.run_eval", return_value=standalone_eval_result
        ) as run,
        patch(
            "sdk.utils.evaluations.log_and_deduct_cost_for_api_request",
            side_effect=new_ledger_row,
        ) as ledger,
        patch("ee.usage.services.emitter.emit") as emit,
        patch("sdk.utils.evaluations.trigger_inline_eval"),
        patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
    ):
        yield SimpleNamespace(run=run, ledger=ledger, emit=emit, check=check)


@pytest.fixture
def workflow():
    with patch("tfc.temporal.evaluations.start_evaluation_workflow") as start:

        def _start_batch(*, evaluation_ids, max_concurrent=None, workflow_id=None):
            for eval_id in evaluation_ids:
                start(evaluation_id=eval_id)
            return workflow_id or "batch-wf-id"

        with patch(
            "tfc.temporal.evaluations.start_evaluation_batch_workflow",
            side_effect=_start_batch,
        ):
            yield start


def _body(template, shape, **changes):
    inputs, is_async, _ = SHAPES[shape]
    body = {
        "eval_name": template.name,
        "inputs": copy.deepcopy(inputs),
        "is_async": is_async,
    }
    body.update(changes)
    return body


def _post(client, body, key=None):
    from django.test import TestCase

    headers = {"HTTP_IDEMPOTENCY_KEY": key} if key is not None else {}
    # The async workflow starts on commit. The test transaction never commits,
    # so run the request's commit hooks as autocommit does on the real view.
    with TestCase.captureOnCommitCallbacks(execute=True):
        return client.post(URL, body, format="json", **headers)


def _rows(template):
    return Evaluation.no_workspace_objects.filter(eval_template=template).count()


def _counts(billing, workflow, template):
    """Engine runs, ledger (cost) rows, usage emits, workflow starts, eval rows."""
    return (
        billing.run.call_count,
        billing.ledger.call_count,
        billing.emit.call_count,
        workflow.call_count,
        _rows(template),
    )


def _scope_workspace(organization, workspace=None):
    """``sdk_client``'s API key has no workspace of its own, so its requests
    resolve to the org's default workspace (the ``workspace`` fixture)."""
    from accounts.models import Workspace

    if workspace is not None:
        return workspace
    return Workspace.objects.get(organization=organization, is_default=True)


def _body_hash(body, organization, workspace=None):
    """The body hash the view computes: the validated body plus the workspace."""
    serializer = SDKStandaloneEvalV2RequestSerializer(data=body)
    assert serializer.is_valid(), serializer.errors
    workspace = _scope_workspace(organization, workspace)
    return request_body_hash(serializer.validated_data, str(workspace.id))


def _key_for(organization, key, workspace=None):
    """The cache key the view uses for the raw header value ``key``."""
    workspace = _scope_workspace(organization, workspace)
    return idempotency_cache_key(
        str(organization.id),
        str(workspace.id),
        NEW_EVAL_ROUTE,
        idempotency_key_digest(key),
    )


def _in_progress(body, organization, **extra):
    """A claim another request holds right now."""
    return {
        "state": "in_progress",
        "body_hash": _body_hash(body, organization),
        "owner": uuid4().hex,
        "started_at": time.time(),
        **extra,
    }


def _eval_ids(response):
    return [item["eval_id"] for item in response.json()["result"][0]["evaluations"]]


@pytest.mark.django_db
@pytest.mark.parametrize("shape", list(SHAPES))
def test_same_key_twice_runs_and_bills_once(
    sdk_client, eval_template, billing, workflow, shape
):
    body = _body(eval_template, shape)
    key = str(uuid4())
    _, is_async, items = SHAPES[shape]

    first = _post(sdk_client, body, key)
    assert first.status_code == 200, first.data
    after_first = _counts(billing, workflow, eval_template)

    second = _post(sdk_client, body, key)

    assert second.status_code == 200, second.data
    assert second.json() == first.json()
    # The replay ran nothing, wrote no cost row and emitted no usage.
    assert _counts(billing, workflow, eval_template) == after_first
    assert _rows(eval_template) == items
    if is_async:
        assert workflow.call_count == items
        billing.run.assert_not_called()
        billing.ledger.assert_not_called()
    else:
        assert billing.run.call_count == items
        assert billing.ledger.call_count == items
        workflow.assert_not_called()
        evaluations = first.json()["result"][0]["evaluations"]
        assert [item["output"] for item in evaluations] == [1.0] * items
        assert evaluations[0]["reason"] == "Evaluation completed"


@pytest.mark.requires_ee
@pytest.mark.django_db
@pytest.mark.parametrize("shape", SYNC_SHAPES)
def test_replay_emits_no_second_usage_event(
    sdk_client, eval_template, billing, workflow, shape
):
    # With the real BillingConfig each sync run emits one UsageEvent, so this
    # proves the replay adds none (not 0 == 0).
    body = _body(eval_template, shape)
    key = str(uuid4())
    _, _, items = SHAPES[shape]

    first = _post(sdk_client, body, key)
    assert first.status_code == 200, first.data
    assert billing.emit.call_count == items

    second = _post(sdk_client, body, key)

    assert second.status_code == 200, second.data
    assert billing.emit.call_count == items
    assert billing.ledger.call_count == items


@pytest.mark.django_db
def test_billed_run_whose_row_insert_fails_keeps_the_key(
    sdk_client, organization, eval_template, billing, workflow
):
    # The run is logged as a success and billed before its Evaluation row is
    # written. Post-charge save failure still returns 200 with skipped_step
    # not_stored, and a same-key retry must not re-run or bill again (or
    # return an empty evaluations list).
    body = _body(eval_template, "single")
    key = str(uuid4())
    with patch.object(
        Evaluation.objects, "create", side_effect=RuntimeError("insert failed")
    ):
        first = _post(sdk_client, body, key)

    assert first.status_code == 200, first.data
    [entry] = first.json()["result"][0]["evaluations"]
    assert entry["eval_id"] is None
    assert entry["skipped_step"] == "not_stored"
    assert billing.run.call_count == 1
    assert billing.ledger.call_count == 1
    stored = cache.get(_key_for(organization, key))
    assert stored["state"] == "done"
    assert stored["http_status"] == 200
    assert stored["eval_ids"] == []
    assert stored["replay_unavailable"] is True
    assert "insert failed" not in repr(stored)

    second = _post(sdk_client, body, key)

    assert second.status_code == 409, second.data
    assert second.json()["code"] == "idempotency_replay_unavailable"
    assert billing.run.call_count == 1
    assert billing.ledger.call_count == 1
    assert _rows(eval_template) == 0


@pytest.mark.django_db
@pytest.mark.parametrize(
    "value",
    [
        pytest.param(True, id="bool"),
        pytest.param(False, id="false"),
        pytest.param(3, id="int"),
        pytest.param(0.25, id="float"),
        pytest.param("Passed", id="str"),
        pytest.param(["Passed"], id="pass-list"),
        pytest.param(["a", "b"], id="list"),
        pytest.param({"label": "x", "score": 2}, id="dict"),
        pytest.param(None, id="none"),
    ],
)
def test_replay_restores_the_original_output_type(
    sdk_client, eval_template, billing, workflow, standalone_eval_result, value
):
    # Evaluation.value is a text column; the replay must not turn 0.25 into
    # "0.25" or True into "True".
    billing.run.return_value = replace(standalone_eval_result, value=value)
    body = _body(eval_template, "single")
    key = str(uuid4())

    first = _post(sdk_client, body, key)
    second = _post(sdk_client, body, key)

    assert first.status_code == second.status_code == 200, first.data
    assert first.json()["result"][0]["evaluations"][0]["output"] == value
    assert second.json() == first.json()
    assert billing.run.call_count == 1
    assert billing.ledger.call_count == 1


@pytest.mark.django_db
@pytest.mark.parametrize("shape", list(SHAPES))
def test_same_key_with_a_different_body_is_409_and_does_not_run(
    sdk_client, eval_template, billing, workflow, shape
):
    key = str(uuid4())
    first = _post(sdk_client, _body(eval_template, shape), key)
    assert first.status_code == 200, first.data
    after_first = _counts(billing, workflow, eval_template)

    second = _post(
        sdk_client, _body(eval_template, shape, custom_eval_name="different"), key
    )

    assert second.status_code == 409, second.data
    assert second.json()["code"] == "idempotency_key_reused"
    assert _counts(billing, workflow, eval_template) == after_first


@pytest.mark.django_db
@pytest.mark.parametrize("shape", SYNC_SHAPES)
def test_in_flight_sync_claim_is_409_in_progress(
    sdk_client, organization, eval_template, billing, workflow, shape
):
    body = _body(eval_template, shape)
    key = str(uuid4())
    cache.set(
        _key_for(organization, key),
        _in_progress(body, organization),
        timeout=IDEMPOTENCY_TTL_SECONDS,
    )

    response = _post(sdk_client, body, key)

    assert response.status_code == 409, response.data
    assert response.json()["code"] == "idempotency_in_progress"
    assert "new Idempotency-Key will work" in response.json()["message"]
    assert _counts(billing, workflow, eval_template) == (0, 0, 0, 0, 0)


@pytest.mark.django_db
@pytest.mark.parametrize("shape", list(SHAPES))
def test_claim_older_than_the_lease_is_stale_and_never_reruns(
    sdk_client, organization, eval_template, billing, workflow, shape
):
    # An orphaned claim (killed worker, lost add reply, failed delete): the
    # client is told a new key works, and the old key still never runs.
    body = _body(eval_template, shape)
    key = str(uuid4())
    started_at = time.time() - IDEMPOTENCY_LEASE_SECONDS - 5
    cache.set(
        _key_for(organization, key),
        _in_progress(body, organization, started_at=started_at),
        timeout=IDEMPOTENCY_TTL_SECONDS,
    )

    first = _post(sdk_client, body, key)
    second = _post(sdk_client, body, key)

    for response in (first, second):
        assert response.status_code == 409, response.data
        assert response.json()["code"] == "idempotency_stale"
        assert "new Idempotency-Key will work" in response.json()["message"]
    assert _counts(billing, workflow, eval_template) == (0, 0, 0, 0, 0)
    assert cache.get(_key_for(organization, key))["started_at"] == started_at


@pytest.mark.django_db
def test_claim_within_the_lease_is_still_in_progress(
    sdk_client, organization, eval_template, billing, workflow
):
    body = _body(eval_template, "single")
    key = str(uuid4())
    cache.set(
        _key_for(organization, key),
        _in_progress(
            body, organization, started_at=time.time() - IDEMPOTENCY_LEASE_SECONDS + 60
        ),
        timeout=IDEMPOTENCY_TTL_SECONDS,
    )

    response = _post(sdk_client, body, key)

    assert response.status_code == 409, response.data
    assert response.json()["code"] == "idempotency_in_progress"
    billing.run.assert_not_called()


@pytest.mark.django_db
def test_a_new_key_works_after_a_stale_claim(
    sdk_client, organization, eval_template, billing, workflow
):
    body = _body(eval_template, "single")
    stale_key = str(uuid4())
    cache.set(
        _key_for(organization, stale_key),
        _in_progress(
            body, organization, started_at=time.time() - IDEMPOTENCY_LEASE_SECONDS - 5
        ),
        timeout=IDEMPOTENCY_TTL_SECONDS,
    )
    assert _post(sdk_client, body, stale_key).json()["code"] == "idempotency_stale"

    response = _post(sdk_client, body, str(uuid4()))

    assert response.status_code == 200, response.data
    assert billing.run.call_count == 1


@pytest.mark.django_db
@pytest.mark.parametrize("shape", ASYNC_SHAPES)
def test_in_flight_async_claim_returns_the_original_eval_ids(
    sdk_client,
    user,
    organization,
    workspace,
    eval_template,
    billing,
    workflow,
    shape,
):
    body = _body(eval_template, shape)
    key = str(uuid4())
    _, _, items = SHAPES[shape]
    rows = [
        Evaluation.objects.create(
            user=user,
            organization=organization,
            workspace=workspace,
            eval_template=eval_template,
            input_data={"input": f"in {index}"},
        )
        for index in range(items)
    ]
    cache.set(
        _key_for(organization, key),
        _in_progress(body, organization, eval_ids=[str(row.id) for row in rows]),
        timeout=IDEMPOTENCY_TTL_SECONDS,
    )

    response = _post(sdk_client, body, key)

    assert response.status_code == 200, response.data
    assert response.json()["result"] == [
        {
            "evaluations": [
                {
                    "name": eval_template.name,
                    "output_type": eval_template.config.get("output", "score"),
                    "eval_id": str(row.id),
                }
                for row in rows
            ]
        }
    ]
    # No new row and no second workflow.
    assert _counts(billing, workflow, eval_template) == (0, 0, 0, 0, items)


@pytest.mark.django_db
@pytest.mark.parametrize("shape", ASYNC_SHAPES)
def test_in_flight_async_claim_before_every_row_exists_is_409(
    sdk_client,
    user,
    organization,
    workspace,
    eval_template,
    billing,
    workflow,
    shape,
):
    body = _body(eval_template, shape)
    key = str(uuid4())
    _, _, items = SHAPES[shape]
    known = [
        str(
            Evaluation.objects.create(
                user=user,
                organization=organization,
                workspace=workspace,
                eval_template=eval_template,
                input_data={"input": "in 0"},
            ).id
        )
        for _ in range(items - 1)
    ]
    cache.set(
        _key_for(organization, key),
        _in_progress(body, organization, eval_ids=known),
        timeout=IDEMPOTENCY_TTL_SECONDS,
    )

    response = _post(sdk_client, body, key)

    assert response.status_code == 409, response.data
    assert response.json()["code"] == "idempotency_in_progress"
    assert _counts(billing, workflow, eval_template) == (0, 0, 0, 0, items - 1)


@pytest.mark.django_db
def test_async_row_is_recorded_before_its_workflow_starts(
    user, workspace, eval_template
):
    from sdk.utils.async_evaluations import _handle_async_eval

    order = []
    # The view runs in autocommit, where a commit hook runs as it is
    # registered; stand in for that. Running hooks at the end instead would
    # pass even if the row were recorded after the start was queued.
    with (
        patch(
            "sdk.utils.async_evaluations.transaction",
            SimpleNamespace(on_commit=lambda callback: callback()),
        ),
        patch(
            "tfc.temporal.evaluations.start_evaluation_workflow",
            side_effect=lambda evaluation_id: order.append(("workflow", evaluation_id)),
        ),
    ):
        result = _handle_async_eval(
            eval_template=eval_template,
            inputs=dict(SINGLE_INPUTS),
            model=None,
            user=user,
            workspace=workspace,
            span_id=None,
            custom_eval_name=None,
            trace_eval=False,
            is_batched=False,
            on_evaluation_created=lambda row: order.append(("created", str(row.id))),
        )

    eval_id = result[0]["evaluations"][0]["eval_id"]
    assert order == [("created", eval_id), ("workflow", eval_id)]


def test_async_claim_writes_eval_ids_as_rows_are_created():
    claim = EvalIdempotencyClaim(
        organization_id=str(uuid4()),
        key=str(uuid4()),
        body_hash="hash",
        is_async=True,
        expected_items=2,
    )
    assert claim.acquire() is None
    first = SimpleNamespace(id=uuid4(), value=None)

    claim.record_created(first)

    assert cache.get(claim.cache_key) == {
        "state": "in_progress",
        "body_hash": "hash",
        "owner": claim.owner,
        "started_at": claim.started_at,
        "eval_ids": [str(first.id)],
    }


def test_claim_record_carries_owner_and_start_time():
    claim = EvalIdempotencyClaim(
        organization_id=str(uuid4()), key=str(uuid4()), body_hash="hash"
    )
    before = time.time()

    assert claim.acquire() is None

    stored = cache.get(claim.cache_key)
    assert stored["state"] == "in_progress"
    assert len(stored["owner"]) == 32 and stored["owner"] == claim.owner
    assert before - 1 <= stored["started_at"] <= time.time()
    # Another request gets its own owner token.
    other = EvalIdempotencyClaim(
        organization_id=claim.organization_id, key=claim.key, body_hash="hash"
    )
    assert other.owner != claim.owner


def test_release_only_frees_a_claim_this_request_owns():
    claim = EvalIdempotencyClaim(
        organization_id=str(uuid4()), key=str(uuid4()), body_hash="hash"
    )
    foreign = {**claim._in_progress_record(), "owner": uuid4().hex}
    cache.set(claim.cache_key, foreign, timeout=IDEMPOTENCY_TTL_SECONDS)

    claim.finish(SimpleNamespace(status_code=400, data={"code": "invalid"}))

    assert cache.get(claim.cache_key) == foreign


class _JumpingClock:
    """Stands in for the ``time`` module in eval_idempotency: the first read
    (the claim's started_at) is now, every later read is past the lease, as
    if the request ran longer than IDEMPOTENCY_LEASE_SECONDS."""

    def __init__(self):
        self.start = time.time()
        self.reads = 0

    def time(self):
        self.reads += 1
        if self.reads == 1:
            return self.start
        return self.start + IDEMPOTENCY_LEASE_SECONDS + 60


def test_failure_past_the_lease_is_stored_never_released(monkeypatch):
    spy = MagicMock(wraps=cache)
    monkeypatch.setattr(eval_idempotency, "cache", spy)
    claim = EvalIdempotencyClaim(
        organization_id=str(uuid4()),
        key=str(uuid4()),
        body_hash="hash",
        started_at=time.time() - IDEMPOTENCY_LEASE_SECONDS - 5,
    )
    assert claim.acquire() is None

    claim.finish(SimpleNamespace(status_code=400, data={"code": "invalid"}))

    spy.delete.assert_not_called()
    assert cache.get(claim.cache_key) == {
        "state": "done",
        "body_hash": "hash",
        "http_status": 400,
        "eval_ids": [],
        "value_types": [],
        "error": {"kind": "error", "code": "idempotency_original_failed"},
    }
    [done_write] = spy.set.call_args_list
    assert done_write.kwargs["timeout"] == IDEMPOTENCY_TTL_SECONDS


def test_release_past_the_lease_is_refused_even_for_the_owner():
    claim = EvalIdempotencyClaim(
        organization_id=str(uuid4()),
        key=str(uuid4()),
        body_hash="hash",
        started_at=time.time() - IDEMPOTENCY_LEASE_SECONDS - 5,
    )
    assert claim.acquire() is None

    claim._release()

    assert cache.get(claim.cache_key)["owner"] == claim.owner


def _held_claim(**overrides):
    claim = EvalIdempotencyClaim(
        organization_id=str(uuid4()), key=str(uuid4()), body_hash="hash", **overrides
    )
    assert claim.acquire() is None
    return claim


def test_compare_and_delete_with_a_wrong_owner_deletes_nothing():
    claim = _held_claim()
    before = cache.get(claim.cache_key)

    deleted = compare_and_delete_claim(claim.cache_key, uuid4().hex, claim.started_at)

    assert deleted is False
    assert cache.get(claim.cache_key) == before


def test_compare_and_delete_past_the_lease_deletes_nothing():
    claim = _held_claim(started_at=time.time() - IDEMPOTENCY_LEASE_SECONDS - 5)

    deleted = compare_and_delete_claim(claim.cache_key, claim.owner, claim.started_at)

    assert deleted is False
    assert cache.get(claim.cache_key)["owner"] == claim.owner


def test_compare_and_delete_never_removes_a_done_record():
    claim = _held_claim()
    claim.finish(SimpleNamespace(status_code=200))

    deleted = compare_and_delete_claim(claim.cache_key, claim.owner, claim.started_at)

    assert deleted is False
    assert cache.get(claim.cache_key)["state"] == "done"


def test_compare_and_delete_frees_the_owners_claim_within_the_lease():
    claim = _held_claim()

    deleted = compare_and_delete_claim(claim.cache_key, claim.owner, claim.started_at)

    assert deleted is True
    assert cache.get(claim.cache_key) is None


@pytest.mark.django_db
def test_stale_key_stays_refused_after_its_owner_fails_pre_charge(
    sdk_client, organization, eval_template, billing, workflow
):
    # (a) A holds the key past its lease. A retry is told idempotency_stale.
    # A then fails before any row or charge: the key must still never run.
    body = _body(eval_template, "single")
    key = str(uuid4())
    cache_key = _key_for(organization, key)
    owner_a = EvalIdempotencyClaim(
        organization_id=str(organization.id),
        workspace_id=cache_key.split(":")[4],
        key=idempotency_key_digest(key),
        body_hash=_body_hash(body, organization),
        started_at=time.time() - IDEMPOTENCY_LEASE_SECONDS - 5,
    )
    assert owner_a.cache_key == cache_key
    assert owner_a.acquire() is None

    retry = _post(sdk_client, body, key)
    assert retry.status_code == 409, retry.data
    assert retry.json()["code"] == "idempotency_stale"

    # Neither a direct release nor A's failure path frees the key.
    owner_a._release()
    assert cache.get(cache_key)["owner"] == owner_a.owner
    owner_a.finish(SimpleNamespace(status_code=400, data={"code": "invalid"}))
    assert cache.get(cache_key)["state"] == "done"

    again = _post(sdk_client, body, key)

    assert again.status_code == 400, again.data
    assert again.json()["code"] == "idempotency_original_failed"
    assert _counts(billing, workflow, eval_template) == (0, 0, 0, 0, 0)


REDIS_CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        # Never dialled: get_redis_connection is mocked and make_key is local.
        "LOCATION": "redis://127.0.0.1:1/0",
        "KEY_PREFIX": "futureagi",
        "OPTIONS": {"CLIENT_CLASS": "django_redis.client.DefaultClient"},
    }
}


@pytest.mark.parametrize("script_result", [1, 0])
def test_compare_and_delete_uses_the_lua_script_on_django_redis(script_result):
    from django.core.cache import caches
    from django.test import override_settings

    cache_key = idempotency_cache_key(
        str(uuid4()), str(uuid4()), NEW_EVAL_ROUTE, idempotency_key_digest("k")
    )
    owner, started_at = uuid4().hex, time.time() - 30
    connection = MagicMock()
    connection.eval.return_value = script_result

    with (
        override_settings(CACHES=REDIS_CACHES),
        patch(
            "django_redis.get_redis_connection", return_value=connection
        ) as get_connection,
    ):
        full_key = caches["default"].make_key(cache_key)
        deleted = compare_and_delete_claim(cache_key, owner, started_at)

    assert deleted is bool(script_result)
    get_connection.assert_called_once_with("default")
    connection.eval.assert_called_once()
    args = connection.eval.call_args.args
    assert args[0] == COMPARE_AND_DELETE_LUA
    assert args[1] == 1
    # The same full key Django writes (prefix and version included).
    assert args[2] == full_key == f"futureagi:1:{cache_key}"
    assert args[3] == owner
    assert float(args[4]) == started_at
    assert abs(float(args[5]) - time.time()) < 5
    # The release window (LEASE - MARGIN), not the stale threshold.
    assert float(args[6]) == IDEMPOTENCY_RELEASE_WINDOW_SECONDS
    assert IDEMPOTENCY_RELEASE_WINDOW_SECONDS == IDEMPOTENCY_LEASE_SECONDS - 5
    connection.delete.assert_not_called()


def test_lua_script_checks_owner_and_lease_before_deleting():
    script = " ".join(COMPARE_AND_DELETE_LUA.split())

    assert "redis.call('GET', KEYS[1])" in script
    assert "string.find(value, ARGV[1], 1, true)" in script
    assert "tonumber(ARGV[3]) - tonumber(ARGV[2]) > tonumber(ARGV[4])" in script
    # DEL is the last step, reached only after both checks.
    assert script.index("redis.call('DEL', KEYS[1])") > script.index("ARGV[4]")


def test_django_redis_pickle_writes_the_owner_token_verbatim():
    # The Lua owner check relies on it: django_redis pickles the record and
    # the 32-char hex token appears as plain bytes in the stored value.
    from django_redis.serializers.pickle import PickleSerializer

    claim = EvalIdempotencyClaim(
        organization_id=str(uuid4()), key=str(uuid4()), body_hash="hash"
    )
    stored = PickleSerializer({}).dumps(claim._in_progress_record())

    assert claim.owner.encode("ascii") in stored


def _lua_mirror(store, keys, argv):
    """Test-only Python mirror of COMPARE_AND_DELETE_LUA, step for step, over a
    dict standing in for Redis (values are the raw stored bytes). The Lua is
    never executed here (no Redis in tests); the text check below pins that
    the two implement the same steps in the same order."""
    value = store.get(keys[0])
    if value is None:
        return 0
    owner = argv[0].encode("ascii")
    if owner not in value:
        return 0
    if float(argv[2]) - float(argv[1]) > float(argv[3]):
        return 0
    del store[keys[0]]
    return 1


# (Lua step, mirror step), in execution order.
_LUA_MIRROR_STEPS = [
    ("redis.call('GET', KEYS[1])", "store.get(keys[0])"),
    ("if not value then return 0", "if value is None: return 0"),
    (
        "if not string.find(value, ARGV[1], 1, true) then return 0",
        "if owner not in value: return 0",
    ),
    (
        "if tonumber(ARGV[3]) - tonumber(ARGV[2]) > tonumber(ARGV[4]) then return 0",
        "if float(argv[2]) - float(argv[1]) > float(argv[3]): return 0",
    ),
    ("return redis.call('DEL', KEYS[1])", "del store[keys[0]] return 1"),
]


# The exact script, byte for byte. If COMPARE_AND_DELETE_LUA changes, update
# this copy AND _lua_mirror together (and re-check the text-step test below).
_PINNED_COMPARE_AND_DELETE_LUA = """
local value = redis.call('GET', KEYS[1])
if not value then
  return 0
end
if not string.find(value, ARGV[1], 1, true) then
  return 0
end
if tonumber(ARGV[3]) - tonumber(ARGV[2]) > tonumber(ARGV[4]) then
  return 0
end
return redis.call('DEL', KEYS[1])
"""


def test_lua_script_text_is_pinned():
    assert COMPARE_AND_DELETE_LUA == _PINNED_COMPARE_AND_DELETE_LUA


def test_lua_and_its_python_mirror_implement_the_same_steps():
    import inspect

    lua = " ".join(COMPARE_AND_DELETE_LUA.split())
    mirror = " ".join(inspect.getsource(_lua_mirror).split())
    lua_positions = [lua.index(lua_step) for lua_step, _ in _LUA_MIRROR_STEPS]
    mirror_positions = [mirror.index(step) for _, step in _LUA_MIRROR_STEPS]

    assert lua_positions == sorted(lua_positions)
    assert mirror_positions == sorted(mirror_positions)
    # Nothing else in the script deletes or writes.
    assert lua.count("redis.call(") == 2


def _encoded_record(claim, caches_setting):
    """The bytes django_redis would store for this claim's in_progress record
    under ``caches_setting`` (serializer, then compressor)."""
    from django.core.cache import caches
    from django.test import override_settings

    with override_settings(CACHES=caches_setting):
        return caches["default"].client.encode(claim._in_progress_record())


def _lua_path(claim, stored_bytes, caches_setting=None):
    """Run compare_and_delete_claim on the django_redis path, with the mocked
    connection's eval executing the mirror over a store holding
    ``stored_bytes`` at the full Django key. Returns (deleted, store)."""
    from django.core.cache import caches
    from django.test import override_settings

    store = {}

    def run_script(script, numkeys, *rest):
        assert script == COMPARE_AND_DELETE_LUA
        return _lua_mirror(store, rest[:numkeys], rest[numkeys:])

    connection = MagicMock()
    connection.eval.side_effect = run_script
    with (
        override_settings(CACHES=caches_setting or REDIS_CACHES),
        patch("django_redis.get_redis_connection", return_value=connection),
    ):
        store[caches["default"].make_key(claim.cache_key)] = stored_bytes
        deleted = compare_and_delete_claim(
            claim.cache_key, claim.owner, claim.started_at
        )
    connection.eval.assert_called_once()
    return deleted, store


ZLIB_REDIS_CACHES = {
    "default": {
        **REDIS_CACHES["default"],
        "OPTIONS": {
            **REDIS_CACHES["default"]["OPTIONS"],
            "COMPRESSOR": "django_redis.compressors.zlib.ZlibCompressor",
        },
    }
}


def test_lua_path_deletes_the_owners_uncompressed_claim_within_the_window():
    # Positive control for the mirror: the plain pickled record is found.
    claim = EvalIdempotencyClaim(
        organization_id=str(uuid4()), key=str(uuid4()), body_hash="hash"
    )
    stored = _encoded_record(claim, REDIS_CACHES)

    deleted, store = _lua_path(claim, stored)

    assert claim.owner.encode("ascii") in stored
    assert deleted is True
    assert store == {}


def test_compressing_serializer_hides_the_token_so_nothing_is_deleted():
    # (b1) With django_redis's zlib compressor the stored bytes no longer
    # contain the owner token: the script's find fails and nothing is deleted
    # (fail closed; the claim goes stale, never a re-run).
    claim = EvalIdempotencyClaim(
        organization_id=str(uuid4()), key=str(uuid4()), body_hash="hash"
    )
    stored = _encoded_record(claim, ZLIB_REDIS_CACHES)

    assert claim.owner.encode("ascii") not in stored

    # The production call, with the mocked Redis returning those bytes.
    deleted, store = _lua_path(claim, stored, ZLIB_REDIS_CACHES)

    assert deleted is False
    assert list(store.values()) == [stored]
    # The script-equivalent check on its own also returns 0.
    direct = {"k": stored}
    window = str(IDEMPOTENCY_RELEASE_WINDOW_SECONDS)
    argv = [claim.owner, repr(claim.started_at), repr(time.time()), window]
    assert _lua_mirror(direct, ["k"], argv) == 0
    assert direct == {"k": stored}


@pytest.mark.parametrize(
    "elapsed",
    [
        pytest.param(IDEMPOTENCY_LEASE_SECONDS + 5, id="expired"),
        pytest.param(IDEMPOTENCY_LEASE_SECONDS, id="at-lease"),
        pytest.param(IDEMPOTENCY_LEASE_SECONDS - 2, id="inside-margin"),
        pytest.param(
            IDEMPOTENCY_LEASE_SECONDS - IDEMPOTENCY_RELEASE_MARGIN_SECONDS + 1,
            id="just-past-window",
        ),
    ],
)
def test_no_delete_past_the_release_window_on_either_path(elapsed):
    # (b2) expired lease and (b3) now - started_at in (LEASE - MARGIN, LEASE]:
    # nothing is deleted on the lock path or the Lua path.
    started_at = time.time() - elapsed
    claim = _held_claim(started_at=started_at)
    before = cache.get(claim.cache_key)

    assert (
        compare_and_delete_claim(claim.cache_key, claim.owner, claim.started_at)
        is False
    )
    assert cache.get(claim.cache_key) == before

    stored = _encoded_record(claim, REDIS_CACHES)
    deleted, store = _lua_path(claim, stored)

    assert deleted is False
    assert list(store.values()) == [stored]


def test_both_paths_delete_inside_the_release_window():
    # Control for the test above: just inside LEASE - MARGIN, both delete.
    elapsed = IDEMPOTENCY_RELEASE_WINDOW_SECONDS - 2
    claim = _held_claim(started_at=time.time() - elapsed)

    assert compare_and_delete_claim(claim.cache_key, claim.owner, claim.started_at)
    assert cache.get(claim.cache_key) is None

    deleted, store = _lua_path(claim, _encoded_record(claim, REDIS_CACHES))

    assert deleted is True
    assert store == {}


def test_stale_replay_threshold_stays_at_the_lease():
    # The margin only narrows releases; replays still call a claim stale only
    # past LEASE, so inside the margin a replay says in_progress.
    from sdk.utils.eval_idempotency import _is_stale

    now = time.time()
    inside_margin = {"started_at": now - IDEMPOTENCY_LEASE_SECONDS + 2}
    past_lease = {"started_at": now - IDEMPOTENCY_LEASE_SECONDS - 1}

    assert _is_stale(inside_margin, now=now) is False
    assert _is_stale(past_lease, now=now) is True


@pytest.mark.django_db
def test_request_failing_past_its_lease_never_lets_the_key_run_again(
    sdk_client, organization, eval_template, billing, workflow, monkeypatch
):
    # Request A outlives its lease (a retry may already have been told
    # idempotency_stale), then fails before any row or charge.
    body = _body(eval_template, "single")
    bad = {**body, "inputs": {**body["inputs"], "bogus": "unexpected"}}
    key = str(uuid4())
    monkeypatch.setattr(eval_idempotency, "time", _JumpingClock())

    failed = _post(sdk_client, bad, key)

    assert failed.status_code == 400, failed.data
    stored = cache.get(_key_for(organization, key))
    assert stored["state"] == "done"
    assert stored["http_status"] == 400
    assert stored["eval_ids"] == []
    assert stored["error"]["code"] == "idempotency_original_failed"

    # The next same-key request replays the failure and does not run.
    monkeypatch.setattr(eval_idempotency, "time", time)
    replay = _post(sdk_client, bad, key)

    assert replay.status_code == 400, replay.data
    assert replay.json()["code"] == "idempotency_original_failed"
    assert "new Idempotency-Key will work" in replay.json()["message"]
    assert _counts(billing, workflow, eval_template) == (0, 0, 0, 0, 0)
    assert cache.get(_key_for(organization, key))["state"] == "done"


@pytest.mark.django_db
@pytest.mark.parametrize("shape", SYNC_SHAPES)
def test_metering_refusal_past_the_lease_is_stored_and_not_rerun(
    sdk_client, organization, eval_template, billing, workflow, shape, monkeypatch
):
    body = _body(eval_template, shape)
    key = str(uuid4())
    billing.check.return_value = DENIED
    monkeypatch.setattr(eval_idempotency, "time", _JumpingClock())

    refused = _post(sdk_client, body, key)

    assert refused.status_code == 402, refused.data
    assert cache.get(_key_for(organization, key))["state"] == "done"

    # Even with metering allowed again, the old key does not run.
    billing.check.return_value = ALLOWED
    monkeypatch.setattr(eval_idempotency, "time", time)
    replay = _post(sdk_client, body, key)

    assert replay.status_code == 402, replay.data
    assert replay.json()["code"] == "idempotency_original_failed"
    assert _counts(billing, workflow, eval_template) == (0, 0, 0, 0, 0)


def _assert_original_failed_409(response):
    assert response.status_code == 409, response.data
    assert response.json()["code"] == "idempotency_original_failed"
    assert "new Idempotency-Key will work" in response.json()["message"]


@pytest.mark.django_db
@pytest.mark.parametrize("shape", list(SHAPES))
def test_server_error_past_the_window_replays_as_409_original_failed(
    sdk_client, organization, eval_template, billing, workflow, shape, monkeypatch
):
    # A 500 before any row or charge, past the release window: the stored
    # terminal record must reach the client as a non-retryable 409, not a
    # generic 500 that looks transient.
    body = _body(eval_template, shape)
    key = str(uuid4())
    engine_down = RuntimeError("engine down")
    monkeypatch.setattr(eval_idempotency, "time", _JumpingClock())
    with (
        patch(
            "sdk.views.evaluations._run_standalone_eval", side_effect=engine_down
        ) as run_single,
        patch(
            "sdk.views.evaluations._run_batched_standalone_eval",
            side_effect=engine_down,
        ) as run_batched,
        patch(
            "sdk.views.evaluations._handle_async_eval", side_effect=engine_down
        ) as run_async,
    ):
        failed = _post(sdk_client, body, key)

        assert failed.status_code == 500, failed.data
        stored = cache.get(_key_for(organization, key))
        assert stored["state"] == "done"
        assert stored["http_status"] == 500
        assert stored["eval_ids"] == []
        assert stored["error"]["code"] == "idempotency_original_failed"
        calls = run_single.call_count + run_batched.call_count + run_async.call_count
        assert calls == 1

        monkeypatch.setattr(eval_idempotency, "time", time)
        retry = _post(sdk_client, body, key)

        _assert_original_failed_409(retry)
        assert (
            run_single.call_count + run_batched.call_count + run_async.call_count == 1
        )
    assert _counts(billing, workflow, eval_template) == (0, 0, 0, 0, 0)


@pytest.mark.django_db
def test_unhandled_exception_past_the_window_replays_as_409_original_failed(
    sdk_client, organization, eval_template, billing, workflow, monkeypatch
):
    # The finish(None) path: _run_new_eval raises past the window. The
    # exception still propagates, the terminal record is stored, and the
    # same-key retry gets 409 without calling the run again.
    from sdk.views.evaluations import StandaloneEvalView_v2

    body = _body(eval_template, "single")
    key = str(uuid4())
    monkeypatch.setattr(eval_idempotency, "time", _JumpingClock())
    with patch.object(
        StandaloneEvalView_v2,
        "_run_new_eval",
        side_effect=RuntimeError("worker failure"),
    ) as run_new_eval:
        with pytest.raises(RuntimeError):
            _post(sdk_client, body, key)

        stored = cache.get(_key_for(organization, key))
        assert stored["state"] == "done"
        assert stored["http_status"] == 500
        assert stored["eval_ids"] == []
        assert stored["error"]["code"] == "idempotency_original_failed"

        monkeypatch.setattr(eval_idempotency, "time", time)
        retry = _post(sdk_client, body, key)

        _assert_original_failed_409(retry)
        assert run_new_eval.call_count == 1
    assert _counts(billing, workflow, eval_template) == (0, 0, 0, 0, 0)


def test_stored_4xx_original_failure_keeps_its_status():
    from tfc.utils.general_methods import GeneralMethods

    claim = EvalIdempotencyClaim(
        organization_id=str(uuid4()), key=str(uuid4()), body_hash="hash"
    )
    stored = {
        "state": "done",
        "body_hash": "hash",
        "http_status": 402,
        "eval_ids": [],
        "value_types": [],
        "error": {"kind": "error", "code": "idempotency_original_failed"},
    }

    response = eval_idempotency.replay_response(
        GeneralMethods(), claim, stored, organization=None, workspace=None
    )

    assert response.status_code == 402
    assert response.data["code"] == "idempotency_original_failed"


@pytest.mark.django_db
@pytest.mark.parametrize("shape", list(SHAPES))
def test_request_succeeding_past_its_lease_still_stores_and_replays(
    sdk_client, organization, eval_template, billing, workflow, shape, monkeypatch
):
    body = _body(eval_template, shape)
    key = str(uuid4())
    monkeypatch.setattr(eval_idempotency, "time", _JumpingClock())

    first = _post(sdk_client, body, key)

    assert first.status_code == 200, first.data
    assert cache.get(_key_for(organization, key))["state"] == "done"
    after_first = _counts(billing, workflow, eval_template)

    monkeypatch.setattr(eval_idempotency, "time", time)
    replay = _post(sdk_client, body, key)

    assert replay.status_code == 200, replay.data
    assert replay.json() == first.json()
    assert _counts(billing, workflow, eval_template) == after_first


class _DoneWriteFails:
    """The real cache, except every ``set`` raises (the done write after a
    successful run fails, as on a Redis blip)."""

    def __init__(self, real):
        self.real = real

    def add(self, *args, **kwargs):
        return self.real.add(*args, **kwargs)

    def get(self, *args, **kwargs):
        return self.real.get(*args, **kwargs)

    def delete(self, *args, **kwargs):
        return self.real.delete(*args, **kwargs)

    def set(self, *args, **kwargs):
        raise ConnectionInterrupted(connection=None)


@pytest.mark.django_db
@pytest.mark.parametrize("shape", list(SHAPES))
def test_failed_done_write_returns_the_result_and_never_reruns(
    sdk_client, organization, eval_template, billing, workflow, shape, monkeypatch
):
    # The run succeeds and its result is returned; the done write fails, so
    # the claim stays in_progress. A same-key retry gets 409 in_progress
    # within the lease (idempotency_stale after it), never a second run.
    monkeypatch.setattr(eval_idempotency, "cache", _DoneWriteFails(cache))
    body = _body(eval_template, shape)
    key = str(uuid4())
    _, _, items = SHAPES[shape]

    first = _post(sdk_client, body, key)

    assert first.status_code == 200, first.data
    assert len(_eval_ids(first)) == items
    after_first = _counts(billing, workflow, eval_template)
    stored = cache.get(_key_for(organization, key))
    assert stored["state"] == "in_progress"

    retry = _post(sdk_client, body, key)

    assert retry.status_code == 409, retry.data
    assert retry.json()["code"] == "idempotency_in_progress"
    assert _counts(billing, workflow, eval_template) == after_first

    stale = {**stored, "started_at": stored["started_at"] - IDEMPOTENCY_LEASE_SECONDS}
    cache.set(_key_for(organization, key), stale, timeout=IDEMPOTENCY_TTL_SECONDS)
    later = _post(sdk_client, body, key)

    assert later.status_code == 409, later.data
    assert later.json()["code"] == "idempotency_stale"
    assert _counts(billing, workflow, eval_template) == after_first


class _SetNxCache:
    """A shared store whose ``add`` is atomic SET NX (check and write under one
    lock: exactly one add per key wins). ``get`` and ``set`` are plain and
    deliberately slow, so a claim built from get-then-set instead of ``add``
    lets two concurrent callers both see the key free and both "win"."""

    def __init__(self, slow_seconds=0.05):
        self.values = {}
        self.add_calls = []
        self.lock = threading.Lock()
        self.slow_seconds = slow_seconds

    def add(self, key, value, timeout=None):
        with self.lock:
            won = key not in self.values
            self.add_calls.append((key, won, timeout))
            if won:
                self.values[key] = copy.deepcopy(value)
            return won

    def get(self, key, default=None):
        time.sleep(self.slow_seconds)
        return copy.deepcopy(self.values.get(key, default))

    def set(self, key, value, timeout=None):
        time.sleep(self.slow_seconds)
        self.values[key] = copy.deepcopy(value)

    def delete(self, key):
        self.values.pop(key, None)


def _race_two_claims(make_claim):
    """Start two claims for the same key at the same instant; return the two
    acquire() results."""
    barrier = threading.Barrier(2)
    results = [None, None]
    errors = []

    def run(index):
        claim = make_claim()
        try:
            barrier.wait(timeout=5)
            won = claim.acquire() is None
            results[index] = ("won" if won else "lost", claim)
        except Exception as exc:  # surfaced below, not swallowed
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(index,)) for index in (0, 1)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not errors, errors
    return results


@pytest.mark.parametrize("store_kind", ["set-nx-fake", "django-cache"])
def test_two_concurrent_claims_exactly_one_wins(store_kind, monkeypatch):
    # Fails if acquire() ever stops being one atomic SET NX (for example a
    # get-then-set): with the slow fake both racers would then win.
    if store_kind == "set-nx-fake":
        store = _SetNxCache()
        monkeypatch.setattr(eval_idempotency, "cache", store)
    organization_id, key = str(uuid4()), idempotency_key_digest("race-key")

    results = _race_two_claims(
        lambda: EvalIdempotencyClaim(
            organization_id=organization_id, key=key, body_hash="same-body"
        )
    )

    outcomes = sorted(outcome for outcome, _ in results)
    assert outcomes == ["lost", "won"]
    [winner] = [claim for outcome, claim in results if outcome == "won"]
    stored = eval_idempotency.cache.get(winner.cache_key)
    assert stored["owner"] == winner.owner
    if store_kind == "set-nx-fake":
        assert sorted(won for _, won, _ in store.add_calls) == [False, True]


def test_the_race_test_catches_a_non_atomic_claim(monkeypatch):
    # The control: the same race with a get-then-set claim lets both win,
    # so the test above is not passing by luck of scheduling.
    store = _SetNxCache()
    monkeypatch.setattr(eval_idempotency, "cache", store)

    def get_then_set(self):
        if store.get(self.cache_key) is None:
            store.set(self.cache_key, self._in_progress_record())
            return None
        return store.get(self.cache_key)

    monkeypatch.setattr(EvalIdempotencyClaim, "acquire", get_then_set)
    organization_id, key = str(uuid4()), idempotency_key_digest("race-key")

    results = _race_two_claims(
        lambda: EvalIdempotencyClaim(
            organization_id=organization_id, key=key, body_hash="same-body"
        )
    )

    assert sorted(outcome for outcome, _ in results) == ["won", "won"]


@pytest.mark.django_db
@pytest.mark.parametrize("shape", list(SHAPES))
def test_claim_is_atomic_the_second_add_loses_and_does_not_run(
    sdk_client, organization, eval_template, billing, workflow, shape, monkeypatch
):
    store = _SetNxCache(slow_seconds=0)
    monkeypatch.setattr(eval_idempotency, "cache", store)
    body = _body(eval_template, shape)
    key = str(uuid4())
    cache_key = _key_for(organization, key)
    # Request A has claimed the key and is still running.
    holder = EvalIdempotencyClaim(
        organization_id=str(organization.id),
        workspace_id=cache_key.split(":")[4],
        key=idempotency_key_digest(key),
        body_hash=_body_hash(body, organization),
        is_async=SHAPES[shape][1],
        expected_items=SHAPES[shape][2],
    )
    assert holder.cache_key == cache_key
    assert holder.acquire() is None

    # Request B, same key and body, arrives while A runs.
    response = _post(sdk_client, body, key)

    assert [won for _, won, _ in store.add_calls] == [True, False]
    assert all(call[0] == cache_key for call in store.add_calls)
    assert response.status_code == 409, response.data
    assert response.json()["code"] == "idempotency_in_progress"
    assert _counts(billing, workflow, eval_template) == (0, 0, 0, 0, 0)
    # B did not touch A's claim.
    assert store.values[cache_key]["owner"] == holder.owner


@pytest.mark.django_db
@pytest.mark.parametrize("shape", SYNC_SHAPES)
def test_sync_metering_refusal_frees_the_key(
    sdk_client, organization, eval_template, billing, workflow, shape
):
    body = _body(eval_template, shape)
    key = str(uuid4())
    _, _, items = SHAPES[shape]
    billing.check.return_value = DENIED

    refused = _post(sdk_client, body, key)

    assert refused.status_code == 402, refused.data
    assert cache.get(_key_for(organization, key)) is None
    assert _counts(billing, workflow, eval_template) == (0, 0, 0, 0, 0)

    billing.check.return_value = ALLOWED
    retried = _post(sdk_client, body, key)

    assert retried.status_code == 200, retried.data
    assert billing.run.call_count == items
    assert billing.ledger.call_count == items
    assert _rows(eval_template) == items


@pytest.mark.django_db
@pytest.mark.parametrize("shape", ASYNC_SHAPES)
def test_async_validation_failure_frees_the_key(
    sdk_client, organization, eval_template, billing, workflow, shape
):
    _, _, items = SHAPES[shape]
    corrected = _body(eval_template, shape)
    extra = "unexpected" if items == 1 else ["unexpected"] * items
    body = {**corrected, "inputs": {**corrected["inputs"], "bogus": extra}}
    key = str(uuid4())

    refused = _post(sdk_client, body, key)

    assert refused.status_code == 400, refused.data
    assert cache.get(_key_for(organization, key)) is None
    workflow.assert_not_called()
    assert _rows(eval_template) == 0

    # The corrected request is a different body: without the freed claim it
    # would be idempotency_key_reused.
    accepted = _post(sdk_client, corrected, key)

    assert accepted.status_code == 200, accepted.data
    assert workflow.call_count == items
    assert len(_eval_ids(accepted)) == items


@pytest.mark.django_db
def test_denial_after_rows_exist_is_stored_and_replayed_without_a_second_run(
    sdk_client, organization, eval_template, billing, workflow
):
    # The second batch item is refused after the first ran and was charged.
    billing.check.side_effect = [ALLOWED, DENIED]
    body = _body(eval_template, "batched")
    key = str(uuid4())

    first = _post(sdk_client, body, key)

    assert first.status_code == 402, first.data
    assert first.json()["failed_index"] == 1
    assert len(first.json()["completed_results"]) == 1
    after_first = _counts(billing, workflow, eval_template)
    assert after_first[:2] == (1, 1)
    stored = cache.get(_key_for(organization, key))
    assert stored["state"] == "done"
    assert stored["http_status"] == 402

    second = _post(sdk_client, body, key)

    assert second.status_code == 402, second.data
    assert second.json() == first.json()
    assert _counts(billing, workflow, eval_template) == after_first
    assert billing.check.call_count == 2


@pytest.mark.django_db
def test_engine_failure_after_rows_exist_is_replayed_without_engine_text(
    sdk_client, organization, eval_template, billing, workflow, standalone_eval_result
):
    engine_error = RuntimeError("engine failed on private text")
    billing.run.side_effect = [standalone_eval_result, engine_error]
    body = _body(eval_template, "batched")
    key = str(uuid4())

    first = _post(sdk_client, body, key)

    assert first.status_code == 400, first.data
    after_first = _counts(billing, workflow, eval_template)
    assert after_first[0] == 2 and after_first[4] == 1
    stored = cache.get(_key_for(organization, key))
    assert stored["state"] == "done" and stored["http_status"] == 400
    assert "private text" not in repr(stored)

    second = _post(sdk_client, body, key)

    assert second.status_code == 400, second.data
    assert second.json()["code"] == first.json()["code"]
    assert "private text" not in second.content.decode()
    # The replay keeps the batch fields, so a caller can still resume.
    assert second.json()["failed_index"] == first.json()["failed_index"] == 1
    assert len(second.json()["completed_results"]) == len(
        first.json()["completed_results"]
    )
    assert _counts(billing, workflow, eval_template) == after_first


class _DownCache:
    def _down(self, *args, **kwargs):
        raise ConnectionInterrupted(connection=None)

    add = get = set = delete = _down


@pytest.mark.django_db
@pytest.mark.parametrize("shape", list(SHAPES))
def test_store_down_with_a_key_is_503_and_runs_nothing(
    sdk_client, eval_template, billing, workflow, shape, monkeypatch
):
    monkeypatch.setattr(eval_idempotency, "cache", _DownCache())

    response = _post(sdk_client, _body(eval_template, shape), str(uuid4()))

    assert response.status_code == 503, response.data
    assert response.json()["code"] == "idempotency_unavailable"
    # A lost add reply may have left a claim behind: say a new key works.
    assert "new Idempotency-Key will work" in response.json()["message"]
    assert _counts(billing, workflow, eval_template) == (0, 0, 0, 0, 0)


@pytest.mark.django_db
def test_claim_lost_between_add_and_get_is_503(
    sdk_client, eval_template, billing, workflow, monkeypatch
):
    lost = SimpleNamespace(
        add=MagicMock(return_value=False), get=MagicMock(return_value=None)
    )
    monkeypatch.setattr(eval_idempotency, "cache", lost)

    response = _post(sdk_client, _body(eval_template, "single"), str(uuid4()))

    assert response.status_code == 503, response.data
    assert _counts(billing, workflow, eval_template) == (0, 0, 0, 0, 0)


@pytest.mark.django_db
def test_store_down_without_a_key_is_unaffected(
    sdk_client, eval_template, billing, workflow, monkeypatch
):
    monkeypatch.setattr(eval_idempotency, "cache", _DownCache())

    response = _post(sdk_client, _body(eval_template, "single"))

    assert response.status_code == 200, response.data
    assert billing.run.call_count == 1


@pytest.mark.django_db
@pytest.mark.parametrize("shape", list(SHAPES))
def test_without_a_key_every_request_runs(
    sdk_client, eval_template, billing, workflow, shape
):
    body = _body(eval_template, shape)
    _, is_async, items = SHAPES[shape]

    first = _post(sdk_client, body)
    second = _post(sdk_client, body)

    assert first.status_code == second.status_code == 200, first.data
    assert set(_eval_ids(first)).isdisjoint(_eval_ids(second))
    assert _rows(eval_template) == 2 * items
    if is_async:
        assert workflow.call_count == 2 * items
    else:
        assert billing.run.call_count == 2 * items
        assert billing.ledger.call_count == 2 * items


@pytest.mark.django_db
@pytest.mark.parametrize(
    "key",
    [
        pytest.param("order-42/retry", id="opaque"),
        pytest.param("retry 2 of order 42", id="inner-spaces"),
        pytest.param("a" * 255, id="max-length"),
        pytest.param("".join(chr(c) for c in range(0x21, 0x7F)), id="all-printable"),
    ],
)
def test_opaque_non_uuid_key_is_honoured(
    sdk_client, organization, eval_template, billing, workflow, key, monkeypatch
):
    spy = MagicMock(wraps=cache)
    monkeypatch.setattr(eval_idempotency, "cache", spy)
    body = _body(eval_template, "single")

    first = _post(sdk_client, body, key)
    second = _post(sdk_client, body, key)

    assert first.status_code == second.status_code == 200, first.data
    assert second.json() == first.json()
    assert billing.run.call_count == 1
    assert billing.ledger.call_count == 1
    # The cache key carries sha256(key), never the raw key.
    cache_key = _key_for(organization, key)
    assert cache_key.endswith(":" + idempotency_key_digest(key))
    assert cache.get(cache_key)["state"] == "done"
    used_keys = [call.args[0] for call in spy.add.call_args_list]
    assert used_keys and all(key not in used for used in used_keys)


@pytest.mark.django_db
def test_surrounding_spaces_are_ignored(sdk_client, eval_template, billing, workflow):
    body = _body(eval_template, "single")

    first = _post(sdk_client, body, "order-42")
    second = _post(sdk_client, body, "  order-42\t")

    assert second.json() == first.json()
    assert billing.run.call_count == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    "header", ["", "   ", "\t \t"], ids=["empty", "spaces", "tabs"]
)
def test_empty_or_whitespace_key_runs_like_base(
    sdk_client, eval_template, billing, workflow, header, monkeypatch
):
    # Treated as no key: the cache is never touched (a down cache would 503).
    monkeypatch.setattr(eval_idempotency, "cache", _DownCache())
    body = _body(eval_template, "single")

    first = _post(sdk_client, body, header)
    second = _post(sdk_client, body, header)

    assert first.status_code == second.status_code == 200, first.data
    assert set(_eval_ids(first)).isdisjoint(_eval_ids(second))
    assert billing.run.call_count == 2
    assert billing.ledger.call_count == 2


@pytest.mark.django_db
def test_key_longer_than_255_is_400_and_runs_nothing(
    sdk_client, eval_template, billing, workflow, monkeypatch
):
    monkeypatch.setattr(eval_idempotency, "cache", _DownCache())

    response = _post(sdk_client, _body(eval_template, "single"), "a" * 256)

    assert response.status_code == 400, response.data
    assert response.json()["code"] == "idempotency_key_invalid"
    assert _counts(billing, workflow, eval_template) == (0, 0, 0, 0, 0)


@pytest.mark.django_db
def test_key_with_a_control_character_is_400_and_runs_nothing(
    sdk_client, eval_template, billing, workflow, monkeypatch
):
    monkeypatch.setattr(eval_idempotency, "cache", _DownCache())

    response = _post(sdk_client, _body(eval_template, "single"), "order\x0142")

    assert response.status_code == 400, response.data
    assert response.json()["code"] == "idempotency_key_invalid"
    assert _counts(billing, workflow, eval_template) == (0, 0, 0, 0, 0)


@pytest.mark.django_db
def test_non_ascii_key_is_400_and_runs_nothing(
    sdk_client, eval_template, billing, workflow, monkeypatch
):
    monkeypatch.setattr(eval_idempotency, "cache", _DownCache())

    response = _post(sdk_client, _body(eval_template, "single"), "commande-é42")

    assert response.status_code == 400, response.data
    assert response.json()["code"] == "idempotency_key_invalid"
    assert _counts(billing, workflow, eval_template) == (0, 0, 0, 0, 0)


@pytest.mark.django_db
def test_keys_are_case_sensitive(sdk_client, eval_template, billing, workflow):
    body = _body(eval_template, "single")

    first = _post(sdk_client, body, "Order-42")
    second = _post(sdk_client, body, "order-42")

    assert first.status_code == second.status_code == 200, first.data
    assert set(_eval_ids(first)).isdisjoint(_eval_ids(second))
    assert billing.run.call_count == 2


def test_body_hash_includes_the_workspace():
    body = {"eval_name": "x", "inputs": {"input": "y"}}

    assert request_body_hash(body, "w1") != request_body_hash(body, "w2")
    assert request_body_hash(body, None) == request_body_hash(body, "none")
    assert request_body_hash(body, "w1") == request_body_hash(dict(body), "w1")


@pytest.mark.django_db
def test_org_a_key_cannot_replay_org_b_evaluations(
    sdk_client, user, organization, eval_template, billing, workflow
):
    from accounts.models import Organization

    other_org = Organization.objects.create(name="Idempotency other org")
    other_row = Evaluation.no_workspace_objects.create(
        user=user,
        organization=other_org,
        eval_template=eval_template,
        input_data={"input": "org b input"},
        value="org-b-output",
        reason="org-b-reason",
        status="completed",
    )
    body = _body(eval_template, "single")
    key = str(uuid4())
    # A done record in org A's scope that points at org B's row.
    cache.set(
        _key_for(organization, key),
        {
            "state": "done",
            "body_hash": _body_hash(body, organization),
            "http_status": 200,
            "eval_ids": [str(other_row.id)],
            "value_types": ["str"],
        },
        timeout=IDEMPOTENCY_TTL_SECONDS,
    )

    response = _post(sdk_client, body, key)

    assert response.status_code == 409, response.data
    assert response.json()["code"] == "idempotency_replay_unavailable"
    content = response.content.decode()
    assert str(other_row.id) not in content
    assert "org-b-output" not in content and "org-b-reason" not in content
    billing.run.assert_not_called()
    billing.ledger.assert_not_called()


@pytest.fixture
def sibling_workspace(user):
    """A second, non-default workspace in the same organization (W2)."""
    from accounts.models import Workspace

    return Workspace.objects.create(
        name="idempotency-sibling", organization=user.organization, created_by=user
    )


@pytest.fixture
def sibling_client(user, sibling_workspace):
    """An SDK client whose API key is bound to W2, as test_eval_structure_access
    binds one to a workspace."""
    from rest_framework.test import APIClient

    from accounts.models import OrgApiKey

    key = OrgApiKey.objects.create(
        organization=user.organization,
        workspace=sibling_workspace,
        user=user,
        api_key="idempotency-sibling-public",
        secret_key="idempotency-sibling-secret",
        type="user",
        enabled=True,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


@pytest.mark.django_db
@pytest.mark.parametrize("shape", list(SHAPES))
def test_another_workspace_with_the_same_key_and_body_gets_its_own_run(
    sdk_client, sibling_client, eval_template, billing, workflow, shape
):
    body = _body(eval_template, shape)
    key = str(uuid4())
    _, is_async, items = SHAPES[shape]

    w1_first = _post(sdk_client, body, key)
    w2_first = _post(sibling_client, body, key)

    assert w1_first.status_code == w2_first.status_code == 200, w2_first.data
    w1_ids, w2_ids = _eval_ids(w1_first), _eval_ids(w2_first)
    # W2 got its own claim and run, never W1's eval ids or outputs.
    assert set(w1_ids).isdisjoint(w2_ids)
    assert not any(eval_id in w2_first.content.decode() for eval_id in w1_ids)
    assert _rows(eval_template) == 2 * items
    after_both = _counts(billing, workflow, eval_template)
    if is_async:
        assert workflow.call_count == 2 * items
    else:
        assert billing.run.call_count == billing.ledger.call_count == 2 * items

    # Each workspace still replays its own result, without running again.
    w1_replay = _post(sdk_client, body, key)
    w2_replay = _post(sibling_client, body, key)

    assert w1_replay.json() == w1_first.json()
    assert w2_replay.json() == w2_first.json()
    assert _counts(billing, workflow, eval_template) == after_both


@pytest.mark.django_db
def test_a_claim_in_another_workspace_cannot_return_its_rows(
    sdk_client,
    sibling_client,
    organization,
    sibling_workspace,
    eval_template,
    billing,
    workflow,
):
    # Even a record in W2's scope that names W1's rows returns none of them:
    # rows are read with the scope GET new-eval/?eval_id= uses.
    body = _body(eval_template, "single")
    w1 = _post(sdk_client, body, str(uuid4()))
    assert w1.status_code == 200, w1.data
    [w1_id] = _eval_ids(w1)
    key = str(uuid4())
    cache.set(
        _key_for(organization, key, workspace=sibling_workspace),
        {
            "state": "done",
            # Hashed with W2, as a W2 request would compute it.
            "body_hash": _body_hash(body, organization, workspace=sibling_workspace),
            "http_status": 200,
            "eval_ids": [w1_id],
            "value_types": ["float"],
        },
        timeout=IDEMPOTENCY_TTL_SECONDS,
    )

    response = _post(sibling_client, body, key)

    assert response.status_code == 409, response.data
    assert response.json()["code"] == "idempotency_replay_unavailable"
    assert w1_id not in response.content.decode()
    assert billing.run.call_count == 1


def test_the_key_includes_the_workspace():
    org, key = str(uuid4()), str(uuid4())
    w1, w2 = str(uuid4()), str(uuid4())
    claim_w1 = EvalIdempotencyClaim(
        organization_id=org, workspace_id=w1, key=key, body_hash="h"
    )
    claim_w2 = EvalIdempotencyClaim(
        organization_id=org, workspace_id=w2, key=key, body_hash="h"
    )
    no_workspace = EvalIdempotencyClaim(organization_id=org, key=key, body_hash="h")

    assert claim_w1.cache_key == f"sdk:idempotency:new-eval:{org}:{w1}:{key}"
    assert no_workspace.cache_key == f"sdk:idempotency:new-eval:{org}:none:{key}"
    assert claim_w1.acquire() is None
    assert claim_w2.acquire() is None
    assert no_workspace.acquire() is None


def test_the_key_is_scoped_to_the_organization():
    key = str(uuid4())
    org_a, org_b = str(uuid4()), str(uuid4())
    claim_a = EvalIdempotencyClaim(organization_id=org_a, key=key, body_hash="h")
    claim_b = EvalIdempotencyClaim(organization_id=org_b, key=key, body_hash="h")

    assert claim_a.cache_key != claim_b.cache_key
    assert claim_a.acquire() is None
    # Org B's identical key is a separate claim, not org A's record.
    assert claim_b.acquire() is None


@pytest.mark.django_db
def test_every_write_uses_the_24h_ttl_and_stores_no_eval_data(
    sdk_client, organization, eval_template, billing, workflow, monkeypatch
):
    spy = MagicMock(wraps=cache)
    monkeypatch.setattr(eval_idempotency, "cache", spy)
    key = str(uuid4())

    response = _post(sdk_client, _body(eval_template, "single"), key)

    assert response.status_code == 200, response.data
    assert IDEMPOTENCY_TTL_SECONDS == 24 * 60 * 60
    writes = spy.add.call_args_list + spy.set.call_args_list
    assert writes
    assert all(call.kwargs.get("timeout") == IDEMPOTENCY_TTL_SECONDS for call in writes)
    # The done record is written with the full 24 h TTL.
    [done_write] = [
        call for call in spy.set.call_args_list if call.args[1]["state"] == "done"
    ]
    assert done_write.args[0] == _key_for(organization, key)
    assert done_write.kwargs["timeout"] == IDEMPOTENCY_TTL_SECONDS
    stored = cache.get(_key_for(organization, key))
    assert set(stored) == {
        "state",
        "body_hash",
        "http_status",
        "eval_ids",
        "value_types",
    }
    assert stored["state"] == "done"
    assert stored["eval_ids"] == _eval_ids(response)
    text = repr(stored)
    for private in ("test input", "test output", "Evaluation completed"):
        assert private not in text


@pytest.mark.django_db
def test_post_charge_inline_trigger_failure_replays_exact_200_with_skipped_step(
    sdk_client, organization, eval_template, billing, workflow
):
    body = _body(eval_template, "single")
    key = str(uuid4())
    with patch(
        "sdk.utils.evaluations.trigger_inline_eval",
        side_effect=RuntimeError("temporal secret-99"),
    ) as inline_mock:
        first = _post(sdk_client, body, key)

        assert first.status_code == 200, first.data
        [entry] = first.json()["result"][0]["evaluations"]
        assert entry["eval_id"] is not None
        assert entry["skipped_step"] == "not_attached_to_span"
        stored = cache.get(_key_for(organization, key))
        assert stored["skipped_steps"] == ["not_attached_to_span"]
        assert "secret-99" not in repr(stored)

        second = _post(sdk_client, body, key)

    assert second.status_code == 200, second.data
    assert second.json() == first.json()
    assert billing.run.call_count == 1
    assert billing.ledger.call_count == 1
    assert inline_mock.call_count == 1


@pytest.mark.django_db
def test_stopped_batch_500_after_rows_exist_replays_completed_results_without_rerunning(
    sdk_client, organization, eval_template, billing, workflow
):
    original_ledger = billing.ledger.side_effect
    calls = {"n": 0}

    def fail_second_ledger(**kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("billing db secret-777")
        return original_ledger(**kwargs)

    billing.ledger.side_effect = fail_second_ledger
    body = _body(eval_template, "batched")
    key = str(uuid4())

    first = _post(sdk_client, body, key)

    assert first.status_code == 500, first.data
    assert first.json()["failed_index"] == 1
    assert len(first.json()["completed_results"]) == 1
    after_first = _counts(billing, workflow, eval_template)
    assert after_first[0] == 1 and after_first[4] == 1
    stored = cache.get(_key_for(organization, key))
    assert stored["state"] == "done" and stored["http_status"] == 500
    assert stored["error"]["kind"] == "batch_error"
    assert stored["error"]["failed_index"] == 1
    assert "secret-777" not in repr(stored)

    second = _post(sdk_client, body, key)

    assert second.status_code == 500, second.data
    assert second.json()["failed_index"] == 1
    assert second.json()["completed_results"] == first.json()["completed_results"]
    assert "secret-777" not in second.content.decode()
    assert _counts(billing, workflow, eval_template) == after_first


@pytest.mark.django_db
def test_stopped_batch_500_on_first_item_frees_key_for_retry(
    sdk_client, organization, eval_template, billing, workflow
):
    original_ledger = billing.ledger.side_effect
    billing.ledger.side_effect = RuntimeError("transient ledger outage")
    body = _body(eval_template, "batched")
    key = str(uuid4())

    first = _post(sdk_client, body, key)

    assert first.status_code == 500, first.data
    assert first.json()["completed_results"] == []
    assert first.json()["failed_index"] == 0
    assert cache.get(_key_for(organization, key)) is None

    billing.ledger.side_effect = original_ledger
    second = _post(sdk_client, body, key)

    assert second.status_code == 200, second.data
    assert len(second.json()["result"][0]["evaluations"]) == 2
    assert billing.run.call_count == 2


@pytest.mark.django_db
def test_batched_not_stored_item_marks_replay_unavailable_instead_of_truncating(
    sdk_client, organization, eval_template, billing, workflow
):
    real_create = Evaluation.objects.create
    calls = {"n": 0}

    def fail_first_create(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db insert failed on item 0")
        return real_create(*args, **kwargs)

    body = _body(eval_template, "batched")
    key = str(uuid4())
    with patch.object(Evaluation.objects, "create", side_effect=fail_first_create):
        first = _post(sdk_client, body, key)

    assert first.status_code == 200, first.data
    entries = first.json()["result"][0]["evaluations"]
    assert len(entries) == 2
    assert entries[0]["eval_id"] is None
    assert entries[0]["skipped_step"] == "not_stored"
    assert entries[1]["eval_id"] is not None
    after_first = _counts(billing, workflow, eval_template)
    assert after_first[0] == 2 and after_first[4] == 1

    second = _post(sdk_client, body, key)

    assert second.status_code == 409, second.data
    assert second.json()["code"] == "idempotency_replay_unavailable"
    assert _counts(billing, workflow, eval_template) == after_first


@pytest.mark.django_db
def test_batched_not_stored_followed_by_500_marks_replay_unavailable(
    sdk_client, organization, eval_template, billing, workflow
):
    original_ledger = billing.ledger.side_effect
    calls = {"n": 0}

    def fail_second_ledger(**kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("second item pre-charge boom")
        return original_ledger(**kwargs)

    billing.ledger.side_effect = fail_second_ledger
    body = _body(eval_template, "batched")
    key = str(uuid4())
    with patch.object(
        Evaluation.objects, "create", side_effect=RuntimeError("item 0 save failed")
    ):
        first = _post(sdk_client, body, key)

    assert first.status_code == 500, first.data
    assert first.json()["failed_index"] == 1
    assert len(first.json()["completed_results"]) == 1
    assert first.json()["completed_results"][0]["skipped_step"] == "not_stored"
    assert billing.run.call_count == 1

    second = _post(sdk_client, body, key)

    assert second.status_code == 409, second.data
    assert second.json()["code"] == "idempotency_replay_unavailable"
    assert billing.run.call_count == 1
    assert _rows(eval_template) == 0


# Stands in for the enterprise refusal class, matched by its module and name.
_TooLargeRefusal = type(
    "InputTooLargeNotSent",
    (RuntimeError,),
    {
        "__module__": "ee.evals.llm.agent_evaluator.evaluator",
        "code": "input_too_large_not_sent",
    },
)


@pytest.mark.django_db
def test_batched_refused_too_large_item_replays_in_position_without_recharging(
    sdk_client, organization, eval_template, billing, workflow, standalone_eval_result
):
    first_result = replace(standalone_eval_result, value=0.25, reason="graded item 0")
    third_result = replace(standalone_eval_result, value=0.75, reason="graded item 2")
    billing.run.side_effect = [
        first_result,
        _TooLargeRefusal("input exceeds cap for private-customer-text-555"),
        third_result,
    ]
    body = {
        "eval_name": eval_template.name,
        "inputs": {
            "input": ["secret-in-0", "secret-in-1", "secret-in-2"],
            "output": ["out 0", "out 1", "out 2"],
        },
        "is_async": False,
    }
    key = str(uuid4())

    first = _post(sdk_client, body, key)

    assert first.status_code == 200, first.data
    first_entries = first.json()["result"][0]["evaluations"]
    assert len(first_entries) == 3
    assert first_entries[0]["eval_id"] is not None
    assert first_entries[0]["output"] == 0.25
    assert first_entries[1]["status"] == "not_graded"
    assert first_entries[1]["error_code"] == "input_too_large_not_sent"
    assert first_entries[1]["eval_id"] is None
    assert first_entries[2]["eval_id"] is not None
    assert first_entries[2]["output"] == 0.75
    after_first = _counts(billing, workflow, eval_template)
    assert after_first == (3, 3, 2, 0, 2)

    second = _post(sdk_client, body, key)

    assert second.status_code == 200, second.data
    second_entries = second.json()["result"][0]["evaluations"]
    assert len(second_entries) == 3
    assert second_entries[0] == first_entries[0]
    assert second_entries[2] == first_entries[2]
    assert second_entries[1]["status"] == "not_graded"
    assert second_entries[1]["error_code"] == "input_too_large_not_sent"
    assert second_entries[1]["eval_id"] is None
    assert second_entries[1]["output"] is None
    assert second_entries[1]["runtime"] == 0
    assert second_entries[1]["name"] == eval_template.name
    assert second_entries[1]["output_type"] == eval_template.config.get(
        "output", "score"
    )
    assert "not charged" in second_entries[1]["reason"]
    assert "private-customer-text-555" not in second_entries[1]["reason"]
    assert _counts(billing, workflow, eval_template) == after_first

    stored = cache.get(_key_for(organization, key))
    assert stored["state"] == "done"
    assert stored["http_status"] == 200
    assert stored["refused_indices"] == [1]
    assert "eval_template_id" not in stored
    assert len(stored["eval_ids"]) == 2
    stored_text = repr(stored)
    for private in (
        "private-customer-text-555",
        "secret-in-0",
        "secret-in-1",
        "secret-in-2",
        "graded item 0",
        "graded item 2",
        eval_template.name,
    ):
        assert private not in stored_text


@pytest.mark.django_db
def test_stopped_batch_500_with_refused_item_replays_in_position_with_failed_index(
    sdk_client, organization, eval_template, billing, workflow, standalone_eval_result
):
    original_ledger = billing.ledger.side_effect
    ledger_calls = {"n": 0}

    def fail_third_ledger(**kwargs):
        ledger_calls["n"] += 1
        if ledger_calls["n"] == 3:
            raise RuntimeError("ledger outage secret-888")
        return original_ledger(**kwargs)

    billing.ledger.side_effect = fail_third_ledger
    billing.run.side_effect = [
        replace(standalone_eval_result, value=0.5, reason="graded item 0"),
        _TooLargeRefusal("input exceeds cap for private-customer-text-666"),
    ]
    body = {
        "eval_name": eval_template.name,
        "inputs": {
            "input": ["in 0", "in 1", "in 2"],
            "output": ["out 0", "out 1", "out 2"],
        },
        "is_async": False,
    }
    key = str(uuid4())

    first = _post(sdk_client, body, key)

    assert first.status_code == 500, first.data
    assert first.json()["failed_index"] == 2
    first_completed = first.json()["completed_results"]
    assert len(first_completed) == 2
    assert first_completed[0]["eval_id"] is not None
    assert first_completed[1]["status"] == "not_graded"
    assert first_completed[1]["error_code"] == "input_too_large_not_sent"
    after_first = _counts(billing, workflow, eval_template)
    assert after_first == (2, 3, 1, 0, 1)

    second = _post(sdk_client, body, key)

    assert second.status_code == 500, second.data
    assert second.json()["failed_index"] == 2
    second_completed = second.json()["completed_results"]
    assert len(second_completed) == 2
    assert second_completed[0] == first_completed[0]
    assert second_completed[1]["status"] == "not_graded"
    assert second_completed[1]["error_code"] == "input_too_large_not_sent"
    assert second_completed[1]["eval_id"] is None
    assert second_completed[1]["name"] == eval_template.name
    assert "secret-888" not in second.content.decode()
    assert "private-customer-text-666" not in second.content.decode()
    assert _counts(billing, workflow, eval_template) == after_first

    stored = cache.get(_key_for(organization, key))
    assert stored["state"] == "done" and stored["http_status"] == 500
    assert stored["refused_indices"] == [1]
    assert stored["error"]["kind"] == "batch_error"
    assert stored["error"]["failed_index"] == 2
    assert "secret-888" not in repr(stored)
    assert "private-customer-text-666" not in repr(stored)


@pytest.mark.django_db
def test_partial_denial_402_with_refused_item_replays_completed_results_in_position(
    sdk_client, organization, eval_template, billing, workflow, standalone_eval_result
):
    billing.check.side_effect = [ALLOWED, ALLOWED, DENIED]
    billing.run.side_effect = [
        replace(standalone_eval_result, value=0.6, reason="graded item 0"),
        _TooLargeRefusal("too large secret-denial-123"),
    ]
    body = {
        "eval_name": eval_template.name,
        "inputs": {
            "input": ["in 0", "in 1", "in 2"],
            "output": ["out 0", "out 1", "out 2"],
        },
        "is_async": False,
    }
    key = str(uuid4())

    first = _post(sdk_client, body, key)

    assert first.status_code == 402, first.data
    assert first.json()["failed_index"] == 2
    first_completed = first.json()["completed_results"]
    assert len(first_completed) == 2
    assert first_completed[0]["eval_id"] is not None
    assert first_completed[1]["status"] == "not_graded"
    after_first = _counts(billing, workflow, eval_template)
    assert after_first == (2, 2, 1, 0, 1)

    second = _post(sdk_client, body, key)

    assert second.status_code == 402, second.data
    assert second.json()["failed_index"] == 2
    second_completed = second.json()["completed_results"]
    assert len(second_completed) == 2
    assert second_completed[0] == first_completed[0]
    assert second_completed[1]["status"] == "not_graded"
    assert second_completed[1]["error_code"] == "input_too_large_not_sent"
    assert second_completed[1]["eval_id"] is None
    assert second_completed[1]["name"] == eval_template.name
    assert "secret-denial-123" not in second.content.decode()
    assert _counts(billing, workflow, eval_template) == after_first


@pytest.mark.django_db
def test_batched_refused_item_before_graded_skipped_step_preserves_alignment(
    sdk_client, organization, eval_template, billing, workflow, standalone_eval_result
):
    billing.run.side_effect = [
        _TooLargeRefusal("too large item 0"),
        replace(standalone_eval_result, value=0.4, reason="graded item 1"),
        replace(standalone_eval_result, value=0.8, reason="graded item 2"),
    ]
    inline_calls = {"n": 0}

    def fail_first_inline(evaluation):
        inline_calls["n"] += 1
        if inline_calls["n"] == 1:
            raise RuntimeError("inline temporal outage")

    body = {
        "eval_name": eval_template.name,
        "inputs": {
            "input": ["in 0", "in 1", "in 2"],
            "output": ["out 0", "out 1", "out 2"],
        },
        "is_async": False,
    }
    key = str(uuid4())

    with patch(
        "sdk.utils.evaluations.trigger_inline_eval", side_effect=fail_first_inline
    ):
        first = _post(sdk_client, body, key)

        assert first.status_code == 200, first.data
        first_entries = first.json()["result"][0]["evaluations"]
        assert first_entries[0]["status"] == "not_graded"
        assert first_entries[1]["skipped_step"] == "not_attached_to_span"
        assert "skipped_step" not in first_entries[2]
        after_first = _counts(billing, workflow, eval_template)

        second = _post(sdk_client, body, key)

    assert second.status_code == 200, second.data
    second_entries = second.json()["result"][0]["evaluations"]
    assert len(second_entries) == 3
    assert second_entries[0]["status"] == "not_graded"
    assert second_entries[0]["error_code"] == "input_too_large_not_sent"
    assert second_entries[1] == first_entries[1]
    assert second_entries[1]["skipped_step"] == "not_attached_to_span"
    assert second_entries[2] == first_entries[2]
    assert "skipped_step" not in second_entries[2]
    assert _counts(billing, workflow, eval_template) == after_first

    stored = cache.get(_key_for(organization, key))
    assert stored["refused_indices"] == [0]
    assert stored["skipped_steps"] == ["not_attached_to_span", None]


@pytest.mark.django_db
def test_all_refused_batch_replays_without_rerunning(
    sdk_client, organization, eval_template, billing, workflow
):
    billing.run.side_effect = [
        _TooLargeRefusal("too large 0"),
        _TooLargeRefusal("too large 1"),
    ]
    body = _body(eval_template, "batched")
    key = str(uuid4())

    first = _post(sdk_client, body, key)

    assert first.status_code == 200, first.data
    first_entries = first.json()["result"][0]["evaluations"]
    assert len(first_entries) == 2
    assert all(e["status"] == "not_graded" for e in first_entries)
    after_first = _counts(billing, workflow, eval_template)
    assert after_first == (2, 2, 0, 0, 0)

    second = _post(sdk_client, body, key)

    assert second.status_code == 200, second.data
    second_entries = second.json()["result"][0]["evaluations"]
    assert len(second_entries) == 2
    for entry in second_entries:
        assert entry["status"] == "not_graded"
        assert entry["error_code"] == "input_too_large_not_sent"
        assert entry["eval_id"] is None
        assert entry["output"] is None
        assert entry["runtime"] == 0
        assert entry["name"] == eval_template.name
    assert _counts(billing, workflow, eval_template) == after_first

    stored = cache.get(_key_for(organization, key))
    assert stored["refused_indices"] == [0, 1]
    assert stored["eval_template_id"] == str(eval_template.id)
    assert eval_template.name not in repr(stored)

    EvalTemplate.no_workspace_objects.filter(id=eval_template.id).update(deleted=True)
    third = _post(sdk_client, body, key)

    assert third.status_code == 409, third.data
    assert third.json()["code"] == "idempotency_replay_unavailable"
    assert _counts(billing, workflow, eval_template) == after_first


@pytest.mark.django_db
@pytest.mark.parametrize(
    "bad_indices",
    [[5], [-1], [0, 0], [True], "bad"],
)
def test_corrupted_refused_indices_fails_closed_with_409(
    sdk_client, user, organization, eval_template, billing, workflow, bad_indices
):
    row = Evaluation.objects.create(
        user=user,
        organization=organization,
        workspace=eval_template.workspace,
        eval_template=eval_template,
        input_data={"input": "in 1"},
        value="0.5",
        reason="ok",
        output_type="score",
        runtime=10,
        status="completed",
    )
    body = _body(eval_template, "batched")
    key = str(uuid4())
    cache.set(
        _key_for(organization, key),
        {
            "state": "done",
            "body_hash": _body_hash(body, organization),
            "http_status": 200,
            "eval_ids": [str(row.id)],
            "value_types": ["float"],
            "refused_indices": bad_indices,
        },
        timeout=IDEMPOTENCY_TTL_SECONDS,
    )

    response = _post(sdk_client, body, key)

    assert response.status_code == 409, response.data
    assert response.json()["code"] == "idempotency_replay_unavailable"
    billing.run.assert_not_called()
    billing.ledger.assert_not_called()


@pytest.mark.django_db
def test_batched_not_stored_with_refused_item_marks_replay_unavailable(
    sdk_client, organization, eval_template, billing, workflow, standalone_eval_result
):
    billing.run.side_effect = [
        replace(standalone_eval_result, value=0.5, reason="graded item 0"),
        _TooLargeRefusal("too large item 1"),
    ]
    body = _body(eval_template, "batched")
    key = str(uuid4())
    with patch.object(
        Evaluation.objects, "create", side_effect=RuntimeError("db insert failed")
    ):
        first = _post(sdk_client, body, key)

    assert first.status_code == 200, first.data
    entries = first.json()["result"][0]["evaluations"]
    assert entries[0]["skipped_step"] == "not_stored"
    assert entries[1]["status"] == "not_graded"
    after_first = _counts(billing, workflow, eval_template)

    second = _post(sdk_client, body, key)

    assert second.status_code == 409, second.data
    assert second.json()["code"] == "idempotency_replay_unavailable"
    assert _counts(billing, workflow, eval_template) == after_first
    stored = cache.get(_key_for(organization, key))
    assert stored["replay_unavailable"] is True
    assert "refused_indices" not in stored


@pytest.mark.django_db
def test_single_upstream_unavailable_releases_key_for_same_key_retry(
    sdk_client, organization, eval_template, billing, workflow, standalone_eval_result
):
    from agentic_eval.core_evals.fi_utils.exceptions import UpstreamUnavailableError

    billing.run.side_effect = [
        UpstreamUnavailableError(
            "RATE_LIMITED: Managed AI rate limit exceeded", retry_after=15.0
        ),
        standalone_eval_result,
    ]
    body = _body(eval_template, "single")
    key = str(uuid4())

    first = _post(sdk_client, body, key)

    assert first.status_code == 503, first.data
    assert first.json()["code"] == "service_unavailable"
    assert first["Retry-After"] == "15"
    assert cache.get(_key_for(organization, key)) is None
    assert billing.emit.call_count == 0
    assert _rows(eval_template) == 0

    retried = _post(sdk_client, body, key)

    assert retried.status_code == 200, retried.data
    assert billing.run.call_count == 2
    assert _rows(eval_template) == 1


@pytest.mark.django_db
def test_partial_batch_upstream_unavailable_replays_without_rerunning(
    sdk_client, organization, eval_template, billing, workflow, standalone_eval_result
):
    from agentic_eval.core_evals.fi_utils.exceptions import UpstreamUnavailableError

    billing.run.side_effect = [
        standalone_eval_result,
        UpstreamUnavailableError(
            "RATE_LIMITED: Managed AI rate limit exceeded", retry_after=30.0
        ),
    ]
    body = _body(eval_template, "batched")
    key = str(uuid4())

    first = _post(sdk_client, body, key)

    assert first.status_code == 503, first.data
    assert first.json()["code"] == "service_unavailable"
    assert "Retry-After" not in first
    assert first.json()["failed_index"] == 1
    assert len(first.json()["completed_results"]) == 1
    after_first = _counts(billing, workflow, eval_template)
    assert after_first[0] == 2 and after_first[4] == 1
    stored = cache.get(_key_for(organization, key))
    assert stored["state"] == "done" and stored["http_status"] == 503

    second = _post(sdk_client, body, key)

    assert second.status_code == 503, second.data
    assert second.json()["code"] == "service_unavailable"
    assert "Retry-After" not in second
    assert second.json()["failed_index"] == 1
    assert second.json()["completed_results"] == first.json()["completed_results"]
    assert _counts(billing, workflow, eval_template) == after_first
