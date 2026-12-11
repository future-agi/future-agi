"""JWT redaction in hosted harness diagnostics runs in linear time."""

from __future__ import annotations

import io
import re
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone
from minio.error import S3Error
from rest_framework.test import APIClient

from simulate.models import AgentScan
from simulate.services import hosted_harness_diagnostics as diagnostics
from simulate.services.hosted_harness import create_hosted_job, register_attempt
from simulate.services.sandbox_logs import clear_diagnostics_cache
from simulate.tests.hosted_job_payloads import hosted_job_payload
from tfc.middleware.workspace_context import clear_workspace_context

# The previous \b-anchored pattern; kept only as a small-input span reference.
_LEGACY_JWT_TOKEN = re.compile(
    r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"
)
_SAMPLE_JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    ".eyJzdWIiOiIxMjM0NTY3ODkwIn0"
    ".SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)
_SECOND_JWT = (
    "eyJ0eXAiOiJKV1QiLCJhbGciOiJSUzI1NiJ9"
    ".eyJpc3MiOiJ0ZXN0LWlzc3VlciJ9"
    ".sig0123456789ABCDEF"
)
_URLSAFE_JWT = "eyJabc-def_0123.ghij-klmn_4567.opqr-stuv_8901"
# ~150 KB with 30,000 "-eyJ" starts and no valid JWT terminator; quadratic with \b.
_ADVERSARIAL_NO_DOTS = "eyJa-" * 30_000
_ADVERSARIAL_ONE_DOT = "eyJ0123456789." + _ADVERSARIAL_NO_DOTS


class _FakeStoredObject(io.BytesIO):
    def release_conn(self) -> None:
        pass


class _FakeMemoryStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put_object(
        self,
        bucket_name,
        object_name,
        data,
        length,
        content_type=None,
        metadata=None,
    ) -> None:
        del bucket_name, content_type, metadata
        self.objects[object_name] = data.read(length)

    def get_object(self, bucket_name, object_name) -> _FakeStoredObject:
        del bucket_name
        if object_name not in self.objects:
            raise S3Error(None, "NoSuchKey", "missing", object_name, "req", "host")
        return _FakeStoredObject(self.objects[object_name])


def _sign_in_workspace_client(user, workspace) -> APIClient:
    clear_workspace_context()
    client = APIClient()
    response = client.post(
        "/accounts/token/",
        {"email": user.email, "password": "testpassword123"},
        format="json",
    )
    assert response.status_code == 200, response.data
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {response.data['access']}",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(
            _ADVERSARIAL_NO_DOTS,
            _ADVERSARIAL_NO_DOTS,
            id="many-starts-no-dots",
        ),
        pytest.param(
            _ADVERSARIAL_ONE_DOT,
            _ADVERSARIAL_ONE_DOT,
            id="one-dot-then-many-starts",
        ),
        pytest.param(
            f"{_ADVERSARIAL_NO_DOTS} jwt={_SAMPLE_JWT}",
            f"{_ADVERSARIAL_NO_DOTS} jwt=[REDACTED]",
            id="adversarial-run-before-real-jwt",
        ),
    ],
)
def test_long_token_like_runs_are_redacted_in_linear_time(text, expected):
    started = time.perf_counter()
    redacted = diagnostics.redact_log_text(text)

    assert time.perf_counter() - started < 5
    assert redacted == expected


@pytest.mark.parametrize(
    ("text", "expected", "matches_legacy"),
    [
        pytest.param(_SAMPLE_JWT, "[REDACTED]", True, id="bare-start"),
        pytest.param(
            f"start {_SAMPLE_JWT} end",
            "start [REDACTED] end",
            True,
            id="space-delimited",
        ),
        pytest.param(
            f"jwt={_SAMPLE_JWT}",
            "jwt=[REDACTED]",
            True,
            id="equals-assignment",
        ),
        pytest.param(
            f"x-jwt:{_SAMPLE_JWT}",
            "x-jwt:[REDACTED]",
            True,
            id="colon-delimiter",
        ),
        pytest.param(
            f'{{"jwt":"{_SAMPLE_JWT}"}}',
            '{"jwt":"[REDACTED]"}',
            True,
            id="json-quoted",
        ),
        pytest.param(
            f"https://example.test/?x={_SAMPLE_JWT}&y=1",
            "https://example.test/?x=[REDACTED]&y=1",
            True,
            id="query-value",
        ),
        pytest.param(
            f"line1\n{_SAMPLE_JWT}\nline2",
            "line1\n[REDACTED]\nline2",
            True,
            id="newline-bounded",
        ),
        pytest.param(
            f"first {_SAMPLE_JWT} second {_SECOND_JWT}",
            "first [REDACTED] second [REDACTED]",
            True,
            id="multiple-jwts",
        ),
        pytest.param(_URLSAFE_JWT, "[REDACTED]", True, id="urlsafe-dashes-underscores"),
        pytest.param(
            f"build-{_SAMPLE_JWT}",
            f"build-{_SAMPLE_JWT}",
            False,
            id="hyphen-glued-inside-token",
        ),
        pytest.param(
            f"prefix_{_SAMPLE_JWT}",
            f"prefix_{_SAMPLE_JWT}",
            True,
            id="underscore-glued-inside-token",
        ),
        pytest.param(
            f"prefixA{_SAMPLE_JWT}",
            f"prefixA{_SAMPLE_JWT}",
            True,
            id="alnum-glued-inside-token",
        ),
        pytest.param(
            "eyJshort.payload.signature",
            "eyJshort.payload.signature",
            True,
            id="segments-below-minimum-length",
        ),
        pytest.param(
            "eyJaaaaaaaaaaaa.bbbbbbbbbbbb",
            "eyJaaaaaaaaaaaa.bbbbbbbbbbbb",
            True,
            id="two-segments-only",
        ),
    ],
)
def test_jwt_redaction_preserves_normal_masked_spans_and_boundaries(
    text, expected, matches_legacy
):
    assert diagnostics.redact_log_text(text) == expected
    if matches_legacy:
        assert _LEGACY_JWT_TOKEN.sub("[REDACTED]", text) == expected


@pytest.mark.django_db
def test_scan_logs_http_endpoint_redacts_jwt_and_handles_long_token_run_linearly(
    user, organization, workspace, monkeypatch
):
    storage = _FakeMemoryStorage()
    monkeypatch.setattr(
        "simulate.services.hosted_harness_diagnostics.get_storage_client",
        lambda: storage,
    )
    scan = AgentScan.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        source={
            "kind": "github",
            "repository": "acme/support",
            "commit_sha": "c" * 40,
        },
        status=AgentScan.Status.FOUND,
        started_at=timezone.now() - timedelta(seconds=10),
        finished_at=timezone.now(),
        report={"status": "found", "agents": [{"name": "support"}]},
    )

    raw_log = "\n".join(
        [
            f"2026-12-03T10:00:00Z INFO jwt={_SAMPLE_JWT}",
            f"2026-12-03T10:00:01Z INFO {_ADVERSARIAL_NO_DOTS}",
        ]
    )
    clear_diagnostics_cache()
    try:
        persist_started = time.perf_counter()
        scan_meta = diagnostics.persist_ephemeral_diagnostics(
            scope="scan",
            organization_id=organization.id,
            resource_id=scan.id,
            sandbox_id="sbx-jwt-linear",
            entrypoint_log=raw_log,
            exit_code=0,
        )
        assert time.perf_counter() - persist_started < 5
        assert scan_meta is not None
        scan.report = {**scan.report, "_diagnostics": scan_meta}
        scan.save(update_fields=["report", "updated_at"])

        client = _sign_in_workspace_client(user, workspace)
        clear_diagnostics_cache()

        read_started = time.perf_counter()
        response = client.get(f"/simulate/agents/scan/{scan.id}/logs/")
        assert time.perf_counter() - read_started < 5
        assert response.status_code == 200, response.content
        body = response.json()
        assert body["scope"] == "scan"
        assert body["available"] is True
        messages = [
            entry["message"]
            for step in body["steps"]
            for entry in step["entries"]
        ]
        joined = "\n".join(messages)
        assert _SAMPLE_JWT not in joined
        assert "jwt=[REDACTED]" in joined
        assert _ADVERSARIAL_NO_DOTS in joined

        download_resp = client.get(
            f"/simulate/agents/scan/{scan.id}/logs/",
            {"download": "text"},
        )
        assert download_resp.status_code == 200
        download_text = download_resp.content.decode("utf-8")
        assert _SAMPLE_JWT not in download_text
        assert "jwt=[REDACTED]" in download_text
    finally:
        clear_diagnostics_cache()


@pytest.mark.django_db
def test_poll_sandbox_diagnostics_handles_long_token_run_and_redacts_jwt(
    organization, monkeypatch
):
    storage = _FakeMemoryStorage()
    monkeypatch.setattr(
        "simulate.services.hosted_harness_diagnostics.get_storage_client",
        lambda: storage,
    )
    job, _ = create_hosted_job(
        organization,
        hosted_job_payload(),
        idempotency_key="jwt-linear-poll",
    )
    attempt = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example",
        provider_ref="sbx-jwt-poll",
    ).attempt

    entrypoint_raw = f"boot {_ADVERSARIAL_NO_DOTS}\njwt={_SAMPLE_JWT}\n"
    process_raw = f"worker x-jwt:{_SECOND_JWT}\n"

    def _exec(command, **_kwargs):
        if command == diagnostics._process_log_command():
            return SimpleNamespace(exit_code=0, result=process_raw)
        if command == diagnostics._authored_files_command():
            return SimpleNamespace(exit_code=0, result="")
        raise AssertionError(f"unexpected command: {command}")

    sandbox = SimpleNamespace(
        process=SimpleNamespace(
            exec=_exec,
            get_session_command_logs=lambda *_args, **_kwargs: SimpleNamespace(
                output=entrypoint_raw
            ),
        )
    )

    started = time.perf_counter()
    capture = diagnostics.poll_sandbox_diagnostics(
        attempt,
        sandbox,
        session_id="entrypoint",
        command_id="cmd-1",
        command=SimpleNamespace(status="running", exit_code=None),
    )
    assert time.perf_counter() - started < 5

    attempt.refresh_from_db()
    assert attempt.diagnostics_object_key
    stored = diagnostics.load_sandbox_diagnostics(attempt.diagnostics_object_key)
    assert stored is not None
    assert stored["entrypoint_log"] == capture.entrypoint_log
    assert _SAMPLE_JWT not in stored["entrypoint_log"]
    assert "jwt=[REDACTED]" in stored["entrypoint_log"]
    assert _ADVERSARIAL_NO_DOTS in stored["entrypoint_log"]
    assert _SECOND_JWT not in stored["process_logs"]
    assert "x-jwt:[REDACTED]" in stored["process_logs"]
