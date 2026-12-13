"""Tests for PLAT-3 §6.1 build overrides, serializer branches, and ALK NATIVE_PYTHONS contract."""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from simulate.serializers.harness_job import (
    HarnessBuildOptionsSerializer,
    HarnessSourceSerializer,
)
from simulate.services.harness_build_overrides import (
    NATIVE_PYTHONS,
    NODE_LOCKFILE,
    declared_python_extras_from_archive,
    validate_overrides,
)
from simulate.services.hosted_harness import HostedHarnessError

_FIXTURE_PATH = Path(__file__).parent / "fixtures" / "alk_native_pythons.v1.json"


def _make_archive(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def test_native_pythons_matches_alk_contract_fixture():
    fixture = json.loads(_FIXTURE_PATH.read_text(encoding="utf-8"))
    assert list(NATIVE_PYTHONS) == fixture


def test_validate_overrides_accepts_allowlisted_values():
    inspection = SimpleNamespace(python_extras=("voice", "mcp"))
    result = validate_overrides(
        {
            "python_version": "3.12",
            "node_lockfile": "ignore_and_resolve",
            "python_extras": ["voice", "mcp", "voice"],
        },
        inspection,
    )
    assert result == {
        "python_version": "3.12",
        "node_lockfile": "ignore_and_resolve",
        "python_extras": ["voice", "mcp"],
    }


@pytest.mark.parametrize(
    "raw",
    [
        {"python_version": "3.10"},
        {"python_version": "3.12; rm -rf /"},
        {"node_lockfile": "npm install --force"},
        {"python_extras": ["voice; whoami"]},
        {"python_extras": ["undeclared"]},
        {"python_extras": [f"e{i}" for i in range(9)]},
        {"shell_cmd": "echo hi"},
    ],
)
def test_validate_overrides_rejects_invalid_or_undeclared(raw):
    inspection = SimpleNamespace(python_extras=("voice",))
    with pytest.raises(HostedHarnessError) as exc_info:
        validate_overrides(raw, inspection)
    assert exc_info.value.code == "build_override_invalid"
    assert exc_info.value.status_code == 400


def test_build_options_serializer_valid_and_invalid_branches():
    ok = HarnessBuildOptionsSerializer(
        data={
            "python_version": NATIVE_PYTHONS[0],
            "node_lockfile": NODE_LOCKFILE[1],
            "python_extras": ["voice", "dev-tools"],
        }
    )
    assert ok.is_valid(), ok.errors
    assert ok.validated_data["python_version"] == "3.12"
    assert ok.validated_data["node_lockfile"] == "ignore_and_resolve"
    assert ok.validated_data["python_extras"] == ["voice", "dev-tools"]

    bad_py = HarnessBuildOptionsSerializer(data={"python_version": "2.7"})
    assert not bad_py.is_valid()
    assert "python_version" in bad_py.errors

    bad_lock = HarnessBuildOptionsSerializer(data={"node_lockfile": "force"})
    assert not bad_lock.is_valid()
    assert "node_lockfile" in bad_lock.errors

    bad_extra_regex = HarnessBuildOptionsSerializer(
        data={"python_extras": ["bad extra!"]}
    )
    assert not bad_extra_regex.is_valid()
    assert "python_extras" in bad_extra_regex.errors

    too_many_extras = HarnessBuildOptionsSerializer(
        data={"python_extras": [f"ex{i}" for i in range(9)]}
    )
    assert not too_many_extras.is_valid()
    assert "python_extras" in too_many_extras.errors


def test_harness_source_serializer_nests_optional_build_options():
    without_opts = HarnessSourceSerializer(
        data={"kind": "github", "repository": "acme/bot"}
    )
    assert without_opts.is_valid(), without_opts.errors

    with_opts = HarnessSourceSerializer(
        data={
            "kind": "github",
            "repository": "acme/bot",
            "build_options": {
                "python_version": "3.13",
                "node_lockfile": "use_committed",
                "python_extras": ["voice"],
            },
        }
    )
    assert with_opts.is_valid(), with_opts.errors
    assert with_opts.validated_data["build_options"]["python_version"] == "3.13"


def test_declared_python_extras_from_archive():
    archive = _make_archive(
        {
            "source/pyproject.toml": (
                b'[project]\nname = "bot"\n'
                b'[project.optional-dependencies]\nvoice = ["livekit"]\ndev = ["pytest"]\n'
            )
        }
    )
    assert declared_python_extras_from_archive(archive) == ("voice", "dev")
