"""Contract tests for the production certification suite manifest machinery."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from simulate.certification.manifest import (
    REPO_ROOT,
    CertificationManifestError,
    campaign_idempotency_key,
    canonical_digest,
    case_idempotency_key,
    expand_enabled_cases,
    load_manifest_text,
    load_suite,
    pending_summary,
    require_admission_ready,
    suite_manifest_path,
    validate_manifest,
)

SHA = "a" * 40
SHA2 = "b" * 40


def _enabled_case(**overrides):
    case = {
        "case_key": "ride_booking__veh002_single",
        "enabled": True,
        "agent": {
            "name": "Ride Booking",
            "model": "gpt-x",
            "secret_ref_set": "ride-booking-test",
            "source": {
                "repository": "https://github.com/future-agi/ride-voice-agent",
                "commit_sha": SHA,
            },
        },
        "target": {"kind": "local_test", "ref": "local-ride-agent"},
        "run_test_id": "l1_chat_top_voice",
        "interactions": [
            {
                "interaction": 1,
                "scenario_ref": "scenarios:samples/agents.yaml",
                "config_ref": "futureagi/simulate/certification/fixtures/ride.yaml",
                "config_sha256": "0" * 64,
                "seed": 11,
            },
            {
                "interaction": 2,
                "scenario_ref": "scenarios:samples/agents.yaml",
                "config_ref": "futureagi/simulate/certification/fixtures/ride.yaml",
                "config_sha256": "0" * 64,
                "seed": 22,
            },
        ],
        "authorization": {
            "owner": "simulations",
            "automated_production_calls": "approved",
            "approved_by": "qa-oncall",
            "approved_at": "2026-10-01",
            "target_ownership": "futureagi",
        },
    }
    case.update(overrides)
    return case


def _doc(cases):
    return {"version": 1, "suite_key": "test_suite", "defaults": {}, "cases": cases}


def _err(fn, code):
    with pytest.raises(CertificationManifestError) as ei:
        fn()
    assert ei.value.code == code
    return ei.value


# ---------------------------------------------------------------------------
# shipped suite
# ---------------------------------------------------------------------------


def test_production_suite_validates_and_is_all_placeholders():
    doc = load_suite("production_agents_v1")
    normalized = validate_manifest(doc)
    summary = pending_summary(normalized)
    assert summary["enabled"] == []
    assert len(summary["disabled"]) == 25
    for case in normalized["cases"]:
        assert case["enabled"] is False
        assert case.get("pending"), (
            f"{case['case_key']} missing pending or exclusion reason"
        )

    by_key = {case["case_key"]: case for case in normalized["cases"]}
    assert by_key["front_desk__load_20"]["scenario_count"] == 20
    assert by_key["ava_portfolio__load_50"]["scenario_count"] == 50
    assert [
        case["case_key"] for case in normalized["cases"] if "quick" in case["tiers"]
    ] == [
        "ride_booking__primary",
        "front_desk__primary",
        "packaged_python_chat__primary",
        "unpackaged_python_chat__primary",
    ]


def test_quick_tier_materializes_an_outbound_voice_case():
    doc = load_suite("production_agents_v1")
    case = next(
        item for item in doc["cases"] if item["case_key"] == "ride_booking__primary"
    )
    case["enabled"] = True
    case.pop("pending")
    case["authorization"].update(
        automated_production_calls="approved",
        approved_by="qa-oncall",
        approved_at="2026-12-03",
    )

    normalized = validate_manifest(_doc([case]), repo_root=REPO_ROOT)
    require_admission_ready(normalized)
    [spec] = expand_enabled_cases(normalized, tier="quick")
    assert spec["interactions"][0]["agent_config"]["call_direction"] == "outbound"
    assert spec["agent"]["secret_ref_set"] == "ride-booking-production-test"
    assert spec["agent"]["source"]["commit_sha"] == (
        "5613f39f5bb7c2491ea667f3f546df5411a55ec2"
    )


def test_production_suite_is_not_admission_ready():
    normalized = validate_manifest(load_suite("production_agents_v1"))
    err = _err(lambda: require_admission_ready(normalized), "suite_not_admission_ready")
    assert "authorization_unverified" in err.message


def test_unknown_suite_key_rejected():
    _err(lambda: suite_manifest_path("no_such_suite"), "unknown_suite")
    _err(lambda: suite_manifest_path("../etc"), "invalid_suite_key")


# ---------------------------------------------------------------------------
# happy path for enabled entries
# ---------------------------------------------------------------------------


def test_enabled_case_validates_and_expands(tmp_path: Path):
    fixture = tmp_path / "agent.yaml"
    content = b"mode: environment_backed\nconfig:\n  target_ref: local-ride-agent\n"
    fixture.write_bytes(content)
    case = _enabled_case()
    for interaction in case["interactions"]:
        interaction["config_ref"] = "agent.yaml"
        interaction["config_sha256"] = hashlib.sha256(content).hexdigest()
    normalized = validate_manifest(_doc([case]), repo_root=tmp_path)
    specs = expand_enabled_cases(normalized)
    assert len(specs) == 1
    spec = specs[0]
    assert spec["case_key"] == "ride_booking__veh002_single"
    assert spec["authorization"]["automated_production_calls"] == "approved"
    assert [i["scenario_key"] for i in spec["interactions"]] == [
        "ride_booking__veh002_single__interaction_01",
        "ride_booking__veh002_single__interaction_02",
    ]
    assert spec["interactions"][0]["agent_config"] == {
        "mode": "environment_backed",
        "config": {"target_ref": "local-ride-agent"},
    }
    require_admission_ready(normalized)


def test_case_key_canonicalization():
    normalized = validate_manifest(
        _doc([_enabled_case(case_key="Ride-Booking  VEH002")])
    )
    assert normalized["cases"][0]["case_key"] == "ride_booking_veh002"


# ---------------------------------------------------------------------------
# rejection matrix
# ---------------------------------------------------------------------------


def test_rejects_mutable_source_ref():
    case = _enabled_case()
    case["agent"]["source"]["commit_sha"] = "main"
    _err(lambda: validate_manifest(_doc([case])), "source_commit_unverified")


def test_rejects_missing_source():
    case = _enabled_case()
    del case["agent"]["source"]
    _err(lambda: validate_manifest(_doc([case])), "source_unrecorded")


def test_rejects_raw_secret_in_target_ref():
    case = _enabled_case()
    case["target"]["ref"] = "https://user:hunter2pass@agents.example.com/x"
    _err(lambda: validate_manifest(_doc([case])), "raw_secret_material")


def test_rejects_raw_secret_in_free_text():
    case = _enabled_case()
    case["notes"] = "debug token sk-abcdef1234567890 do not ship"
    err = _err(lambda: validate_manifest(_doc([case])), "raw_secret_material")
    assert "sk-abc" not in err.message


def test_secret_material_error_never_echoes_the_match():
    case = _enabled_case()
    case["target"]["ref"] = "api_key: sk-live-ABCDEFGHIJ0123"
    err = _err(lambda: validate_manifest(_doc([case])), "raw_secret_material")
    assert "sk-live" not in err.message
    assert "ABCDEFGH" not in err.message
    assert "sk-live" not in str(err.as_dict())
    assert "ABCDEFGH" not in str(err.as_dict())


@pytest.mark.parametrize(
    "value",
    [None, "", "api_key=abc123", ["ride"], "Ride_Set", "-ride", "a" * 129],
)
def test_enabled_case_requires_a_named_credential_set(value):
    case = _enabled_case()
    if value is None:
        del case["agent"]["secret_ref_set"]
    else:
        case["agent"]["secret_ref_set"] = value
    _err(lambda: validate_manifest(_doc([case])), "invalid_secret_refs")


def test_credential_set_name_is_the_only_credential_material_kept():
    [case] = validate_manifest(_doc([_enabled_case()]))["cases"]
    assert case["agent"]["secret_ref_set"] == "ride-booking-test"
    assert all("secret_ref_set" not in item for item in case["interactions"])


def test_rejects_duplicate_case_key_after_canonicalization():
    _err(
        lambda: validate_manifest(
            _doc(
                [
                    _enabled_case(case_key="ride-booking"),
                    _enabled_case(case_key="ride_booking"),
                ]
            )
        ),
        "duplicate_key",
    )


def test_rejects_duplicate_yaml_keys():
    text = "version: 1\nsuite_key: a\ncases:\n  - case_key: x\n    case_key: y\n"
    _err(lambda: load_manifest_text(text), "duplicate_key")


def test_rejects_enabled_with_pending_markers():
    case = _enabled_case(pending=["authorization_unverified"])
    _err(lambda: validate_manifest(_doc([case])), "invalid_schema")


def test_rejects_invalid_tier():
    case = _enabled_case(tiers=["smoke"])
    _err(lambda: validate_manifest(_doc([case])), "invalid_schema")


def test_rejects_invalid_stable_assertion_names():
    case = _enabled_case()
    case["interactions"][0]["stable_assertions"] = [""]
    _err(lambda: validate_manifest(_doc([case])), "invalid_schema")


def test_rejects_disabled_without_pending_markers():
    case = _enabled_case(enabled=False)
    _err(lambda: validate_manifest(_doc([case])), "unmarked_placeholder")


def test_rejects_enabled_without_authorization():
    case = _enabled_case()
    del case["authorization"]
    _err(lambda: validate_manifest(_doc([case])), "authorization_missing")


def test_rejects_unapproved_authorization():
    case = _enabled_case()
    case["authorization"]["automated_production_calls"] = "pending"
    _err(lambda: validate_manifest(_doc([case])), "authorization_unverified")


def test_hosted_service_requires_endpoint_review():
    case = _enabled_case()
    case["target"] = {"kind": "hosted_service", "ref": "agents.example.com"}
    _err(lambda: validate_manifest(_doc([case])), "authorization_unverified")
    case["authorization"]["target_endpoint_reviewed"] = "false"
    _err(lambda: validate_manifest(_doc([case])), "authorization_unverified")
    case["authorization"]["target_endpoint_reviewed"] = True
    normalized = validate_manifest(_doc([case]))
    assert normalized["cases"][0]["target"]["kind"] == "hosted_service"


def test_external_target_requires_live_expiry(tmp_path: Path):
    content = b"mode: connect_only\nconfig:\n  assistant_id: asst-1\n"
    (tmp_path / "agent.yaml").write_bytes(content)
    case = _enabled_case()
    case["authorization"].update(
        target_ownership="external", expires_at="2026-10-27T00:00:00Z"
    )
    for interaction in case["interactions"]:
        interaction["config_ref"] = "agent.yaml"
        interaction["config_sha256"] = hashlib.sha256(content).hexdigest()
    normalized = validate_manifest(_doc([case]), repo_root=tmp_path)
    _err(
        lambda: require_admission_ready(
            normalized, now=datetime(2026, 10, 28, tzinfo=UTC)
        ),
        "authorization_expired",
    )


def test_partial_suite_admits_only_its_enabled_cases(tmp_path: Path):
    content = b"mode: environment_backed\nconfig: {}\n"
    (tmp_path / "agent.yaml").write_bytes(content)
    enabled = _enabled_case()
    for interaction in enabled["interactions"]:
        interaction["config_ref"] = "agent.yaml"
        interaction["config_sha256"] = hashlib.sha256(content).hexdigest()
    disabled = _enabled_case(case_key="second", enabled=False)
    disabled["pending"] = ["source_commit_unverified"]
    normalized = validate_manifest(_doc([enabled, disabled]), repo_root=tmp_path)
    require_admission_ready(normalized)
    assert [s["case_key"] for s in expand_enabled_cases(normalized)] == [
        "ride_booking__veh002_single"
    ]
    assert pending_summary(normalized)["disabled"] == {
        "second": ["source_commit_unverified"]
    }


def test_tier_without_enabled_cases_is_not_admission_ready():
    disabled = _enabled_case(enabled=False)
    disabled["pending"] = ["source_commit_unverified"]
    normalized = validate_manifest(_doc([disabled]))
    err = _err(lambda: require_admission_ready(normalized), "suite_not_admission_ready")
    assert "source_commit_unverified" in err.message


def test_rejects_single_interaction():
    case = _enabled_case()
    case["interactions"] = case["interactions"][:1]
    _err(lambda: validate_manifest(_doc([case])), "invalid_schema")


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("enabled", "false"),
        ("tiers", [{}]),
        ("scenario_count", True),
    ),
)
def test_rejects_malformed_case_policy_fields(field, value):
    case = _enabled_case()
    case[field] = value
    _err(lambda: validate_manifest(_doc([case])), "invalid_schema")


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("compatibility_case_count", "3"),
        ("compatibility_case_count", -1),
        ("expected_duration_seconds", {"quick": True}),
        ("expected_duration_seconds", {"unknown": 60}),
    ),
)
def test_rejects_malformed_operating_defaults(field, value):
    doc = _doc([_enabled_case()])
    doc["defaults"][field] = value
    _err(lambda: validate_manifest(doc), "invalid_schema")


def test_rejects_bad_scenario_ref():
    case = _enabled_case()
    case["interactions"][0]["scenario_ref"] = "https://evil.example/x.yaml"
    _err(lambda: validate_manifest(_doc([case])), "invalid_scenario_ref")


def test_rejects_config_ref_escape():
    case = _enabled_case()
    case["interactions"][0]["config_ref"] = "../../secrets.env"
    _err(lambda: validate_manifest(_doc([case])), "invalid_config_ref")


# ---------------------------------------------------------------------------
# config materialization (repo_root checks)
# ---------------------------------------------------------------------------


def test_config_ref_materialized_from_backend_root(tmp_path: Path):
    backend_root = tmp_path / "app" / "backend"
    fixture = backend_root / "simulate" / "certification" / "fixtures" / "ride.yaml"
    fixture.parent.mkdir(parents=True)
    fixture.write_bytes(b"mode: connect_only\nconfig:\n  assistant_id: ride\n")
    case = _enabled_case()
    for i in case["interactions"]:
        i["config_ref"] = "simulate/certification/fixtures/ride.yaml"
        i["config_sha256"] = hashlib.sha256(
            b"mode: connect_only\nconfig:\n  assistant_id: ride\n"
        ).hexdigest()
    normalized = validate_manifest(_doc([case]), repo_root=backend_root)
    assert normalized["cases"][0]["interactions"][0]["config_ref"] == (
        "simulate/certification/fixtures/ride.yaml"
    )
    assert normalized["cases"][0]["interactions"][0]["agent_config"]["config"] == {
        "assistant_id": "ride"
    }


def test_config_content_changes_suite_digest(tmp_path: Path):
    path = tmp_path / "agent.yaml"
    case = _enabled_case()
    for interaction in case["interactions"]:
        interaction["config_ref"] = "agent.yaml"
    path.write_bytes(b"config:\n  assistant_id: first\n")
    first_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    for interaction in case["interactions"]:
        interaction["config_sha256"] = first_hash
    first = validate_manifest(_doc([case]), repo_root=tmp_path)
    path.write_bytes(b"config:\n  assistant_id: second\n")
    second_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    for interaction in case["interactions"]:
        interaction["config_sha256"] = second_hash
    second = validate_manifest(_doc([case]), repo_root=tmp_path)
    assert canonical_digest(first) != canonical_digest(second)


def test_config_file_rejects_secret_bearing_keys(tmp_path: Path):
    content = b"config:\n  api_key: raw-credential\n"
    (tmp_path / "agent.yaml").write_bytes(content)
    case = _enabled_case()
    for interaction in case["interactions"]:
        interaction["config_ref"] = "agent.yaml"
        interaction["config_sha256"] = hashlib.sha256(content).hexdigest()
    _err(
        lambda: validate_manifest(_doc([case]), repo_root=tmp_path),
        "raw_secret_material",
    )


def test_conflicting_interaction_configs_rejected(tmp_path: Path):
    case = _enabled_case()
    for name, value, interaction in zip(
        ("one.yaml", "two.yaml"),
        ("one", "two"),
        case["interactions"],
        strict=True,
    ):
        content = f"config:\n  assistant_id: {value}\n".encode()
        (tmp_path / name).write_bytes(content)
        interaction["config_ref"] = name
        interaction["config_sha256"] = hashlib.sha256(content).hexdigest()
    _err(
        lambda: validate_manifest(_doc([case]), repo_root=tmp_path),
        "conflicting_agent_config",
    )


def test_config_sha_mismatch_rejected(tmp_path: Path):
    (tmp_path / "ride.yaml").write_bytes(b"actual\n")
    case = _enabled_case()
    case["interactions"][0]["config_ref"] = "ride.yaml"
    case["interactions"][0]["config_sha256"] = "0" * 64
    _err(
        lambda: validate_manifest(_doc([case]), repo_root=tmp_path),
        "config_unmaterialized",
    )


def test_missing_config_file_rejected(tmp_path: Path):
    case = _enabled_case()
    case["interactions"][0]["config_ref"] = "nope.yaml"
    _err(
        lambda: validate_manifest(_doc([case]), repo_root=tmp_path),
        "config_unmaterialized",
    )


# ---------------------------------------------------------------------------
# digests and idempotency keys
# ---------------------------------------------------------------------------


def test_digest_is_order_stable():
    a = {"b": 1, "a": [1, {"y": 2, "x": 1}]}
    b = {"a": [1, {"x": 1, "y": 2}], "b": 1}
    assert canonical_digest(a) == canonical_digest(b)
    assert canonical_digest(a).startswith("sha256:")


def test_idempotency_key_formats():
    assert (
        campaign_idempotency_key("dep-1", "sha256:abc")
        == "certification:dep-1:sha256:abc"
    )
    assert case_idempotency_key("dep-1", "sha256:abc", "case_x") == (
        "certification:dep-1:sha256:abc:case_x"
    )


def test_yaml_roundtrip_loads_shipped_suite():
    text = suite_manifest_path("production_agents_v1").read_text()
    doc = load_manifest_text(text)
    assert doc["suite_key"] == "production_agents_v1"
    # sanity: file stays plain YAML-serializable
    yaml.safe_load(text)
