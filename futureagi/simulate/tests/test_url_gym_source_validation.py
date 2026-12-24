"""Tests for URL-to-Gym source validation, serializers, dispatch metadata, egress, model, and provenance sync."""

from __future__ import annotations

import json
import socket
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from rest_framework import serializers as drf_serializers

from simulate.constants.remote_browser import (
    PROVIDER_EGRESS_DOMAINS,
    RemoteBrowserProvider,
)
from simulate.constants.url_gym import (
    MAX_URL_GYM_EXTRA_ORIGINS,
    MAX_URL_GYM_OPENAPI_BYTES,
    URL_GYM_PROVENANCE_FILENAME,
    CaptureWritePolicy,
    UrlGymMode,
    UrlGymTrack,
)
from simulate.models import HarnessUrlGymBuild
from simulate.serializers.harness_job import (
    HarnessJobCreateSerializer,
    HarnessPreflightSerializer,
    HarnessSourceSerializer,
    UrlGymProvenanceSerializer,
    WebsiteSourceSerializer,
)
from simulate.services.harness_provider import (
    SandboxHarnessProvider,
    _preflight_checks,
    _preflight_source_connectors,
)
from simulate.services.hosted_harness import create_hosted_job
from simulate.services.hosted_harness_gateway import (
    HostedSourceAcquirer,
    acquire_source_archive,
)
from simulate.services.url_gym import (
    authoring_egress,
    dispatch_metadata,
    sync_provenance,
    validate_website_source,
)
from simulate.tests.hosted_job_payloads import hosted_job_payload

_PUBLIC_IP_ADDRINFO = [
    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))
]
_PRIVATE_IP_ADDRINFO = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.42", 0))]


def _public_dns_patch():
    """Patch DNS resolution to a public IP while keeping all SSRF checks active."""
    return patch(
        "tfc.utils.ssrf_guard.socket.getaddrinfo",
        return_value=_PUBLIC_IP_ADDRINFO,
    )


def _website_job_payload(
    *,
    website: dict[str, Any] | None = None,
    secret_refs: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = hosted_job_payload()
    payload["source"] = {
        "kind": "website",
        "website": website
        if website is not None
        else {
            "url": "https://docs.example.com/",
            "authorization_attested": True,
        },
    }
    payload["agent"] = {
        "connector": "auto",
        "config": {},
        "secret_refs": secret_refs or {},
    }
    payload["metadata"] = metadata or {}
    return payload


def _login_secret_ref(key: str = "vault-site-login-1") -> dict[str, str]:
    return {
        "manager": "platform-vault",
        "key": key,
        "version": "1",
        "purpose": "target_site_login",
    }


# ---------------------------------------------------------------------------
# 1. Cross-repo enum pin
# ---------------------------------------------------------------------------


def test_url_gym_enum_values_match_alk_contract() -> None:
    assert tuple(UrlGymMode.values) == ("auto", "replay", "hybrid", "clone")
    assert tuple(UrlGymTrack.values) == ("replay", "hybrid", "clone")
    assert tuple(CaptureWritePolicy.values) == ("block", "sandbox_tenant")


# ---------------------------------------------------------------------------
# 2. Valid website job submission & public domain acceptance
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "public_url",
    [
        "https://docs.example.com/",
        "https://linkedin.com/",
        "https://mail.google.com/",
        "https://app.acme.co.uk/dashboard?tab=overview",
    ],
)
def test_valid_public_website_urls_are_accepted_without_domain_denylist(
    public_url: str,
) -> None:
    website = {
        "url": public_url,
        "authorization_attested": True,
    }
    with _public_dns_patch():
        validate_website_source(website)

        serializer = HarnessJobCreateSerializer(
            data=_website_job_payload(website=website)
        )
        assert serializer.is_valid(), serializer.errors
        validated_source = serializer.validated_data["source"]
        assert validated_source["kind"] == "website"
        assert validated_source["website"]["url"] == public_url
        assert validated_source["website"]["mode"] == UrlGymMode.AUTO
        assert validated_source["website"]["max_states"] == 50
        assert (
            validated_source["website"]["capture_write_policy"]
            == CaptureWritePolicy.BLOCK
        )
        assert validated_source["website"]["target_is_test_tenant"] is False


def test_valid_full_website_job_with_extra_origins_and_openapi() -> None:
    website = {
        "url": "https://app.example.com/start",
        "mode": "hybrid",
        "openapi_spec": '{"openapi":"3.0.0","info":{"title":"App","version":"1.0"},"paths":{}}',
        "extra_origins": [
            "cdn.example.com",
            "https://api.example.com",
            "https://assets.partner.org",
        ],
        "max_states": 25,
        "capture_write_policy": "block",
        "authorization_attested": True,
        "target_is_test_tenant": False,
    }
    with _public_dns_patch():
        validate_website_source(website)
        serializer = HarnessJobCreateSerializer(
            data=_website_job_payload(website=website)
        )
        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["source"]["website"]["max_states"] == 25
        assert serializer.validated_data["source"]["website"]["mode"] == "hybrid"


# ---------------------------------------------------------------------------
# 3. SSRF & URL safety rejection (real guards, no bypass)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://127.0.0.1/",
        "https://169.254.169.254/latest/meta-data/",
        "https://localhost/",
        "https://sub.localhost/login",
        "https://metadata.google.internal/",
        "https://10.0.0.5/",
        "https://[::1]/",
        "http://example.com/",
        "https://user:pass@example.com/",
        "ftp://example.com/",
    ],
)
def test_ssrf_and_non_https_urls_are_rejected(bad_url: str) -> None:
    website = {
        "url": bad_url,
        "authorization_attested": True,
    }
    with pytest.raises(drf_serializers.ValidationError) as exc_info:
        validate_website_source(website)
    assert "url" in exc_info.value.detail

    serializer = HarnessJobCreateSerializer(data=_website_job_payload(website=website))
    assert not serializer.is_valid()
    assert "source" in serializer.errors


def test_domain_resolving_to_private_ip_is_rejected() -> None:
    website = {
        "url": "https://rebind.example.com/",
        "authorization_attested": True,
    }
    with patch(
        "tfc.utils.ssrf_guard.socket.getaddrinfo",
        return_value=_PRIVATE_IP_ADDRINFO,
    ):
        with pytest.raises(drf_serializers.ValidationError) as exc_info:
            validate_website_source(website)
        assert "url" in exc_info.value.detail


# ---------------------------------------------------------------------------
# 4. Attestation, sandbox_tenant, and auth_secret_alias rules
# ---------------------------------------------------------------------------


def test_missing_or_false_attestation_rejected() -> None:
    with _public_dns_patch():
        with pytest.raises(drf_serializers.ValidationError) as exc_info:
            validate_website_source(
                {
                    "url": "https://docs.example.com/",
                    "authorization_attested": False,
                }
            )
        assert "authorization_attested" in exc_info.value.detail

        s_false = HarnessJobCreateSerializer(
            data=_website_job_payload(
                website={
                    "url": "https://docs.example.com/",
                    "authorization_attested": False,
                }
            )
        )
        assert not s_false.is_valid()
        assert "source" in s_false.errors

        s_missing = HarnessJobCreateSerializer(
            data=_website_job_payload(website={"url": "https://docs.example.com/"})
        )
        assert not s_missing.is_valid()
        assert "source" in s_missing.errors


def test_sandbox_tenant_requires_auth_secret_alias_and_test_tenant_flag() -> None:
    login_refs_map = {"SITE_LOGIN": _login_secret_ref()}
    login_refs_seq = [{"alias": "SITE_LOGIN", **_login_secret_ref()}]

    with _public_dns_patch():
        # Missing auth_secret_alias
        with pytest.raises(drf_serializers.ValidationError) as exc_no_alias:
            validate_website_source(
                {
                    "url": "https://staging.example.com/",
                    "authorization_attested": True,
                    "capture_write_policy": "sandbox_tenant",
                    "target_is_test_tenant": True,
                },
                secret_refs=login_refs_map,
            )
        assert "capture_write_policy" in exc_no_alias.value.detail

        # Missing target_is_test_tenant=True
        with pytest.raises(drf_serializers.ValidationError) as exc_no_flag:
            validate_website_source(
                {
                    "url": "https://staging.example.com/",
                    "authorization_attested": True,
                    "capture_write_policy": "sandbox_tenant",
                    "auth_secret_alias": "SITE_LOGIN",
                    "target_is_test_tenant": False,
                },
                secret_refs=login_refs_map,
            )
        assert "capture_write_policy" in exc_no_flag.value.detail

        # Both set + matching target_site_login ref -> accepted (both mapping & sequence)
        valid_sandbox_website = {
            "url": "https://staging.example.com/",
            "authorization_attested": True,
            "capture_write_policy": "sandbox_tenant",
            "auth_secret_alias": "SITE_LOGIN",
            "target_is_test_tenant": True,
        }
        validate_website_source(valid_sandbox_website, secret_refs=login_refs_map)
        validate_website_source(valid_sandbox_website, secret_refs=login_refs_seq)

        serializer = HarnessJobCreateSerializer(
            data=_website_job_payload(
                website=valid_sandbox_website,
                secret_refs=login_refs_map,
            )
        )
        assert serializer.is_valid(), serializer.errors


def test_auth_secret_alias_requires_matching_target_site_login_ref() -> None:
    website = {
        "url": "https://app.example.com/",
        "authorization_attested": True,
        "auth_secret_alias": "SITE_LOGIN",
    }
    wrong_purpose_refs = {
        "SITE_LOGIN": {
            "manager": "platform-vault",
            "key": "vault-key-1",
            "version": "1",
            "purpose": "target_provider",
        }
    }
    with _public_dns_patch():
        # Absent secret_refs
        with pytest.raises(drf_serializers.ValidationError) as exc_missing:
            validate_website_source(website, secret_refs=())
        assert "auth_secret_alias" in exc_missing.value.detail

        # Wrong purpose on matching alias
        with pytest.raises(drf_serializers.ValidationError) as exc_wrong_purpose:
            validate_website_source(website, secret_refs=wrong_purpose_refs)
        assert "auth_secret_alias" in exc_wrong_purpose.value.detail

        # Full job serializer rejects missing or wrong-purpose secret_ref
        s_missing = HarnessJobCreateSerializer(
            data=_website_job_payload(website=website, secret_refs={})
        )
        assert not s_missing.is_valid()
        assert "source" in s_missing.errors

        s_wrong = HarnessJobCreateSerializer(
            data=_website_job_payload(website=website, secret_refs=wrong_purpose_refs)
        )
        assert not s_wrong.is_valid()
        assert "source" in s_wrong.errors

        # Matching target_site_login ref succeeds
        s_ok = HarnessJobCreateSerializer(
            data=_website_job_payload(
                website=website,
                secret_refs={"SITE_LOGIN": _login_secret_ref()},
            )
        )
        assert s_ok.is_valid(), s_ok.errors


# ---------------------------------------------------------------------------
# 5. extra_origins, openapi_spec, max_states, and strict serializer checks
# ---------------------------------------------------------------------------


def test_extra_origins_bounds_and_safety_checks() -> None:
    with _public_dns_patch():
        # > 10 entries rejected
        too_many = [f"s{i}.example.com" for i in range(MAX_URL_GYM_EXTRA_ORIGINS + 1)]
        with pytest.raises(drf_serializers.ValidationError) as exc_many:
            validate_website_source(
                {
                    "url": "https://docs.example.com/",
                    "authorization_attested": True,
                    "extra_origins": too_many,
                }
            )
        assert "extra_origins" in exc_many.value.detail

        s_many = HarnessJobCreateSerializer(
            data=_website_job_payload(
                website={
                    "url": "https://docs.example.com/",
                    "authorization_attested": True,
                    "extra_origins": too_many,
                }
            )
        )
        assert not s_many.is_valid()

        # Private / internal / malformed origins rejected
        for bad_origin in (
            "127.0.0.1",
            "https://169.254.169.254",
            "10.0.0.1",
            "localhost",
            "metadata.google.internal",
            "http://cdn.example.com",
            "user:pass@cdn.example.com",
            "cdn example.com",
            "",
        ):
            with pytest.raises(drf_serializers.ValidationError) as exc_bad:
                validate_website_source(
                    {
                        "url": "https://docs.example.com/",
                        "authorization_attested": True,
                        "extra_origins": [bad_origin],
                    }
                )
            assert "extra_origins" in exc_bad.value.detail, bad_origin


def test_two_label_public_suffix_does_not_bypass_cross_domain_check() -> None:
    # evil.co.uk must NOT be treated as sharing a registrable domain with app.acme.co.uk
    def _fake_getaddrinfo(host: str, port: Any, *args: Any, **kwargs: Any):
        if host == "evil.co.uk":
            return _PRIVATE_IP_ADDRINFO
        return _PUBLIC_IP_ADDRINFO

    with patch(
        "tfc.utils.ssrf_guard.socket.getaddrinfo", side_effect=_fake_getaddrinfo
    ):
        with pytest.raises(drf_serializers.ValidationError) as exc_info:
            validate_website_source(
                {
                    "url": "https://app.acme.co.uk/",
                    "authorization_attested": True,
                    "extra_origins": ["evil.co.uk"],
                }
            )
        assert "extra_origins" in exc_info.value.detail


def test_openapi_spec_size_limit_enforced_in_utf8_bytes() -> None:
    with _public_dns_patch():
        # ASCII > 1 MiB
        oversized_ascii = "a" * (MAX_URL_GYM_OPENAPI_BYTES + 1)
        with pytest.raises(drf_serializers.ValidationError) as exc_ascii:
            validate_website_source(
                {
                    "url": "https://docs.example.com/",
                    "authorization_attested": True,
                    "openapi_spec": oversized_ascii,
                }
            )
        assert "openapi_spec" in exc_ascii.value.detail

        # Multi-byte UTF-8: fewer chars than 1 MiB, but > 1 MiB in UTF-8 bytes
        oversized_utf8 = "\u2603" * 400_000  # 1,200,000 bytes
        assert len(oversized_utf8) < MAX_URL_GYM_OPENAPI_BYTES
        with pytest.raises(drf_serializers.ValidationError) as exc_utf8:
            validate_website_source(
                {
                    "url": "https://docs.example.com/",
                    "authorization_attested": True,
                    "openapi_spec": oversized_utf8,
                }
            )
        assert "openapi_spec" in exc_utf8.value.detail


def test_max_states_bounds_and_source_serializer_strictness() -> None:
    with _public_dns_patch():
        for bad_states in (4, 51, True):
            with pytest.raises(drf_serializers.ValidationError) as exc_info:
                validate_website_source(
                    {
                        "url": "https://docs.example.com/",
                        "authorization_attested": True,
                        "max_states": bad_states,
                    }
                )
            assert "max_states" in exc_info.value.detail

        # StrictInputSerializer rejects unknown fields
        ws = WebsiteSourceSerializer(
            data={
                "url": "https://docs.example.com/",
                "authorization_attested": True,
                "unexpected_key": "nope",
            }
        )
        assert not ws.is_valid()
        assert "unexpected_key" in ws.errors

        # kind="website" requires website payload
        s_missing_block = HarnessSourceSerializer(data={"kind": "website"})
        assert not s_missing_block.is_valid()
        assert "website" in s_missing_block.errors

        # Non-website kind forbids website payload
        s_wrong_kind = HarnessSourceSerializer(
            data={
                "kind": "github",
                "repository": "future-agi/agent",
                "website": {
                    "url": "https://docs.example.com/",
                    "authorization_attested": True,
                },
            }
        )
        assert not s_wrong_kind.is_valid()
        assert "website" in s_wrong_kind.errors


# ---------------------------------------------------------------------------
# 6. dispatch_metadata and authoring_egress
# ---------------------------------------------------------------------------


def test_dispatch_metadata_and_authoring_egress() -> None:
    non_website = SimpleNamespace(payload=hosted_job_payload())
    assert dispatch_metadata(non_website) == {}
    assert authoring_egress(non_website) == frozenset()

    website_payload = _website_job_payload(
        website={
            "url": "https://docs.example.com/guide",
            "mode": "replay",
            "extra_origins": ["cdn.example.com"],
            "max_states": 20,
            "capture_write_policy": "block",
            "authorization_attested": True,
            "target_is_test_tenant": False,
        }
    )
    website_job = SimpleNamespace(payload=website_payload)

    meta = dispatch_metadata(website_job)
    assert meta == {
        "url_gym_request": {
            "url": "https://docs.example.com/guide",
            "mode": "replay",
            "extra_origins": ["cdn.example.com"],
            "max_states": 20,
            "capture_write_policy": "block",
            "auth_secret_alias": None,
            "target_is_test_tenant": False,
            "authorization_attested": True,
        }
    }

    # Default egress contains ONLY Steel + Browserbase provider hosts — never target hosts
    default_egress = authoring_egress(website_job)
    assert default_egress == (
        PROVIDER_EGRESS_DOMAINS[RemoteBrowserProvider.STEEL]
        | PROVIDER_EGRESS_DOMAINS[RemoteBrowserProvider.BROWSERBASE]
    )
    assert "docs.example.com" not in default_egress
    assert "cdn.example.com" not in default_egress

    # Explicit remote_browser metadata scopes egress to that provider only
    bb_job = SimpleNamespace(
        payload=_website_job_payload(
            metadata={"remote_browser": {"provider": "browserbase"}}
        )
    )
    assert (
        authoring_egress(bb_job)
        == PROVIDER_EGRESS_DOMAINS[RemoteBrowserProvider.BROWSERBASE]
    )

    custom_steel_job = SimpleNamespace(
        payload=_website_job_payload(
            metadata={
                "remote_browser": {
                    "provider": "steel",
                    "endpoint": "https://steel.acme.example.com/v1",
                }
            }
        )
    )
    assert authoring_egress(custom_steel_job) == frozenset({"steel.acme.example.com"})


# ---------------------------------------------------------------------------
# 7. HarnessUrlGymBuild model & sync_provenance DB tests
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_harness_url_gym_build_model_and_sync_provenance_upsert(organization) -> None:
    payload = _website_job_payload(
        website={
            "url": "https://docs.example.com/",
            "mode": "auto",
            "authorization_attested": True,
        }
    )
    job, created = create_hosted_job(
        organization,
        payload,
        idempotency_key="url-gym-sync-provenance-test",
    )
    assert created is True

    # Missing provenance file -> returns None, no row created
    assert sync_provenance(job, lambda _path: None) is None
    assert not HarnessUrlGymBuild.objects.filter(job=job).exists()

    # Initial sync via callable reader
    provenance_v1 = {
        "schema_version": "alk.url-gym-provenance.v1",
        "track": "replay",
        "reasons": ["zero_mutations", "replay_self_check_clean"],
        "target_url": "https://docs.example.com/",
        "capture_epoch_ms": 1765238400000,
        "origins": ["docs.example.com", "cdn.example.com"],
        "states": 18,
        "exchanges": 312,
        "miss_rate": 0.005,
        "critic_iterations": 0,
        "structural_scores": {"/": 0.96, "/docs": 0.92},
        "archive_digest": "sha256:abc123",
    }

    def _callable_reader(rel_path: str):
        if rel_path == f"generic-harness/{URL_GYM_PROVENANCE_FILENAME}":
            return provenance_v1
        return None

    stage_output = sync_provenance(job, _callable_reader)
    assert stage_output is not None
    assert stage_output["kind"] == "url_gym_provenance"
    assert stage_output["data"]["track"] == "replay"
    assert "docs.example.com" in stage_output["summary"]

    build = HarnessUrlGymBuild.objects.get(job=job)
    assert job.url_gym.pk == build.pk
    assert build.target_url == "https://docs.example.com/"
    assert build.target_host == "docs.example.com"
    assert build.requested_mode == UrlGymMode.AUTO
    assert build.resolved_track == UrlGymTrack.REPLAY
    assert build.track_reasons == ["zero_mutations", "replay_self_check_clean"]
    assert build.capture_epoch_ms == 1765238400000
    assert build.miss_rate == pytest.approx(0.005)
    assert build.structural_score == pytest.approx(0.94)
    assert build.provenance["archive_digest"] == "sha256:abc123"

    # Second sync via object with read_text() updates existing row idempotently
    provenance_v2 = {
        **provenance_v1,
        "track": "hybrid",
        "reasons": ["two_mutation_endpoints"],
        "miss_rate": 0.012,
        "structural_score": 0.89,
    }

    class _TextReader:
        def read_text(self, rel_path: str) -> str:
            if rel_path == URL_GYM_PROVENANCE_FILENAME:
                return json.dumps(provenance_v2)
            raise FileNotFoundError(rel_path)

    stage_output_v2 = sync_provenance(job, _TextReader())
    assert stage_output_v2 is not None
    assert stage_output_v2["kind"] == "url_gym_provenance"
    assert HarnessUrlGymBuild.objects.filter(job=job).count() == 1
    build.refresh_from_db()
    assert build.resolved_track == UrlGymTrack.HYBRID
    assert build.track_reasons == ["two_mutation_endpoints"]
    assert build.miss_rate == pytest.approx(0.012)
    assert build.structural_score == pytest.approx(0.89)


def test_provenance_serializer_rejects_invalid_payloads() -> None:
    bad_track = UrlGymProvenanceSerializer(
        data={
            "track": "invalid_track",
            "target_url": "https://docs.example.com/",
        }
    )
    assert not bad_track.is_valid()
    assert "track" in bad_track.errors

    bad_miss_rate = UrlGymProvenanceSerializer(
        data={
            "track": "replay",
            "target_url": "https://docs.example.com/",
            "miss_rate": float("nan"),
        }
    )
    assert not bad_miss_rate.is_valid()
    assert "miss_rate" in bad_miss_rate.errors

    # Empty list structural_scores (legacy/empty ALK output) coerces cleanly to {}
    empty_scores = UrlGymProvenanceSerializer(
        data={
            "track": "replay",
            "target_url": "https://docs.example.com/",
            "structural_scores": [],
        }
    )
    assert empty_scores.is_valid(), empty_scores.errors
    assert empty_scores.validated_data["structural_scores"] == {}


# ---------------------------------------------------------------------------
# 8. P1-17: extra_origins ALWAYS run full SSRF validation
# ---------------------------------------------------------------------------


def test_extra_origins_nip_io_metadata_ip_is_rejected() -> None:
    """P1-17: target=https://x.nip.io with extra_origins=['169.254.169.254.nip.io'] MUST be rejected."""
    metadata_ip = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 0))]

    def _fake_getaddrinfo(host: str, port: Any, *args: Any, **kwargs: Any):
        if host == "169.254.169.254.nip.io":
            return metadata_ip
        return _PUBLIC_IP_ADDRINFO

    with patch(
        "tfc.utils.ssrf_guard.socket.getaddrinfo", side_effect=_fake_getaddrinfo
    ):
        with pytest.raises(drf_serializers.ValidationError) as exc_info:
            validate_website_source(
                {
                    "url": "https://x.nip.io/",
                    "authorization_attested": True,
                    "extra_origins": ["169.254.169.254.nip.io"],
                }
            )
        assert "extra_origins" in exc_info.value.detail


def test_extra_origins_same_registrable_domain_private_ip_is_rejected() -> None:
    """P1-17: same-domain extra_origins MUST NOT skip SSRF DNS validation."""
    internal_ip = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 0))]

    def _fake_getaddrinfo(host: str, port: Any, *args: Any, **kwargs: Any):
        if host == "internal.example.com":
            return internal_ip
        return _PUBLIC_IP_ADDRINFO

    with patch(
        "tfc.utils.ssrf_guard.socket.getaddrinfo", side_effect=_fake_getaddrinfo
    ):
        with pytest.raises(drf_serializers.ValidationError) as exc_info:
            validate_website_source(
                {
                    "url": "https://app.example.com/",
                    "authorization_attested": True,
                    "extra_origins": ["internal.example.com"],
                }
            )
        assert "extra_origins" in exc_info.value.detail


# ---------------------------------------------------------------------------
# 9. P0-3: Provider preflight, source acquisition, and sandbox provider accept website jobs
# ---------------------------------------------------------------------------


def test_website_source_provider_preflight_and_sandbox_flattening_do_not_raise_422() -> (
    None
):
    payload = _website_job_payload(
        website={
            "url": "https://docs.example.com/start",
            "mode": "replay",
            "extra_origins": ["cdn.example.com"],
            "authorization_attested": True,
        }
    )

    with patch.object(
        HostedSourceAcquirer,
        "acquire",
        side_effect=AssertionError(
            "HostedSourceAcquirer must not be called for website"
        ),
    ):
        assert _preflight_source_connectors(None, payload) == ([], [], 0, [], [], [])

    checks = _preflight_checks("website", None, 0, [], [], [])
    source_check = next(item for item in checks if item["id"] == "source")
    assert source_check["status"] == "skipped"

    archive, commit = acquire_source_archive(
        organization_id=None,
        workspace_id=None,
        source=payload["source"],
        label="website-test",
    )
    assert isinstance(archive, bytes) and len(archive) > 0
    assert commit == ""

    flattened = SandboxHarnessProvider._flatten_source(payload)
    assert flattened["website"]["url"] == "https://docs.example.com/start"
    assert (
        flattened["metadata"]["url_gym_request"]["url"]
        == "https://docs.example.com/start"
    )
    assert flattened["metadata"]["url_gym_request"]["mode"] == "replay"


# ---------------------------------------------------------------------------
# 10. Inline credential_values purpose inference for website login & remote browser
# ---------------------------------------------------------------------------


def test_website_auth_secret_alias_with_inline_credential_values_passes_create_and_preflight() -> (
    None
):
    payload = _website_job_payload(
        website={
            "url": "https://app.example.com/dashboard",
            "mode": "replay",
            "authorization_attested": True,
            "auth_secret_alias": "TARGET_SITE_LOGIN",
        }
    )
    payload["credential_values"] = {"TARGET_SITE_LOGIN": "user@example.com:s3cr3t"}
    with patch(
        "tfc.utils.ssrf_guard.socket.getaddrinfo", return_value=_PUBLIC_IP_ADDRINFO
    ):
        for serializer_cls in (HarnessJobCreateSerializer, HarnessPreflightSerializer):
            ser = serializer_cls(data=payload)
            assert ser.is_valid(), ser.errors
            ref = ser.validated_data["agent"]["secret_refs"]["TARGET_SITE_LOGIN"]
            assert ref["purpose"] == "target_site_login"


def test_remote_browser_credential_alias_with_inline_credential_values_gets_browser_provider_purpose() -> (
    None
):
    from simulate.services.hosted_harness_gateway import (
        resolve_platform_browser_provider_secrets,
    )

    payload = _website_job_payload(
        website={
            "url": "https://app.example.com/dashboard",
            "mode": "replay",
            "authorization_attested": True,
        },
        metadata={
            "remote_browser": {
                "provider": "browserbase",
                "credential_alias": "BROWSERBASE_API_KEY",
            }
        },
    )
    payload["credential_values"] = {"BROWSERBASE_API_KEY": "bb-key-123"}
    with patch(
        "tfc.utils.ssrf_guard.socket.getaddrinfo", return_value=_PUBLIC_IP_ADDRINFO
    ):
        ser = HarnessJobCreateSerializer(data=payload)
        assert ser.is_valid(), ser.errors
        ref = ser.validated_data["agent"]["secret_refs"]["BROWSERBASE_API_KEY"]
        assert ref["purpose"] == "browser_provider"
        assert resolve_platform_browser_provider_secrets(ser.validated_data) == {}


@pytest.mark.django_db
def test_hosted_provider_create_and_preflight_fail_fast_without_remote_browser_and_replay_survives(
    organization, user, workspace, settings, monkeypatch
) -> None:
    from simulate.services.harness_provider import HostedHarnessProvider

    for env_name in (settings.ALK_HOSTED_BROWSER_PROVIDER_SECRET_ENV or {}).values():
        monkeypatch.delenv(str(env_name), raising=False)
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.com"
    settings.HARNESS_VERSIONING_ENABLED = False

    payload = _website_job_payload(
        website={
            "url": "https://app.example.com/dashboard",
            "mode": "replay",
            "authorization_attested": True,
        }
    )
    provider = HostedHarnessProvider()
    req = SimpleNamespace(
        user=user,
        headers={"Idempotency-Key": "website-no-rb-1"},
        META={},
        data=payload,
        validated_data=payload,
        build_absolute_uri=lambda path="/": f"https://platform.example.com{path}",
    )

    with (
        patch(
            "simulate.services.harness_provider.request_organization",
            return_value=organization,
        ),
        patch(
            "simulate.services.harness_provider.request_workspace",
            return_value=workspace,
        ),
        patch(
            "simulate.services.hosted_harness_ingress._public_base_url",
            return_value="https://platform.example.com",
        ),
        patch(
            "simulate.temporal.client.hosted_harness_gateway_workflow_running",
            return_value=False,
        ),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow",
            return_value=None,
        ),
    ):
        preflight_resp = provider.preflight(req)
        assert preflight_resp.status_code == 422
        assert preflight_resp.data["error"] == "website_capture_requires_remote_browser"

        create_resp = provider.create(req)
        assert create_resp.status_code == 422
        assert create_resp.data["error"] == "website_capture_requires_remote_browser"

        # Now configure platform remote browser, create succeeds, then remove env and replay still succeeds.
        monkeypatch.setenv("ALK_BROWSERBASE_API_KEY", "bb-key-test")
        req.headers = {"Idempotency-Key": "website-replay-1"}
        created = provider.create(req)
        assert created.status_code in (200, 201, 202), created.data
        created_id = created.data["job"]["job_id"]

        monkeypatch.delenv("ALK_BROWSERBASE_API_KEY", raising=False)
        replayed = provider.create(req)
        assert replayed.status_code in (200, 201, 202), replayed.data
        assert replayed.data["job"]["job_id"] == created_id
