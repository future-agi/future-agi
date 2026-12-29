"""A transient database connect timeout must not drop a usage log row.

log_and_deduct_cost_for_api_request opens its connections before any statement
and retries a connect timeout once. No statement is ever repeated, so no row is
written twice and the recorded amounts are unchanged.
"""

from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.db import OperationalError
from psycopg.errors import ConnectionTimeout

from ee.usage.utils import usage_entries
from tfc.constants.api_calls import APICallStatusChoices

ORGANIZATION = SimpleNamespace(id="00000000-0000-4000-8000-000000000001")
CALL_TYPE = "synthetic-non-billing-call"


def _connect_timeout():
    # Django re-raises the driver error as its own OperationalError "from" it.
    error = OperationalError("connection timeout expired")
    error.__cause__ = ConnectionTimeout("connection timeout expired")
    return error


class FakeConnection:
    """Django's lazy connect: the first use connects, failing `timeouts` times."""

    def __init__(self, timeouts=0, error=None, in_atomic_block=False):
        self.timeouts = timeouts
        self.error = error
        self.in_atomic_block = in_atomic_block
        self.connected = False
        self.ensure_calls = 0
        self.close_calls = 0

    def ensure_connection(self):
        self.ensure_calls += 1
        if self.connected:
            return
        # Django's connect() resets the transaction state before it connects.
        self.in_atomic_block = False
        if self.error is not None:
            raise self.error
        if self.timeouts:
            self.timeouts -= 1
            raise _connect_timeout()
        self.connected = True

    def close(self):
        self.close_calls += 1
        self.connected = False


def _run(
    connections,
    *,
    read_alias="default",
    create_side_effect=None,
    billing=False,
    rate_limited=False,
):
    """Call the logger with ORM statements faked on top of `connections`."""
    call_type = SimpleNamespace(name=CALL_TYPE)
    row = SimpleNamespace(status=APICallStatusChoices.PROCESSING.value)
    rate_limit_detail = (
        {"time": "minute", "title": "rate limit", "duration": "60s"}
        if rate_limited
        else {}
    )

    def get(**kwargs):
        connections[read_alias].ensure_connection()
        return call_type

    def create(**kwargs):
        if create_side_effect is not None:
            raise create_side_effect
        connections["default"].ensure_connection()
        return row

    router = Mock()
    router.db_for_read.return_value = read_alias
    router.db_for_write.return_value = "default"
    with ExitStack() as stack:
        stack.enter_context(
            patch.object(
                usage_entries, "check_audio_in_mappings", return_value=(False, 0)
            )
        )
        stack.enter_context(
            patch.object(
                usage_entries,
                "check_if_api_call_is_rate_limited",
                return_value=(rate_limited, rate_limit_detail),
            )
        )
        stack.enter_context(patch.object(usage_entries, "router", router))
        stack.enter_context(patch.object(usage_entries, "connections", connections))
        sleep = stack.enter_context(patch.object(usage_entries.time, "sleep"))
        warning = stack.enter_context(patch.object(usage_entries.logger, "warning"))
        stack.enter_context(
            patch.object(
                usage_entries, "get_error_message", return_value="rate limit alert"
            )
        )
        stack.enter_context(
            patch.object(usage_entries, "call_websocket", return_value=None)
        )
        stack.enter_context(
            patch.object(usage_entries.APICallType.objects, "get", side_effect=get)
        )
        create_mock = stack.enter_context(
            patch.object(usage_entries.APICallLog.objects, "create", side_effect=create)
        )
        stack.enter_context(
            patch.object(
                usage_entries,
                "check_if_api_call_is_billing_api_call",
                return_value=billing,
            )
        )
        deduct = stack.enter_context(
            patch.object(usage_entries, "deduct_cost_for_request", return_value=row)
        )
        result = usage_entries.log_and_deduct_cost_for_api_request(
            ORGANIZATION, CALL_TYPE, config={"input_tokens": 7}
        )
    return SimpleNamespace(
        result=result,
        row=row,
        call_type=call_type,
        create=create_mock,
        deduct=deduct,
        sleep=sleep,
        warning=warning,
    )


def test_connect_timeout_once_then_success_logs_the_row_once():
    default = FakeConnection(timeouts=1)
    run = _run({"default": default})

    assert run.result is run.row
    assert default.close_calls == 1
    run.sleep.assert_called_once()
    run.create.assert_called_once()
    kwargs = run.create.call_args.kwargs
    assert kwargs["api_call_type"] is run.call_type
    assert kwargs["cost"] == 0
    assert kwargs["deducted_cost"] == 0
    assert kwargs["input_token_count"] == 7
    assert kwargs["status"] == APICallStatusChoices.PROCESSING.value


def test_connect_timeout_retry_charges_a_billing_call_exactly_once():
    # The retry happens before any statement, so the charge runs once, with
    # the same arguments a call with no timeout would have passed.
    default = FakeConnection(timeouts=1)
    run = _run({"default": default}, billing=True)

    assert run.result is run.row
    run.sleep.assert_called_once()
    run.create.assert_not_called()
    run.deduct.assert_called_once()
    args = run.deduct.call_args.args
    assert args[0] is ORGANIZATION
    assert args[1] == CALL_TYPE
    assert args[2] is run.call_type
    assert args[3] == 7

    no_timeout = _run({"default": FakeConnection()}, billing=True)
    assert no_timeout.deduct.call_args == run.deduct.call_args


def test_write_alias_connect_timeout_is_retried_before_any_statement():
    # The call-type read goes to a replica; the first primary connect would
    # otherwise happen inside the write itself.
    replica = FakeConnection()
    default = FakeConnection(timeouts=1)
    run = _run({"replica": replica, "default": default}, read_alias="replica")

    assert run.result is run.row
    assert default.close_calls == 1
    run.sleep.assert_called_once()
    run.create.assert_called_once()


def test_repeated_connect_timeout_gives_up_after_one_retry():
    default = FakeConnection(timeouts=2)
    run = _run({"default": default})

    assert run.result is None
    assert default.ensure_calls == 2
    run.sleep.assert_called_once()
    run.create.assert_not_called()


def test_other_operational_error_is_not_retried():
    default = FakeConnection(error=OperationalError("synthetic statement failure"))
    run = _run({"default": default})

    assert run.result is None
    assert default.ensure_calls == 1
    assert default.close_calls == 0
    run.sleep.assert_not_called()
    run.create.assert_not_called()


def test_connect_timeout_inside_caller_transaction_is_not_retried():
    default = FakeConnection(timeouts=1, in_atomic_block=True)
    run = _run({"default": default})

    assert run.result is None
    assert default.ensure_calls == 1
    assert default.close_calls == 0
    run.sleep.assert_not_called()
    run.create.assert_not_called()


def test_failure_during_the_write_is_never_retried():
    default = FakeConnection()
    run = _run({"default": default}, create_side_effect=_connect_timeout())

    assert run.result is None
    run.create.assert_called_once()
    run.sleep.assert_not_called()


def test_connect_timeout_retry_handles_rate_limited_branch_once():
    default = FakeConnection(timeouts=1)
    run = _run({"default": default}, billing=True, rate_limited=True)

    assert run.result is run.row
    assert default.close_calls == 1
    run.sleep.assert_called_once()
    run.deduct.assert_not_called()
    run.create.assert_called_once()
    kwargs = run.create.call_args.kwargs
    assert kwargs["status"] == APICallStatusChoices.RATE_LIMITED.value
    assert kwargs["cost"] == 0
    assert kwargs["deducted_cost"] == 0


def test_replica_only_connect_timeout_is_retried_without_closing_primary():
    replica = FakeConnection(timeouts=1)
    default = FakeConnection()
    run = _run({"replica": replica, "default": default}, read_alias="replica")

    assert run.result is run.row
    assert replica.close_calls == 1
    assert default.close_calls == 0
    run.sleep.assert_called_once()
    run.create.assert_called_once()


def test_exhausted_connect_timeout_emits_warning():
    default = FakeConnection(timeouts=2)
    run = _run({"default": default})

    assert run.result is None
    run.warning.assert_called_once_with(
        "usage_logging_db_connect_timeout",
        api_call_type=CALL_TYPE,
        alias="default",
        attempts=2,
    )
