"""Offline scenario mailbox error responses preserve status and retryable flags
and omit internal server exception text.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import shlex
from types import SimpleNamespace
from typing import Any

import pytest
from django.db import IntegrityError, OperationalError

from simulate.services.hosted_harness import (
    HostedHarnessError,
    create_hosted_job,
    register_attempt,
)
from simulate.services.hosted_harness_gateway import (
    _ENTRYPOINT_COMMAND_ID_FILE,
    HostedHarnessGateway,
)
from simulate.services.hosted_sandbox.guest_files import PROBE_ABSENT
from simulate.tests.hosted_job_payloads import hosted_job_payload as _payload

_GATEWAY_LOGGER = "simulate.hosted_harness_gateway"


def _make_attempt(organization, key: str):
    job, _ = create_hosted_job(organization, _payload(), idempotency_key=key)
    return register_attempt(
        job.id,
        endpoint_base_url="https://platform.example.com",
        provider_ref=f"sandbox-{key}",
        snapshot_name="alk-hosted-v1",
    ).attempt


def _make_mailbox_sandbox(requests: dict[str, dict[str, Any]]):
    files: dict[str, bytes] = {
        _ENTRYPOINT_COMMAND_ID_FILE: b"command-1",
        **{
            path: json.dumps(body, separators=(",", ":")).encode("utf-8")
            for path, body in requests.items()
        },
    }
    uploads: dict[str, bytes] = {}
    listing_result = "\n".join(sorted(requests))

    def download(path: str, timeout: int | None = None) -> bytes:
        if path in uploads:
            return uploads[path]
        if path in files:
            return files[path]
        raise FileNotFoundError(path)

    def upload(body: bytes, path: str) -> None:
        uploads[path] = body

    def exec_command(command: str = "", *args: Any, **kwargs: Any) -> SimpleNamespace:
        del args, kwargs
        match = re.search(r'head -c (\d+) (.+?) >"\$t"', command)
        if match is not None and "wc -c" in command:
            limit = int(match.group(1))
            path = shlex.split(match.group(2))[0]
            if path in uploads:
                data = uploads[path]
            elif path in files:
                data = files[path]
            else:
                return SimpleNamespace(exit_code=1, result=PROBE_ABSENT)
            cut = data[:limit]
            encoded = base64.b64encode(cut).decode("ascii")
            return SimpleNamespace(exit_code=0, result=f"{len(cut)}\n{encoded}\n")
        probe_match = re.match(r"test -f (.+?) \|\|", command)
        if probe_match is not None:
            path = shlex.split(probe_match.group(1))[0]
            if path in uploads or path in files:
                return SimpleNamespace(exit_code=0, result="")
            return SimpleNamespace(exit_code=1, result=PROBE_ABSENT)
        return SimpleNamespace(exit_code=0, result=listing_result)

    sandbox = SimpleNamespace(
        process=SimpleNamespace(
            exec=exec_command,
            get_session_command=lambda *args, **kwargs: SimpleNamespace(
                exit_code=None, status="running"
            ),
        ),
        fs=SimpleNamespace(download_file=download, upload_file=upload),
    )
    return sandbox, uploads


def _make_gateway(sandbox, monkeypatch) -> HostedHarnessGateway:
    monkeypatch.setattr(
        HostedHarnessGateway,
        "_capture_diagnostics",
        lambda *args, **kwargs: None,
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = SimpleNamespace(get=lambda *args, **kwargs: sandbox)
    return gateway


@pytest.mark.django_db
def test_offline_control_preserves_retryable_status_and_details_for_hosted_error(
    organization, monkeypatch
):
    attempt = _make_attempt(organization, "offline-error-retryable-provision")
    request_path = "/work/outbound-spool/control/001.request.json"
    response_path = "/work/outbound-spool/control/001.response.json"
    sandbox, uploads = _make_mailbox_sandbox(
        {
            request_path: {
                "job_id": str(attempt.job_id),
                "attempt_id": str(attempt.id),
                "attempt_number": attempt.attempt_number,
                "payload": {
                    "operation": "provision",
                    "personas": [{"scenario_key": "a"}],
                },
            }
        }
    )

    def fail_provision(actual_attempt, payload):
        raise HostedHarnessError(
            "scenario_provision_count_mismatch",
            "scenario provisioning did not create one dataset-backed suite",
            status_code=500,
            retryable=True,
            details={"expected": 2, "actual": 1},
        )

    monkeypatch.setattr(
        "simulate.services.hosted_harness.provision_scenarios", fail_provision
    )
    gateway = _make_gateway(sandbox, monkeypatch)

    gateway.inspect(attempt)

    assert json.loads(uploads[response_path]) == {
        "error": {
            "code": "scenario_provision_count_mismatch",
            "message": "scenario provisioning did not create one dataset-backed suite",
            "status_code": 500,
            "retryable": True,
            "details": {"expected": 2, "actual": 1},
        }
    }


@pytest.mark.django_db
def test_offline_control_preserves_retryable_status_on_begin_scenarios_error(
    organization, monkeypatch
):
    attempt = _make_attempt(organization, "offline-error-retryable-begin")
    request_path = "/work/outbound-spool/control/001.request.json"
    response_path = "/work/outbound-spool/control/001.response.json"
    sandbox, uploads = _make_mailbox_sandbox(
        {
            request_path: {
                "job_id": str(attempt.job_id),
                "attempt_id": str(attempt.id),
                "attempt_number": attempt.attempt_number,
                "payload": {
                    "operation": "begin",
                    "run_test_id": "rt-1",
                    "scenario_keys": ["a"],
                },
            }
        }
    )

    def fail_begin(actual_attempt, payload):
        raise HostedHarnessError(
            "scenario_call_mapping_incomplete",
            "pre-allocation did not create a call for every scenario",
            status_code=500,
            retryable=True,
        )

    monkeypatch.setattr("simulate.services.hosted_harness.begin_scenarios", fail_begin)

    HostedHarnessGateway._sync_offline_control(attempt, sandbox)

    body = json.loads(uploads[response_path])
    assert body == {
        "error": {
            "code": "scenario_call_mapping_incomplete",
            "message": "pre-allocation did not create a call for every scenario",
            "status_code": 500,
            "retryable": True,
        }
    }
    assert "details" not in body["error"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("request_overrides", "expected_code", "expected_status"),
    [
        (
            {"attempt_id": "other-attempt"},
            "offline_control_binding_mismatch",
            403,
        ),
        (
            {"payload": "not-an-object"},
            "offline_control_payload_invalid",
            400,
        ),
        (
            {"payload": {"operation": "unknown_op"}},
            "offline_control_operation_unknown",
            400,
        ),
        (
            {
                "payload": {
                    "operation": "begin",
                    "run_test_id": "missing-run-test",
                    "scenario_keys": ["a"],
                }
            },
            "run_test_mismatch",
            403,
        ),
    ],
    ids=[
        "binding-mismatch",
        "invalid-payload",
        "unknown-operation",
        "real-begin-unprovisioned",
    ],
)
def test_offline_control_preserves_non_retryable_4xx_status_flags(
    organization, request_overrides, expected_code, expected_status
):
    attempt = _make_attempt(organization, f"offline-4xx-{expected_code}")
    request_path = "/work/outbound-spool/control/001.request.json"
    response_path = "/work/outbound-spool/control/001.response.json"
    request_body: dict[str, Any] = {
        "job_id": str(attempt.job_id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "payload": {"operation": "provision", "personas": []},
    }
    request_body.update(request_overrides)
    sandbox, uploads = _make_mailbox_sandbox({request_path: request_body})

    HostedHarnessGateway._sync_offline_control(attempt, sandbox)

    error = json.loads(uploads[response_path])["error"]
    assert error["code"] == expected_code
    assert error["status_code"] == expected_status
    assert error["retryable"] is False
    assert error["message"]


@pytest.mark.django_db
def test_offline_control_omits_untyped_db_exception_text_and_marks_retryable_500(
    organization, monkeypatch, caplog
):
    attempt = _make_attempt(organization, "offline-error-untyped-db")
    request_path = "/work/outbound-spool/control/001.request.json"
    response_path = "/work/outbound-spool/control/001.response.json"
    sandbox, uploads = _make_mailbox_sandbox(
        {
            request_path: {
                "job_id": str(attempt.job_id),
                "attempt_id": str(attempt.id),
                "attempt_number": attempt.attempt_number,
                "payload": {
                    "operation": "provision",
                    "personas": [{"scenario_key": "a"}],
                },
            }
        }
    )
    raw_db_error = (
        "terminating statement due to statement timeout "
        "DETAIL: relation simulate_hostedharnessjob locked by pid 4242"
    )

    def fail_with_db_error(actual_attempt, payload):
        raise OperationalError(raw_db_error)

    monkeypatch.setattr(
        "simulate.services.hosted_harness.provision_scenarios", fail_with_db_error
    )
    gateway = _make_gateway(sandbox, monkeypatch)

    with caplog.at_level(logging.ERROR, logger=_GATEWAY_LOGGER):
        gateway.inspect(attempt)

    uploaded_text = uploads[response_path].decode("utf-8")
    assert json.loads(uploaded_text) == {
        "error": {
            "code": "offline_control_failed",
            "message": "platform error",
            "status_code": 500,
            "retryable": True,
        }
    }
    for internal_fragment in (
        "terminating statement",
        "statement timeout",
        "DETAIL",
        "simulate_hostedharnessjob",
        "pid 4242",
    ):
        assert internal_fragment not in uploaded_text

    records = [r for r in caplog.records if r.name == _GATEWAY_LOGGER]
    assert len(records) == 1
    assert "offline hosted control failed" in records[0].getMessage()
    assert records[0].exc_info is not None
    assert isinstance(records[0].exc_info[1], OperationalError)
    assert "pid 4242" in str(records[0].exc_info[1])


@pytest.mark.django_db
def test_offline_control_omits_untyped_begin_exception_text(
    organization, monkeypatch, caplog
):
    attempt = _make_attempt(organization, "offline-error-untyped-begin")
    request_path = "/work/outbound-spool/control/001.request.json"
    response_path = "/work/outbound-spool/control/001.response.json"
    sandbox, uploads = _make_mailbox_sandbox(
        {
            request_path: {
                "job_id": str(attempt.job_id),
                "attempt_id": str(attempt.id),
                "attempt_number": attempt.attempt_number,
                "payload": {
                    "operation": "begin",
                    "run_test_id": "rt-1",
                    "scenario_keys": ["a"],
                },
            }
        }
    )

    def fail_with_integrity_error(actual_attempt, payload):
        raise IntegrityError(
            "duplicate key value violates unique constraint simulate_call_pkey "
            "DETAIL: Key (id)=(secret-row-99) already exists."
        )

    monkeypatch.setattr(
        "simulate.services.hosted_harness.begin_scenarios", fail_with_integrity_error
    )

    with caplog.at_level(logging.ERROR, logger=_GATEWAY_LOGGER):
        HostedHarnessGateway._sync_offline_control(attempt, sandbox)

    uploaded_text = uploads[response_path].decode("utf-8")
    assert json.loads(uploaded_text) == {
        "error": {
            "code": "offline_control_failed",
            "message": "platform error",
            "status_code": 500,
            "retryable": True,
        }
    }
    assert "simulate_call_pkey" not in uploaded_text
    assert "secret-row-99" not in uploaded_text
    assert "DETAIL" not in uploaded_text
    assert any(
        r.name == _GATEWAY_LOGGER
        and r.exc_info is not None
        and isinstance(r.exc_info[1], IntegrityError)
        for r in caplog.records
    )


@pytest.mark.django_db
def test_offline_control_handles_transient_error_then_subsequent_retry_request(
    organization, monkeypatch
):
    attempt = _make_attempt(organization, "offline-error-then-retry")
    first_req = "/work/outbound-spool/control/001.request.json"
    first_resp = "/work/outbound-spool/control/001.response.json"
    second_req = "/work/outbound-spool/control/002.request.json"
    second_resp = "/work/outbound-spool/control/002.response.json"
    envelope = {
        "job_id": str(attempt.job_id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "payload": {"operation": "provision", "personas": [{"scenario_key": "a"}]},
    }
    sandbox, uploads = _make_mailbox_sandbox(
        {first_req: envelope, second_req: envelope}
    )
    calls = 0

    def flaky_provision(actual_attempt, payload):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise HostedHarnessError(
                "scenario_provision_count_mismatch",
                "scenario provisioning did not create one dataset-backed suite",
                status_code=500,
                retryable=True,
            )
        return {
            "result": {
                "run_test_id": "run-test-1",
                "scenarios": [{"scenario_key": "a", "scenario_id": "scenario-1"}],
            }
        }

    monkeypatch.setattr(
        "simulate.services.hosted_harness.provision_scenarios", flaky_provision
    )

    HostedHarnessGateway._sync_offline_control(attempt, sandbox)
    # A subsequent poll must skip requests that already have response files.
    HostedHarnessGateway._sync_offline_control(attempt, sandbox)

    assert calls == 2
    assert json.loads(uploads[first_resp]) == {
        "error": {
            "code": "scenario_provision_count_mismatch",
            "message": "scenario provisioning did not create one dataset-backed suite",
            "status_code": 500,
            "retryable": True,
        }
    }
    assert json.loads(uploads[second_resp]) == {
        "result": {
            "run_test_id": "run-test-1",
            "scenarios": [{"scenario_key": "a", "scenario_id": "scenario-1"}],
        }
    }
