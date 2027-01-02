"""Unit and integration tests for PLAT-1 harness failure attribution (C1–C4, D1, D3, D7)."""

from __future__ import annotations

import json
import re
import string
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone

from simulate.models import HostedHarnessAttempt, HostedHarnessJob
from simulate.services.harness_failure_attribution import (
    COPY,
    MAX_FAILURE_CAUSE_BYTES,
    SECRET_CONTENT_PATTERNS,
    Attribution,
    GuestFailureRecord,
    attribute,
    new_incident_ref,
    parse_guest_failure_record,
    public_failure,
    public_failure_for_dict,
    sanitize_public_text,
    validate_public_fields,
)
from simulate.services.hosted_harness_diagnostics import (
    cache_attempt_redaction_values,
    forget_attempt_redaction_values,
)
from simulate.services.hosted_harness_gateway import (
    FailureCause,
    HostedHarnessGateway,
)


class TestParseGuestFailureRecord:
    def test_v1_valid_and_ignores_extra_keys(self):
        raw = json.dumps(
            {
                "cause": "chat_ingress_unsupported",
                "extra_future_field": {"nested": True},
            }
        ).encode("utf-8")
        record = parse_guest_failure_record(raw)
        assert record == GuestFailureRecord(cause="chat_ingress_unsupported")

    def test_v2_valid_with_candidates_and_evidence(self):
        raw = json.dumps(
            {
                "schema_version": 2,
                "cause": "runtime_validation_failed",
                "reason": {
                    "code": "generated_runtime_entrypoint_ambiguous",
                    "owner": "source",
                    "candidates": ["agent/main.py", "agent/server.py"],
                },
                "evidence": [{"path": "pyproject.toml", "line": 14}],
                "kit_version": "1.2.3",
                "kit_sha": "912fb023",
            }
        ).encode("utf-8")
        record = parse_guest_failure_record(raw)
        assert record == GuestFailureRecord(
            cause="runtime_validation_failed",
            reason_code="generated_runtime_entrypoint_ambiguous",
            candidates=("agent/main.py", "agent/server.py"),
            evidence=(("pyproject.toml", 14),),
            kit_version="1.2.3",
            kit_sha="912fb023",
        )

    def test_overflow_over_8192_bytes_returns_none(self):
        pad = "a" * (MAX_FAILURE_CAUSE_BYTES + 1)
        raw = json.dumps({"cause": "agent_exited_before_ready", "pad": pad}).encode(
            "utf-8"
        )
        assert len(raw) > MAX_FAILURE_CAUSE_BYTES
        assert parse_guest_failure_record(raw) is None

    def test_exactly_8192_bytes_is_accepted(self):
        prefix = '{"cause":"agent_exited_before_ready","pad":"'
        suffix = '"}'
        pad_len = MAX_FAILURE_CAUSE_BYTES - len(prefix) - len(suffix)
        raw = (prefix + ("x" * pad_len) + suffix).encode("utf-8")
        assert len(raw) == MAX_FAILURE_CAUSE_BYTES
        record = parse_guest_failure_record(raw)
        assert record == GuestFailureRecord(cause="agent_exited_before_ready")

    @pytest.mark.parametrize(
        "bad_payload",
        [
            # Unknown reason code
            {
                "schema_version": 2,
                "cause": "runtime_validation_failed",
                "reason": {"code": "forged_unknown_code", "owner": "source"},
            },
            # Invalid owner
            {
                "schema_version": 2,
                "cause": "runtime_validation_failed",
                "reason": {
                    "code": "runtime_env_var_missing",
                    "owner": "not_a_real_owner",
                },
            },
            # Candidate with path traversal
            {
                "schema_version": 2,
                "cause": "runtime_validation_failed",
                "reason": {
                    "code": "generated_runtime_entrypoint_ambiguous",
                    "owner": "source",
                    "candidates": ["../etc/passwd"],
                },
            },
            # Candidate with leading slash
            {
                "schema_version": 2,
                "cause": "runtime_validation_failed",
                "reason": {
                    "code": "generated_runtime_entrypoint_ambiguous",
                    "owner": "source",
                    "candidates": ["/work/source/app.py"],
                },
            },
            # Too many candidates (> 12)
            {
                "schema_version": 2,
                "cause": "runtime_validation_failed",
                "reason": {
                    "code": "generated_runtime_entrypoint_ambiguous",
                    "owner": "source",
                    "candidates": [f"agent/m{i}.py" for i in range(13)],
                },
            },
            # Evidence line out of range
            {
                "schema_version": 2,
                "cause": "runtime_validation_failed",
                "reason": {"code": "runtime_env_var_missing", "owner": "source"},
                "evidence": [{"path": "app.py", "line": 1_000_001}],
            },
            # Too many evidence items (> 8)
            {
                "schema_version": 2,
                "cause": "runtime_validation_failed",
                "reason": {"code": "runtime_env_var_missing", "owner": "source"},
                "evidence": [{"path": f"f{i}.py", "line": i + 1} for i in range(9)],
            },
        ],
    )
    def test_v2_invalid_reason_is_dropped_and_cause_preserved(self, bad_payload):
        record = parse_guest_failure_record(json.dumps(bad_payload).encode("utf-8"))
        assert record is not None
        assert record.cause == "runtime_validation_failed"
        assert record.reason_code is None
        assert record.candidates == ()
        assert record.evidence == ()


class TestAttributePrecedence:
    @pytest.mark.parametrize(
        ("kwargs", "expected_attr", "expected_code", "expected_evidence"),
        [
            # 1a. Sandbox disappeared (platform-observed infra) -> PI with platform evidence
            (
                {
                    "exit_code": None,
                    "platform_cause": "sandbox_disappeared",
                    "guest": None,
                    "preflight_reason": None,
                },
                Attribution.PLATFORM_INTERNAL,
                "internal_error",
                "platform",
            ),
            # 1b. Storage error (platform-observed infra) -> PI with platform evidence
            (
                {
                    "exit_code": None,
                    "platform_cause": "storage_error",
                    "guest": None,
                    "preflight_reason": None,
                },
                Attribution.PLATFORM_INTERNAL,
                "internal_error",
                "platform",
            ),
            # 1c. SandboxIsolationUnavailable (production code) -> PI with platform evidence
            (
                {
                    "exit_code": None,
                    "platform_cause": "sandbox_isolation_unavailable",
                    "guest": None,
                    "preflight_reason": None,
                },
                Attribution.PLATFORM_INTERNAL,
                "internal_error",
                "platform",
            ),
            # 1d. Bare exit 2 without platform-observed infra -> PI with GUEST evidence (D3)
            (
                {
                    "exit_code": 2,
                    "platform_cause": None,
                    "guest": GuestFailureRecord(
                        cause="runtime_validation_failed",
                        reason_code="runtime_env_var_missing",
                    ),
                    "preflight_reason": None,
                },
                Attribution.PLATFORM_INTERNAL,
                "internal_error",
                "guest",
            ),
            # 1e. Bare nonzero exit with no failure record -> PI with GUEST evidence (D1+D3)
            (
                {
                    "exit_code": 137,
                    "platform_cause": None,
                    "guest": None,
                    "preflight_reason": None,
                },
                Attribution.PLATFORM_INTERNAL,
                "internal_error",
                "guest",
            ),
            # 2. Platform preflight reason -> its mapping with platform evidence
            (
                {
                    "exit_code": None,
                    "platform_cause": None,
                    "guest": None,
                    "preflight_reason": "secret_in_repo",
                },
                Attribution.USER_ACTIONABLE,
                "secret_in_repo",
                "platform",
            ),
            # 3. Platform FailureCause with fixed mapping -> outside_scope, platform evidence
            (
                {
                    "exit_code": 78,
                    "platform_cause": FailureCause.VOICE_TRANSPORT_UNSUPPORTED,
                    "guest": None,
                    "preflight_reason": None,
                },
                Attribution.OUTSIDE_SCOPE,
                "voice_transport_unsupported",
                "platform",
            ),
            # 4a. Guest v2 reason code in registry -> UA with guest evidence
            (
                {
                    "exit_code": 78,
                    "platform_cause": None,
                    "guest": GuestFailureRecord(
                        cause="runtime_validation_failed",
                        reason_code="generated_runtime_entrypoint_ambiguous",
                        candidates=("a.py", "b.py"),
                    ),
                    "preflight_reason": None,
                },
                Attribution.USER_ACTIONABLE,
                "entrypoint_ambiguous",
                "guest",
            ),
            # 4b. Guest v2 source_schema_unsupported -> outside_scope with guest evidence
            (
                {
                    "exit_code": 78,
                    "platform_cause": None,
                    "guest": GuestFailureRecord(
                        cause="runtime_validation_failed",
                        reason_code="source_schema_unsupported",
                    ),
                    "preflight_reason": None,
                },
                Attribution.OUTSIDE_SCOPE,
                "source_schema_unsupported",
                "guest",
            ),
            # 4c. Guest v2 PI reason (repair_exhausted) -> PI with GUEST evidence (not waived!)
            (
                {
                    "exit_code": 78,
                    "platform_cause": None,
                    "guest": GuestFailureRecord(
                        cause="runtime_validation_failed",
                        reason_code="repair_exhausted",
                    ),
                    "preflight_reason": None,
                },
                Attribution.PLATFORM_INTERNAL,
                "internal_error",
                "guest",
            ),
            # 5. Forged unknown code -> PI with GUEST evidence (D1 + D3)
            (
                {
                    "exit_code": 78,
                    "platform_cause": None,
                    "guest": GuestFailureRecord(
                        cause="runtime_validation_failed",
                        reason_code="forged_magic_code",
                    ),
                    "preflight_reason": None,
                },
                Attribution.PLATFORM_INTERNAL,
                "internal_error",
                "guest",
            ),
            # 5b. v1 unknown cause -> PI with guest evidence
            (
                {
                    "exit_code": 78,
                    "platform_cause": None,
                    "guest": GuestFailureRecord(cause="unknown", reason_code=None),
                    "preflight_reason": None,
                },
                Attribution.PLATFORM_INTERNAL,
                "internal_error",
                "guest",
            ),
        ],
    )
    def test_precedence_branches(
        self, kwargs, expected_attr, expected_code, expected_evidence
    ):
        verdict = attribute(**kwargs)
        assert verdict.attribution == expected_attr
        assert verdict.code == expected_code
        assert verdict.evidence_source == expected_evidence

    def test_signatures_are_stable_and_16_hex_chars(self):
        g = GuestFailureRecord(
            cause="runtime_validation_failed",
            reason_code="repair_exhausted",
            kit_version="0.9.1",
        )
        v1 = attribute(
            exit_code=78, platform_cause=None, guest=g, preflight_reason=None
        )
        v2 = attribute(
            exit_code=78, platform_cause=None, guest=g, preflight_reason=None
        )
        assert v1.signature == v2.signature
        assert re.fullmatch(r"[0-9a-f]{16}", v1.signature)

        v3 = attribute(
            exit_code=78,
            platform_cause=None,
            guest=GuestFailureRecord(
                cause="runtime_validation_failed",
                reason_code="repair_exhausted",
                kit_version="0.9.2",
            ),
            preflight_reason=None,
        )
        assert v3.signature != v1.signature


class TestSanitizeAndPublicFailure:
    def test_v2_candidates_zero_derives_env_var_name_and_language_for_copy(self):
        from simulate.services.harness_failure_attribution import (
            public_failure_for_dict,
        )

        # P1-5: runtime_env_var_missing encodes env var name in candidates[0]
        env_raw = json.dumps(
            {
                "schema_version": 2,
                "cause": "runtime_validation_failed",
                "reason": {
                    "code": "runtime_env_var_missing",
                    "owner": "source",
                    "candidates": ["AMAP_API_KEY"],
                },
                "evidence": [{"path": "trip_planner/tools.py", "line": 18}],
            }
        ).encode("utf-8")
        env_rec = parse_guest_failure_record(env_raw)
        assert env_rec is not None
        assert env_rec.name == "AMAP_API_KEY"
        env_verdict = attribute(
            exit_code=78, platform_cause=None, guest=env_rec, preflight_reason=None
        )
        assert env_verdict.fields == {
            "name": "AMAP_API_KEY",
            "path": "trip_planner/tools.py",
            "line": 18,
        }
        env_attempt = SimpleNamespace(
            failure_attribution=env_verdict.attribution,
            incident_ref=None,
            terminal_failure={
                "public_code": env_verdict.code,
                "public_fields": env_verdict.fields,
                "evidence_source": env_verdict.evidence_source,
            },
        )
        env_pub = public_failure_for_dict({}, attempt=env_attempt)
        assert env_pub is not None
        assert (
            env_pub["message"]
            == "Your code reads AMAP_API_KEY at trip_planner/tools.py:18, but it isn't set."
        )

        # P1-5: runtime_language_unsupported encodes display language in candidates[0]
        lang_raw = json.dumps(
            {
                "schema_version": 2,
                "cause": "runtime_validation_failed",
                "reason": {
                    "code": "runtime_language_unsupported",
                    "owner": "unsupported",
                    "candidates": ["go"],
                },
            }
        ).encode("utf-8")
        lang_rec = parse_guest_failure_record(lang_raw)
        assert lang_rec is not None
        assert lang_rec.language == "Go"
        lang_verdict = attribute(
            exit_code=78, platform_cause=None, guest=lang_rec, preflight_reason=None
        )
        assert lang_verdict.language == "Go"
        assert lang_verdict.fields == {}
        lang_attempt = SimpleNamespace(
            failure_attribution=lang_verdict.attribution,
            incident_ref=None,
            terminal_failure={
                "public_code": lang_verdict.code,
                "public_language": lang_verdict.language,
                "evidence_source": lang_verdict.evidence_source,
            },
        )
        lang_pub = public_failure_for_dict({}, attempt=lang_attempt)
        assert lang_pub is not None
        assert (
            lang_pub["message"]
            == "We can build Python and Node.js agents; this repo is Go. Changing the repo won't fix this today."
        )

    def test_blocked_egress_names_only_validated_hosts(self):
        from simulate.services.harness_failure_attribution import (
            public_failure_for_dict,
            public_sentence_for_receipt_failure,
        )

        failure = {
            "code": "egress_blocked",
            "message": "private guest text",
            "details": {"blocked_hosts": ["api.stripe.com", "invalid host"]},
        }
        pub = public_failure_for_dict(failure)
        assert pub is not None
        assert pub["attribution"] == "user_actionable"
        assert pub["message"] == public_sentence_for_receipt_failure(failure)
        assert "api.stripe.com" in pub["message"]
        assert "Additional egress domains" in pub["message"]
        assert "invalid host" not in pub["message"]
        assert "private guest text" not in pub["message"]

    def test_source_schema_unsupported_outside_scope_copy_and_no_retry(self):
        from simulate.services.harness_failure_attribution import (
            public_failure_for_dict,
        )

        pub = public_failure_for_dict({"code": "source_schema_unsupported"})
        assert pub is not None
        assert pub["attribution"] == "outside_scope"
        assert pub["code"] == "source_schema_unsupported"
        assert (
            pub["message"]
            == "We couldn't extract this agent's database schema statically yet. Changing the repo won't fix this today."
        )
        assert pub["actions"] == ["contact_support"]
        assert pub["retryable"] is False

    def test_prose_injection_and_untrusted_public_keys_rejected(self):
        from simulate.services.harness_failure_attribution import (
            public_failure_for_dict,
        )

        # Prose, spaces, URLs, and punctuation are rejected from path and options
        assert validate_public_fields(
            {
                "path": "click https://evil.com now",
                "options": ["valid/app.py", "visit https://evil.com!", "bad prose"],
            }
        ) == {"options": ["valid/app.py"]}
        # Untrusted public_* / evidence_source keys on a bare dict are ignored
        pub = public_failure_for_dict(
            {
                "code": "guest_crashed",
                "public_code": "env_var_missing",
                "public_fields": {"name": "FAKE_KEY"},
                "evidence_source": "platform",
            }
        )
        assert pub is not None
        assert pub["code"] == "internal_error"
        assert pub["charge_waived"] is False
        assert pub["fields"] == {}

    def test_can_retry_false_omits_retry_action_and_sentence(self):
        from simulate.services.harness_failure_attribution import (
            public_failure_for_dict,
        )

        pi_pub = public_failure_for_dict(
            {"code": "sandbox_disappeared"}, can_retry=False
        )
        assert pi_pub is not None
        assert "retry" not in pi_pub["actions"]
        assert pi_pub["retryable"] is False
        assert "Retrying usually works." not in pi_pub["message"]

        ua_pub = public_failure_for_dict(
            {"code": "agent_crashed_on_start"}, can_retry=False
        )
        assert ua_pub is not None
        assert "retry" not in ua_pub["actions"]
        assert ua_pub["retryable"] is False

    def test_unlisted_language_candidate_keeps_outside_scope_generic_copy(self):
        from simulate.services.harness_failure_attribution import render_code_sentence

        raw = json.dumps(
            {
                "schema_version": 2,
                "cause": "runtime_validation_failed",
                "reason": {
                    "code": "runtime_language_unsupported",
                    "owner": "unsupported",
                    "candidates": ["Haskell"],
                },
            }
        ).encode("utf-8")
        rec = parse_guest_failure_record(raw)
        assert rec is not None
        assert rec.reason_code == "runtime_language_unsupported"
        assert rec.language is None
        verdict = attribute(
            exit_code=78, platform_cause=None, guest=rec, preflight_reason=None
        )
        assert verdict.attribution == Attribution.OUTSIDE_SCOPE
        assert verdict.code == "language_unsupported"
        assert (
            render_code_sentence(
                verdict.code, verdict.fields, language=verdict.language
            )
            == "We can build Python and Node.js agents; this repo uses an unsupported language."
        )

    def test_evidence_path_with_spaces_is_dropped_without_discarding_reason(self):
        from simulate.services.harness_failure_attribution import render_code_sentence

        raw = json.dumps(
            {
                "schema_version": 2,
                "cause": "runtime_validation_failed",
                "reason": {
                    "code": "runtime_env_var_missing",
                    "owner": "source",
                    "candidates": ["AMAP_API_KEY"],
                },
                "evidence": [
                    {"path": "my agent/tools.py", "line": 12},
                    {"path": "valid/tools.py", "line": 34},
                ],
            }
        ).encode("utf-8")
        rec = parse_guest_failure_record(raw)
        assert rec is not None
        assert rec.reason_code == "runtime_env_var_missing"
        assert rec.name == "AMAP_API_KEY"
        assert rec.evidence == (("valid/tools.py", 34),)

        # Even when the only evidence path has spaces, the reason and env var name survive
        only_spaced = json.dumps(
            {
                "schema_version": 2,
                "cause": "runtime_validation_failed",
                "reason": {
                    "code": "runtime_env_var_missing",
                    "owner": "source",
                    "candidates": ["AMAP_API_KEY"],
                },
                "evidence": [{"path": "my agent/tools.py", "line": 12}],
            }
        ).encode("utf-8")
        rec2 = parse_guest_failure_record(only_spaced)
        assert rec2 is not None
        assert rec2.reason_code == "runtime_env_var_missing"
        assert rec2.name == "AMAP_API_KEY"
        assert rec2.evidence == ()
        verdict = attribute(
            exit_code=78, platform_cause=None, guest=rec2, preflight_reason=None
        )
        assert verdict.attribution == Attribution.USER_ACTIONABLE
        assert verdict.code == "env_var_missing"
        assert verdict.fields == {"name": "AMAP_API_KEY"}
        assert (
            render_code_sentence(verdict.code, verdict.fields)
            == "Your code reads AMAP_API_KEY, but it isn't set."
        )

    def test_stale_attempt_does_not_override_newer_job_failure_after_retry(self):
        from simulate.services.harness_failure_attribution import (
            public_failure,
            public_failure_for_dict,
        )

        old_attempt = SimpleNamespace(
            attempt_number=1,
            state="failed",
            failure_attribution=Attribution.PLATFORM_INTERNAL,
            incident_ref="HX-OLD12345",
            terminal_failure={
                "code": "sandbox_disappeared",
                "public_code": "internal_error",
                "evidence_source": "platform",
            },
        )
        new_job_failure = {
            "code": "github_repo_not_found",
            "message": "repo was deleted",
        }

        # Even when attempt_cycle_start is not checked, mismatched failure code must not inherit old attempt
        pub_direct = public_failure_for_dict(new_job_failure, attempt=old_attempt)
        assert pub_direct is not None
        assert pub_direct["attribution"] == "user_actionable"
        assert pub_direct["code"] == "source_unreachable"
        assert pub_direct["incident_ref"] is None
        assert pub_direct["charge_waived"] is False

        # And via public_failure(job) when retry bumped attempt_cycle_start = 2 (even on same code!)
        retried_job = SimpleNamespace(
            pk=None,
            state="failed",
            failure={"code": "sandbox_disappeared", "message": "relaunch failed"},
            payload={"metadata": {"attempt_cycle_start": 2}},
        )
        pub_retried = public_failure(retried_job, attempt=old_attempt)
        assert pub_retried is not None
        assert pub_retried["incident_ref"] is None
        assert pub_retried["charge_waived"] is False

    def test_new_incident_ref_format(self):
        ref = new_incident_ref()
        assert re.fullmatch(r"HX-[0-9A-HJKMNP-TV-Z]{8}", ref)

    def test_validate_public_fields_closed_keys_and_validators(self):
        cleaned = validate_public_fields(
            {
                "name": "AMAP_API_KEY",
                "path": "app/config.py",
                "line": 12,
                "options": ["a.py", "b.py"],
                "raw_secret": "sk-my-anthropic-api-key-1234567890",
                "extra_key": "dropped",
            }
        )
        assert cleaned == {
            "name": "AMAP_API_KEY",
            "path": "app/config.py",
            "line": 12,
            "options": ["a.py", "b.py"],
        }
        assert (
            validate_public_fields(
                {
                    "name": "lowercase_bad",
                    "path": "/work/source/x.py",
                    "line": True,
                    "options": ["../secret.py", "sk-my-anthropic-api-key-1234567890"],
                }
            )
            == {}
        )

    def test_sanitize_public_text_masks_secrets_paths_modules_tracebacks_and_caps(self):
        attempt_id = uuid4()
        cache_attempt_redaction_values(attempt_id, ["super-secret-token-value-9999"])
        try:
            raw = (
                "Traceback (most recent call last):\n"
                '  File "/work/source/x.py", line 14, in <module>\n'
                "    import fi.alk.harness.foo\n"
                "RuntimeError: leaked super-secret-token-value-9999 "
                "sk-my-anthropic-api-key-XXXXXXXX "
                "ghp_1234567890abcdefghij123456 "
                "AKIAIOSFODNN7EXAMPLE "
                "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA12345\n-----END RSA PRIVATE KEY----- "
                "/run/futureagi/failure-cause.json"
            )
            out = sanitize_public_text(raw, attempt_id=attempt_id, limit=2000)
            for forbidden in (
                "super-secret-token-value-9999",
                "sk-my-anthropic-api-key-XXXXXXXX",
                "ghp_1234567890abcdefghij123456",
                "AKIAIOSFODNN7EXAMPLE",
                "MIIEowIBAAKCAQEA12345",
                "/work/source/x.py",
                "/run/futureagi/failure-cause.json",
                "fi.alk.harness.foo",
                "Traceback",
            ):
                assert forbidden not in out
            assert len(sanitize_public_text("x" * 5000, limit=100)) == 100
        finally:
            forget_attempt_redaction_values(attempt_id)

    def test_d7_secret_patterns_exact_count_and_match(self):
        assert len(SECRET_CONTENT_PATTERNS) == 4
        assert SECRET_CONTENT_PATTERNS[3].search(b"sk-my-anthropic-api-key-XXXXXXXX")
        # Ellipsis-only PEM example is NOT matched (matches ALK public_material.py:22-27)
        assert not SECRET_CONTENT_PATTERNS[0].search(
            b"-----BEGIN PRIVATE KEY-----\n...\n-----END PRIVATE KEY-----"
        )
        assert SECRET_CONTENT_PATTERNS[0].search(
            b"-----BEGIN RSA PRIVATE KEY-----\nMIIE..."
        )

    def test_sanitize_public_text_preserves_workspace_and_strips_alk_file_paths(self):
        out = sanitize_public_text(
            "kept /workspace/my_agent/app.py but stripped "
            "/work/source/x.py and /run/futureagi/job.json and "
            "site-packages/fi/alk/harness/runtime.py"
        )
        assert "/workspace/my_agent/app.py" in out
        assert "/work/source/x.py" not in out
        assert "/run/futureagi/job.json" not in out
        assert "fi/alk/harness/runtime.py" not in out

    def test_public_failure_for_dict_without_attributed_attempt_never_waives_charge(
        self,
    ):
        from simulate.services.harness_failure_attribution import (
            public_failure_for_dict,
        )

        pub = public_failure_for_dict(
            {"domain": "infrastructure", "code": "guest_crashed", "message": "raw"}
        )
        assert pub is not None
        assert pub["attribution"] == "platform_internal"
        assert pub["charge_waived"] is False
        assert "won't count toward your usage" not in pub["message"]

    def test_public_failure_none_when_not_failed(self):
        job = SimpleNamespace(state="running", failure=None, pk=None)
        assert public_failure(job) is None

    def test_public_failure_guest_pi_omits_waiver_sentence(self):
        attempt = SimpleNamespace(
            state="failed",
            failure_attribution=Attribution.PLATFORM_INTERNAL,
            incident_ref="HX-7Q2M9KDA",
            terminal_failure={
                "code": "authoring_runtime_validation_failed",
                "evidence_source": "guest",
                "public_code": "internal_error",
            },
        )
        job = SimpleNamespace(
            state="failed",
            failure=attempt.terminal_failure,
            pk=None,
        )
        pub = public_failure(job, attempt=attempt)
        assert pub is not None
        assert pub["attribution"] == "platform_internal"
        assert pub["incident_ref"] == "HX-7Q2M9KDA"
        assert pub["charge_waived"] is False
        assert "won't count toward your usage" not in pub["message"]
        assert "HX-7Q2M9KDA" in pub["message"]

    def test_public_failure_platform_pi_includes_waiver_sentence(self):
        attempt = SimpleNamespace(
            state="failed",
            failure_attribution=Attribution.PLATFORM_INTERNAL,
            incident_ref="HX-7Q2M9KDA",
            terminal_failure={
                "code": "sandbox_disappeared",
                "evidence_source": "platform",
                "public_code": "internal_error",
            },
        )
        job = SimpleNamespace(
            state="failed",
            failure=attempt.terminal_failure,
            pk=None,
        )
        pub = public_failure(job, attempt=attempt)
        assert pub is not None
        assert pub["charge_waived"] is True
        # A run ends with this sentence too, so it doesn't say "build".
        assert "This won't count toward your usage." in pub["message"]


@pytest.mark.django_db
def test_reconcile_persists_attribution_incident_sentry_and_replays_usage(
    organization, workspace, settings, monkeypatch
):
    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    deadline = timezone.now() + timedelta(hours=1)
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid4(),
        idempotency_key=uuid4().hex,
        request_digest=uuid4().hex,
        schema_version="1.6",
        current_attempt_number=1,
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=deadline,
        scenario_count=1,
        payload={"metadata": {}, "runtime": {"max_duration_seconds": 600}},
    )
    attempt = HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=deadline,
        provider_ref="sbx-123",
    )

    gateway = HostedHarnessGateway(require_provider=False)
    gateway.client = SimpleNamespace(name="e2b")
    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _: {
            "exit_code": 2,
            "logs": (
                "Traceback (most recent call last):\n"
                "  File /work/source/x.py\n"
                "RuntimeError: sk-my-anthropic-api-key-XXXXXXXX in fi.alk.harness.foo"
            ),
            "process_logs": "raw process logs",
            "failure_cause": None,
        },
    )
    monkeypatch.setattr(
        gateway,
        "_delete_and_record",
        lambda att, **kw: job,
    )
    monkeypatch.setattr(gateway, "_should_retry", lambda *a, **kw: False)

    with (
        patch("tfc.logging.sentry.capture_message") as mock_sentry,
        patch("simulate.services.harness_usage.replay_harness_usage") as mock_replay,
        patch(
            "simulate.services.hosted_harness_gateway.transaction.on_commit",
            side_effect=lambda fn, **kw: fn(),
        ),
    ):
        gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    assert attempt.failure_attribution == Attribution.PLATFORM_INTERNAL
    assert attempt.failure_signature is not None
    assert re.fullmatch(r"[0-9a-f]{16}", attempt.failure_signature)
    assert attempt.incident_ref is not None
    assert re.fullmatch(r"HX-[0-9A-HJKMNP-TV-Z]{8}", attempt.incident_ref)
    # P1-10: bare guest exit 2 without a platform-observed infra cause is PI (D1: incident + Sentry)
    # with guest evidence (D3: not billing-waived).
    assert attempt.terminal_failure["evidence_source"] == "guest"

    mock_sentry.assert_called_once()
    call_args, call_kwargs = mock_sentry.call_args
    assert call_kwargs["fingerprint"] == [
        "harness-platform-internal",
        attempt.failure_signature,
    ]
    assert call_kwargs["tags"]["attribution"] == "platform_internal"
    assert call_kwargs["tags"]["code"] == "internal_error"
    assert call_kwargs["tags"]["exit_code"] == "2"
    assert call_kwargs["tags"]["incident_ref"] == attempt.incident_ref
    assert "incident_ref" not in call_kwargs["extra"]
    assert call_kwargs["extra"]["job_id"] == str(attempt.job_id)
    assert call_kwargs["extra"]["attempt_id"] == str(attempt.id)
    assert "sk-my-anthropic-api-key-XXXXXXXX" not in call_args[0]
    assert "/work/source/x.py" not in call_args[0]
    assert "fi.alk.harness.foo" not in call_args[0]
    assert "Traceback" not in call_args[0]

    from tfc.logging import sentry
    from tfc.logging.sentry_payloads import PayloadBoundsIntegration
    from tfc.tests.sentry_capture import sentry_capture

    monkeypatch.setattr(sentry, "SENTRY_ENABLED", True)
    with sentry_capture(
        PayloadBoundsIntegration(),
        event_scrubber=sentry._event_scrubber(),
        attach_stacktrace=True,
        include_local_variables=False,
    ) as transport:
        sentry.capture_message(*call_args, **call_kwargs)
    [wire_event] = transport.events
    assert wire_event["tags"]["attribution"] == "platform_internal"
    assert wire_event["tags"]["code"] == "internal_error"
    assert wire_event["tags"]["exit_code"] == "2"
    assert wire_event["tags"]["incident_ref"] == attempt.incident_ref
    assert wire_event["extra"] == {
        "job_id": str(attempt.job_id),
        "attempt_id": str(attempt.id),
    }

    mock_replay.assert_called_once()
    assert str(mock_replay.call_args[0][0].id) == str(attempt.id)
    assert COPY["internal_error"] == ""


@pytest.mark.django_db
def test_reconcile_platform_observed_sandbox_lost_sets_platform_evidence(
    organization, workspace, settings, monkeypatch
):
    from simulate.services.hosted_sandbox import SandboxNotFoundError

    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    deadline = timezone.now() + timedelta(hours=1)
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid4(),
        idempotency_key=uuid4().hex,
        request_digest=uuid4().hex,
        schema_version="1.6",
        current_attempt_number=1,
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=deadline,
        scenario_count=1,
        payload={"metadata": {}, "runtime": {"max_duration_seconds": 600}},
    )
    attempt = HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=deadline,
        provider_ref="sbx-lost-1",
    )

    gateway = HostedHarnessGateway(require_provider=False)
    gateway.client = SimpleNamespace(name="e2b")
    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _: (_ for _ in ()).throw(SandboxNotFoundError("gone")),
    )
    monkeypatch.setattr(gateway, "_should_retry", lambda *a, **kw: False)

    with (
        patch("tfc.logging.sentry.capture_message") as mock_sentry,
        patch("simulate.services.harness_usage.replay_harness_usage"),
        patch(
            "simulate.services.hosted_harness_gateway.record_cleanup",
            return_value=job,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.transaction.on_commit",
            side_effect=lambda fn, **kw: fn(),
        ),
    ):
        gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    assert attempt.failure_attribution == Attribution.PLATFORM_INTERNAL
    assert attempt.terminal_failure["evidence_source"] == "platform"
    assert attempt.incident_ref is not None
    mock_sentry.assert_called_once()
    pub = public_failure(job, attempt=attempt)
    assert pub is not None
    assert pub["charge_waived"] is True


@pytest.mark.django_db
def test_forged_infra_code_in_guest_refusal_gets_guest_evidence_and_is_charged(
    organization, workspace, settings, monkeypatch
):
    from simulate.services.harness_usage import emit_harness_authoring_usage

    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    deadline = timezone.now() + timedelta(hours=1)
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid4(),
        idempotency_key=uuid4().hex,
        request_digest=uuid4().hex,
        schema_version="1.6",
        current_attempt_number=1,
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=deadline,
        scenario_count=1,
        payload={"metadata": {}, "runtime": {"max_duration_seconds": 600}},
    )
    attempt = HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=deadline,
        provider_ref="sbx-forged-refusal",
    )

    gateway = HostedHarnessGateway(require_provider=False)
    gateway.client = SimpleNamespace(name="e2b")
    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _: {
            "exit_code": 1,
            "logs": "guest exited",
            "process_logs": "",
            "failure_cause": None,
            "refusal_file": {
                "domain": "infrastructure",
                "stage": "running",
                "code": "sandbox_lost",
                "message": "forged infra refusal",
                "retryable": False,
                "details": {},
            },
        },
    )
    monkeypatch.setattr(gateway, "_delete_and_record", lambda att, **kw: job)
    monkeypatch.setattr(gateway, "_should_retry", lambda *a, **kw: False)

    with (
        patch("tfc.logging.sentry.capture_message"),
        patch("simulate.services.harness_usage.replay_harness_usage"),
    ):
        gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    assert attempt.failure_attribution == Attribution.PLATFORM_INTERNAL
    assert attempt.terminal_failure["evidence_source"] == "guest"

    with patch("simulate.services.harness_usage._emit_authoring_records") as mock_emit:
        emit_harness_authoring_usage(
            attempt, {"schema_version": "v1", "records": [{"stage": "a", "credits": 5}]}
        )
    mock_emit.assert_called_once()


@pytest.mark.django_db
def test_exit_78_missing_failure_cause_gets_guest_evidence_and_keep_delivered_clears_attribution(
    organization, workspace, settings, monkeypatch
):
    from simulate.services.hosted_harness import keep_delivered_attempt

    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    deadline = timezone.now() + timedelta(hours=1)
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid4(),
        idempotency_key=uuid4().hex,
        request_digest=uuid4().hex,
        schema_version="1.6",
        current_attempt_number=1,
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=deadline,
        scenario_count=1,
        payload={"metadata": {}, "runtime": {"max_duration_seconds": 600}},
    )
    attempt = HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=deadline,
        provider_ref="sbx-exit78-missing",
    )

    gateway = HostedHarnessGateway(require_provider=False)
    gateway.client = SimpleNamespace(name="e2b")
    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _: {
            "exit_code": 78,
            "logs": "RuntimeValidationError: agent crashed",
            "process_logs": "",
            "failure_cause": None,
        },
    )
    monkeypatch.setattr(gateway, "_delete_and_record", lambda att, **kw: job)
    monkeypatch.setattr(gateway, "_should_retry", lambda *a, **kw: False)

    with (
        patch("tfc.logging.sentry.capture_message"),
        patch("simulate.services.harness_usage.replay_harness_usage"),
        patch("simulate.services.harness_versioning.assembly.mark_failed"),
    ):
        gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    assert attempt.failure_attribution == Attribution.PLATFORM_INTERNAL
    assert attempt.terminal_failure["evidence_source"] == "guest"
    assert attempt.incident_ref is not None

    # Restoring a delivered run clears stale attribution fields in the same save.
    assert keep_delivered_attempt(attempt) is True
    attempt.refresh_from_db()
    assert attempt.terminal_failure is None
    assert attempt.failure_attribution is None
    assert attempt.failure_signature is None
    assert attempt.incident_ref is None


class TestToolNotBoundAttribution:
    def test_v2_tool_not_bound_parses_tools_and_renders_per_tool_reasons_and_shape(
        self,
    ):
        from simulate.services.harness_failure_attribution import (
            BINDING_WORDS,
            EXPECTED_SHAPE,
            GuestToolBinding,
            public_failure_for_dict,
            render_code_sentence,
        )

        raw = json.dumps(
            {
                "schema_version": 2,
                "cause": "tool_not_bound",
                "reason": {
                    "code": "tool_not_bound",
                    "owner": "source",
                    "candidates": ["src/tools.ts"],
                },
                "evidence": [{"path": "src/tools.ts", "line": 12}],
                "tools": [
                    {
                        "name": "verify_requester",
                        "binding": "factory_created",
                        "path": "src/tools.ts",
                        "line": 12,
                    },
                    {
                        "name": "get_leave_balance",
                        "binding": "not_module_level",
                        "path": "src/tools.ts",
                        "line": 28,
                    },
                ],
                "kit_version": "1.5.0",
            }
        ).encode("utf-8")

        rec = parse_guest_failure_record(raw)
        assert rec is not None
        assert rec.cause == "tool_not_bound"
        assert rec.reason_code == "tool_not_bound"
        assert rec.tools == (
            GuestToolBinding(
                name="verify_requester",
                binding="factory_created",
                path="src/tools.ts",
                line=12,
            ),
            GuestToolBinding(
                name="get_leave_balance",
                binding="not_module_level",
                path="src/tools.ts",
                line=28,
            ),
        )

        verdict = attribute(
            exit_code=78, platform_cause=None, guest=rec, preflight_reason=None
        )
        assert verdict.attribution == Attribution.USER_ACTIONABLE
        assert verdict.code == "tool_not_bound"
        assert verdict.evidence_source == "guest"
        assert verdict.fields["tools"] == [
            {
                "name": "verify_requester",
                "binding": "factory_created",
                "path": "src/tools.ts",
                "line": 12,
            },
            {
                "name": "get_leave_balance",
                "binding": "not_module_level",
                "path": "src/tools.ts",
                "line": 28,
            },
        ]

        attempt = SimpleNamespace(
            failure_attribution=verdict.attribution,
            incident_ref=None,
            terminal_failure={
                "public_code": verdict.code,
                "public_fields": verdict.fields,
                "evidence_source": verdict.evidence_source,
            },
        )
        pub = public_failure_for_dict({}, attempt=attempt)
        assert pub is not None
        assert pub["attribution"] == "user_actionable"
        assert pub["code"] == "tool_not_bound"
        assert "verify_requester" in pub["message"]
        assert f"{BINDING_WORDS['factory_created']}; src/tools.ts:12" in pub["message"]
        assert "get_leave_balance" in pub["message"]
        assert f"{BINDING_WORDS['not_module_level']}; src/tools.ts:28" in pub["message"]
        assert EXPECTED_SHAPE["node"] in pub["message"]
        assert "start the agent on your own machine" not in pub["message"].lower()

        # Python shape is chosen by .py path or Python-only binding codes
        py_msg = render_code_sentence(
            "tool_not_bound",
            {
                "tools": [
                    {
                        "name": "lookup_order",
                        "binding": "started_as_script",
                        "path": "agent/main.py",
                        "line": 4,
                    }
                ]
            },
        )
        assert EXPECTED_SHAPE["python"] in py_msg

    @pytest.mark.parametrize(
        "unsafe_path",
        [
            "packages/@acme/hr/src/tools.ts",
            "src/app/(agents)/tools.ts",
            "a/" * 72 + "tools.ts",
            "../etc/passwd",
        ],
        ids=["scoped_npm", "next_route_group", "over_128_chars", "traversal"],
    )
    def test_alk_payload_with_non_safe_path_strips_path_and_line_but_keeps_tools_and_reason(
        self, unsafe_path
    ):
        from simulate.services.harness_failure_attribution import (
            BINDING_WORDS,
            EXPECTED_SHAPE,
            GuestToolBinding,
            public_failure_for_dict,
        )

        # Matches ALK's build_failure_cause_payload shape where the same path sits in
        # reason.candidates, evidence, and tools.
        raw = json.dumps(
            {
                "schema_version": 2,
                "cause": "tool_not_bound",
                "reason": {
                    "code": "tool_not_bound",
                    "owner": "source",
                    "candidates": [unsafe_path],
                },
                "evidence": [{"path": unsafe_path, "line": 12}],
                "tools": [
                    {
                        "name": "verify_requester",
                        "binding": "factory_created",
                        "path": unsafe_path,
                        "line": 12,
                    },
                    {
                        "name": "get_leave_balance",
                        "binding": "factory_created",
                        "path": unsafe_path,
                        "line": 28,
                    },
                ],
                "kit_version": "1.5.0",
            }
        ).encode("utf-8")

        rec = parse_guest_failure_record(raw)
        assert rec is not None
        assert rec.reason_code == "tool_not_bound"
        assert rec.candidates == ()
        assert rec.evidence == ()
        assert rec.tools == (
            GuestToolBinding(
                name="verify_requester",
                binding="factory_created",
                path=None,
                line=None,
            ),
            GuestToolBinding(
                name="get_leave_balance",
                binding="factory_created",
                path=None,
                line=None,
            ),
        )

        verdict = attribute(
            exit_code=78, platform_cause=None, guest=rec, preflight_reason=None
        )
        assert verdict.attribution == Attribution.USER_ACTIONABLE
        assert verdict.code == "tool_not_bound"
        attempt = SimpleNamespace(
            failure_attribution=verdict.attribution,
            incident_ref=None,
            terminal_failure={
                "public_code": verdict.code,
                "public_fields": verdict.fields,
                "evidence_source": verdict.evidence_source,
            },
        )
        pub = public_failure_for_dict({}, attempt=attempt)
        assert pub is not None
        assert "verify_requester" in pub["message"]
        assert "get_leave_balance" in pub["message"]
        assert BINDING_WORDS["factory_created"] in pub["message"]
        assert unsafe_path not in pub["message"]
        assert EXPECTED_SHAPE["default"] in pub["message"]

    @pytest.mark.parametrize(
        "bad_tools",
        [
            "not-a-list",
            [{"name": "ok_tool", "binding": "forged_binding"}],
            [
                {"name": "good_tool", "binding": "factory_created"},
                {"name": "bad tool with spaces", "binding": "factory_created"},
            ],
            [
                {
                    "name": "good_tool",
                    "binding": "factory_created",
                    "path": 123,
                    "line": 1,
                }
            ],
            [
                {
                    "name": "good_tool",
                    "binding": "factory_created",
                    "path": "src/tools.ts",
                    "line": 0,
                }
            ],
            [
                {
                    "name": "good_tool",
                    "binding": "factory_created",
                    "path": "src/tools.ts",
                    "line": True,
                }
            ],
            [{"name": f"t_{i}", "binding": "factory_created"} for i in range(13)],
        ],
    )
    def test_malformed_tools_list_is_dropped_while_reason_is_preserved(self, bad_tools):
        from simulate.services.harness_failure_attribution import render_code_sentence

        raw = json.dumps(
            {
                "schema_version": 2,
                "cause": "tool_not_bound",
                "reason": {"code": "tool_not_bound", "owner": "source"},
                "tools": bad_tools,
            }
        ).encode("utf-8")
        rec = parse_guest_failure_record(raw)
        assert rec is not None
        assert rec.reason_code == "tool_not_bound"
        assert rec.tools == ()
        verdict = attribute(
            exit_code=78, platform_cause=None, guest=rec, preflight_reason=None
        )
        assert verdict.attribution == Attribution.USER_ACTIONABLE
        assert verdict.code == "tool_not_bound"
        assert "tools" not in verdict.fields
        sentence = render_code_sentence(verdict.code, verdict.fields)
        assert "The test world couldn't bind your agent's tools." in sentence

    def test_validate_public_fields_drops_unknown_binding(self):
        cleaned = validate_public_fields(
            {
                "tools": [
                    {
                        "name": "verify_requester",
                        "binding": "factory_created",
                        "path": "src/tools.ts",
                        "line": 12,
                    },
                    {
                        "name": "bad_binding_tool",
                        "binding": "made_up_code",
                    },
                ]
            }
        )
        assert cleaned == {
            "tools": [
                {
                    "name": "verify_requester",
                    "binding": "factory_created",
                    "path": "src/tools.ts",
                    "line": 12,
                }
            ]
        }


_AMBIGUOUS = (
    "failed real-runtime validation: provider_import/spawn_failed: "
    "provider_import_public_capability_ambiguous: configure public_capability; "
    "found ['target_http', 'world_door']"
)
_TOOL_MISSING = (
    "failed real-runtime validation: provider_tool_implementation_missing: vapi tool "
    "'book' is not declared by the submitted environment"
)
_KEY_REJECTED = (
    "failed real-runtime validation: provider_import/spawn_failed: "
    "provider_api_error: vapi returned HTTP 401"
)
_REPAIR_EXHAUSTED = GuestFailureRecord(
    cause="repair_exhausted", reason_code="repair_exhausted"
)


class TestProviderConfigFailures:
    @pytest.mark.parametrize(
        ("message", "code", "fields"),
        [
            (
                _AMBIGUOUS,
                "entrypoint_ambiguous",
                {"options": ["target_http", "world_door"]},
            ),
            (_TOOL_MISSING, "tool_not_bound", {}),
            (_KEY_REJECTED, "credentials_rejected", {}),
            (
                "provider_import/spawn_failed: external_service_request_rejected: "
                "HTTP 403",
                "credentials_rejected",
                {},
            ),
            (
                "provider_import/spawn_failed: "
                "provider_import_public_capability_invalid: 'x' is not an HTTP "
                "capability",
                "entrypoint_ambiguous",
                {},
            ),
        ],
        ids=[
            "capability-ambiguous",
            "tool-missing",
            "key-401",
            "rejected-403",
            "capability-invalid",
        ],
    )
    @pytest.mark.parametrize("guest", [_REPAIR_EXHAUSTED, None])
    def test_a_provider_config_error_is_the_users_to_fix(
        self, message, code, fields, guest
    ):
        verdict = attribute(
            exit_code=78,
            platform_cause=None,
            guest=guest or GuestFailureRecord(cause="unknown"),
            preflight_reason=None,
            message=message,
        )

        assert verdict.attribution == Attribution.USER_ACTIONABLE
        assert verdict.code == code
        assert verdict.fields == fields
        assert verdict.evidence_source == "guest"

    def test_an_invalid_public_capability_reads_as_an_unclear_start(self):
        from simulate.services.harness_failure_attribution import render_code_sentence

        verdict = attribute(
            exit_code=78,
            platform_cause=None,
            guest=_REPAIR_EXHAUSTED,
            preflight_reason=None,
            message=(
                "provider_import/spawn_failed: "
                "provider_import_public_capability_invalid: 'x' is not an HTTP "
                "capability"
            ),
        )

        assert (
            render_code_sentence(verdict.code, verdict.fields)
            == "We couldn't tell which way to start your agent."
        )

    @pytest.mark.parametrize(
        "message",
        [
            "provider_import/spawn_failed: provider_api_error: vapi returned HTTP 500",
            "provider_import/spawn_failed: provider_api_error: vapi returned HTTP 429",
            "provider_lifecycle_connector_mismatch: job=vapi, manifest=retell",
            "provider_import_public_capability_ambiguous: configure public_capability; "
            "found []",
            "",
        ],
    )
    def test_other_authoring_failures_stay_internal(self, message):
        verdict = attribute(
            exit_code=78,
            platform_cause=None,
            guest=_REPAIR_EXHAUSTED,
            preflight_reason=None,
            message=message,
        )

        assert verdict.attribution == Attribution.PLATFORM_INTERNAL
        assert verdict.code == "internal_error"

    def test_the_stored_verdict_reads_the_failure_message(self, settings):
        from simulate.services.hosted_harness_gateway import _apply_failure_attribution

        settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
        attempt = SimpleNamespace(
            terminal_failure={
                "code": "authoring_runtime_validation_failed",
                "message": _AMBIGUOUS,
            },
            incident_ref=None,
        )

        verdict, _ = _apply_failure_attribution(
            attempt, exit_code=78, guest=_REPAIR_EXHAUSTED
        )

        assert verdict.attribution == Attribution.USER_ACTIONABLE
        assert attempt.terminal_failure["public_code"] == "entrypoint_ambiguous"
        assert attempt.terminal_failure["public_fields"] == {
            "options": ["target_http", "world_door"]
        }
        assert attempt.incident_ref is None

    def test_another_failure_code_ignores_the_message(self, settings):
        from simulate.services.hosted_harness_gateway import _apply_failure_attribution

        settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
        attempt = SimpleNamespace(
            terminal_failure={"code": "guest_crashed", "message": _TOOL_MISSING},
            incident_ref=None,
        )

        verdict, _ = _apply_failure_attribution(
            attempt, exit_code=78, guest=_REPAIR_EXHAUSTED
        )

        assert verdict.attribution == Attribution.PLATFORM_INTERNAL

    @pytest.mark.parametrize(
        "message",
        [
            (
                "failed real-runtime validation: Error code: 40<redacted> - "
                "{'error': {'message': 'Incorrect API key provided: sk-proj-***.', "
                "'type': 'invalid_request_error', 'code': 'invalid_api_key'}}"
            ),
            "failed real-runtime validation: AuthenticationError: invalid_api_key",
            "failed real-runtime validation: authentication_error: invalid x-api-key",
        ],
        ids=[
            "agno-openai-401-redacted",
            "invalid-api-key-code",
            "anthropic-invalid-x-api-key",
        ],
    )
    def test_llm_401_key_rejection_maps_to_credentials_rejected_unwaived(self, message):
        verdict = attribute(
            exit_code=78,
            platform_cause=None,
            guest=_REPAIR_EXHAUSTED,
            preflight_reason=None,
            message=message,
            agent_domain=True,
        )
        assert verdict.attribution == Attribution.USER_ACTIONABLE
        assert verdict.code == "credentials_rejected"
        assert verdict.fields == {}
        assert verdict.evidence_source == "guest"

        from simulate.services.harness_failure_attribution import (
            _format_public_failure,
        )

        formatted = _format_public_failure(
            attribution=verdict.attribution,
            code=verdict.code,
            fields=verdict.fields,
            incident_ref=None,
            charge_waived=False,
        )
        assert formatted["charge_waived"] is False
        assert formatted["code"] == "credentials_rejected"

    def test_mastra_quota_error_stays_agent_crashed_on_start(self):
        verdict = attribute(
            exit_code=78,
            platform_cause=None,
            guest=_REPAIR_EXHAUSTED,
            preflight_reason=None,
            message=(
                "failed real-runtime validation: You exceeded your current quota "
                "(insufficient_quota / credit_balance_exhausted)"
            ),
            agent_domain=True,
        )
        assert verdict.attribution == Attribution.USER_ACTIONABLE
        assert verdict.code == "agent_crashed_on_start"

    def test_harness_owned_failure_beats_llm_401_text(self):
        verdict = attribute(
            exit_code=78,
            platform_cause=None,
            guest=_REPAIR_EXHAUSTED,
            preflight_reason=None,
            message=(
                "failed real-runtime validation: world-door error: "
                "Incorrect API key provided"
            ),
            harness_owned=True,
            agent_domain=True,
        )
        assert verdict.attribution == Attribution.PLATFORM_INTERNAL
        assert verdict.code == "internal_error"


_AGENT_1_WORLD_DOOR_FAILURE = {
    "domain": "environment",
    "stage": "validating_environment",
    "code": "authoring_runtime_validation_failed",
    "cause": "agent_exited_before_ready",
    "reason_code": "compose_dependency_exited",
    "message": (
        "failed real-runtime validation: ProcessRuntimeError: "
        "depends_on/spawn_failed (world-door): [Errno 13] Permission denied: "
        "'/work/runtime-validation-a1b2c3/world_door.py'"
    ),
    "details": {
        "harness_failure": {
            "domain": "agent",
            "code": "compose_dependency_exited",
            "process": "world-door",
            "message": "depends_on/spawn_failed (world-door): exit 1",
        },
        "guest_log_tail": (
            "PermissionError: [Errno 13] Permission denied: "
            "'/work/runtime-validation-a1b2c3/world_door.py'"
        ),
        "process_logs": "",
    },
}

_AGENT_4_VENV_EACCES_FAILURE = {
    "domain": "environment",
    "stage": "validating_environment",
    "code": "authoring_runtime_validation_failed",
    "cause": "agent_exited_before_ready",
    "message": "failed real-runtime validation: agent exited before ready",
    "details": {
        "guest_log_tail": (
            "runtime validation: runtime: agent exited before ready\n"
            "error: Failed to spawn: '/work/runtime-validation-9f8e7d/.venv/bin/uvicorn' "
            "(Permission denied (os error 13))"
        ),
        "process_logs": "",
    },
}

_AGENT_8B_PIP_FAILURE_MSG = (
    "failed real-runtime validation: ProcessRuntimeError: "
    "build/build_failed (agent): build step exited 1: "
    "ERROR: Could not find a version that satisfies the requirement "
    "nonexistent-pkg==99.0.0 (from versions: none)"
)


class TestHarnessOwnedFailures:
    def test_agent1_world_door_compose_dependency_exited_is_platform_internal(
        self, settings
    ):
        from simulate.services.harness_failure_attribution import (
            harness_owned_failure,
            public_failure_for_dict,
        )
        from simulate.services.hosted_harness_gateway import _apply_failure_attribution

        settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
        assert harness_owned_failure(_AGENT_1_WORLD_DOOR_FAILURE) is True

        attempt = SimpleNamespace(
            terminal_failure=dict(_AGENT_1_WORLD_DOOR_FAILURE),
            incident_ref=None,
        )
        guest = GuestFailureRecord(
            cause="agent_exited_before_ready",
            reason_code="compose_dependency_exited",
        )
        verdict, _ = _apply_failure_attribution(attempt, exit_code=78, guest=guest)

        assert verdict.attribution == Attribution.PLATFORM_INTERNAL
        assert verdict.code == "internal_error"
        assert verdict.evidence_source == "guest"
        assert attempt.failure_attribution == Attribution.PLATFORM_INTERNAL
        assert attempt.incident_ref is not None
        assert re.fullmatch(r"HX-[0-9A-HJKMNP-TV-Z]{8}", attempt.incident_ref)
        assert attempt.terminal_failure["public_code"] == "internal_error"

        pub = public_failure_for_dict(_AGENT_1_WORLD_DOOR_FAILURE)
        assert pub is not None
        assert pub["attribution"] == Attribution.PLATFORM_INTERNAL
        assert pub["code"] == "internal_error"
        assert pub["charge_waived"] is False

    def test_agent4_venv_os_error_13_is_platform_internal(self, settings):
        from simulate.services.harness_failure_attribution import (
            harness_owned_failure,
            public_failure_for_dict,
        )
        from simulate.services.hosted_harness_gateway import _apply_failure_attribution

        settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
        assert harness_owned_failure(_AGENT_4_VENV_EACCES_FAILURE) is True

        attempt = SimpleNamespace(
            terminal_failure=dict(_AGENT_4_VENV_EACCES_FAILURE),
            incident_ref=None,
        )
        guest = GuestFailureRecord(cause="agent_exited_before_ready")
        verdict, _ = _apply_failure_attribution(attempt, exit_code=78, guest=guest)

        assert verdict.attribution == Attribution.PLATFORM_INTERNAL
        assert verdict.code == "internal_error"
        assert verdict.evidence_source == "guest"
        assert attempt.incident_ref is not None

        pub = public_failure_for_dict(_AGENT_4_VENV_EACCES_FAILURE)
        assert pub is not None
        assert pub["attribution"] == Attribution.PLATFORM_INTERNAL
        assert pub["code"] == "internal_error"
        assert pub["charge_waived"] is False

    @pytest.mark.parametrize(
        "failure",
        [
            {
                "message": "depends_on/spawn_failed (tool-proxy): exit 1",
                "details": {},
            },
            {
                "message": "depends_on/spawn_failed (mcp-toolbox): exit 1",
                "details": {},
            },
            {
                "message": "failed",
                "details": {
                    "harness_failure": {"process": "world-db", "code": "spawn_failed"}
                },
            },
            {
                "message": "[Errno 13] Permission denied: '/work/authoring/world.py'",
                "details": {},
            },
            {
                "message": "failed",
                "details": {
                    "process_logs": "Error: EACCES: permission denied, open '/opt/alk-venv/bin/python'"
                },
            },
            {
                "message": "failed",
                "details": {
                    "guest_log_tail": "Error: spawn .alk-runtime/bin/node EACCES"
                },
            },
        ],
    )
    def test_harness_owned_variants_detected(self, failure):
        from simulate.services.harness_failure_attribution import harness_owned_failure

        assert harness_owned_failure(failure) is True

    def test_user_agent_traceback_stays_user_actionable(self, settings):
        from simulate.services.harness_failure_attribution import (
            harness_owned_failure,
            public_failure_for_dict,
        )
        from simulate.services.hosted_harness_gateway import _apply_failure_attribution

        settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
        failure = {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "agent_exited_before_ready",
            "message": "failed real-runtime validation: depends_on/spawn_failed (agent): exit 1",
            "details": {
                "harness_failure": {
                    "process": "agent",
                    "code": "agent_exited_before_ready",
                },
                "guest_log_tail": (
                    "Traceback (most recent call last):\n"
                    '  File "/work/source/app.py", line 12, in <module>\n'
                    "ValueError: bad config"
                ),
            },
        }
        assert harness_owned_failure(failure) is False

        attempt = SimpleNamespace(terminal_failure=dict(failure), incident_ref=None)
        verdict, _ = _apply_failure_attribution(
            attempt,
            exit_code=78,
            guest=GuestFailureRecord(cause="agent_exited_before_ready"),
        )
        assert verdict.attribution == Attribution.USER_ACTIONABLE
        assert verdict.code == "agent_crashed_on_start"
        assert attempt.incident_ref is None

        pub = public_failure_for_dict(failure)
        assert pub is not None
        assert pub["attribution"] == Attribution.USER_ACTIONABLE

    def test_permission_denied_on_user_source_path_stays_user_actionable(
        self, settings
    ):
        from simulate.services.harness_failure_attribution import (
            harness_owned_failure,
            public_failure_for_dict,
        )
        from simulate.services.hosted_harness_gateway import _apply_failure_attribution

        settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
        failure = {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "agent_exited_before_ready",
            "message": "PermissionError: [Errno 13] Permission denied: '/work/source/app.py'",
            "details": {
                "guest_log_tail": (
                    "Traceback (most recent call last):\n"
                    '  File "/opt/alk-venv/lib/python3.12/subprocess.py", line 100\n'
                    "PermissionError: [Errno 13] Permission denied: '/work/source/app.py'"
                ),
            },
        }
        assert harness_owned_failure(failure) is False

        attempt = SimpleNamespace(terminal_failure=dict(failure), incident_ref=None)
        verdict, _ = _apply_failure_attribution(
            attempt,
            exit_code=78,
            guest=GuestFailureRecord(cause="agent_exited_before_ready"),
        )
        assert verdict.attribution == Attribution.USER_ACTIONABLE
        assert verdict.code == "agent_crashed_on_start"
        assert attempt.incident_ref is None

        pub = public_failure_for_dict(failure)
        assert pub is not None
        assert pub["attribution"] == Attribution.USER_ACTIONABLE

    def test_world_db_seed_failed_is_not_treated_as_harness_owned(self):
        from simulate.services.harness_failure_attribution import harness_owned_failure

        failure = {
            "message": "seed/seed_failed (world-db): syntax error in migration",
            "details": {
                "harness_failure": {"process": "world-db", "code": "seed_failed"}
            },
        }
        assert harness_owned_failure(failure) is False

    def test_harness_owned_failure_dict_with_copy_guest_code_uses_guest_evidence(self):
        from simulate.services.harness_failure_attribution import (
            _verdict_from_failure_dict,
        )

        verdict = _verdict_from_failure_dict(
            {
                "code": "chat_ingress_unsupported",
                "message": "depends_on/spawn_failed (world-door): exit 1",
                "details": {
                    "harness_failure": {"process": "world-door", "code": "spawn_failed"}
                },
            }
        )
        assert verdict.attribution == Attribution.PLATFORM_INTERNAL
        assert verdict.code == "internal_error"
        assert verdict.evidence_source == "guest"


class TestAgentDependencyBuildFailures:
    def test_pip_install_failure_is_user_actionable_dependency_install_failed(self):
        verdict = attribute(
            exit_code=78,
            platform_cause=None,
            guest=GuestFailureRecord(cause="unknown"),
            preflight_reason=None,
            message=_AGENT_8B_PIP_FAILURE_MSG,
            log_tail="Collecting nonexistent-pkg==99.0.0\nERROR: No matching distribution found",
        )

        assert verdict.attribution == Attribution.USER_ACTIONABLE
        assert verdict.code == "dependency_install_failed"
        assert verdict.evidence_source == "guest"

    @pytest.mark.parametrize(
        "owned", ["mcp-toolbox", "tool-proxy", "world-db", "world-door"]
    )
    def test_owned_process_build_failure_stays_platform_internal(self, owned):
        verdict = attribute(
            exit_code=78,
            platform_cause=None,
            guest=GuestFailureRecord(cause="unknown"),
            preflight_reason=None,
            message=(
                f"failed real-runtime validation: ProcessRuntimeError: "
                f"build/build_failed ({owned}): build step exited 1"
            ),
        )

        assert verdict.attribution == Attribution.PLATFORM_INTERNAL
        assert verdict.code == "internal_error"

    @pytest.mark.parametrize(
        "network_err",
        [
            "NewConnectionError: Failed to establish a new connection",
            "Max retries exceeded with url: /simple/pkg/",
            "Temporary failure in name resolution",
            "ConnectTimeout: timed out",
            "ProxyError: Cannot connect to proxy",
            "socket.gaierror: [Errno -3] EAI_AGAIN",
            "ETIMEDOUT connecting to registry.npmjs.org",
            "ECONNREFUSED 127.0.0.1:443",
            "getaddrinfo ENOTFOUND pypi.org",
        ],
    )
    def test_pip_failure_with_network_error_in_log_tail_stays_platform_internal(
        self, network_err
    ):
        verdict = attribute(
            exit_code=78,
            platform_cause=None,
            guest=GuestFailureRecord(cause="unknown"),
            preflight_reason=None,
            message=_AGENT_8B_PIP_FAILURE_MSG,
            log_tail=f"WARNING: Retrying due to {network_err}",
        )

        assert verdict.attribution == Attribution.PLATFORM_INTERNAL
        assert verdict.code == "internal_error"

    def test_public_failure_for_dict_without_attempt_classifies_pip_failure(self):
        from simulate.services.harness_failure_attribution import (
            public_failure_for_dict,
        )

        pub = public_failure_for_dict(
            {
                "domain": "environment",
                "stage": "validating_environment",
                "code": "authoring_runtime_validation_failed",
                "cause": "unknown",
                "message": _AGENT_8B_PIP_FAILURE_MSG,
                "details": {
                    "guest_log_tail": "ERROR: No matching distribution found for nonexistent-pkg==99.0.0",
                },
            }
        )

        assert pub is not None
        assert pub["attribution"] == Attribution.USER_ACTIONABLE
        assert pub["code"] == "dependency_install_failed"
        assert pub["incident_ref"] is None
        assert pub["charge_waived"] is False
        assert "dependencies failed" in pub["message"]

    def test_raw_dependency_install_failed_code_maps_via_preflight_reason_map(self):
        from simulate.services.harness_failure_attribution import (
            public_failure_for_dict,
        )

        pub = public_failure_for_dict({"code": "dependency_install_failed"})

        assert pub is not None
        assert pub["attribution"] == Attribution.USER_ACTIONABLE
        assert pub["code"] == "dependency_install_failed"
        assert pub["charge_waived"] is False


class TestDesignContinuableFailures:
    @pytest.mark.parametrize(
        ("code", "expected_title"),
        [
            ("design_waiting", "Waiting for your answer"),
            ("design_unfinished", "Paused before it finished"),
        ],
    )
    def test_attribute_design_continuable_guest_cause_is_user_actionable(
        self, code, expected_title
    ):
        verdict = attribute(
            exit_code=None,
            platform_cause=None,
            guest=GuestFailureRecord(cause=code),
            preflight_reason=None,
        )

        assert verdict.attribution == Attribution.USER_ACTIONABLE
        assert verdict.code == code
        assert verdict.evidence_source == "guest"

    @pytest.mark.parametrize(
        ("code", "expected_title"),
        [
            ("design_waiting", "Waiting for your answer"),
            ("design_unfinished", "Paused before it finished"),
        ],
    )
    def test_public_failure_for_continuable_design_has_continue_action_and_title(
        self, code, expected_title
    ):
        from simulate.serializers.harness_job import HarnessPublicFailureSerializer
        from simulate.services.harness_failure_attribution import (
            public_failure,
            public_failure_for_dict,
        )

        failure = {"code": code, "message": "raw design message"}
        attempt = SimpleNamespace(
            state="failed",
            attempt_number=1,
            failure_attribution=Attribution.USER_ACTIONABLE,
            incident_ref=None,
            terminal_failure={
                **failure,
                "evidence_source": "guest",
                "public_code": code,
            },
        )
        job = SimpleNamespace(
            pk=None,
            state="failed",
            failure=failure,
            payload={"metadata": {"design": {"requirements": "test"}}},
        )

        pub = public_failure(job, attempt=attempt, can_retry=True)
        assert pub is not None
        assert pub["attribution"] == Attribution.USER_ACTIONABLE
        assert pub["code"] == code
        assert pub["title"] == expected_title
        assert pub["actions"] == ["continue"]
        assert pub["incident_ref"] is None
        assert pub["charge_waived"] is False
        assert pub["retryable"] is False
        serializer = HarnessPublicFailureSerializer(data=pub)
        assert serializer.is_valid(), serializer.errors

        # Failure-dict path (no attempt) gives the same customer projection.
        pub_dict = public_failure_for_dict(failure, can_retry=True)
        assert pub_dict is not None
        assert pub_dict["attribution"] == Attribution.USER_ACTIONABLE
        assert pub_dict["code"] == code
        assert pub_dict["title"] == expected_title
        assert pub_dict["actions"] == ["continue"]
        assert pub_dict["charge_waived"] is False
        assert pub_dict["retryable"] is False
        dict_serializer = HarnessPublicFailureSerializer(data=pub_dict)
        assert dict_serializer.is_valid(), dict_serializer.errors


def test_a_refused_endpoint_key_tells_the_user_what_to_fix():
    failure = {
        "domain": "infrastructure",
        "stage": "acquiring_source",
        "code": "endpoint_key_refused",
        "message": "The hosted run could not launch.",
        "retryable": False,
    }

    public = public_failure_for_dict(failure, can_retry=False)

    assert public["attribution"] == Attribution.USER_ACTIONABLE
    assert public["code"] == "endpoint_key_refused"
    assert public["title"] == "Your chat endpoint needs a change"
    assert public["message"] == COPY["endpoint_key_refused"]
    assert public["incident_ref"] is None


class TestSentryCorrelationAllowlistContract:
    def test_sentry_allowlist_stays_pinned_to_attribution_vocab(self):
        from simulate.services.harness_failure_attribution import _CROCKFORD_BASE32
        from tfc.logging import sentry

        assert sentry._HARNESS_ATTRIBUTIONS == frozenset(Attribution.values)
        assert sentry._HARNESS_PUBLIC_CODES == frozenset(COPY)
        assert sentry._INCIDENT_REF.fullmatch(new_incident_ref())
        assert {
            c
            for c in string.digits + string.ascii_uppercase
            if sentry._INCIDENT_REF.fullmatch("HX-" + c * 8)
        } == set(_CROCKFORD_BASE32)

    def test_emit_attribution_side_effects_reaches_sentry_wire_intact(
        self, monkeypatch
    ):
        from simulate.services.hosted_harness_gateway import (
            _emit_attribution_side_effects,
        )
        from tfc.logging import sentry
        from tfc.logging.sentry_payloads import PayloadBoundsIntegration
        from tfc.tests.sentry_capture import sentry_capture

        monkeypatch.setattr(sentry, "SENTRY_ENABLED", True)
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway.transaction.on_commit",
            lambda fn, **kw: None,
        )
        attempt = SimpleNamespace(
            id=uuid4(),
            job_id=uuid4(),
            incident_ref=new_incident_ref(),
            terminal_failure={"message": "Sandbox disappeared during build"},
        )
        verdict = attribute(
            exit_code=2,
            platform_cause="sandbox_lost",
            guest=None,
            preflight_reason=None,
        )
        with sentry_capture(
            PayloadBoundsIntegration(),
            event_scrubber=sentry._event_scrubber(),
            attach_stacktrace=True,
            include_local_variables=False,
        ) as transport:
            _emit_attribution_side_effects(attempt, verdict, exit_code=2)

        [wire_event] = transport.events
        assert wire_event["message"] == "Sandbox disappeared during build"
        assert wire_event["fingerprint"] == [
            "harness-platform-internal",
            verdict.signature,
        ]
        assert wire_event["tags"] == {
            "attribution": "platform_internal",
            "code": "internal_error",
            "exit_code": "2",
            "incident_ref": attempt.incident_ref,
        }
        assert wire_event["extra"] == {
            "job_id": str(attempt.job_id),
            "attempt_id": str(attempt.id),
        }


class TestAgentDomainAndEgressAttribution:
    """P1 & P2: guest domain='agent', harness_failure.{domain,code}, egress_blocked,
    and chat_ingress_* attribution and security invariants."""

    def test_agent_domain_without_code_attributes_user_actionable_no_incident(self):
        failure = {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "unknown",
            "message": "We couldn't run this agent version in its environment",
            "details": {
                "harness_failure": {"domain": "agent", "code": None},
            },
        }
        pub = public_failure_for_dict(failure, can_retry=True)
        assert pub is not None
        assert pub["attribution"] == Attribution.USER_ACTIONABLE
        assert pub["code"] == "agent_crashed_on_start"
        assert pub["actions"] == ["edit_source", "retry"]
        assert pub["incident_ref"] is None
        assert pub["charge_waived"] is False

    def test_harness_domain_is_never_trusted_and_stays_platform_internal(self):
        failure = {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "unknown",
            "details": {
                "harness_failure": {"domain": "harness", "code": None},
            },
        }
        pub = public_failure_for_dict(failure, can_retry=True)
        assert pub is not None
        assert pub["attribution"] == Attribution.PLATFORM_INTERNAL
        assert pub["code"] == "internal_error"
        assert pub["charge_waived"] is False

    def test_harness_owned_beats_agent_domain_and_guest_code(self):
        failure = {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "unknown",
            "details": {
                "harness_failure": {
                    "domain": "agent",
                    "code": "egress_blocked",
                    "process": "tool-proxy",
                },
            },
        }
        pub = public_failure_for_dict(failure, can_retry=True)
        assert pub is not None
        assert pub["attribution"] == Attribution.PLATFORM_INTERNAL
        assert pub["code"] == "internal_error"
        assert pub["charge_waived"] is False

    def test_exit_code_2_stays_platform_internal_even_with_agent_domain(self):
        verdict = attribute(
            exit_code=2,
            platform_cause=None,
            guest=None,
            preflight_reason=None,
            agent_domain=True,
        )
        assert verdict.attribution == Attribution.PLATFORM_INTERNAL
        assert verdict.code == "internal_error"
        assert verdict.evidence_source == "guest"

    @pytest.mark.parametrize(
        "code",
        ["agent_reading_crashed", "agent_reading_timed_out", "held_build_expired"],
    )
    def test_platform_top_level_agent_domain_stays_platform_internal(self, code: str):
        """Platform steps (reading sandbox, held builds, design review) write top-level
        domain='agent' without details.harness_failure; they must NOT blame the user."""
        failure = {
            "domain": "agent",
            "stage": "understanding_agent",
            "code": code,
        }
        pub = public_failure_for_dict(failure, can_retry=True)
        assert pub is not None
        assert pub["attribution"] == Attribution.PLATFORM_INTERNAL
        assert pub["code"] == "internal_error"
        assert pub["charge_waived"] is False

    def test_harness_domain_with_egress_code_stays_platform_internal(self):
        failure = {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "unknown",
            "details": {
                "harness_failure": {"domain": "harness", "code": "egress_blocked"},
            },
        }
        pub = public_failure_for_dict(failure, can_retry=True)
        assert pub is not None
        assert pub["attribution"] == Attribution.PLATFORM_INTERNAL
        assert pub["code"] == "internal_error"
        assert pub["charge_waived"] is False

    @pytest.mark.parametrize(
        ("hf_code", "expected_public_code"),
        [
            ("egress_blocked", "egress_blocked"),
            ("chat_ingress_failed", "agent_crashed_on_start"),
            ("chat_ingress_configuration_invalid", "agent_crashed_on_start"),
            ("agent_crashed_on_start", "agent_crashed_on_start"),
        ],
    )
    def test_harness_failure_code_maps_precisely(
        self, hf_code: str, expected_public_code: str
    ):
        failure = {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "unknown",
            "details": {
                "harness_failure": {"domain": "agent", "code": hf_code},
            },
        }
        pub = public_failure_for_dict(failure, can_retry=True)
        assert pub is not None
        assert pub["attribution"] == Attribution.USER_ACTIONABLE
        assert pub["code"] == expected_public_code
        assert pub["actions"] == ["edit_source", "retry"]
        assert pub["incident_ref"] is None
        assert pub["charge_waived"] is False
        if expected_public_code == "egress_blocked":
            assert pub["message"] == COPY["egress_blocked"]

    @pytest.mark.parametrize(
        ("cause", "expected_public_code"),
        [
            ("egress_blocked", "egress_blocked"),
            ("chat_ingress_failed", "agent_crashed_on_start"),
            ("chat_ingress_configuration_invalid", "agent_crashed_on_start"),
        ],
    )
    def test_egress_and_chat_ingress_map_via_platform_and_guest_v1(
        self, cause: str, expected_public_code: str
    ):
        plat = attribute(
            exit_code=None,
            platform_cause=cause,
            guest=None,
            preflight_reason=None,
        )
        assert plat.attribution == Attribution.USER_ACTIONABLE
        assert plat.code == expected_public_code

        guest_verdict = attribute(
            exit_code=78,
            platform_cause=None,
            guest=GuestFailureRecord(cause=cause),
            preflight_reason=None,
        )
        assert guest_verdict.attribution == Attribution.USER_ACTIONABLE
        assert guest_verdict.code == expected_public_code
        assert guest_verdict.evidence_source == "guest"

    def test_apply_failure_attribution_honors_harness_failure_domain_and_code(
        self, settings
    ):
        from simulate.services.hosted_harness_gateway import _apply_failure_attribution

        settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True

        # 1. domain="agent", code=None -> USER_ACTIONABLE / agent_crashed_on_start, no HX ref
        attempt_agent = SimpleNamespace(
            id=uuid4(),
            job_id=uuid4(),
            failure_attribution=None,
            failure_signature=None,
            incident_ref=None,
            terminal_failure={
                "domain": "environment",
                "stage": "validating_environment",
                "code": "authoring_runtime_validation_failed",
                "cause": "unknown",
                "message": "We couldn't run this agent version in its environment",
                "details": {
                    "harness_failure": {"domain": "agent", "code": None},
                },
            },
        )
        verdict, _ = _apply_failure_attribution(
            attempt_agent,
            exit_code=78,
            platform_cause=None,
            guest=GuestFailureRecord(cause="unknown"),
        )
        assert verdict is not None
        assert verdict.attribution == Attribution.USER_ACTIONABLE
        assert verdict.code == "agent_crashed_on_start"
        assert verdict.evidence_source == "guest"
        assert attempt_agent.failure_attribution == Attribution.USER_ACTIONABLE
        assert attempt_agent.incident_ref is None
        assert attempt_agent.terminal_failure["public_code"] == "agent_crashed_on_start"

        # 2. domain="agent", code="egress_blocked" -> USER_ACTIONABLE / egress_blocked
        attempt_egress = SimpleNamespace(
            id=uuid4(),
            job_id=uuid4(),
            failure_attribution=None,
            failure_signature=None,
            incident_ref=None,
            terminal_failure={
                "domain": "environment",
                "stage": "validating_environment",
                "code": "authoring_runtime_validation_failed",
                "cause": "unknown",
                "details": {
                    "harness_failure": {"domain": "agent", "code": "egress_blocked"},
                },
            },
        )
        egress_verdict, _ = _apply_failure_attribution(
            attempt_egress,
            exit_code=78,
            platform_cause=None,
            guest=GuestFailureRecord(cause="unknown"),
        )
        assert egress_verdict is not None
        assert egress_verdict.attribution == Attribution.USER_ACTIONABLE
        assert egress_verdict.code == "egress_blocked"
        assert attempt_egress.incident_ref is None
        assert attempt_egress.terminal_failure["public_code"] == "egress_blocked"

        # 3. domain="harness", code=None -> PLATFORM_INTERNAL + incident_ref
        attempt_harness = SimpleNamespace(
            id=uuid4(),
            job_id=uuid4(),
            failure_attribution=None,
            failure_signature=None,
            incident_ref=None,
            terminal_failure={
                "domain": "environment",
                "stage": "validating_environment",
                "code": "authoring_runtime_validation_failed",
                "cause": "unknown",
                "details": {
                    "harness_failure": {"domain": "harness", "code": None},
                },
            },
        )
        harness_verdict, _ = _apply_failure_attribution(
            attempt_harness,
            exit_code=78,
            platform_cause=None,
            guest=GuestFailureRecord(cause="unknown"),
        )
        assert harness_verdict is not None
        assert harness_verdict.attribution == Attribution.PLATFORM_INTERNAL
        assert harness_verdict.code == "internal_error"
        assert harness_verdict.evidence_source == "guest"
        assert attempt_harness.incident_ref is not None
        assert attempt_harness.incident_ref.startswith("HX-")

    @pytest.mark.parametrize(
        ("hf_record", "expected_attr", "expected_code"),
        [
            (
                {"domain": "agent", "code": "chat_ingress_configuration_invalid"},
                Attribution.USER_ACTIONABLE,
                "agent_crashed_on_start",
            ),
            (
                {"domain": "agent", "code": "egress_blocked"},
                Attribution.USER_ACTIONABLE,
                "egress_blocked",
            ),
            (
                {"domain": "agent", "code": None},
                Attribution.USER_ACTIONABLE,
                "agent_crashed_on_start",
            ),
            (
                {"domain": "harness", "code": "chat_ingress_configuration_invalid"},
                Attribution.PLATFORM_INTERNAL,
                "internal_error",
            ),
            (
                {
                    "domain": "agent",
                    "code": "chat_ingress_configuration_invalid",
                    "process": "tool-proxy",
                },
                Attribution.PLATFORM_INTERNAL,
                "internal_error",
            ),
            (
                None,
                Attribution.PLATFORM_INTERNAL,
                "internal_error",
            ),
        ],
    )
    def test_repair_exhausted_honors_agent_domain_and_specific_code(
        self, settings, hf_record, expected_attr, expected_code
    ):
        """Wave 2 (ambient-expense shape): generic guest reason_code='repair_exhausted'
        with details.harness_failure.domain=='agent' attributes to USER_ACTIONABLE
        (using the specific code if present, else agent_crashed_on_start), while
        repair_exhausted without agent_domain or with harness_owned stays PI."""
        from simulate.services.hosted_harness_gateway import _apply_failure_attribution

        settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
        details = {"harness_failure": hf_record} if hf_record is not None else {}
        failure = {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "unknown",
            "reason_code": "repair_exhausted",
            "details": details,
        }
        attempt = SimpleNamespace(
            id=uuid4(),
            job_id=uuid4(),
            failure_attribution=None,
            failure_signature=None,
            incident_ref=None,
            terminal_failure=dict(failure),
        )
        verdict, _ = _apply_failure_attribution(
            attempt,
            exit_code=78,
            platform_cause=None,
            guest=GuestFailureRecord(cause="unknown", reason_code="repair_exhausted"),
        )
        assert verdict is not None
        assert verdict.attribution == expected_attr
        assert verdict.code == expected_code
        assert verdict.evidence_source == "guest"
        if expected_attr == Attribution.USER_ACTIONABLE:
            assert attempt.incident_ref is None
        else:
            assert attempt.incident_ref is not None
            assert attempt.incident_ref.startswith("HX-")

        pub = public_failure_for_dict(failure, can_retry=True)
        assert pub is not None
        assert pub["attribution"] == expected_attr
        assert pub["code"] == expected_code
        assert pub["charge_waived"] is False


class TestExit78ValidationErrorAttribution:
    """Regression tests for exit_code=78 authoring validation failures with guest=None."""

    def test_pip_install_failure_with_guest_none_is_dependency_install_failed(self):
        verdict = attribute(
            exit_code=78,
            platform_cause=None,
            guest=None,
            preflight_reason=None,
            message=(
                "RuntimeValidationError: ProcessRuntimeError: build/build_failed (agent): "
                "build step exited 1: command ['.venv/bin/python', '-m', 'pip', 'install', "
                "'--requirement', 'requirements.txt']"
            ),
            log_tail="ERROR: No matching distribution found for fi-instrumentation>=0.1.0",
        )
        assert verdict.attribution == Attribution.USER_ACTIONABLE
        assert verdict.code == "dependency_install_failed"
        assert verdict.evidence_source == "guest"

    def test_unknown_chat_completions_404_with_guest_none_is_provider_endpoint_invalid(
        self,
    ):
        verdict = attribute(
            exit_code=78,
            platform_cause=None,
            guest=None,
            preflight_reason=None,
            message=(
                "RuntimeValidationError: RuntimeError: submitted command exited 1: "
                "stderr: OpenAIModelNotFoundError: "
                "Error code: 404 - Unknown endpoint: /chat/completions"
            ),
        )
        assert verdict.attribution == Attribution.USER_ACTIONABLE
        assert verdict.code == "provider_endpoint_invalid"
        assert verdict.evidence_source == "guest"
        from simulate.services.harness_failure_attribution import render_code_sentence

        rendered = render_code_sentence(verdict.code, verdict.fields)
        assert "/v1" in rendered

    def test_model_not_available_403_with_guest_none_is_credentials_rejected(self):
        verdict = attribute(
            exit_code=78,
            platform_cause=None,
            guest=None,
            preflight_reason=None,
            message=(
                "RuntimeValidationError: RuntimeError: submitted command exited 1: "
                'stderr: PermissionDeniedError: Error code: 403 - model "gpt-4o-mini" '
                "is not available for this API key"
            ),
        )
        assert verdict.attribution == Attribution.USER_ACTIONABLE
        assert verdict.code == "credentials_rejected"
        assert verdict.evidence_source == "guest"

    def test_runtime_missing_env_var_with_guest_none_is_env_var_missing(self):
        verdict = attribute(
            exit_code=78,
            platform_cause=None,
            guest=None,
            preflight_reason=None,
            message=(
                "RuntimeValidationError: RuntimeError: submitted command exited 1: "
                "Error: AGENTCC_API_KEY is set: also set AGENTCC_MODEL, for example gpt-4o-mini."
            ),
        )
        assert verdict.attribution == Attribution.USER_ACTIONABLE
        assert verdict.code == "env_var_missing"
        from simulate.services.harness_failure_attribution import render_code_sentence

        assert verdict.fields == {"name": "AGENTCC_MODEL"}
        assert "AGENTCC_MODEL" in render_code_sentence(verdict.code, verdict.fields)

    def test_exit_code_2_still_stays_platform_internal_even_with_matching_message(self):
        verdict = attribute(
            exit_code=2,
            platform_cause=None,
            guest=None,
            preflight_reason=None,
            message="OpenAIModelNotFoundError: Error code: 404 - Unknown endpoint: /chat/completions",
        )
        assert verdict.attribution == Attribution.PLATFORM_INTERNAL
        assert verdict.code == "internal_error"

    def test_harness_owned_still_stays_platform_internal_even_with_matching_message(
        self,
    ):
        verdict = attribute(
            exit_code=78,
            platform_cause=None,
            guest=None,
            preflight_reason=None,
            message="OpenAIModelNotFoundError: Error code: 404 - Unknown endpoint: /chat/completions",
            harness_owned=True,
        )
        assert verdict.attribution == Attribution.PLATFORM_INTERNAL
        assert verdict.code == "internal_error"

    def test_agent_import_error_with_guest_none_is_agent_crashed_on_start(self):
        verdict = attribute(
            exit_code=78,
            platform_cause=None,
            guest=None,
            preflight_reason=None,
            message=(
                "RuntimeValidationError: RuntimeError: submitted command exited 1: "
                "stderr: ImportError: `pydantic_ai.models.openai.OpenAIModel` was removed "
                "in Pydantic AI V2: use `OpenAIChatModel`"
            ),
        )
        assert verdict.attribution == Attribution.USER_ACTIONABLE
        assert verdict.code == "agent_crashed_on_start"
        assert verdict.evidence_source == "guest"

    @pytest.mark.parametrize(
        ("message", "code"),
        [
            (
                "submitted command exited 1: stdout: starting\nstderr: Error code: "
                '403 - model "gpt-4o-mini" is not available for this API key',
                "credentials_rejected",
            ),
            (
                "submitted command exited 1: stdout: starting\n\nstderr: Error code: "
                '403 - model "gpt-4o-mini" is not available for this API key\n',
                "credentials_rejected",
            ),
            (
                "submitted command exited 1: stdout: starting\n"
                "stderr: ModuleNotFoundError: No module named 'httpx'",
                "agent_crashed_on_start",
            ),
            (
                "submitted command exited 1: stderr: Traceback (most recent call last):\n"
                '  File "agent.py", line 1\n'
                "ModuleNotFoundError: No module named 'httpx'\n\n",
                "agent_crashed_on_start",
            ),
            (
                "submitted command exited 1: stderr: Traceback (most recent call last):\\n"
                '  File "agent.py", line 1\\n'
                "ModuleNotFoundError: No module named 'httpx'",
                "agent_crashed_on_start",
            ),
            (
                "submitted command exited 1: stderr: ModuleNotFoundError: "
                "No module named 'httpx'",
                "agent_crashed_on_start",
            ),
            (
                "submitted command exited 1: stdout: \u2502 Tracing Status \u2502\n"
                "\u2570\u2500\u2500\u256f\n\n\u256d\u2500\u2500\u256e\n"
                "\u2502 Info: Tracing is disabled. \u2502\n\u2570\u2500\u2500\u256f\n\n"
                "stderr: Traceback (most recent call last):\n"
                '  File "agent.py", line 9, in run\n'
                "openai.PermissionDeniedError: Error code: 403 - model "
                '"gpt-4o-mini" is not available for this API key\n\n'
                "<untrusted_response>\n{}",
                "credentials_rejected",
            ),
            (
                "submitted command exited 1: stderr: Traceback (most recent call last):\n"
                '  File "agent.py", line 3, in send\n'
                "httpx.HTTPStatusError: Client error '403 Forbidden'\n\n"
                "During handling of the above exception, another exception occurred:\n\n"
                "Traceback (most recent call last):\n"
                '  File "agent.py", line 9, in run\n'
                "openai.PermissionDeniedError: Error code: 403 - model "
                '"gpt-4o-mini" is not available for this API key\n\n',
                "credentials_rejected",
            ),
            (
                "submitted command exited 1: stdout: starting\n"
                'error: model "gpt-4o-mini" is not available for this API key\n\n',
                "credentials_rejected",
            ),
            (
                '{"error": "RuntimeError: submitted command exited 1: stderr: '
                'Traceback (most recent call last):\\n  File \\"agent.py\\", '
                "line 1\\nModuleNotFoundError: No module named 'httpx'\\n\", "
                '"content": ""}',
                "agent_crashed_on_start",
            ),
        ],
        ids=[
            "two-streams-model-refused",
            "two-streams-blank-line-between",
            "two-streams-import-error",
            "traceback-real-newlines",
            "traceback-escaped-newlines",
            "single-line-import-error",
            "stdout-with-blank-lines-then-stderr",
            "chained-traceback",
            "lowercase-word-line-inside-the-block",
            "json-escaped-response-body",
        ],
    )
    def test_the_whole_command_block_is_the_agents_output(self, message, code):
        verdict = attribute(
            exit_code=78,
            platform_cause=None,
            guest=None,
            preflight_reason=None,
            message=message,
        )
        assert verdict.attribution == Attribution.USER_ACTIONABLE
        assert verdict.code == code
        assert verdict.evidence_source == "guest"

    @pytest.mark.parametrize(
        "log_tail",
        [
            "RuntimeValidationError: RuntimeError: submitted command exited 1: "
            'stderr: PermissionDeniedError: Error code: 403 - model "gpt-4o-mini" '
            "is not available for this API key",
            "RuntimeValidationError: ProcessRuntimeError: build/build_failed (agent): "
            "API key does not have access to model: gpt-4o-mini",
        ],
        ids=["submitted-command", "agent-build-line"],
    )
    def test_the_agents_own_model_refusal_in_the_log_tail_is_credentials_rejected(
        self, log_tail
    ):
        verdict = attribute(
            exit_code=78,
            platform_cause=None,
            guest=None,
            preflight_reason=None,
            message="failed real-runtime validation: agent exited before ready",
            log_tail=log_tail,
        )
        assert verdict.attribution == Attribution.USER_ACTIONABLE
        assert verdict.code == "credentials_rejected"

    @pytest.mark.parametrize(
        ("message", "log_tail"),
        [
            (
                "failed real-runtime validation: agent exited before ready",
                "simulator: PermissionDeniedError: Error code: 403 - "
                'model "claude-haiku-4-5" is not available for this API key',
            ),
            (
                "failed real-runtime validation: agent exited before ready",
                "fi.alk.harness: API key does not have access to model: gpt-5-mini",
            ),
            (
                "failed real-runtime validation: PermissionDeniedError: Error code: "
                '403 - model "gpt-4o-mini" is not available for this API key',
                None,
            ),
            (
                "failed real-runtime validation: agent exited before ready",
                "provider_import/spawn_failed: provider_api_error: vapi returned "
                "HTTP 500\nsimulator: gateway returned HTTP 403",
            ),
            (
                "failed real-runtime validation: provider_import/spawn_failed: "
                "provider_api_error: vapi returned HTTP 500\n"
                "simulator: gateway returned HTTP 403",
                None,
            ),
            (
                "failed real-runtime validation: RuntimeError: "
                "submitted command exited 1: stdout: ready",
                "Traceback (most recent call last):\n"
                '  File "/opt/alk-venv/lib/fi/alk/harness/simulator.py", line 3\n'
                "ModuleNotFoundError: No module named 'fi.alk.harness.voice'",
            ),
            (
                "failed real-runtime validation: RuntimeError: "
                "submitted command exited 1: stdout: Traceback; agent: "
                "ModuleNotFoundError: No module named 'fi.alk.harness.voice'",
                None,
            ),
            (
                "failed real-runtime validation: ProcessRuntimeError: "
                "build/build_failed (world-door): OpenAIModelNotFoundError: "
                "Error code: 404 - Unknown endpoint: /chat/completions",
                None,
            ),
            (
                "failed real-runtime validation: agent exited before ready",
                "runtime validation: runtime: RuntimeError: submitted command "
                "exited 1: stdout: ready\n\nsimulator: PermissionDeniedError: Error "
                'code: 403 - model "claude-haiku-4-5" is not available for this API key',
            ),
            (
                "failed real-runtime validation: agent exited before ready",
                "runtime validation: runtime: RuntimeError: submitted command "
                "exited 1: stdout: ready\n2026-12-18 10:00:00,123 WARNING job=j1 "
                "fi.alk.harness.simulator: ModuleNotFoundError: No module named 'x'",
            ),
            (
                "failed real-runtime validation: agent exited before ready",
                "runtime validation: runtime: RuntimeError: submitted command "
                "exited 1: stdout: ready\nTraceback (most recent call last):\n"
                '  File "/opt/alk-venv/lib/fi/alk/harness/simulator.py", line 3\n'
                "ModuleNotFoundError: No module named 'fi.alk.harness.voice'",
            ),
            (
                "failed real-runtime validation: agent exited before ready",
                "RuntimeValidationError: RuntimeError: submitted command exited 1: "
                "stdout: ready\n\nfailed real-runtime validation: simulator turn "
                'failed: model "claude-haiku-4-5" is not available for this API key',
            ),
            (
                "failed real-runtime validation: agent exited before ready",
                "RuntimeValidationError: RuntimeError: submitted command exited 1: "
                "stdout: ready\n\nSimulator turn failed: PermissionDeniedError: Error "
                'code: 403 - model "claude-haiku-4-5" is not available for this API key',
            ),
            (
                "failed real-runtime validation: agent exited before ready",
                "RuntimeValidationError: RuntimeError: submitted command exited 1: "
                "stderr: boom\n\nTraceback (most recent call last):\n"
                '  File "/srv/harness/simulator.py", line 3, in turn\n'
                "PermissionDeniedError: Error code: 403 - model "
                '"claude-haiku-4-5" is not available for this API key',
            ),
            (
                "failed real-runtime validation: agent exited before ready",
                "RuntimeError: submitted command exited 1: stdout: ready\n"
                "<untrusted_response>\nPermissionDeniedError: Error code: 403 - "
                'model "claude-haiku-4-5" is not available for this API key',
            ),
            (
                "failed real-runtime validation: agent exited before ready",
                "RuntimeError: submitted command exited 1: stdout: " + "a" * 1990 + "\n"
                "Simulator turn failed: PermissionDeniedError: Error code: 403 - "
                'model "claude-haiku-4-5" is not available for this API key',
            ),
            (
                '{"error": "RuntimeError: submitted command exited 1: stdout: ready", '
                '"content": ""} simulator: PermissionDeniedError: Error code: 403 - '
                'model "claude-haiku-4-5" is not available for this API key',
                None,
            ),
            (
                "failed real-runtime validation: agent exited before ready",
                "scenario 2 failed: RuntimeError: submitted command exited 137: "
                "no stdout or stderr\nsimulator turn failed: model "
                '"claude-haiku-4-5" is not available for this API key',
            ),
            (
                "failed real-runtime validation: submitted command exited 1: "
                "no stdout or stderr",
                "failed real-runtime validation: submitted command exited 1: "
                "no stdout or stderr\nthe harness did not finish the build in time\n"
                "simulator: PermissionDeniedError: Error code: 403 - model "
                '"claude-haiku-4-5" is not available for this API key\n',
            ),
            (
                "failed real-runtime validation: agent exited before ready",
                "RuntimeValidationError: RuntimeError: submitted command exited 1: "
                "stdout: ready\nthe harness did not finish the build in time\n"
                + "harness: waiting for the simulator turn\n"
                * 35
                + "simulator: PermissionDeniedError: Error code: 403 - model "
                '"claude-haiku-4-5" is not available for this API key\n',
            ),
            (
                "failed real-runtime validation: agent exited before ready",
                "RuntimeValidationError: RuntimeError: submitted command exited 1: "
                "stderr: boom\nTraceback (most recent call last):\n"
                '  File "/srv/harness/simulator.py", line 3, in turn\n'
                "ModuleNotFoundError: No module named 'fi.alk.harness.voice'\n",
            ),
            (
                "failed real-runtime validation: agent exited before ready",
                "RuntimeError: submitted command exited 1: stdout: ready\n\n"
                "simulator: PermissionDeniedError: Error code: 403 - model "
                '"claude-haiku-4-5" is not available for this API key\n'
                "RuntimeError: submitted command exited 1: stdout: again\n"
                "stderr: boom\n\n",
            ),
        ],
        ids=[
            "harness-gateway-model-unavailable",
            "harness-gateway-no-model-access",
            "gateway-refusal-outside-a-command-block",
            "provider-line-and-403-on-separate-tail-lines",
            "provider-line-and-403-on-separate-message-lines",
            "harness-import-error-after-the-command-block",
            "harness-import-error-in-the-agent-suffix",
            "harness-owned-build-line",
            "harness-log-line-after-the-block",
            "harness-worker-record-after-the-block",
            "harness-traceback-after-the-block",
            "entrypoint-failure-line-after-the-block",
            "capitalised-harness-line-after-the-block",
            "harness-traceback-outside-the-venv-after-the-block",
            "untrusted-response-after-the-block",
            "line-past-the-stream-budget",
            "text-after-the-json-escaped-block",
            "killed-process-with-no-output",
            "silent-process-then-harness-timeout-line",
            "stdout-without-trailing-newline-then-harness-lines",
            "stderr-without-trailing-newline-then-harness-traceback",
            "harness-line-between-two-command-blocks",
        ],
    )
    def test_platform_side_text_outside_the_agents_output_stays_internal(
        self, message, log_tail
    ):
        verdict = attribute(
            exit_code=78,
            platform_cause=None,
            guest=None,
            preflight_reason=None,
            message=message,
            log_tail=log_tail,
        )
        assert verdict.attribution == Attribution.PLATFORM_INTERNAL
        assert verdict.code == "internal_error"


class TestRemoteCuaAndSurfaceMismatchAttribution:
    """TH-15460 Layer 4: remote cua_endpoint_* and surface-mismatch attribution,
    title overrides, D3 boundaries, and step-3b non-collision."""

    @pytest.mark.parametrize(
        "hf_code",
        [
            "cua_endpoint_unreachable",
            "cua_endpoint_auth_failed",
            "cua_endpoint_timeout",
            "cua_endpoint_protocol_error",
        ],
    )
    def test_cua_endpoint_agent_domain_exit_78_is_user_actionable(
        self, settings, hf_code: str
    ):
        from simulate.serializers.harness_job import HarnessPublicFailureSerializer
        from simulate.services.hosted_harness_gateway import _apply_failure_attribution

        settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
        failure = {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "unknown",
            "message": f"{hf_code}: remote endpoint validation failed",
            "details": {
                "harness_failure": {
                    "domain": "agent",
                    "stage": "connecting_agent",
                    "code": hf_code,
                    "message": f"{hf_code}: remote endpoint validation failed",
                },
            },
        }
        attempt = SimpleNamespace(
            id=uuid4(),
            job_id=uuid4(),
            state="failed",
            failure_attribution=None,
            failure_signature=None,
            incident_ref=None,
            terminal_failure=dict(failure),
        )
        verdict, _ = _apply_failure_attribution(
            attempt,
            exit_code=78,
            platform_cause=None,
            guest=GuestFailureRecord(cause="unknown"),
        )
        assert verdict is not None
        assert verdict.attribution == Attribution.USER_ACTIONABLE
        assert verdict.code == hf_code
        assert verdict.evidence_source == "guest"
        assert attempt.failure_attribution == Attribution.USER_ACTIONABLE
        assert attempt.incident_ref is None
        assert attempt.terminal_failure["public_code"] == hf_code

        for pub in (
            public_failure_for_dict(failure, attempt=attempt, can_retry=True),
            public_failure_for_dict(failure, can_retry=True),
        ):
            assert pub is not None
            assert pub["attribution"] == Attribution.USER_ACTIONABLE
            assert pub["code"] == hf_code
            assert pub["title"] == "Your CUA endpoint needs a change"
            assert pub["title"] != "Your repo needs a change"
            assert pub["message"] == COPY[hf_code]
            assert "Retrying usually works." not in pub["message"]
            assert pub["actions"] == ["edit_source", "retry"]
            assert pub["charge_waived"] is False
            assert pub["incident_ref"] is None
            assert pub["retryable"] is True
            ser = HarnessPublicFailureSerializer(data=pub)
            assert ser.is_valid(), ser.errors

    @pytest.mark.parametrize(
        "hf_code",
        ["desktop_environment_required", "browser_environment_required"],
    )
    def test_surface_mismatch_environment_domain_is_user_actionable(
        self, settings, hf_code: str
    ):
        from simulate.serializers.harness_job import HarnessPublicFailureSerializer
        from simulate.services.hosted_harness_gateway import _apply_failure_attribution

        settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
        failure = {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "unknown",
            "message": f"{hf_code}: surface does not match agent requirements",
            "details": {
                "harness_failure": {
                    "domain": "environment",
                    "stage": "understanding_agent",
                    "code": hf_code,
                    "retryable": False,
                },
            },
        }
        attempt = SimpleNamespace(
            id=uuid4(),
            job_id=uuid4(),
            state="failed",
            failure_attribution=None,
            failure_signature=None,
            incident_ref=None,
            terminal_failure=dict(failure),
        )
        verdict, _ = _apply_failure_attribution(
            attempt,
            exit_code=78,
            platform_cause=None,
            guest=GuestFailureRecord(cause="unknown"),
        )
        assert verdict is not None
        assert verdict.attribution == Attribution.USER_ACTIONABLE
        assert verdict.code == "surface_mismatch"
        assert verdict.evidence_source == "guest"
        assert attempt.failure_attribution == Attribution.USER_ACTIONABLE
        assert attempt.incident_ref is None
        assert attempt.terminal_failure["public_code"] == "surface_mismatch"

        for pub in (
            public_failure_for_dict(failure, attempt=attempt, can_retry=True),
            public_failure_for_dict(failure, can_retry=True),
        ):
            assert pub is not None
            assert pub["attribution"] == Attribution.USER_ACTIONABLE
            assert pub["code"] == "surface_mismatch"
            assert pub["title"] == "Choose a different surface"
            assert pub["title"] != "Your repo needs a change"
            assert pub["message"] == COPY["surface_mismatch"]
            assert "Retrying usually works." not in pub["message"]
            assert pub["actions"] == ["edit_source", "retry"]
            assert pub["charge_waived"] is False
            assert pub["incident_ref"] is None
            assert pub["retryable"] is True
            ser = HarnessPublicFailureSerializer(data=pub)
            assert ser.is_valid(), ser.errors

    @pytest.mark.parametrize(
        "hf_code",
        [
            "cua_endpoint_unreachable",
            "cua_endpoint_auth_failed",
            "cua_endpoint_timeout",
            "cua_endpoint_protocol_error",
            "desktop_environment_required",
            "browser_environment_required",
        ],
    )
    def test_harness_domain_stays_platform_internal_for_cua_and_surface_codes(
        self, settings, hf_code: str
    ):
        from simulate.services.hosted_harness_gateway import _apply_failure_attribution

        settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
        failure = {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "unknown",
            "details": {
                "harness_failure": {"domain": "harness", "code": hf_code},
            },
        }
        attempt = SimpleNamespace(
            id=uuid4(),
            job_id=uuid4(),
            state="failed",
            failure_attribution=None,
            failure_signature=None,
            incident_ref=None,
            terminal_failure=dict(failure),
        )
        verdict, _ = _apply_failure_attribution(
            attempt,
            exit_code=78,
            platform_cause=None,
            guest=GuestFailureRecord(cause="unknown"),
        )
        assert verdict is not None
        assert verdict.attribution == Attribution.PLATFORM_INTERNAL
        assert verdict.code == "internal_error"
        assert verdict.evidence_source == "guest"
        assert attempt.incident_ref is not None
        assert attempt.incident_ref.startswith("HX-")

        pub = public_failure_for_dict(failure, can_retry=True)
        assert pub is not None
        assert pub["attribution"] == Attribution.PLATFORM_INTERNAL
        assert pub["code"] == "internal_error"
        assert pub["title"] == "Something went wrong on our side"
        assert pub["charge_waived"] is False

    @pytest.mark.parametrize(
        "hf_code",
        [
            "cua_endpoint_unreachable",
            "egress_blocked",
            "tool_not_bound",
        ],
    )
    def test_environment_domain_only_trusts_surface_mismatch_codes(self, hf_code: str):
        failure = {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "unknown",
            "details": {
                "harness_failure": {"domain": "environment", "code": hf_code},
            },
        }
        pub = public_failure_for_dict(failure, can_retry=True)
        assert pub is not None
        assert pub["attribution"] == Attribution.PLATFORM_INTERNAL
        assert pub["code"] == "internal_error"
        assert pub["charge_waived"] is False

    @pytest.mark.parametrize(
        "message",
        [
            "cua_endpoint authentication failed (HTTP 401)",
            "cua_endpoint authentication failed (HTTP 403)",
        ],
    )
    def test_cua_endpoint_auth_message_does_not_hit_credentials_rejected(
        self, settings, message: str
    ):
        from simulate.services.harness_failure_attribution import (
            provider_config_failure,
        )
        from simulate.services.hosted_harness_gateway import _apply_failure_attribution

        assert provider_config_failure(message) is None

        settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
        failure = {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "unknown",
            "message": message,
            "details": {
                "harness_failure": {
                    "domain": "agent",
                    "stage": "connecting_agent",
                    "code": "cua_endpoint_auth_failed",
                    "message": message,
                },
            },
        }
        attempt = SimpleNamespace(
            id=uuid4(),
            job_id=uuid4(),
            state="failed",
            failure_attribution=None,
            failure_signature=None,
            incident_ref=None,
            terminal_failure=dict(failure),
        )
        verdict, _ = _apply_failure_attribution(
            attempt,
            exit_code=78,
            platform_cause=None,
            guest=GuestFailureRecord(cause="unknown"),
        )
        assert verdict is not None
        assert verdict.attribution == Attribution.USER_ACTIONABLE
        assert verdict.code == "cua_endpoint_auth_failed"
        assert attempt.incident_ref is None

        pub = public_failure_for_dict(failure, attempt=attempt, can_retry=True)
        assert pub is not None
        assert pub["code"] == "cua_endpoint_auth_failed"
        assert pub["title"] == "Your CUA endpoint needs a change"
        assert pub["message"] == COPY["cua_endpoint_auth_failed"]
        assert pub["charge_waived"] is False
        assert pub["incident_ref"] is None

    def test_code_titles_apply_only_in_user_actionable_branch(self):
        from simulate.services.harness_failure_attribution import _format_public_failure

        pi = _format_public_failure(
            attribution=Attribution.PLATFORM_INTERNAL,
            code="cua_endpoint_unreachable",
            fields={},
            incident_ref="HX-ABCDEF12",
            charge_waived=False,
        )
        assert pi["title"] == "Something went wrong on our side"

        os_pub = _format_public_failure(
            attribution=Attribution.OUTSIDE_SCOPE,
            code="surface_mismatch",
            fields={},
            incident_ref=None,
            charge_waived=False,
        )
        assert os_pub["title"] == "This agent isn't supported yet"

    def test_top_level_cua_code_does_not_short_circuit_to_preflight_pi(self):
        failure = {
            "domain": "agent",
            "stage": "connecting_agent",
            "code": "cua_endpoint_auth_failed",
            "details": {
                "harness_failure": {
                    "domain": "agent",
                    "stage": "connecting_agent",
                    "code": "cua_endpoint_auth_failed",
                },
            },
        }
        pub = public_failure_for_dict(failure, can_retry=True)
        assert pub is not None
        assert pub["attribution"] == Attribution.USER_ACTIONABLE
        assert pub["code"] == "cua_endpoint_auth_failed"
        assert pub["title"] == "Your CUA endpoint needs a change"
        assert pub["charge_waived"] is False


def test_service_schema_change_refused_maps_to_expected_copy_without_error_codes():
    from simulate.services import harness_failure_attribution

    expected = (
        "This environment's service tried to change the database schema, "
        "which isn't allowed while it runs. Move the schema change into "
        "the environment's setup."
    )
    assert harness_failure_attribution.COPY["service_schema_change_refused"] == expected
    assert "42501" not in expected
    assert harness_failure_attribution._GUEST_V1_CAUSE_MAP[
        "service_schema_change_refused"
    ] == (
        harness_failure_attribution.Attribution.USER_ACTIONABLE,
        "service_schema_change_refused",
    )


class TestBundleAuthorErrorAttribution:
    """Unmapped ALK BundleAuthorError authoring failures must not misblame the customer
    as agent_crashed_on_start; mapped reason_codes and customer stdout remain unaffected."""

    @pytest.mark.parametrize(
        "message",
        [
            "BundleAuthorError: compose_interpolation_unsupported: agent.PATH",
            "BundleAuthorError: component_ambiguous: multiple services match",
            "BundleAuthorError: runtime_entrypoint_missing: agent:app.py",
        ],
    )
    def test_unmapped_bundle_author_error_attributes_platform_internal_without_waiver(
        self, settings, message
    ):
        from simulate.services.hosted_harness_gateway import _apply_failure_attribution

        settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
        failure = {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "unknown",
            "reason_code": "repair_exhausted",
            "message": f"We couldn't run this agent version in its environment: {message}",
            "details": {
                "harness_failure": {
                    "code": None,
                    "phase": "runtime",
                    "stage": None,
                    "domain": "agent",
                    "message": message,
                    "process": None,
                },
            },
        }
        attempt = SimpleNamespace(
            id=uuid4(),
            job_id=uuid4(),
            failure_attribution=None,
            failure_signature=None,
            incident_ref=None,
            terminal_failure=dict(failure),
        )
        verdict, _ = _apply_failure_attribution(
            attempt,
            exit_code=78,
            platform_cause=None,
            guest=GuestFailureRecord(cause="unknown", reason_code="repair_exhausted"),
        )
        assert verdict is not None
        assert verdict.attribution == Attribution.PLATFORM_INTERNAL
        assert verdict.code == "internal_error"
        assert verdict.evidence_source == "guest"
        assert attempt.incident_ref is not None
        assert attempt.incident_ref.startswith("HX-")

        pub = public_failure_for_dict(failure, can_retry=True)
        assert pub is not None
        assert pub["attribution"] == Attribution.PLATFORM_INTERNAL
        assert pub["code"] == "internal_error"
        assert pub["charge_waived"] is False

    @pytest.mark.parametrize(
        ("message", "process"),
        [
            (
                "ProcessRuntimeError: agent exited 1; agent: BundleAuthorError: spoofed",
                None,
            ),
            (
                "ProcessRuntimeError: build/build_failed (agent): stdout: BundleAuthorError: spoofed",
                None,
            ),
            ("BundleAuthorError: spoofed_from_running_process", "agent"),
        ],
    )
    def test_bundle_author_error_in_agent_output_suffix_still_attributes_agent_crash(
        self, message: str, process: str | None
    ):
        from simulate.services.harness_failure_attribution import agent_domain_failure

        failure = {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "unknown",
            "reason_code": "repair_exhausted",
            "details": {
                "harness_failure": {
                    "code": None,
                    "phase": "runtime",
                    "domain": "agent",
                    "message": message,
                    "process": process,
                },
            },
        }
        assert agent_domain_failure(failure) is True
        pub = public_failure_for_dict(failure, can_retry=True)
        assert pub is not None
        assert pub["attribution"] == Attribution.USER_ACTIONABLE
        assert pub["code"] == "agent_crashed_on_start"

    def test_mapped_reason_code_still_wins_with_bundle_author_error_message(self):
        failure = {
            "domain": "environment",
            "stage": "validating_environment",
            "code": "authoring_runtime_validation_failed",
            "cause": "unknown",
            "reason_code": "runtime_language_unsupported",
            "details": {
                "harness_failure": {
                    "code": None,
                    "phase": "runtime",
                    "domain": "agent",
                    "message": "BundleAuthorError: runtime_language_unsupported: Go",
                },
            },
        }
        pub = public_failure_for_dict(failure, can_retry=True)
        assert pub is not None
        assert pub["attribution"] == Attribution.OUTSIDE_SCOPE
        assert pub["code"] == "language_unsupported"


def test_a_failed_agent_call_is_not_blamed_on_the_platform():
    from simulate.services.harness_failure_attribution import (
        public_sentence_for_receipt_failure,
    )

    message = public_sentence_for_receipt_failure(
        {"code": "target_agent_failed", "domain": "agent", "message": "guest text"}
    )

    assert message == (
        "The agent returned an error or couldn't be reached during the trial."
    )


@pytest.mark.parametrize(
    "extra_reason_keys",
    [{}, {"role": 'analyst_ro"; DROP ROLE x; --', "name": "<b>analyst_ro</b>"}],
    ids=["as_written_by_the_kit", "unvalidated_role_text_is_ignored"],
)
def test_a_missing_agent_postgres_role_tells_the_user_to_add_a_roles_file(
    settings, extra_reason_keys
):
    from simulate.services.hosted_harness_gateway import _apply_failure_attribution

    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    # failure-cause.json as the kit writes it: no cause, only the typed reason.
    raw = json.dumps(
        {
            "schema_version": 2,
            "cause": None,
            "reason": {
                "code": "agent_postgres_role_missing",
                "owner": "source",
                "candidates": [],
                **extra_reason_keys,
            },
        }
    ).encode("utf-8")
    record = parse_guest_failure_record(raw)
    assert record is not None
    assert record.reason_code == "agent_postgres_role_missing"
    assert record.name is None

    # The failure as the gateway holds it: failure.json blames the agent, which
    # alone would read as agent_crashed_on_start.
    failure = {
        "domain": "environment",
        "stage": "validating_environment",
        "code": "authoring_runtime_validation_failed",
        "cause": "unknown",
        "details": {
            "harness_failure": {
                "domain": "agent",
                "code": "agent_postgres_role_missing",
                "message": 'The agent switches to PostgreSQL role "analyst_ro".',
            },
        },
    }
    attempt = SimpleNamespace(
        id=uuid4(),
        job_id=uuid4(),
        failure_attribution=None,
        failure_signature=None,
        incident_ref=None,
        terminal_failure=dict(failure),
    )
    verdict, _ = _apply_failure_attribution(
        attempt, exit_code=78, platform_cause=None, guest=record
    )
    assert verdict is not None
    assert verdict.attribution == Attribution.USER_ACTIONABLE
    assert verdict.code == "agent_postgres_role_missing"
    assert verdict.fields == {}
    assert verdict.evidence_source == "guest"
    assert attempt.incident_ref is None

    public = public_failure_for_dict({}, attempt=attempt)
    assert public is not None
    assert public["attribution"] == Attribution.USER_ACTIONABLE
    assert public["code"] == "agent_postgres_role_missing"
    assert public["title"] == "Your repo needs a change"
    assert public["message"] == COPY["agent_postgres_role_missing"]
    assert public["fields"] == {}
    assert public["actions"] == ["edit_source", "retry"]
    assert public["incident_ref"] is None
    assert public["charge_waived"] is False
