"""Cross-repo parity and structural validation tests for alk-env.schema.json."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator, ValidationError

from omega_hub.services import refs as omega_refs
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubEntry,
    EnvHubPackaging,
    EnvHubVersion,
)
from simulate.services import env_hub

SCHEMA_PATH = Path(env_hub.__file__).with_name("alk-env.schema.json")
MANIFEST_SCHEMA_ID = "futureagi.env-package.v1"
MANIFEST_API_VERSION = "1"
DRAFT_2020_12_URI = "https://json-schema.org/draft/2020-12/schema"

# Pinned SHA-256 matching ALK's src/fi/alk/envkit/alk-env.schema.json.
PINNED_SCHEMA_SHA256 = (
    "eb40a3a89a6fdb7c8ccbdef8a369b13925806f4f53ef2f9ff65e0e2453816b5d"
)

EXPECTED_MODALITIES = (
    "audio",
    "browser",
    "chat",
    "code",
    "computer_use",
    "document",
    "image",
    "shell",
    "speech",
    "text",
    "tool",
    "tools",
    "vision",
    "voice",
)
EXPECTED_FORK_OVERRIDES = (
    "tasks",
    "events",
    "persona",
    "tools",
    "verifier",
    "world",
)
SAMPLE_DIGEST = "sha256:" + ("a" * 64)


def _load_schema() -> dict[str, Any]:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def _assert_all_objects_closed(node: Any, path: str = "$") -> None:
    if isinstance(node, dict):
        if node.get("type") == "object":
            assert node.get("additionalProperties") is False, (
                f"Schema object at {path} must set additionalProperties to false"
            )
        for key, value in node.items():
            _assert_all_objects_closed(value, f"{path}.{key}")
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _assert_all_objects_closed(item, f"{path}[{index}]")


def _valid_manifest(packaging: EnvHubPackaging) -> dict[str, Any]:
    manifest: dict[str, Any] = {
        "schema": MANIFEST_SCHEMA_ID,
        "api": MANIFEST_API_VERSION,
        "name": "@acme/parcel-desk",
        "version": "1.0.0",
        "kind": packaging.value,
        "title": "Parcel desk",
        "summary": "Reroute parcels without breaking delivery rules.",
        "domain": "operations_simulation",
        "modalities": ["text", "tool"],
        "withheld": ["src/parcel_desk/held/**"],
        "answer_exposure": EnvHubAnswerExposure.WITHHELD.value,
        "license": {
            "package": "Apache-2.0",
            "holder": "Acme Corp",
            "source_url": "https://acme.example/parcel-desk",
            "notice": "NOTICE",
            "data": [
                {
                    "spdx": "CC-BY-4.0",
                    "holder": "Example Corp",
                    "source_url": "https://example.com/data",
                    "attribution": "Parcel data by Example Corp, CC BY 4.0",
                }
            ],
        },
        "splits": {"train": 40, "test": 10},
        "limits": {
            "max_turns": 20,
            "call_timeout_seconds": 30,
            "memory_mb": 1024,
        },
    }
    if packaging is EnvHubPackaging.PYTHON_WHEEL:
        manifest["entrypoints"] = {
            "world": "parcel_desk.world:ParcelDesk",
            "tasks": "parcel_desk.held.tasks:Tasks",
            "verifier": "parcel_desk.held.verify:Held",
            "reference": "parcel_desk.held.verify:Solve",
        }
    elif packaging is EnvHubPackaging.RELEASE_PAIR:
        manifest["release"] = {"root": "."}
    elif packaging is EnvHubPackaging.HARBOR:
        manifest["harbor"] = {"root": "tasks"}
    elif packaging is EnvHubPackaging.CORPUS:
        manifest["corpus"] = {"release": "release"}
    elif packaging is EnvHubPackaging.BUNDLE_V2:
        manifest["bundle"] = {"root": "authoring"}
        manifest["license"] = {"package": "LicenseRef-Proprietary"}
    return manifest


def test_manifest_schema_matches_pinned_sha256() -> None:
    assert SCHEMA_PATH.is_file(), f"Committed schema missing at {SCHEMA_PATH}"

    schema_bytes = SCHEMA_PATH.read_bytes()
    actual_sha256 = hashlib.sha256(schema_bytes).hexdigest()
    assert actual_sha256 == PINNED_SCHEMA_SHA256

    parsed = json.loads(schema_bytes.decode("utf-8"))
    assert isinstance(parsed, dict)


def test_manifest_schema_is_valid_draft_2020_12_and_closed() -> None:
    schema = _load_schema()
    Draft202012Validator.check_schema(schema)

    assert schema["$schema"] == DRAFT_2020_12_URI
    assert schema["$id"] == MANIFEST_SCHEMA_ID
    assert schema["properties"]["schema"]["const"] == MANIFEST_SCHEMA_ID
    assert schema["properties"]["api"]["const"] == MANIFEST_API_VERSION
    _assert_all_objects_closed(schema)


def test_manifest_schema_enums_and_bounds_match_platform_models() -> None:
    schema = _load_schema()
    defs = schema["$defs"]

    package_kinds = defs["PackageKind"]["enum"]
    assert len(package_kinds) == len(set(package_kinds))
    assert set(package_kinds) == set(EnvHubVersion.Packaging.values)
    assert "cua_replica" not in package_kinds

    answer_exposures = defs["AnswerExposure"]["enum"]
    assert answer_exposures == list(EnvHubVersion.AnswerExposure.values)

    domains = defs["EnvDomain"]["enum"]
    domain_max_length = EnvHubVersion._meta.get_field("domain").max_length
    assert domains
    assert len(domains) == len(set(domains))
    assert all(
        isinstance(domain, str) and 0 < len(domain) <= domain_max_length
        for domain in domains
    )

    assert defs["EnvModality"]["enum"] == list(EXPECTED_MODALITIES)
    assert defs["ForkOverride"]["enum"] == list(EXPECTED_FORK_OVERRIDES)

    properties = schema["properties"]
    assert (
        properties["title"]["maxLength"]
        == EnvHubEntry._meta.get_field("title").max_length
    )
    assert (
        properties["summary"]["maxLength"]
        == EnvHubEntry._meta.get_field("summary").max_length
    )

    license_spdx_max_length = EnvHubVersion._meta.get_field("license_spdx").max_length
    assert (
        defs["LicenseConfig"]["properties"]["package"]["maxLength"]
        == license_spdx_max_length
    )
    assert (
        defs["DataLicenseEntry"]["properties"]["spdx"]["maxLength"]
        == license_spdx_max_length
    )

    version_regex = re.compile(properties["version"]["pattern"])
    for candidate_version in (
        "0.0.1",
        "1.2.3",
        "999999.0.1",
        "01.0.0",
        "1.0.03",
        "1.0",
        "1.0.0-alpha.1",
        "1000000.0.0",
    ):
        assert bool(version_regex.fullmatch(candidate_version)) is omega_refs.is_semver(
            candidate_version
        )

    name_regex = re.compile(properties["name"]["pattern"])
    for candidate_ref in (
        "@acme/parcel-desk",
        "@futureagi/retail-v2",
        "acme/parcel-desk",
        "@a/parcel-desk",
        "@acme/ab",
        "@Acme/parcel-desk",
        "@acme/parcel_desk",
    ):
        expected_valid = candidate_ref.startswith("@") and bool(
            omega_refs.REF.match(candidate_ref[1:])
        )
        assert bool(name_regex.fullmatch(candidate_ref)) is expected_valid


@pytest.mark.parametrize(
    "packaging",
    list(EnvHubPackaging),
    ids=lambda packaging: packaging.value,
)
def test_manifest_schema_accepts_every_packaging_kind(
    packaging: EnvHubPackaging,
) -> None:
    validator = Draft202012Validator(_load_schema())
    validator.validate(_valid_manifest(packaging))


def test_manifest_schema_accepts_python_wheel_fork_with_partial_entrypoints() -> None:
    validator = Draft202012Validator(_load_schema())
    fork_manifest = _valid_manifest(EnvHubPackaging.PYTHON_WHEEL)
    fork_manifest["base"] = {
        "ref": "@acme/parcel-desk@1.0.0",
        "digest": SAMPLE_DIGEST,
        "override": ["tasks"],
    }
    fork_manifest["entrypoints"] = {"tasks": "parcel_desk.custom_tasks:Tasks"}
    validator.validate(fork_manifest)


def _with_extra_root_key(manifest: dict[str, Any]) -> dict[str, Any]:
    manifest["unexpected"] = True
    return manifest


def _with_extra_license_key(manifest: dict[str, Any]) -> dict[str, Any]:
    manifest["license"]["unexpected"] = True
    return manifest


def _with_extra_splits_key(manifest: dict[str, Any]) -> dict[str, Any]:
    manifest["splits"]["held_out"] = 5
    return manifest


def _with_wrong_schema_id(manifest: dict[str, Any]) -> dict[str, Any]:
    manifest["schema"] = "futureagi.env-package.v2"
    return manifest


def _with_wrong_api_version(manifest: dict[str, Any]) -> dict[str, Any]:
    manifest["api"] = "2"
    return manifest


def _with_unknown_packaging_kind(manifest: dict[str, Any]) -> dict[str, Any]:
    manifest["kind"] = "cua_replica"
    return manifest


def _with_unknown_answer_exposure(manifest: dict[str, Any]) -> dict[str, Any]:
    manifest["answer_exposure"] = "secret"
    return manifest


def _with_unknown_domain(manifest: dict[str, Any]) -> dict[str, Any]:
    manifest["domain"] = "unknown_domain"
    return manifest


def _with_unknown_modality(manifest: dict[str, Any]) -> dict[str, Any]:
    manifest["modalities"] = ["telepathy"]
    return manifest


def _with_missing_python_wheel_entrypoint(manifest: dict[str, Any]) -> dict[str, Any]:
    del manifest["entrypoints"]["verifier"]
    return manifest


def _with_conflicting_source_section(manifest: dict[str, Any]) -> dict[str, Any]:
    manifest["harbor"] = {"root": "tasks"}
    return manifest


def _with_missing_harbor_section(manifest: dict[str, Any]) -> dict[str, Any]:
    harbor_manifest = _valid_manifest(EnvHubPackaging.HARBOR)
    del harbor_manifest["harbor"]
    return harbor_manifest


def _with_leading_zero_semver(manifest: dict[str, Any]) -> dict[str, Any]:
    manifest["version"] = "01.0.0"
    return manifest


def _with_invalid_ref_name(manifest: dict[str, Any]) -> dict[str, Any]:
    manifest["name"] = "acme/parcel-desk"
    return manifest


def _with_invalid_fork_digest(manifest: dict[str, Any]) -> dict[str, Any]:
    manifest["base"] = {
        "ref": "@acme/parcel-desk@1.0.0",
        "digest": "md5:1234",
        "override": ["tasks"],
    }
    return manifest


@pytest.mark.parametrize(
    "mutator",
    [
        _with_extra_root_key,
        _with_extra_license_key,
        _with_extra_splits_key,
        _with_wrong_schema_id,
        _with_wrong_api_version,
        _with_unknown_packaging_kind,
        _with_unknown_answer_exposure,
        _with_unknown_domain,
        _with_unknown_modality,
        _with_missing_python_wheel_entrypoint,
        _with_conflicting_source_section,
        _with_missing_harbor_section,
        _with_leading_zero_semver,
        _with_invalid_ref_name,
        _with_invalid_fork_digest,
    ],
    ids=lambda mutator: mutator.__name__.removeprefix("_with_"),
)
def test_manifest_schema_rejects_invalid_manifests(
    mutator: Callable[[dict[str, Any]], dict[str, Any]],
) -> None:
    validator = Draft202012Validator(_load_schema())
    invalid_manifest = mutator(_valid_manifest(EnvHubPackaging.PYTHON_WHEEL))
    with pytest.raises(ValidationError):
        validator.validate(invalid_manifest)
