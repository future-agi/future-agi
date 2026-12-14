"""Tests for Platform remote browser validation, egress domains, summaries, and secret purposes."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.constants.remote_browser import (
    HARD_SESSION_CEILING_S,
    PROVIDER_EGRESS_DOMAINS,
    BrowserEgressPolicy,
    RemoteBrowserProvider,
    remote_browser_egress_domains,
)
from simulate.serializers.harness_job import (
    HarnessAgentSerializer,
    SecretReferenceSerializer,
)
from simulate.services.browser_surface import (
    MAX_WRITE_PATTERNS,
    SurfaceValidationError,
    detect_surface_kind,
    has_live_sites,
    surface_summary_from_metadata,
    validate_surface_metadata,
)
from simulate.services.harness_credentials import mint_secret_refs
from simulate.services.rl_built import cua_rl_refusal

# ---------------------------------------------------------------------------
# 1. Valid remote_browser metadata
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "metadata",
    [
        {
            "remote_browser": {
                "provider": "browserbase",
                "credential_alias": "BROWSERBASE_API_KEY",
                "project_id": "proj-123",
                "session_timeout_s": 600,
                "stealth": "basic",
                "verified": True,
                "proxy": {"mode": "provider_residential", "country": "US"},
                "solve_captcha": False,
                "record_session": True,
                "block_heavy_media": True,
            },
            "browser_allowed_sites": ["www.example.com"],
            "browser_egress_policy": "top_level_and_subresources",
            "browser_read_only_writes": True,
            "browser_allowed_write_patterns": [
                "https://*.algolia.net/1/indexes/*/queries"
            ],
        },
        {
            "remote_browser": {
                "provider": "steel",
                "credential_alias": "STEEL_API_KEY",
                "endpoint": "https://steel.acme.example.com:8443/v1",
                "session_timeout_s": HARD_SESSION_CEILING_S,
                "stealth": "advanced",
                "proxy": {"mode": "byo", "url_alias": "MY_PROXY_URL"},
            },
            "browser_egress_policy": "open_read_only",
            "browser_read_only_writes": True,
            # Empty/absent browser_allowed_sites is valid under open_read_only
            "browser_allowed_sites": [],
        },
        {
            "remote_browser": {
                "provider": "anchor",
                "credential_alias": "ANCHOR_API_KEY",
                "stealth": "off",
            },
            "browser_egress_policy": "open_read_only",
            "browser_read_only_writes": True,
        },
        {
            "remote_browser": {
                "provider": "remote_cdp",
                "endpoint": "wss://cdp.acme.example.com/devtools/browser/abc",
                "session_timeout_s": 120,
            },
            "browser_allowed_sites": ["docs.example.com"],
            "browser_egress_policy": "strict",
            # Explicit disabled desktop_environment does not conflict
            "desktop_environment": {"enabled": False},
        },
    ],
)
def test_validate_surface_metadata_accepts_valid_remote_browser(
    metadata: dict,
) -> None:
    validate_surface_metadata(metadata)


# ---------------------------------------------------------------------------
# 2. Invalid remote_browser / egress_policy / write_patterns / conflicts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bad_metadata", "expected_key"),
    [
        # Not an object
        ({"remote_browser": "browserbase"}, "remote_browser"),
        # Unknown provider
        (
            {"remote_browser": {"provider": "hyperbrowser"}},
            "remote_browser",
        ),
        ({"remote_browser": {"provider": ""}}, "remote_browser"),
        ({"remote_browser": {}}, "remote_browser"),
        # Unknown keys (explicitly rejecting K2 screenshot_* keys)
        (
            {
                "remote_browser": {
                    "provider": "browserbase",
                    "screenshot_format": "jpeg",
                }
            },
            "remote_browser",
        ),
        (
            {
                "remote_browser": {
                    "provider": "browserbase",
                    "screenshot_quality": 80,
                }
            },
            "remote_browser",
        ),
        (
            {
                "remote_browser": {
                    "provider": "browserbase",
                    "unexpected_field": True,
                }
            },
            "remote_browser",
        ),
        # session_timeout_s bounds and bool rejection
        (
            {
                "remote_browser": {
                    "provider": "browserbase",
                    "session_timeout_s": HARD_SESSION_CEILING_S + 1,
                }
            },
            "remote_browser",
        ),
        (
            {
                "remote_browser": {
                    "provider": "browserbase",
                    "session_timeout_s": 0,
                }
            },
            "remote_browser",
        ),
        (
            {
                "remote_browser": {
                    "provider": "browserbase",
                    "session_timeout_s": -10,
                }
            },
            "remote_browser",
        ),
        (
            {
                "remote_browser": {
                    "provider": "browserbase",
                    "session_timeout_s": True,
                }
            },
            "remote_browser",
        ),
        # remote_cdp requires endpoint
        ({"remote_browser": {"provider": "remote_cdp"}}, "remote_browser"),
        # Non-https/wss schemes rejected
        (
            {
                "remote_browser": {
                    "provider": "remote_cdp",
                    "endpoint": "ws://cdp.acme.example.com/devtools",
                }
            },
            "remote_browser",
        ),
        (
            {
                "remote_browser": {
                    "provider": "steel",
                    "endpoint": "http://steel.acme.example.com",
                }
            },
            "remote_browser",
        ),
        (
            {
                "remote_browser": {
                    "provider": "remote_cdp",
                    "endpoint": "file:///etc/passwd",
                }
            },
            "remote_browser",
        ),
        # Private / loopback / link-local / metadata / obfuscated endpoints rejected
        (
            {
                "remote_browser": {
                    "provider": "remote_cdp",
                    "endpoint": "wss://127.0.0.1:9222/devtools",
                }
            },
            "remote_browser",
        ),
        (
            {
                "remote_browser": {
                    "provider": "remote_cdp",
                    "endpoint": "wss://localhost:9222/devtools",
                }
            },
            "remote_browser",
        ),
        (
            {
                "remote_browser": {
                    "provider": "remote_cdp",
                    "endpoint": "wss://[::1]:9222/devtools",
                }
            },
            "remote_browser",
        ),
        (
            {
                "remote_browser": {
                    "provider": "steel",
                    "endpoint": "https://10.0.0.5:3000",
                }
            },
            "remote_browser",
        ),
        (
            {
                "remote_browser": {
                    "provider": "steel",
                    "endpoint": "https://169.254.169.254/latest/meta-data/",
                }
            },
            "remote_browser",
        ),
        (
            {
                "remote_browser": {
                    "provider": "steel",
                    "endpoint": "https://metadata.google.internal/",
                }
            },
            "remote_browser",
        ),
        (
            {
                "remote_browser": {
                    "provider": "steel",
                    "endpoint": "https://127.1/v1",
                }
            },
            "remote_browser",
        ),
        (
            {
                "remote_browser": {
                    "provider": "steel",
                    "endpoint": "https://user:pass@steel.acme.example.com/",
                }
            },
            "remote_browser",
        ),
        # Proxy validation
        (
            {
                "remote_browser": {
                    "provider": "browserbase",
                    "proxy": {"mode": "byo"},
                }
            },
            "remote_browser",
        ),
        (
            {
                "remote_browser": {
                    "provider": "browserbase",
                    "proxy": {"mode": "none", "url_alias": "SECRET_PROXY"},
                }
            },
            "remote_browser",
        ),
        (
            {
                "remote_browser": {
                    "provider": "browserbase",
                    "proxy": {"mode": "provider_residential", "country": "USA"},
                }
            },
            "remote_browser",
        ),
        # Mutual exclusivity conflicts
        (
            {
                "remote_browser": {"provider": "browserbase"},
                "simulated_sites": [{"host": "shop.acme.com", "name": "Shop"}],
            },
            "remote_browser",
        ),
        (
            {
                "remote_browser": {"provider": "browserbase"},
                "browser_local_world": True,
            },
            "remote_browser",
        ),
        (
            {
                "remote_browser": {"provider": "browserbase"},
                "desktop_environment": True,
            },
            "remote_browser",
        ),
        (
            {
                "remote_browser": {"provider": "browserbase"},
                "desktop_environment": {"width": 1280, "height": 800},
            },
            "remote_browser",
        ),
        (
            {
                "remote_browser": {"provider": "browserbase"},
                "surface_works_by": "screen",
            },
            "remote_browser",
        ),
        (
            {
                "remote_browser": {"provider": "browserbase"},
                "browser_host_overrides": {"app.acme.com": "127.0.0.1:4101"},
            },
            "remote_browser",
        ),
        # Egress policy rules
        ({"browser_egress_policy": "allow_all"}, "browser_egress_policy"),
        (
            {"browser_egress_policy": "top_level_and_subresources"},
            "browser_egress_policy",
        ),
        (
            {
                "browser_egress_policy": "open_read_only",
                "browser_read_only_writes": True,
            },
            "browser_egress_policy",
        ),
        (
            {
                "remote_browser": {"provider": "browserbase"},
                "browser_egress_policy": "open_read_only",
            },
            "browser_egress_policy",
        ),
        (
            {
                "remote_browser": {"provider": "browserbase"},
                "browser_egress_policy": "open_read_only",
                "browser_read_only_writes": False,
            },
            "browser_egress_policy",
        ),
        # browser_allowed_write_patterns validation
        (
            {"browser_allowed_write_patterns": "https://api.example.com/*"},
            "browser_allowed_write_patterns",
        ),
        (
            {"browser_allowed_write_patterns": [""]},
            "browser_allowed_write_patterns",
        ),
        (
            {
                "browser_allowed_write_patterns": [
                    f"https://example.com/{i}" for i in range(MAX_WRITE_PATTERNS + 1)
                ]
            },
            "browser_allowed_write_patterns",
        ),
    ],
)
def test_validate_surface_metadata_rejects_invalid_remote_browser_configs(
    bad_metadata: dict, expected_key: str
) -> None:
    with pytest.raises(SurfaceValidationError) as exc_info:
        validate_surface_metadata(bad_metadata)
    assert expected_key in exc_info.value.errors


# ---------------------------------------------------------------------------
# 3. Live-site detection, RL refusal, and surface kind detection
# ---------------------------------------------------------------------------


def test_has_live_sites_and_rl_refusal_for_remote_browser() -> None:
    meta = {
        "remote_browser": {"provider": "browserbase"},
        "browser_egress_policy": BrowserEgressPolicy.OPEN_READ_ONLY,
        "browser_read_only_writes": True,
        "browser_allowed_sites": [],
    }
    assert has_live_sites(meta) is True
    assert has_live_sites({"metadata": meta}, is_payload=True) is True
    assert detect_surface_kind(meta) == "browser"
    assert detect_surface_kind({"metadata": meta}, is_payload=True) == "browser"

    # C11 single source of truth: cua_rl_refusal blocks remote_browser via has_live_sites.
    fake_job = SimpleNamespace(payload={"metadata": meta}, stage_outputs=[])
    refusal = cua_rl_refusal(fake_job)
    assert refusal is not None
    assert refusal.code == "environment_live_site"
    assert refusal.status_code == 409


# ---------------------------------------------------------------------------
# 4. Safe surface summary (never echoes aliases or endpoint secrets)
# ---------------------------------------------------------------------------


def test_surface_summary_projects_safe_remote_browser_and_redacts_secrets() -> None:
    meta = {
        "remote_browser": {
            "provider": "steel",
            "credential_alias": "SECRET_STEEL_ALIAS",
            "project_id": "proj-secret-42",
            "endpoint": "https://steel.acme.example.com/v1?apiKey=super-secret-token",
            "session_timeout_s": 900,
            "stealth": "advanced",
            "verified": True,
            "proxy": {"mode": "byo", "country": "DE", "url_alias": "BYO_PROXY_SECRET"},
            "solve_captcha": True,
            "record_session": False,
            "block_heavy_media": False,
        },
        "browser_egress_policy": "top_level_and_subresources",
        "browser_read_only_writes": True,
    }
    summary = surface_summary_from_metadata(meta)
    assert summary is not None
    assert summary["kind"] == "browser"
    assert summary["live_sites"] is True
    assert summary["rl_blocked_reason"] == "live_site"
    assert summary["remote_browser"] == {
        "provider": "steel",
        "egress_policy": "top_level_and_subresources",
        "solve_captcha": True,
        "record_session": False,
        "block_heavy_media": False,
        "stealth": "advanced",
        "verified": True,
        "session_timeout_s": 900,
    }

    serialized = json.dumps(summary)
    for forbidden in (
        "SECRET_STEEL_ALIAS",
        "BYO_PROXY_SECRET",
        "super-secret-token",
        "credential_alias",
        "proxy_url_alias",
        "url_alias",
        "steel.acme.example.com",
    ):
        assert forbidden not in serialized

    # Non-remote browser surface returns remote_browser=None
    local_summary = surface_summary_from_metadata(
        {"browser_allowed_sites": ["app.example.com"]}
    )
    assert local_summary is not None
    assert local_summary["remote_browser"] is None


# ---------------------------------------------------------------------------
# 5. Provider egress domains
# ---------------------------------------------------------------------------


def test_remote_browser_egress_domains_returns_exact_provider_hosts() -> None:
    assert remote_browser_egress_domains(None) == frozenset()
    assert remote_browser_egress_domains({}) == frozenset()
    assert remote_browser_egress_domains({"remote_browser": "bad"}) == frozenset()
    assert (
        remote_browser_egress_domains({"remote_browser": {"provider": "unknown"}})
        == frozenset()
    )

    assert remote_browser_egress_domains(
        {"remote_browser": {"provider": RemoteBrowserProvider.BROWSERBASE}}
    ) == frozenset({"api.browserbase.com", "connect.browserbase.com"})
    assert PROVIDER_EGRESS_DOMAINS[RemoteBrowserProvider.BROWSERBASE] == frozenset(
        {"api.browserbase.com", "connect.browserbase.com"}
    )

    assert remote_browser_egress_domains(
        {"remote_browser": {"provider": RemoteBrowserProvider.STEEL}}
    ) == frozenset({"api.steel.dev", "connect.steel.dev"})
    assert remote_browser_egress_domains(
        {
            "remote_browser": {
                "provider": RemoteBrowserProvider.STEEL,
                "endpoint": "https://steel.acme.example.com:3000/v1?token=abc",
            }
        }
    ) == frozenset({"steel.acme.example.com"})

    assert remote_browser_egress_domains(
        {"remote_browser": {"provider": RemoteBrowserProvider.ANCHOR}}
    ) == frozenset({"api.anchorbrowser.io", "connect.anchorbrowser.io"})

    assert remote_browser_egress_domains(
        {
            "remote_browser": {
                "provider": RemoteBrowserProvider.REMOTE_CDP,
                "endpoint": "wss://cdp.acme.example.com:9443/devtools/browser/1?sig=xyz",
            }
        }
    ) == frozenset({"cdp.acme.example.com"})

    # Private / invalid endpoints fail closed to empty set
    assert (
        remote_browser_egress_domains(
            {
                "remote_browser": {
                    "provider": RemoteBrowserProvider.REMOTE_CDP,
                    "endpoint": "wss://127.0.0.1:9222/devtools",
                }
            }
        )
        == frozenset()
    )
    assert (
        remote_browser_egress_domains(
            {
                "remote_browser": {
                    "provider": RemoteBrowserProvider.STEEL,
                    "endpoint": "http://10.0.0.2:3000",
                }
            }
        )
        == frozenset()
    )


# ---------------------------------------------------------------------------
# 6. Secret ref minting and serializer purpose choices
# ---------------------------------------------------------------------------


def test_mint_secret_refs_supports_browser_provider_and_target_site_login() -> None:
    org = SimpleNamespace(id="org-1")
    with patch(
        "simulate.services.harness_credentials.HostedHarnessSecret.objects.create"
    ) as mock_create:
        default_refs = mint_secret_refs(org, {"OPENAI_API_KEY": "sk-1"})
        assert default_refs["OPENAI_API_KEY"]["purpose"] == "target_provider"

        created_keys: list[str] = []
        browser_refs = mint_secret_refs(
            org,
            {"BROWSERBASE_API_KEY": "bb-secret"},
            created=created_keys,
            purpose="browser_provider",
        )
        assert browser_refs["BROWSERBASE_API_KEY"]["manager"] == "platform-vault"
        assert browser_refs["BROWSERBASE_API_KEY"]["purpose"] == "browser_provider"
        assert len(created_keys) == 1

        login_refs = mint_secret_refs(
            org,
            {"SITE_LOGIN_PASSWORD": "pw"},
            purpose="target_site_login",
        )
        assert login_refs["SITE_LOGIN_PASSWORD"]["purpose"] == "target_site_login"
        assert mock_create.call_count == 3

        with pytest.raises(ValueError, match="unsupported secret purpose"):
            mint_secret_refs(org, {"X": "y"}, purpose="simulator_provider")


@pytest.mark.parametrize("purpose", ["browser_provider", "target_site_login"])
def test_secret_reference_and_agent_serializers_accept_new_purposes(
    purpose: str,
) -> None:
    ref_serializer = SecretReferenceSerializer(
        data={
            "manager": "platform-vault",
            "key": "harness-key-123",
            "version": "1",
            "purpose": purpose,
        }
    )
    assert ref_serializer.is_valid(), ref_serializer.errors
    assert ref_serializer.validated_data["purpose"] == purpose

    agent_serializer = HarnessAgentSerializer(
        data={
            "connector": "auto",
            "config": {},
            "secret_refs": {
                "BROWSERBASE_API_KEY": {
                    "manager": "platform-vault",
                    "key": "harness-key-123",
                    "version": "1",
                    "purpose": purpose,
                }
            },
        }
    )
    assert agent_serializer.is_valid(), agent_serializer.errors
    assert (
        agent_serializer.validated_data["secret_refs"]["BROWSERBASE_API_KEY"]["purpose"]
        == purpose
    )


def test_agent_serializer_still_rejects_simulator_provider_purpose() -> None:
    agent_serializer = HarnessAgentSerializer(
        data={
            "connector": "auto",
            "config": {},
            "secret_refs": {
                "DEEPGRAM_API_KEY": {
                    "manager": "platform-vault",
                    "key": "harness-key-123",
                    "purpose": "simulator_provider",
                }
            },
        }
    )
    assert not agent_serializer.is_valid()
    assert "target_provider" in str(agent_serializer.errors)
