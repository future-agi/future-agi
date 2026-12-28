"""Tests for the production certification v2 suite manifest and committed-suite gate.

Pure manifest validation tests run with no Django DB dependency; the
``test_committed_suites_materialize`` gate runs every enabled case's payload
through the real ``HarnessJobCreateSerializer`` so typos, bad connectors,
missing SHAs, or secret leaks fail CI before merge.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from simulate.certification.manifest import (
    CertificationManifestError,
    campaign_idempotency_key,
    case_idempotency_key,
    expand_enabled_cases,
    expiring_authorizations,
    load_manifest_text,
    load_suite,
    load_suite_dir,
    pending_summary,
    require_admission_ready,
    suite_digest,
    suite_manifest_path,
    validate_manifest,
)

SHA = "a" * 40
FP = "b" * 64
MANIFEST_SETTINGS = {
    "PRODUCTION_CERTIFICATION_ECHO_BASE_URL": "https://echo.example.test"
}


def _validate(doc: dict, *, settings: dict[str, str] | None = None) -> dict:
    return validate_manifest(
        doc,
        manifest_settings=MANIFEST_SETTINGS if settings is None else settings,
    )


def _base_suite(cases: list[dict] | None = None, **overrides) -> dict:
    doc = {
        "version": 2,
        "suite_key": "test_suite_v2",
        "lanes": ["oss_repos", "archive_agents", "voice_providers", "product_flows"],
        "defaults": {
            "max_concurrent": {"quick": 4, "full": 6},
            "max_duration_seconds": 3600,
            "scenario_count": 2,
            "seed": 42,
            "verify": "build",
            "artifacts": {"level": "full"},
            "alerts": {
                "digest_interval_seconds": 600,
                "storm_min_failures": 5,
                "storm_failure_ratio": 0.5,
            },
        },
        "env_presets": {
            "agentcc-openai": {
                "OPENAI_BASE_URL": "https://gateway.futureagi.com/v1",
                "OPENAI_MODEL": "vertex_ai/gemini-3.7-flash",
            },
            "livekit-cloud": {
                "LIVEKIT_URL": "wss://example.livekit.cloud",
            },
        },
        "authorization": {
            "futureagi": {
                "owner": "simulations",
                "automated_production_calls": "approved",
                "approved_by": "futureagi-simulations",
                "approved_at": "2026-12-22T00:00:00Z",
                "target_ownership": "futureagi",
            },
            "provider_test": {
                "owner": "simulations",
                "automated_production_calls": "approved",
                "approved_by": "futureagi-simulations",
                "approved_at": "2026-12-22T00:00:00Z",
                "target_ownership": "provider_test",
                "target_endpoint_reviewed": True,
            },
            "external": {
                "owner": "simulations",
                "automated_production_calls": "approved",
                "approved_by": "futureagi-simulations",
                "approved_at": "2026-12-22T00:00:00Z",
                "target_ownership": "external",
                "expires_at": "2027-12-22T00:00:00Z",
            },
        },
        "cases": cases if cases is not None else [_github_case()],
    }
    doc.update(overrides)
    return doc


def _github_case(**overrides) -> dict:
    case = {
        "case_key": "sample_github_agent",
        "lane": "oss_repos",
        "name": "Sample GitHub Agent",
        "tiers": ["quick", "full"],
        "source": {
            "kind": "github",
            "repository": "future-agi/sample-agent",
            "commit_sha": SHA,
        },
        "agent": {
            "connector": "auto",
            "credentials": ["openai-agentcc"],
            "env_preset": "agentcc-openai",
            "env": {"MODEL_PROVIDER": "openai"},
        },
        "authorization": "futureagi",
        "expect": {"outcome": "completed"},
    }
    case.update(overrides)
    return case


def _err(fn, code: str) -> CertificationManifestError:
    with pytest.raises(CertificationManifestError) as exc:
        fn()
    assert exc.value.code == code, (
        f"expected {code!r}, got {exc.value.code!r}: {exc.value}"
    )
    return exc.value


# ---------------------------------------------------------------------------
# shipped v2 suite + directory loader
# ---------------------------------------------------------------------------


def test_shipped_v2_suite_loads_validates_and_is_admission_ready():
    doc = load_suite("production_agents_v2")
    normalized = _validate(doc)
    require_admission_ready(normalized, now=datetime(2027, 1, 1, tzinfo=UTC))
    quick = expand_enabled_cases(normalized, tier="quick")
    assert len(quick) == 9
    assert {c["case_key"] for c in quick} >= {
        "strands_fastapi_mcp",
        "mcp_agent_fastapi_ws",
        "claude_agent_sdk_api",
    }
    assert suite_manifest_path("production_agents_v2").is_dir()


def test_directory_loader_enforces_stem_and_lane_structure(tmp_path: Path):
    suite_dir = tmp_path / "demo_suite"
    (suite_dir / "cases" / "oss_repos").mkdir(parents=True)
    (suite_dir / "suite.yaml").write_text(
        yaml.safe_dump(
            {
                "version": 2,
                "suite_key": "demo_suite",
                "lanes": ["oss_repos"],
                "defaults": {},
                "authorization": {
                    "futureagi": {
                        "owner": "simulations",
                        "automated_production_calls": "approved",
                        "approved_by": "futureagi-simulations",
                        "approved_at": "2026-12-22T00:00:00Z",
                        "target_ownership": "futureagi",
                    }
                },
            }
        )
    )
    # Wrong stem vs case_key -> invalid_case_key
    bad_file = suite_dir / "cases" / "oss_repos" / "wrong_stem.yaml"
    bad_file.write_text(yaml.safe_dump(_github_case(case_key="other_key")))
    _err(lambda: load_suite_dir(suite_dir), "invalid_case_key")
    bad_file.unlink()

    # Unknown lane directory -> unknown_lane
    (suite_dir / "cases" / "unlisted_lane").mkdir()
    (suite_dir / "cases" / "unlisted_lane" / "a_case.yaml").write_text(
        yaml.safe_dump(_github_case(case_key="a_case"))
    )
    _err(lambda: load_suite_dir(suite_dir), "unknown_lane")


def test_unknown_suite_key_and_duplicate_yaml_keys_are_rejected():
    _err(lambda: suite_manifest_path("no_such_suite"), "unknown_suite")
    _err(lambda: suite_manifest_path("../escape"), "invalid_suite_key")
    _err(
        lambda: load_manifest_text("version: 2\nversion: 2\n"),
        "duplicate_key",
    )


# ---------------------------------------------------------------------------
# validation rules (§2.2)
# ---------------------------------------------------------------------------


def test_rejects_v1_schema_and_unknown_lane():
    _err(lambda: _validate(_base_suite(version=1)), "invalid_schema")
    _err(
        lambda: _validate(_base_suite([_github_case(lane="made_up")])),
        "unknown_lane",
    )


def test_rejects_sensitive_env_names_and_secret_values_in_env_and_presets():
    # Sensitive env name in case env
    case = _github_case()
    case["agent"]["env"]["OPENAI_API_KEY"] = "not-even-a-real-key"
    _err(lambda: _validate(_base_suite([case])), "raw_secret_material")

    # Secret-shaped value in non-sensitive env name
    case2 = _github_case()
    case2["agent"]["env"]["CUSTOM_MODEL"] = "sk-1234567890abcdef"
    _err(lambda: _validate(_base_suite([case2])), "raw_secret_material")

    # Sensitive env name in suite env_preset
    bad_presets = {"bad-preset": {"ANTHROPIC_API_KEY": "placeholder"}}
    _err(
        lambda: _validate(_base_suite(env_presets=bad_presets)),
        "raw_secret_material",
    )

    # Runner-owned cloud project env is forbidden in case env and suite presets
    gcp_case = _github_case()
    gcp_case["agent"]["env"]["GOOGLE_CLOUD_PROJECT"] = "some-project"
    _err(lambda: _validate(_base_suite([gcp_case])), "internal_identifier")

    gcp_presets = {"bad-gcp": {"GOOGLE_CLOUD_PROJECT": "some-project"}}
    _err(
        lambda: _validate(_base_suite(env_presets=gcp_presets)),
        "internal_identifier",
    )


def test_quick_tier_forbids_quarantined_disabled_and_parked_cases():
    # Quarantined in quick -> rejected
    q = _github_case(
        known_issue={"url": "https://github.com/future-agi/future-agi/issues/1"}
    )
    _err(lambda: _validate(_base_suite([q])), "quick_tier_unstable")
    # Quarantined in full only -> accepted
    q_full = {**q, "tiers": ["full"]}
    normalized = _validate(_base_suite([q_full]))
    assert pending_summary(normalized)["quarantined"] == {
        "sample_github_agent": "https://github.com/future-agi/future-agi/issues/1"
    }

    # Disabled in quick -> rejected
    dis = _github_case(enabled=False, pending=["waiting"])
    _err(lambda: _validate(_base_suite([dis])), "quick_tier_unstable")

    # Parked in quick -> rejected; parked in full -> accepted
    parked = _github_case(expect={"outcome": "parked", "fields": ["TAVILY_API_KEY"]})
    _err(lambda: _validate(_base_suite([parked])), "quick_tier_unstable")
    _validate(_base_suite([{**parked, "tiers": ["full"]}]))


def test_source_validation_github_archive_remote_website():
    # GitHub missing SHA when enabled -> source_commit_unverified
    no_sha = _github_case(source={"kind": "github", "repository": "a/b"})
    _err(lambda: _validate(_base_suite([no_sha])), "source_commit_unverified")

    # GitHub subfolder traversal -> invalid_source
    bad_sub = _github_case(
        source={
            "kind": "github",
            "repository": "a/b",
            "commit_sha": SHA,
            "subfolder": "../secret",
        }
    )
    _err(lambda: _validate(_base_suite([bad_sub])), "invalid_source")

    # Archive requires fixture, 64-hex fingerprint, pinned origin
    good_archive = _github_case(
        lane="archive_agents",
        source={
            "kind": "archive",
            "fixture": "python-chat-unpackaged",
            "source_fingerprint": FP,
            "origin": {
                "repository": "future-agi/certification-agents",
                "commit_sha": SHA,
                "path": "archive_agents/python-chat-unpackaged",
            },
        },
    )
    _validate(_base_suite([good_archive]))
    bad_archive = copy.deepcopy(good_archive)
    bad_archive["source"]["source_fingerprint"] = "short"
    _err(
        lambda: _validate(_base_suite([bad_archive])),
        "archive_fixture_unpinned",
    )

    # Remote / website forbid http:// and IP literals
    ip_remote = _github_case(
        lane="product_flows",
        source={"kind": "remote", "endpoint": "https://127.0.0.1/cua/turn"},
    )
    _err(lambda: _validate(_base_suite([ip_remote])), "invalid_source")

    http_web = _github_case(
        lane="product_flows",
        source={"kind": "website", "website": {"url": "http://example.com"}},
    )
    _err(lambda: _validate(_base_suite([http_web])), "invalid_source")


def test_expect_verify_hints_and_presets_rules():
    # parked without fields -> invalid_schema
    _err(
        lambda: _validate(
            _base_suite([_github_case(tiers=["full"], expect={"outcome": "parked"})])
        ),
        "invalid_schema",
    )
    # completed with code -> invalid_schema
    _err(
        lambda: _validate(
            _base_suite(
                [_github_case(expect={"outcome": "completed", "code": "unexpected"})]
            )
        ),
        "invalid_schema",
    )
    # simulate with refused -> invalid_schema
    _err(
        lambda: _validate(
            _base_suite(
                [
                    _github_case(
                        verify="simulate",
                        expect={"outcome": "refused", "code": "secret_in_repo"},
                    )
                ]
            )
        ),
        "invalid_schema",
    )
    # unknown env_preset -> invalid_schema
    bad_preset = _github_case()
    bad_preset["agent"]["env_preset"] = "no-such-preset"
    _err(lambda: _validate(_base_suite([bad_preset])), "invalid_schema")

    # unknown hint key -> invalid_schema
    bad_hint = _github_case()
    bad_hint["agent"]["hints"] = {"unlisted_hint": True}
    _err(lambda: _validate(_base_suite([bad_hint])), "invalid_schema")

    # multiple presets merge cleanly with case env overriding preset
    multi = _github_case()
    multi["agent"]["env_preset"] = ["agentcc-openai", "livekit-cloud"]
    multi["agent"]["env"] = {"OPENAI_MODEL": "custom-model"}
    [norm_case] = _validate(_base_suite([multi]))["cases"]
    assert norm_case["agent"]["env"]["OPENAI_MODEL"] == "custom-model"
    assert norm_case["agent"]["env"]["LIVEKIT_URL"] == "wss://example.livekit.cloud"


def test_authorization_expiry_and_selection_expansion():
    ext_case = _github_case(
        lane="product_flows",
        authorization="external",
    )
    norm = _validate(_base_suite([ext_case]))
    require_admission_ready(norm, now=datetime(2027, 1, 1, tzinfo=UTC))
    _err(
        lambda: require_admission_ready(norm, now=datetime(2028, 1, 1, tzinfo=UTC)),
        "authorization_expired",
    )
    assert expiring_authorizations(norm, now=datetime(2027, 10, 22, tzinfo=UTC)) == []
    assert expiring_authorizations(norm, now=datetime(2027, 10, 24, tzinfo=UTC)) == [
        "sample_github_agent"
    ]

    two = _validate(
        _base_suite(
            [
                _github_case(case_key="case_a", lane="oss_repos"),
                _github_case(case_key="case_b", lane="archive_agents"),
            ]
        )
    )
    assert [c["case_key"] for c in expand_enabled_cases(two, lanes=["oss_repos"])] == [
        "case_a"
    ]
    assert [c["case_key"] for c in expand_enabled_cases(two, case_keys=["case_b"])] == [
        "case_b"
    ]
    # Digest and idempotency keys remain deterministic and honor attempt + length cap
    d = suite_digest(two)
    assert campaign_idempotency_key("dep", d) == f"certification:dep:{d}"
    assert campaign_idempotency_key("dep", d, attempt=2) == (
        f"certification:dep:{d}:attempt-2"
    )
    assert case_idempotency_key("dep", d, "case_a") == f"certification:dep:{d}:case_a"
    assert (
        case_idempotency_key("dep", d, "case_a", attempt=2)
        == f"certification:dep:{d}:attempt-2:case_a"
    )
    long_key = case_idempotency_key("gke-release:" + "x" * 160, d, "y" * 80, attempt=12)
    assert len(long_key) <= 240
    assert long_key != case_idempotency_key(
        "gke-release:" + "x" * 160, d, "y" * 80, attempt=13
    )


def test_manifest_setting_placeholder_substitution_and_allowlist():
    remote_case = _github_case(
        lane="product_flows",
        source={
            "kind": "remote",
            "endpoint": "${PRODUCTION_CERTIFICATION_ECHO_BASE_URL}/cua/turn?case=browser",
        },
    )
    resolved = _validate(_base_suite([remote_case]))
    assert (
        resolved["cases"][0]["source"]["endpoint"]
        == "https://echo.example.test/cua/turn?case=browser"
    )

    # Empty allowlisted setting fails closed with certification_setting_missing.
    _err(
        lambda: _validate(
            _base_suite([remote_case]),
            settings={"PRODUCTION_CERTIFICATION_ECHO_BASE_URL": ""},
        ),
        "certification_setting_missing",
    )

    # Non-https resolved value is rejected by the existing URL validator.
    _err(
        lambda: _validate(
            _base_suite([remote_case]),
            settings={
                "PRODUCTION_CERTIFICATION_ECHO_BASE_URL": "http://echo.example.test"
            },
        ),
        "invalid_source",
    )

    # Unknown placeholder name is rejected even if present in manifest_settings.
    unknown_case = _github_case(
        lane="product_flows",
        source={"kind": "remote", "endpoint": "${SECRET_KEY}/cua/turn"},
    )
    _err(
        lambda: _validate(
            _base_suite([unknown_case]),
            settings={"SECRET_KEY": "https://evil.example.test"},
        ),
        "unknown_manifest_setting",
    )


def test_image_world_validator_rejects_placeholder_or_missing_digest_when_enabled():
    base_case = {
        "case_key": "container_image_test",
        "name": "Container image test",
        "lane": "product_flows",
        "tiers": ["full"],
        "runner": "image_world",
        "authorization": "futureagi",
        "expect": {"outcome": "completed"},
    }
    for bad_ref in (
        "",
        "repo/img:latest",
        "repo/img@sha256:" + "0" * 64,
        "repo/img@sha256:" + "0" * 63 + "1",
    ):
        doc = _base_suite(
            [
                {
                    **base_case,
                    "enabled": True,
                    "flow": {"image_ref": bad_ref, "runtime": "sqlite_mcp"},
                }
            ]
        )
        _err(lambda d=doc: _validate(d), "invalid_image_ref")

    # Disabled with pending marker is allowed while image is unpublished.
    disabled_doc = _base_suite(
        [
            {
                **base_case,
                "enabled": False,
                "pending": ["fixture_image_unpublished"],
                "flow": {"image_ref": "", "runtime": "sqlite_mcp"},
            }
        ]
    )
    normalized = _validate(disabled_doc)
    assert normalized["cases"][0]["enabled"] is False
    assert normalized["cases"][0]["pending"] == ["fixture_image_unpublished"]
