"""deploy/secrets-manifest.toml stays complete and agrees with every installer.

The manifest names every credential an install reads (compose, the Helm chart,
hosted) and how each is handled. These tests fail when a compose file, the
chart, .env.example or the reference starts reading a credential the manifest
does not list, when an installer generates a different set than the manifest
says, or when the generated bash include is stale.

Files are parsed, never run: no Docker, no services, no database, no values.
"""

from __future__ import annotations

import copy
import importlib.util
import re
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "secrets_manifest", ROOT / "scripts" / "secrets_manifest.py"
)
sm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sm)


@pytest.fixture(scope="module")
def data() -> dict:
    return sm.load()


def entry(data: dict, key: str) -> dict:
    return next(e for e in data["credential"] if e["key"] == key)


def test_the_repository_manifest_has_no_problems(data: dict) -> None:
    assert sm.problems(data) == []


def test_keys_are_unique_and_never_hold_a_value(data: dict) -> None:
    keys = [e["key"] for e in data["credential"]] + [
        e["key"] for e in data["not_credential"]
    ]
    assert len(keys) == len(set(keys))
    allowed = {
        "key",
        "kind",
        "generator",
        "lifecycle",
        "group",
        "generated_by",
        "required_when",
        "read_outside",
        "note",
    }
    for e in data["credential"]:
        assert set(e) <= allowed, e["key"]


def test_an_unlisted_credential_name_is_reported(data: dict) -> None:
    with mock.patch.object(sm, "_env_example_keys", return_value={"SOME_NEW_API_KEY"}):
        found = sm.problems(data)
    assert any(p.startswith("SOME_NEW_API_KEY:") and ".env.example" in p for p in found)


def test_settings_about_a_credential_are_not_credentials() -> None:
    assert sm.credential_like("OPENAI_API_KEY")
    assert not sm.credential_like("SECRET_KEY_FILE")
    assert not sm.credential_like("RECAPTCHA_SECRET_KEY_ENABLED")


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("kind", "unknown", "kind must be one of"),
        ("generator", "dice", "generator must be one of"),
        ("lifecycle", "sometimes", "lifecycle must be one of"),
        ("generated_by", ["robot"], "generated_by must list installers"),
    ],
)
def test_malformed_entries_are_reported(
    data: dict, field: str, value, message: str
) -> None:
    broken = copy.deepcopy(data)
    entry(broken, "SECRET_KEY")[field] = value
    assert any(
        p.startswith("SECRET_KEY:") and message in p for p in sm.problems(broken)
    )


def test_a_not_credential_needs_a_reason(data: dict) -> None:
    broken = copy.deepcopy(data)
    broken["not_credential"][0]["reason"] = ""
    assert any("needs a reason" in p for p in sm.problems(broken))


def test_an_installer_that_disagrees_with_the_manifest_is_reported(data: dict) -> None:
    broken = copy.deepcopy(data)
    entry(broken, "CH_PASSWORD")["generated_by"] = ["helm"]
    found = sm.problems(broken)
    assert any("bin/lib/secrets.ps1" in p for p in found)
    assert any("env-generators.json" in p for p in found)
    assert any("secrets-manifest.sh is stale" in p for p in found)


def test_the_chart_generates_only_what_the_manifest_says(data: dict) -> None:
    broken = copy.deepcopy(data)
    entry(broken, "PROPERTY_CATALOG_API_PASSWORD")["generated_by"] = []
    assert any(
        p.startswith("PROPERTY_CATALOG_API_PASSWORD:") and "chart generates it" in p
        for p in sm.problems(broken)
    )


def test_the_bash_include_lists_what_bin_install_generates(data: dict) -> None:
    text = sm.shell_include(data)
    assert (ROOT / "bin" / "lib" / "secrets-manifest.sh").read_text(
        encoding="utf-8"
    ) == text
    fresh = {
        e["key"]
        for e in data["credential"]
        if e.get("kind") == "generated"
        and "compose" in e.get("generated_by", [])
        and e["lifecycle"] == "fresh_only"
    }
    array = re.search(r"^MANIFEST_FRESH_SECRETS=\(([^)]*)\)", text, re.MULTILINE)
    assert array is not None
    assert array.group(1).split() == [
        "SECRET_KEY",
        "PG_PASSWORD",
        "MINIO_ROOT_PASSWORD",
        "AGENTCC_INTERNAL_API_KEY",
        "AGENTCC_ADMIN_TOKEN",
        "CH_PASSWORD",
    ], "bin/install's order, which its messages print"
    assert set(array.group(1).split()) == fresh


def test_hosted_only_keys_say_where_they_are_read(data: dict) -> None:
    for e in data["credential"]:
        if "read_outside" in e:
            assert e["read_outside"].strip(), e["key"]


def test_dead_is_the_only_lifecycle_an_external_credential_takes(data: dict) -> None:
    broken = copy.deepcopy(data)
    entry(broken, "OPENAI_API_KEY")["lifecycle"] = "fresh_only"
    assert any(
        p.startswith("OPENAI_API_KEY:") and 'only lifecycle = "dead"' in p
        for p in sm.problems(broken)
    )
    dead = [e["key"] for e in data["credential"] if e.get("lifecycle") == "dead"]
    assert dead and all(entry(data, k)["kind"] == "external" for k in dead)
