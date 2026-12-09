"""Tests for typed surface summary serializers and replay alias/determinism validation."""

from __future__ import annotations

import pytest

from simulate.constants.remote_browser import (
    BrowserEgressPolicy,
    RemoteBrowserProvider,
)
from simulate.serializers.harness_environment import (
    HarnessEnvironmentSurfaceSitesResponseSerializer,
    HarnessEnvironmentSurfaceSummarySerializer,
    HarnessEnvironmentWorldSerializer,
    RemoteBrowserSummarySerializer,
    UrlGymSummarySerializer,
)
from simulate.services.browser_surface import (
    MAX_CAPTURE_EPOCH_MS,
    MAX_DETERMINISM_SEED,
    MAX_SITE_HOST_ALIASES,
    SurfaceValidationError,
    _validate_start_url,
    has_live_sites,
    surface_summary_from_metadata,
    validate_surface_metadata,
)


# ---------------------------------------------------------------------------
# 1. Typed surface summary serializers & additive legacy passthrough
# ---------------------------------------------------------------------------


def test_surface_fields_use_typed_summary_serializer_at_both_sites() -> None:
    sites_resp_field = HarnessEnvironmentSurfaceSitesResponseSerializer().fields[
        "surface"
    ]
    world_field = HarnessEnvironmentWorldSerializer().fields["surface"]

    for field in (sites_resp_field, world_field):
        assert isinstance(field, HarnessEnvironmentSurfaceSummarySerializer)
        assert field.required is False
        assert field.allow_null is True

    summary_fields = HarnessEnvironmentSurfaceSummarySerializer().fields
    assert isinstance(summary_fields["remote_browser"], RemoteBrowserSummarySerializer)
    assert summary_fields["remote_browser"].required is False
    assert summary_fields["remote_browser"].allow_null is True
    assert isinstance(summary_fields["url_gym"], UrlGymSummarySerializer)
    assert summary_fields["url_gym"].required is False
    assert summary_fields["url_gym"].allow_null is True

    rb_fields = RemoteBrowserSummarySerializer().fields
    assert set(rb_fields["provider"].choices) == set(RemoteBrowserProvider.values)
    assert set(rb_fields["egress_policy"].choices) == set(BrowserEgressPolicy.values)


def test_surface_summary_serializer_with_remote_browser_nullable_url_gym_and_legacy_keys() -> (
    None
):
    summary = surface_summary_from_metadata(
        {
            "remote_browser": {
                "provider": "steel",
                "credential_alias": "STEEL_API_KEY",
                "session_timeout_s": 900,
                "stealth": "advanced",
                "verified": True,
                "solve_captcha": True,
                "record_session": False,
                "block_heavy_media": False,
            },
            "browser_egress_policy": "top_level_and_subresources",
            "browser_read_only_writes": True,
            "browser_allowed_sites": ["docs.example.com"],
            "max_parallel_browsers": 8,
        }
    )
    assert summary is not None
    assert summary["url_gym"] is None

    # Include an extra legacy key and verify additive passthrough.
    payload_with_legacy = {
        **summary,
        "legacy_custom_flag": "keep-me",
        "desktop": False,
    }
    serialized = HarnessEnvironmentSurfaceSummarySerializer(payload_with_legacy).data

    assert serialized["kind"] == "browser"
    assert serialized["works_by"] == "page"
    assert serialized["live_sites"] is True
    assert serialized["rl_blocked_reason"] == "live_site"
    assert serialized["max_parallel_browsers"] == 8
    assert serialized["url_gym"] is None
    assert serialized["remote_browser"] == {
        "provider": "steel",
        "egress_policy": "top_level_and_subresources",
        "solve_captcha": True,
        "record_session": False,
        "block_heavy_media": False,
        "stealth": "advanced",
        "verified": True,
        "session_timeout_s": 900,
    }
    # Legacy keys from surface_summary_from_metadata and callers pass through untouched.
    assert serialized["action_limit"] == 30
    assert serialized["readiness_checks"] == summary["readiness_checks"]
    assert serialized["legacy_custom_flag"] == "keep-me"
    assert serialized["desktop"] is False


def test_surface_summary_serializer_with_url_gym_and_wrapper_serializers() -> None:
    summary = surface_summary_from_metadata(
        {
            "simulated_sites": [
                {"host": "acme-docs.test", "name": "Acme Docs (replay)"}
            ],
            "site_host_aliases": {
                "docs.acme.com": "acme-docs.test",
                "cdn.acme.com": "acme-docs.test",
            },
            "browser_first_page": "https://docs.acme.com/",
            "url_gym": {
                "track": "replay",
                "mode": "auto",
                "target_url": "https://docs.acme.com/",
                "capture_epoch_ms": 1765238400000,
                "archive_digest": "sha256:deadbeef",
                "origins_count": 2,
            },
        }
    )
    assert summary is not None
    assert summary["live_sites"] is False
    assert summary["rl_blocked_reason"] is None
    assert summary["remote_browser"] is None
    assert summary["url_gym"] == {
        "track": "replay",
        "mode": "auto",
        "target_url": "https://docs.acme.com/",
        "capture_epoch_ms": 1765238400000,
        "archive_digest": "sha256:deadbeef",
        "origins_count": 2,
    }
    assert summary["site_host_aliases"] == {
        "docs.acme.com": "acme-docs.test",
        "cdn.acme.com": "acme-docs.test",
    }

    resp_data = HarnessEnvironmentSurfaceSitesResponseSerializer(
        {"surface": summary}
    ).data
    assert resp_data["surface"]["url_gym"] == summary["url_gym"]
    assert resp_data["surface"]["remote_browser"] is None
    assert resp_data["surface"]["first_page"] == "https://docs.acme.com/"

    null_resp = HarnessEnvironmentSurfaceSitesResponseSerializer(
        {"surface": None}
    ).data
    assert null_resp["surface"] is None

    world_data = HarnessEnvironmentWorldSerializer(
        {
            "runtime": {},
            "personas": [],
            "stores": [],
            "tables": [],
            "total_rows": 0,
            "surface": summary,
        }
    ).data
    assert world_data["surface"]["url_gym"]["track"] == "replay"
    assert world_data["surface"]["site_host_aliases"] == {
        "docs.acme.com": "acme-docs.test",
        "cdn.acme.com": "acme-docs.test",
    }


def test_remote_browser_summary_serializer_strips_unexpected_secret_fields() -> None:
    serialized = HarnessEnvironmentSurfaceSummarySerializer(
        {
            "kind": "browser",
            "remote_browser": {
                "provider": "browserbase",
                "egress_policy": "strict",
                "credential_alias": "LEAKED_ALIAS",
                "endpoint": "wss://secret.example.com?token=123",
            },
        }
    ).data
    assert serialized["remote_browser"] == {
        "provider": "browserbase",
        "egress_policy": "strict",
    }
    assert "credential_alias" not in serialized["remote_browser"]
    assert "endpoint" not in serialized["remote_browser"]


def test_url_gym_summary_counts_origins_list_fallback() -> None:
    summary = surface_summary_from_metadata(
        {
            "simulated_sites": [{"host": "acme-docs.test"}],
            "url_gym": {
                "track": "hybrid",
                "origins": ["docs.acme.com", "api.acme.com", "cdn.acme.com"],
            },
        }
    )
    assert summary is not None
    assert summary["url_gym"] == {
        "track": "hybrid",
        "mode": None,
        "target_url": None,
        "capture_epoch_ms": None,
        "archive_digest": None,
        "origins_count": 3,
    }


# ---------------------------------------------------------------------------
# 2. site_host_aliases validation
# ---------------------------------------------------------------------------


def test_validate_site_host_aliases_accepts_valid_and_max_64_entries() -> None:
    aliases_64 = {
        f"origin-{i}.acme.com": "acme-docs.test" for i in range(MAX_SITE_HOST_ALIASES)
    }
    validate_surface_metadata(
        {
            "simulated_sites": [{"host": "acme-docs.test", "name": "Acme Docs"}],
            "site_host_aliases": aliases_64,
            "browser_first_page": "https://origin-0.acme.com/",
        }
    )
    # Empty mapping is valid.
    validate_surface_metadata(
        {
            "simulated_sites": [{"host": "acme-docs.test"}],
            "site_host_aliases": {},
        }
    )


@pytest.mark.parametrize(
    "bad_metadata",
    [
        # Not a mapping
        {
            "simulated_sites": [{"host": "acme-docs.test"}],
            "site_host_aliases": ["docs.acme.com"],
        },
        # Exceeds 64 keys
        {
            "simulated_sites": [{"host": "acme-docs.test"}],
            "site_host_aliases": {
                f"origin-{i}.acme.com": "acme-docs.test"
                for i in range(MAX_SITE_HOST_ALIASES + 1)
            },
        },
        # IP literals
        {
            "simulated_sites": [{"host": "acme-docs.test"}],
            "site_host_aliases": {"127.0.0.1": "acme-docs.test"},
        },
        {
            "simulated_sites": [{"host": "acme-docs.test"}],
            "site_host_aliases": {"8.8.8.8": "acme-docs.test"},
        },
        {
            "simulated_sites": [{"host": "acme-docs.test"}],
            "site_host_aliases": {"[::1]": "acme-docs.test"},
        },
        {
            "simulated_sites": [{"host": "acme-docs.test"}],
            "site_host_aliases": {"127.1": "acme-docs.test"},
        },
        # localhost / *.localhost / metadata.*
        {
            "simulated_sites": [{"host": "acme-docs.test"}],
            "site_host_aliases": {"localhost": "acme-docs.test"},
        },
        {
            "simulated_sites": [{"host": "acme-docs.test"}],
            "site_host_aliases": {"app.localhost": "acme-docs.test"},
        },
        {
            "simulated_sites": [{"host": "acme-docs.test"}],
            "site_host_aliases": {"metadata.google.internal": "acme-docs.test"},
        },
        {
            "simulated_sites": [{"host": "acme-docs.test"}],
            "site_host_aliases": {"metadata.acme.com": "acme-docs.test"},
        },
        # Reserved TLDs (.test, .local, .invalid, .internal, .example)
        {
            "simulated_sites": [{"host": "acme-docs.test"}],
            "site_host_aliases": {"other.acme.test": "acme-docs.test"},
        },
        {
            "simulated_sites": [{"host": "acme-docs.test"}],
            "site_host_aliases": {"other.acme.local": "acme-docs.test"},
        },
        {
            "simulated_sites": [{"host": "acme-docs.test"}],
            "site_host_aliases": {"other.acme.invalid": "acme-docs.test"},
        },
        {
            "simulated_sites": [{"host": "acme-docs.test"}],
            "site_host_aliases": {"other.acme.internal": "acme-docs.test"},
        },
        {
            "simulated_sites": [{"host": "acme-docs.test"}],
            "site_host_aliases": {"other.acme.example": "acme-docs.test"},
        },
        # Wildcard / malformed hostname
        {
            "simulated_sites": [{"host": "acme-docs.test"}],
            "site_host_aliases": {"*.acme.com": "acme-docs.test"},
        },
        {
            "simulated_sites": [{"host": "acme-docs.test"}],
            "site_host_aliases": {"singlelabel": "acme-docs.test"},
        },
        # Target not in declared simulated_sites
        {
            "site_host_aliases": {"docs.acme.com": "acme-docs.test"},
        },
        {
            "simulated_sites": [{"host": "other-site.test"}],
            "site_host_aliases": {"docs.acme.com": "acme-docs.test"},
        },
        {
            "browser_host_overrides": {"acme-docs.test": "127.0.0.1:8080"},
            "site_host_aliases": {"docs.acme.com": "acme-docs.test"},
        },
        # Non-string target
        {
            "simulated_sites": [{"host": "acme-docs.test"}],
            "site_host_aliases": {"docs.acme.com": 123},
        },
    ],
)
def test_validate_site_host_aliases_rejects_invalid_entries(
    bad_metadata: dict,
) -> None:
    with pytest.raises(SurfaceValidationError) as exc_info:
        validate_surface_metadata(bad_metadata)
    assert "site_host_aliases" in exc_info.value.errors


# ---------------------------------------------------------------------------
# 3. browser_determinism validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "determinism",
    [
        {"capture_epoch_ms": 1765238400000, "seed": 1337},
        {
            "capture_epoch_ms": 0,
            "seed": 0,
            "timezone": "UTC",
            "locale": "en-US",
            "freeze_clock": True,
        },
        {
            "capture_epoch_ms": MAX_CAPTURE_EPOCH_MS,
            "seed": MAX_DETERMINISM_SEED,
            "timezone": "America/New_York",
            "locale": "zh-Hans-CN",
            "freeze_clock": False,
        },
        {
            "capture_epoch_ms": 1700000000000,
            "seed": 42,
            "timezone": None,
            "locale": "fr",
            "freeze_clock": None,
        },
    ],
)
def test_validate_browser_determinism_accepts_valid_configs(
    determinism: dict,
) -> None:
    validate_surface_metadata({"browser_determinism": determinism})


@pytest.mark.parametrize(
    "bad_determinism",
    [
        # Not an object
        "utc",
        ["capture_epoch_ms"],
        # Unknown key
        {"capture_epoch_ms": 1000, "seed": 1, "unknown_key": True},
        # Missing required fields
        {"seed": 1},
        {"capture_epoch_ms": 1000},
        # capture_epoch_ms type / bounds
        {"capture_epoch_ms": True, "seed": 1},
        {"capture_epoch_ms": -1, "seed": 1},
        {"capture_epoch_ms": MAX_CAPTURE_EPOCH_MS + 1, "seed": 1},
        {"capture_epoch_ms": "1765238400000", "seed": 1},
        {"capture_epoch_ms": 1234.5, "seed": 1},
        # seed type / bounds
        {"capture_epoch_ms": 1000, "seed": False},
        {"capture_epoch_ms": 1000, "seed": -1},
        {"capture_epoch_ms": 1000, "seed": MAX_DETERMINISM_SEED + 1},
        {"capture_epoch_ms": 1000, "seed": "42"},
        # Unknown / invalid timezone
        {"capture_epoch_ms": 1000, "seed": 1, "timezone": "PST"},
        {"capture_epoch_ms": 1000, "seed": 1, "timezone": "Mars/Olympus"},
        {"capture_epoch_ms": 1000, "seed": 1, "timezone": ""},
        {"capture_epoch_ms": 1000, "seed": 1, "timezone": " UTC "},
        {"capture_epoch_ms": 1000, "seed": 1, "timezone": 123},
        # Invalid BCP-47 locale
        {"capture_epoch_ms": 1000, "seed": 1, "locale": "en_US"},
        {"capture_epoch_ms": 1000, "seed": 1, "locale": "english"},
        {"capture_epoch_ms": 1000, "seed": 1, "locale": "123"},
        {"capture_epoch_ms": 1000, "seed": 1, "locale": ""},
        {"capture_epoch_ms": 1000, "seed": 1, "locale": "en-US!"},
        {"capture_epoch_ms": 1000, "seed": 1, "locale": 42},
        # Non-bool freeze_clock
        {"capture_epoch_ms": 1000, "seed": 1, "freeze_clock": "true"},
        {"capture_epoch_ms": 1000, "seed": 1, "freeze_clock": 1},
    ],
)
def test_validate_browser_determinism_rejects_invalid_configs(
    bad_determinism: object,
) -> None:
    with pytest.raises(SurfaceValidationError) as exc_info:
        validate_surface_metadata({"browser_determinism": bad_determinism})
    assert "browser_determinism" in exc_info.value.errors


# ---------------------------------------------------------------------------
# 4. _validate_start_url aliased host & has_live_sites alias-only replay
# ---------------------------------------------------------------------------


def test_validate_start_url_accepts_aliased_host_and_enforces_url_safety() -> None:
    assert (
        _validate_start_url(
            "https://docs.acme.com/getting-started",
            simulated_hosts={"acme-docs.test"},
            allowed_sites=["other.example.com"],
            aliased_hosts={"docs.acme.com"},
        )
        is None
    )
    # Without alias, mismatched allowed_sites rejects it.
    assert (
        _validate_start_url(
            "https://docs.acme.com/getting-started",
            simulated_hosts={"acme-docs.test"},
            allowed_sites=["other.example.com"],
        )
        is not None
    )
    # Alias still cannot bypass non-default port or userinfo rules.
    assert (
        _validate_start_url(
            "https://user:pass@docs.acme.com/",
            simulated_hosts={"acme-docs.test"},
            allowed_sites=[],
            aliased_hosts={"docs.acme.com"},
        )
        is not None
    )
    assert (
        _validate_start_url(
            "https://docs.acme.com:8443/",
            simulated_hosts={"acme-docs.test"},
            allowed_sites=[],
            aliased_hosts={"docs.acme.com"},
        )
        is not None
    )


def test_has_live_sites_is_false_for_alias_only_replay_metadata() -> None:
    replay_meta = {
        "simulated_sites": [{"host": "acme-docs.test", "name": "Acme Docs (replay)"}],
        "site_host_aliases": {
            "docs.acme.com": "acme-docs.test",
            "cdn.acme.com": "acme-docs.test",
        },
        "browser_first_page": "https://docs.acme.com/",
        "browser_determinism": {
            "capture_epoch_ms": 1765238400000,
            "seed": 1337,
            "timezone": "UTC",
            "locale": "en-US",
        },
    }
    validate_surface_metadata(replay_meta)
    assert has_live_sites(replay_meta) is False
    assert has_live_sites({"metadata": replay_meta}, is_payload=True) is False

    summary = surface_summary_from_metadata(replay_meta)
    assert summary is not None
    assert summary["live_sites"] is False
    assert summary["rl_blocked_reason"] is None


# ---------------------------------------------------------------------------
# 5. Reserved Platform secret alias rejection (Opus Wave 2 P2-1 hardening)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "reserved_alias",
    [
        "FI_POLICY_API_KEY",
        "ALK_SIMULATOR_API_KEY",
        "AGENTCC_API_KEY",
        "AGENTCC_GEMINI_KEY",
        "FUTURE_AGI_OBSERVABILITY_API_KEY",
        "OTEL_EXPORTER_OTLP_HEADERS",
        "agentcc_api_key",
    ],
)
def test_validate_remote_browser_rejects_reserved_platform_secret_aliases(
    reserved_alias: str,
) -> None:
    with pytest.raises(SurfaceValidationError) as exc_info:
        validate_surface_metadata(
            {
                "remote_browser": {
                    "provider": "browserbase",
                    "credential_alias": reserved_alias,
                }
            }
        )
    assert "remote_browser" in exc_info.value.errors
    assert "reserved" in exc_info.value.errors["remote_browser"]

    with pytest.raises(SurfaceValidationError) as proxy_exc_info:
        validate_surface_metadata(
            {
                "remote_browser": {
                    "provider": "browserbase",
                    "credential_alias": "BROWSERBASE_API_KEY",
                    "proxy": {"mode": "byo", "url_alias": reserved_alias},
                }
            }
        )
    assert "remote_browser" in proxy_exc_info.value.errors
    assert "reserved" in proxy_exc_info.value.errors["remote_browser"]
