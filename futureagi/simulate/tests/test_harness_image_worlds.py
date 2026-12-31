"""Tests for "World from your image" (container-image world inspection, proof, and publish)."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from django.utils import timezone

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import _viewer_client
from conftest import WorkspaceAwareAPIClient
from simulate.models import (
    HarnessEnvironmentRelease,
    HarnessImageWorldInspection,
    HarnessSuiteRelease,
    HostedHarnessJob,
)
from simulate.services import (
    harness_environment,
    harness_image_worlds,
    harness_releases,
)
from simulate.services.harness_image_worlds import (
    CHECK_NAMES,
    DEFAULT_NOT_READ,
    REVIEW_SECTIONS,
    SUPPORTED_RUNTIMES,
    _default_name_for_image,
    inspect_image_world,
    prove_image_world,
    publish_image_world,
    review_image_world,
    validate_pinned_image_ref,
    validate_release_name,
    validate_runtime,
)
from simulate.services.harness_releases import ANY_WORKSPACE, list_releases
from simulate.services.hosted_harness import HostedHarnessError

BASE = "/simulate/api/harness-image-worlds"
PINNED_IMAGE = "ghcr.io/acme/billing-world@sha256:" + "a" * 64
RESOLVED_DIGEST = PINNED_IMAGE


def _sample_alk_inspection(
    *,
    image_ref: str = PINNED_IMAGE,
    runtime: str = "sqlite_mcp",
    probe_source: str = "docker",
    resolved_image_digest: str = RESOLVED_DIGEST,
) -> dict:
    """Return an ALK `ContainerImageInspection`-shaped payload using canonical `SourceModel`,
    `table_row_counts`, and `tool_definitions`, plus disallowed extra keys to verify strict
    allowlist extraction strips raw data and JSON schema examples."""
    pinned_digest = (
        image_ref.split("@", 1)[1] if "@" in image_ref else "sha256:" + "a" * 64
    )
    engine = {
        "postgres_rest": "postgres",
        "postgres_mcp": "postgres",
        "mysql_rest": "mysql",
        "mysql_mcp": "mysql",
        "sqlite_rest": "sqlite",
        "sqlite_mcp": "sqlite",
    }.get(runtime, "sqlite")
    action_kind = "openapi" if runtime.endswith("_rest") else "mcp"
    return {
        "image_ref": image_ref,
        "runtime": runtime,
        "probe_source": probe_source,
        "resolved_image_digest": resolved_image_digest,
        "source_model": {
            "schema_version": "futureagi.source-model.v2",
            "source_digest": pinned_digest,
            "engine": engine,
            "fingerprint": "sha256:" + "0" * 64,
            "tables": [
                {
                    "name": "customers",
                    "primary_key": ("id",),
                    "unique_keys": (),
                    "foreign_keys": (),
                    "check_constraints": (),
                    "columns": [
                        {
                            "name": "id",
                            "logical_type": "integer",
                            "native_type": "INTEGER",
                            "nullable": False,
                            "has_default": False,
                            "default_expression": None,
                            "raw_sample": "should-be-stripped",
                        },
                        {
                            "name": "email",
                            "logical_type": "string",
                            "native_type": "TEXT",
                            "nullable": False,
                            "has_default": False,
                            "default_expression": None,
                        },
                    ],
                    "sample_rows": [{"id": 1, "email": "alice@secret.example"}],
                },
                {
                    "name": "invoices",
                    "primary_key": ("id",),
                    "unique_keys": (),
                    "foreign_keys": [
                        {
                            "columns": ("customer_id",),
                            "referenced_table": "customers",
                            "referenced_columns": ("id",),
                        }
                    ],
                    "check_constraints": (),
                    "columns": [
                        {
                            "name": "id",
                            "logical_type": "integer",
                            "native_type": "INTEGER",
                            "nullable": False,
                            "has_default": False,
                            "default_expression": None,
                        },
                        {
                            "name": "customer_id",
                            "logical_type": "integer",
                            "native_type": "INTEGER",
                            "nullable": False,
                            "has_default": False,
                            "default_expression": None,
                        },
                        {
                            "name": "amount_cents",
                            "logical_type": "integer",
                            "native_type": "INTEGER",
                            "nullable": False,
                            "has_default": False,
                            "default_expression": None,
                        },
                    ],
                },
            ],
            "actions": [
                {
                    "name": "get_invoice",
                    "input_schema": {
                        "type": "object",
                        "properties": {"id": {"type": "integer"}},
                        "required": ["id"],
                        "additionalProperties": False,
                    },
                    "implementation_kind": action_kind,
                    "implementation_ref": "get_invoice",
                    "effect": "read_only",
                },
                {
                    "name": "update_invoice",
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "integer"},
                            "amount_cents": {"type": "integer"},
                        },
                        "required": ["id"],
                        "additionalProperties": False,
                    },
                    "implementation_kind": action_kind,
                    "implementation_ref": "update_invoice",
                    "effect": "mutating",
                },
            ],
        },
        "table_row_counts": {"customers": 42, "invoices": 120},
        "tool_definitions": [
            {
                "name": "get_invoice",
                "description": "Fetch an invoice by id",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "id": {
                            "type": "integer",
                            "example": 99999,
                            "examples": [11111, 22222],
                        }
                    },
                    "required": ["id"],
                    "additionalProperties": False,
                },
                "mutates_state": False,
                "extra_secret": "drop-me",
            },
            {
                "name": "update_invoice",
                "description": "Update an invoice amount",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "amount_cents": {"type": "integer"},
                    },
                    "required": ["id"],
                    "additionalProperties": False,
                },
                "mutates_state": True,
            },
        ],
        "personal_data": [
            {
                "table": "customers",
                "column": "email",
                "kind": "email",
                "action": "replace_with_generated_data",
                "sample_values": ["alice@secret.example"],
                "value": "bob@secret.example",
            }
        ],
        "schema_sql": (
            "CREATE TABLE customers (id INTEGER PRIMARY KEY, email TEXT NOT NULL);\n"
            "CREATE TABLE invoices (id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL "
            "REFERENCES customers(id), amount_cents INTEGER NOT NULL);"
        ),
    }


def _passing_proof_report(*, probe_source: str = "docker") -> dict:
    return {
        "image_ref": PINNED_IMAGE,
        "runtime": "sqlite_mcp",
        "probe_source": probe_source,
        "checks": [
            {"name": name, "passed": True, "detail": f"{name} verified"}
            for name in CHECK_NAMES
        ],
        "all_passed": True,
    }


def _write_sealed_environment_dir(
    destination: Path,
    *,
    name: str,
    tools: list[dict],
    snapshot: Any = None,
) -> str:
    """Write a valid sealed environment release directory matching ALK's release format."""
    destination.mkdir(parents=True, exist_ok=True)
    tool_defs = [
        {
            "name": tool["name"],
            "description": tool.get("description") or "",
            "parameters": tool.get("parameters")
            or {"type": "object", "properties": {}},
            "mutates_state": bool(tool.get("mutates_state", False)),
        }
        for tool in tools
    ]
    (destination / "tools.json").write_text(json.dumps(tool_defs), encoding="utf-8")
    (destination / "policy.json").write_text(
        json.dumps({"rules": []}), encoding="utf-8"
    )
    files = []
    for path in sorted(destination.rglob("*")):
        if path.is_file():
            content = path.read_bytes()
            files.append(
                {
                    "path": path.relative_to(destination).as_posix(),
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "size": len(content),
                }
            )
    metadata: dict = {
        "source_kind": "container_image",
        "image_ref": getattr(snapshot, "image_ref", PINNED_IMAGE),
        "resolved_image_digest": (
            getattr(snapshot, "resolved_image_digest", None) or None
        ),
        "runtime": getattr(snapshot, "runtime", "sqlite_mcp"),
        "inspected_at": getattr(snapshot, "inspected_at", None),
        "catalogue": {
            "title": name,
            "summary": "Sealed container world",
            "channel": "chat",
            "records": {"customers": 42},
            "apps": [],
            "example_requests": [],
        },
    }
    manifest = {
        "schema_version": harness_releases.ENVIRONMENT_RELEASE_SCHEMA,
        "name": name,
        "files": files,
        "metadata": metadata,
    }
    manifest["digest"] = harness_releases._release_digest(manifest)
    (destination / "release.json").write_text(json.dumps(manifest), encoding="utf-8")
    return manifest["digest"]


def _write_sealed_suite_dir(
    destination: Path,
    *,
    name: str,
    env_digest: str,
    scenario_keys: tuple[str, ...] = ("core-read-lookup", "core-write-mutation"),
) -> str:
    """Write a valid PostgreSQL-proved suite release directory as ALK `seal_container_suite` emits."""
    destination.mkdir(parents=True, exist_ok=True)
    scenarios = []
    personas = []
    proved = {}
    for key in scenario_keys:
        rel_dir = f"scenarios/{key}"
        (destination / rel_dir).mkdir(parents=True, exist_ok=True)
        (destination / rel_dir / "scenario.json").write_text(
            json.dumps({"name": key}), encoding="utf-8"
        )
        scenarios.append({"key": key, "path": rel_dir, "origin": "base"})
        personas.append({"scenario_key": key, "name": f"Persona {key}"})
        proved[key] = {"holds": True}

    (destination / "proofs.json").write_text(
        json.dumps(
            {
                "runtime": {
                    "engine": harness_releases.RUNTIME_ENGINE,
                    "scenarios": proved,
                }
            }
        ),
        encoding="utf-8",
    )
    (destination / "provision.json").write_text(
        json.dumps({"personas": personas}), encoding="utf-8"
    )
    files = []
    for path in sorted(destination.rglob("*")):
        if path.is_file():
            content = path.read_bytes()
            files.append(
                {
                    "path": path.relative_to(destination).as_posix(),
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "size": len(content),
                }
            )
    manifest = {
        "schema_version": harness_releases.SUITE_RELEASE_SCHEMA,
        "name": name,
        "environment": {"digest": env_digest, "name": name},
        "policy_profile": {},
        "scenarios": scenarios,
        "files": files,
    }
    manifest["digest"] = harness_releases._release_digest(manifest)
    (destination / "suite.json").write_text(json.dumps(manifest), encoding="utf-8")
    return manifest["digest"]


def _other_org_client() -> tuple[Organization, Workspace, WorkspaceAwareAPIClient]:
    from tfc.constants.roles import OrganizationRoles

    other_org = Organization.objects.create(
        name=f"Other Org {uuid.uuid4().hex[:6]}",
    )
    other_user = User.objects.create_user(
        email=f"other-user-{uuid.uuid4().hex[:6]}@futureagi.com",
        password="test-password-123",
        name="Other User",
        organization=other_org,
        organization_role=OrganizationRoles.OWNER,
    )
    other_ws = Workspace.objects.create(
        organization=other_org,
        name="Default",
        is_default=True,
        created_by=other_user,
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=other_user)
    client.set_workspace(other_ws)
    return other_org, other_ws, client


@pytest.fixture(autouse=True)
def _pin_in_process_executor(settings):
    """Keep existing in-process unit tests pinned to the in_process executor."""
    settings.HARNESS_CONTAINER_IMAGE_EXECUTOR = "in_process"


class TestImageRefRuntimeAndSlugValidation:
    @pytest.mark.parametrize(
        "ref",
        [
            PINNED_IMAGE,
            "postgres@sha256:" + "0" * 64,
            "123456789012.dkr.ecr.us-east-1.amazonaws.com/acme/returns-desk:v1.2@sha256:"
            + "f" * 64,
            "us-central1-docker.pkg.dev/proj/repo/img@sha256:" + "9" * 64,
            "registry.acme.example:5000/org/app:v1.2@sha256:" + "e" * 64,
        ],
    )
    def test_valid_pinned_refs_pass(self, ref):
        assert validate_pinned_image_ref(ref) == ref

    @pytest.mark.parametrize(
        "ref",
        [
            "ghcr.io/acme/app:latest",
            "postgres:16",
            "postgres",
            "registry.acme.example:5000/org/app:v1",
        ],
    )
    def test_unpinned_refs_raise_400(self, ref):
        with pytest.raises(HostedHarnessError) as exc:
            validate_pinned_image_ref(ref)
        assert exc.value.status_code == 400
        assert exc.value.code == "image_ref_unpinned"

    @pytest.mark.parametrize(
        "ref",
        [
            "",
            "-ghcr.io/acme/app@sha256:" + "a" * 64,
            "--privileged@sha256:" + "a" * 64,
            "ghcr.io/acme/app~1@sha256:" + "a" * 64,
            "ghcr.io/acme/app@sha256:1234",
            "ghcr.io/acme/app@sha256:" + "A" * 64,
            "ghcr.io/acme/app@md5:" + "a" * 32,
            f" {PINNED_IMAGE}",
            f"{PINNED_IMAGE}; rm -rf /",
            f"{PINNED_IMAGE} && id",
            "ghcr.io/acme/../evil@sha256:" + "a" * 64,
            "ghcr.io/acme/app@sha256:" + "a" * 64 + "@sha256:" + "b" * 64,
            # SSRF / internal registry host protections
            "localhost:5000/org/app@sha256:" + "f" * 64,
            "127.0.0.1:5000/org/app@sha256:" + "f" * 64,
            "10.0.0.5:5000/x@sha256:" + "f" * 64,
            "169.254.169.254:80/a/b@sha256:" + "f" * 64,
            "100.64.0.1:5000/x@sha256:" + "f" * 64,
            "metadata.google.internal/x@sha256:" + "f" * 64,
            "internal-registry:5000/x@sha256:" + "f" * 64,
            "0177.0.0.1:5000/x@sha256:" + "f" * 64,
        ],
    )
    def test_bad_or_unsafe_refs_raise_400(self, ref):
        with pytest.raises(HostedHarnessError) as exc:
            validate_pinned_image_ref(ref)
        assert exc.value.status_code == 400
        assert exc.value.code == "image_ref_invalid"

    def test_dns_resolving_to_private_or_metadata_ip_is_blocked(self, monkeypatch):
        from tfc.utils import ssrf_guard

        def fake_getaddrinfo(_host, _port):
            return [(2, 1, 6, "", ("169.254.169.254", 0))]

        monkeypatch.setattr(ssrf_guard.socket, "getaddrinfo", fake_getaddrinfo)
        with pytest.raises(HostedHarnessError) as exc:
            harness_image_worlds._assert_registry_host_public(PINNED_IMAGE)
        assert exc.value.status_code == 400
        assert exc.value.code == "image_ref_invalid"
        assert exc.value.details["failed_stage"] == "verify_access"

    @pytest.mark.django_db
    def test_long_ecr_resolved_image_digest_persists(
        self, organization, workspace, user, monkeypatch
    ):
        ecr_ref = (
            "123456789012.dkr.ecr.us-east-1.amazonaws.com/acme/returns-desk@sha256:"
            + "b" * 64
        )
        assert len(ecr_ref) > 128

        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_inspect",
            lambda *_args, **_kwargs: _sample_alk_inspection(
                image_ref=ecr_ref, resolved_image_digest=ecr_ref
            ),
        )
        row = inspect_image_world(
            organization,
            workspace,
            user,
            image_ref=ecr_ref,
            runtime="sqlite_mcp",
        )
        row.refresh_from_db()
        assert row.resolved_image_digest == ecr_ref

    @pytest.mark.parametrize(
        "runtime",
        [
            "postgres_rest",
            "postgres_mcp",
            "mysql_rest",
            "mysql_mcp",
            "sqlite_rest",
            "sqlite_mcp",
        ],
    )
    def test_all_six_runtimes_are_supported(self, runtime):
        assert validate_runtime(runtime) == runtime

    def test_auto_runtime_accepted_only_when_allowed(self):
        assert validate_runtime("auto", allow_auto=True) == "auto"
        with pytest.raises(HostedHarnessError) as exc:
            validate_runtime("auto")
        assert exc.value.code == "runtime_unsupported"

    @pytest.mark.parametrize(
        "runtime", ["oracle_rest", "mongo", "", "sqlite", "postgres"]
    )
    def test_unsupported_runtimes_raise_400_with_stage_metadata(self, runtime):
        with pytest.raises(HostedHarnessError) as exc:
            validate_runtime(runtime)
        assert exc.value.status_code == 400
        assert exc.value.code == "runtime_unsupported"
        payload = exc.value.as_dict()
        assert payload["failed_stage"] == "detect_runtime"
        assert payload["supported_runtimes"] == [
            "postgres_rest",
            "postgres_mcp",
            "mysql_rest",
            "mysql_mcp",
            "sqlite_rest",
            "sqlite_mcp",
        ]
        assert any(
            s["id"] == "detect_runtime" and s["status"] == "failed"
            for s in payload["stages"]
        )

    @pytest.mark.parametrize("slug", ["billing_world", "a", "world_v2_final"])
    def test_valid_release_slugs_pass(self, slug):
        assert validate_release_name(slug) == slug

    @pytest.mark.parametrize(
        "slug",
        ["", "returns-desk", "Billing World v1", "123_world", "_leading", "UPPER"],
    )
    def test_invalid_release_slugs_raise_400(self, slug):
        with pytest.raises(HostedHarnessError) as exc:
            validate_release_name(slug)
        assert exc.value.status_code == 400
        assert exc.value.code == "container_name_invalid"

    @pytest.mark.parametrize(
        ("image_ref", "expected"),
        [
            (PINNED_IMAGE, "billing_world"),
            ("ghcr.io/acme/123-App@sha256:" + "a" * 64, "w_123_app"),
            ("ghcr.io/acme/my--world.v2:1.0@sha256:" + "a" * 64, "my_world_v2"),
        ],
    )
    def test_default_name_for_image_produces_valid_slug(self, image_ref, expected):
        derived = _default_name_for_image(image_ref)
        assert derived == expected
        assert validate_release_name(derived) == derived


@pytest.mark.django_db
class TestFeatureFlag:
    def test_enabled_by_default(self, auth_client, settings):
        assert settings.HARNESS_CONTAINER_IMAGE_WORLDS_ENABLED is True
        list_resp = auth_client.get(f"{BASE}/")
        assert list_resp.status_code == 200, list_resp.content
        assert list_resp.json() == {"results": []}

    def test_disabled_when_flag_off_returns_503(self, auth_client, settings):
        settings.HARNESS_CONTAINER_IMAGE_WORLDS_ENABLED = False
        resp = auth_client.post(
            f"{BASE}/inspect/",
            {"image_ref": PINNED_IMAGE, "runtime": "sqlite_mcp"},
            format="json",
        )
        assert resp.status_code == 503, resp.content
        assert resp.json()["error"] == "container_image_worlds_disabled"

        get_resp = auth_client.get(f"{BASE}/{uuid.uuid4()}/")
        assert get_resp.status_code == 503
        assert get_resp.json()["error"] == "container_image_worlds_disabled"

        list_resp = auth_client.get(f"{BASE}/")
        assert list_resp.status_code == 503
        assert list_resp.json()["error"] == "container_image_worlds_disabled"


@pytest.mark.django_db
class TestHarnessImageWorldAPI:
    @pytest.fixture(autouse=True)
    def _enable_feature(self, settings, monkeypatch):
        settings.HARNESS_CONTAINER_IMAGE_WORLDS_ENABLED = True
        settings.HARNESS_CONTAINER_IMAGE_PROOF_POSTGRES_DSN = None
        self.uploaded_archives: dict[str, bytes] = {}
        monkeypatch.setattr(
            harness_releases,
            "_upload",
            lambda object_key, body: self.uploaded_archives.__setitem__(
                object_key, body
            ),
        )

    def test_validation_errors_return_400(self, auth_client):
        private_tag = auth_client.post(
            f"{BASE}/inspect/",
            {"image_ref": "127.0.0.1:5000/acme/app:latest", "runtime": "sqlite_mcp"},
            format="json",
        )
        assert private_tag.status_code == 400, private_tag.content
        private_body = private_tag.json()
        assert private_body["error"] == "image_ref_invalid"
        assert private_body["failed_stage"] == "resolve_digest"
        assert isinstance(private_body["stages"], list) and private_body["stages"]

        bad_digest = auth_client.post(
            f"{BASE}/inspect/",
            {
                "image_ref": "ghcr.io/acme/app@sha256:not-a-valid-hex",
                "runtime": "sqlite_mcp",
            },
            format="json",
        )
        assert bad_digest.status_code == 400, bad_digest.content
        assert bad_digest.json()["error"] == "image_ref_invalid"
        assert bad_digest.json()["failed_stage"] == "resolve_digest"

        for unsupported_runtime in ("oracle_rest", "mongo", ""):
            bad_runtime = auth_client.post(
                f"{BASE}/inspect/",
                {"image_ref": PINNED_IMAGE, "runtime": unsupported_runtime},
                format="json",
            )
            assert bad_runtime.status_code == 400, bad_runtime.content
            bad_runtime_body = bad_runtime.json()
            assert bad_runtime_body["error"] == "runtime_unsupported"
            assert bad_runtime_body["failed_stage"] == "detect_runtime"
            assert bad_runtime_body["supported_runtimes"] == list(SUPPORTED_RUNTIMES)
            assert (
                isinstance(bad_runtime_body["stages"], list)
                and bad_runtime_body["stages"]
            )

        for bad_name in ("returns-desk", "Billing World v1", "123_world"):
            resp = auth_client.post(
                f"{BASE}/inspect/",
                {
                    "image_ref": PINNED_IMAGE,
                    "runtime": "sqlite_mcp",
                    "name": bad_name,
                },
                format="json",
            )
            assert resp.status_code == 400, resp.content

        unknown_field = auth_client.post(
            f"{BASE}/inspect/",
            {
                "image_ref": PINNED_IMAGE,
                "runtime": "sqlite_mcp",
                "unexpected": "nope",
            },
            format="json",
        )
        assert unknown_field.status_code == 400, unknown_field.content

    def test_default_inspector_fails_loudly_without_mock_data(
        self, auth_client, monkeypatch
    ):
        import builtins

        real_import = builtins.__import__

        def block_alk(name, *args, **kwargs):
            if name == "fi.alk.harness.container_image":
                raise ModuleNotFoundError(name)
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_alk)

        resp = auth_client.post(
            f"{BASE}/inspect/",
            {"image_ref": PINNED_IMAGE, "runtime": "sqlite_mcp"},
            format="json",
        )
        assert resp.status_code == 503, resp.content
        assert resp.json()["error"] == "container_image_inspector_unavailable"
        assert HarnessImageWorldInspection.no_workspace_objects.count() == 0

    def test_unexpected_alk_runtime_error_propagates_not_swallowed(
        self, organization, workspace, user, monkeypatch
    ):
        def boom(_image_ref, _runtime):
            raise RuntimeError("unexpected programming bug")

        monkeypatch.setattr(harness_image_worlds, "_alk_inspect", boom)

        with pytest.raises(RuntimeError, match="unexpected programming bug"):
            inspect_image_world(
                organization,
                workspace,
                user,
                image_ref=PINNED_IMAGE,
                runtime="sqlite_mcp",
            )

    def test_image_probe_failed_sanitizes_docker_stderr(self, auth_client, monkeypatch):
        raw_stderr = "docker: Error response from daemon: secret-registry-token=xyz123"
        fake_exc = SimpleNamespace(
            code="image_probe_failed", detail=raw_stderr, retryable=False
        )
        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_inspect",
            lambda image_ref, runtime: (_ for _ in ()).throw(
                harness_image_worlds._map_container_image_error(
                    fake_exc, image_ref=image_ref, runtime=runtime
                )
            ),
        )

        resp = auth_client.post(
            f"{BASE}/inspect/",
            {"image_ref": PINNED_IMAGE, "runtime": "sqlite_mcp"},
            format="json",
        )
        assert resp.status_code == 422, resp.content
        payload = resp.json()
        assert payload["error"] == "image_probe_failed"
        assert "secret-registry-token" not in payload["message"]
        assert "daemon" not in payload["message"]

    def test_happy_path_end_to_end_and_private_release_scoping(
        self, auth_client, organization, monkeypatch
    ):
        proved_snapshots = []
        sealed_calls = []

        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_inspect",
            lambda image_ref, runtime: _sample_alk_inspection(
                image_ref=image_ref,
                runtime=runtime,
                probe_source="docker",
                resolved_image_digest=RESOLVED_DIGEST,
            ),
        )

        def fake_prove(snapshot, *_args, **_kwargs):
            proved_snapshots.append(snapshot)
            return _passing_proof_report(probe_source=snapshot.probe_source)

        def fake_seal(snapshot, _world_dir, destination: Path, *, name: str, **_kwargs):
            sealed_calls.append((snapshot, name))
            digest = _write_sealed_environment_dir(
                destination, name=name, tools=snapshot.tools, snapshot=snapshot
            )
            return {"digest": digest, "name": name, "release_path": str(destination)}

        monkeypatch.setattr(harness_image_worlds, "_alk_prove", fake_prove)
        monkeypatch.setattr(harness_image_worlds, "_alk_seal", fake_seal)

        # 1. Inspect with default slug name derived from image_ref
        created = auth_client.post(
            f"{BASE}/inspect/",
            {
                "image_ref": PINNED_IMAGE,
                "runtime": "sqlite_mcp",
            },
            format="json",
        )
        assert created.status_code == 201, created.content
        body = created.json()
        inspection_id = body["id"]
        assert body["name"] == "billing_world"
        assert body["image_ref"] == PINNED_IMAGE
        assert body["runtime"] == "sqlite_mcp"
        assert body["probe_source"] == "docker"
        assert body["resolved_image_digest"] == RESOLVED_DIGEST
        assert body["status"] == "inspected"
        assert "error" not in body
        assert "failure_code" not in body
        assert "failed_stage" not in body
        assert body["inspected_at"] is not None
        assert body["scenario_count"] == 0
        assert body["not_read"] == [dict(item) for item in DEFAULT_NOT_READ]
        assert len(body["stages"]) == 4
        assert all(stage["status"] == "done" for stage in body["stages"])
        assert body["release_digest"] is None
        assert body["suite_digest"] is None
        assert body["reviews"] == dict.fromkeys(REVIEW_SECTIONS, False)
        assert body["checks"] == dict.fromkeys(CHECK_NAMES, "not_run")
        # Strict allowlist stripped raw rows, raw PII values, extra tool keys, and JSON schema examples.
        assert "sample_rows" not in body["tables"][0]
        assert "raw_sample" not in body["tables"][0]["columns"][0]
        assert "extra_secret" not in body["tools"][0]
        assert "example" not in body["tools"][0]["parameters"]["properties"]["id"]
        assert "examples" not in body["tools"][0]["parameters"]["properties"]["id"]
        assert body["personal_data"] == [
            {
                "table": "customers",
                "column": "email",
                "kind": "email",
                "action": "replace_with_generated_data",
            }
        ]
        assert "alice@secret.example" not in json.dumps(body)

        # 2. Retrieve
        fetched = auth_client.get(f"{BASE}/{inspection_id}/")
        assert fetched.status_code == 200, fetched.content
        assert fetched.json()["id"] == inspection_id

        # 3. Review all 4 sections
        for section in REVIEW_SECTIONS:
            reviewed = auth_client.post(
                f"{BASE}/{inspection_id}/review/",
                {"section": section, "approved": True},
                format="json",
            )
            assert reviewed.status_code == 200, reviewed.content
            assert reviewed.json()["reviews"][section] is True

        # 4. Prove (verifies probe_source + resolved_image_digest round-trip!)
        proved = auth_client.post(
            f"{BASE}/{inspection_id}/prove/",
            {},
            format="json",
        )
        assert proved.status_code == 200, proved.content
        proved_body = proved.json()
        assert proved_body["status"] == "proved"
        assert proved_body["checks"] == dict.fromkeys(CHECK_NAMES, "passed")
        assert proved_snapshots[0].probe_source == "docker"
        assert proved_snapshots[0].resolved_image_digest == RESOLVED_DIGEST

        # Invalid slug at publish rejected with 400
        bad_publish = auth_client.post(
            f"{BASE}/{inspection_id}/publish/",
            {"name": "Billing World v1"},
            format="json",
        )
        assert bad_publish.status_code == 400, bad_publish.content

        # 5. Publish with valid slug name (default: no proof Postgres DSN -> honest env-only release)
        published = auth_client.post(
            f"{BASE}/{inspection_id}/publish/",
            {"name": "billing_world_v1"},
            format="json",
        )
        assert published.status_code == 201, published.content
        pub_body = published.json()
        assert pub_body["status"] == "published"
        assert pub_body["name"] == "billing_world_v1"
        release_digest = pub_body["release_digest"]
        assert release_digest and release_digest.startswith("sha256:")
        assert pub_body["suite_digest"] is None
        assert pub_body["scenario_count"] == 0
        assert len(sealed_calls) == 1
        assert sealed_calls[0][0].probe_source == "docker"
        assert sealed_calls[0][0].resolved_image_digest == RESOLVED_DIGEST
        # 1 environment archive (no fabricated PostgreSQL suite proof)
        assert len(self.uploaded_archives) == 1

        # Idempotent publish returns the same published record without re-sealing.
        published_again = auth_client.post(
            f"{BASE}/{inspection_id}/publish/",
            {"name": "other_slug_ignored"},
            format="json",
        )
        assert published_again.status_code == 201, published_again.content
        assert published_again.json()["release_digest"] == release_digest
        assert published_again.json()["suite_digest"] is None
        assert len(sealed_calls) == 1

        # Verify org-private HarnessEnvironmentRelease exists without any fabricated suite.
        release = HarnessEnvironmentRelease.no_workspace_objects.get(
            organization=organization, digest=release_digest
        )
        assert release.name == "billing_world_v1"
        assert release.organization_id == organization.id
        assert not HarnessSuiteRelease.no_workspace_objects.filter(
            environment=release
        ).exists()

        owner_releases = list_releases(organization, ANY_WORKSPACE)
        owner_digests = {item["digest"]: item for item in owner_releases}
        assert release_digest in owner_digests
        release_entry = owner_digests[release_digest]
        assert release_entry["system"] is False
        assert release_entry["suites"] == []
        insp_record = HarnessImageWorldInspection.no_workspace_objects.get(
            id=inspection_id
        )
        assert release_entry["container_image"] == {
            "image_ref": PINNED_IMAGE,
            "resolved_image_digest": RESOLVED_DIGEST,
            "runtime": "sqlite_mcp",
            "inspected_at": insp_record.inspected_at.isoformat(),
        }
        assert datetime.fromisoformat(
            release_entry["container_image"]["inspected_at"]
        ) == datetime.fromisoformat(body["inspected_at"])

        other_org, _other_ws, other_client = _other_org_client()
        try:
            other_releases = list_releases(other_org, ANY_WORKSPACE)
            assert release_digest not in {item["digest"] for item in other_releases}

            owner_api = auth_client.get("/simulate/api/harness-releases/")
            assert owner_api.status_code == 200
            assert release_digest in {
                item["digest"] for item in owner_api.json()["results"]
            }

            other_api = other_client.get("/simulate/api/harness-releases/")
            assert other_api.status_code == 200
            assert release_digest not in {
                item["digest"] for item in other_api.json()["results"]
            }
        finally:
            other_client.stop_workspace_injection()

    def test_gate_enforcement_and_review_uncheck_resets_proof(
        self, auth_client, monkeypatch
    ):
        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_inspect",
            lambda image_ref, runtime: _sample_alk_inspection(
                image_ref=image_ref, runtime=runtime
            ),
        )
        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_seal",
            lambda snapshot, _world_dir, dest, *, name, **_kw: {
                "digest": _write_sealed_environment_dir(
                    dest, name=name, tools=snapshot.tools, snapshot=snapshot
                )
            },
        )

        created = auth_client.post(
            f"{BASE}/inspect/",
            {"image_ref": PINNED_IMAGE, "runtime": "sqlite_mcp"},
            format="json",
        )
        assert created.status_code == 201
        inspection_id = created.json()["id"]

        # Prove before reviews -> 409 review_incomplete
        prove_early = auth_client.post(
            f"{BASE}/{inspection_id}/prove/", {}, format="json"
        )
        assert prove_early.status_code == 409, prove_early.content
        assert prove_early.json()["error"] == "review_incomplete"

        # Tick only 3 of 4 sections -> still 409
        for section in REVIEW_SECTIONS[:3]:
            assert (
                auth_client.post(
                    f"{BASE}/{inspection_id}/review/",
                    {"section": section, "approved": True},
                    format="json",
                ).status_code
                == 200
            )
        assert (
            auth_client.post(
                f"{BASE}/{inspection_id}/prove/", {}, format="json"
            ).status_code
            == 409
        )

        # Publish before prove -> 409 proof_required
        publish_early = auth_client.post(
            f"{BASE}/{inspection_id}/publish/", {}, format="json"
        )
        assert publish_early.status_code == 409
        assert publish_early.json()["error"] == "proof_required"

        # Tick 4th section
        assert (
            auth_client.post(
                f"{BASE}/{inspection_id}/review/",
                {"section": REVIEW_SECTIONS[3], "approved": True},
                format="json",
            ).status_code
            == 200
        )

        # Prove with 1 failed check -> status remains inspected; publish -> 409 proof_required
        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_prove",
            lambda _snapshot, *_a, **_kw: {
                "checks": [
                    {
                        "name": "starts_from_pinned_image",
                        "passed": True,
                        "detail": "ok",
                    },
                    {
                        "name": "resets_to_same_state_twice",
                        "passed": True,
                        "detail": "ok",
                    },
                    {
                        "name": "reference_solution_passes",
                        "passed": True,
                        "detail": "ok",
                    },
                    {
                        "name": "wrong_answer_fails",
                        "passed": False,
                        "detail": "Incorrect answer scored 1.0",
                    },
                ]
            },
        )
        failed_proof = auth_client.post(
            f"{BASE}/{inspection_id}/prove/", {}, format="json"
        )
        assert failed_proof.status_code == 200
        assert failed_proof.json()["status"] == "inspected"
        assert failed_proof.json()["checks"]["wrong_answer_fails"] == "failed"

        publish_failed_proof = auth_client.post(
            f"{BASE}/{inspection_id}/publish/", {}, format="json"
        )
        assert publish_failed_proof.status_code == 409
        assert publish_failed_proof.json()["error"] == "proof_required"

        # Prove with all 4 checks passing -> status == proved
        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_prove",
            lambda _snapshot, *_a, **_kw: _passing_proof_report(),
        )
        passed_proof = auth_client.post(
            f"{BASE}/{inspection_id}/prove/", {}, format="json"
        )
        assert passed_proof.status_code == 200
        assert passed_proof.json()["status"] == "proved"

        # Un-checking a review resets checks to not_run and status to inspected
        unchecked = auth_client.post(
            f"{BASE}/{inspection_id}/review/",
            {"section": "tools", "approved": False},
            format="json",
        )
        assert unchecked.status_code == 200, unchecked.content
        unchecked_body = unchecked.json()
        assert unchecked_body["status"] == "inspected"
        assert unchecked_body["reviews"]["tools"] is False
        assert unchecked_body["checks"] == dict.fromkeys(CHECK_NAMES, "not_run")
        assert unchecked_body["check_details"] == {}

        publish_after_reset = auth_client.post(
            f"{BASE}/{inspection_id}/publish/", {}, format="json"
        )
        assert publish_after_reset.status_code == 409
        assert publish_after_reset.json()["error"] == "proof_required"

    def test_race_safety_untick_during_prove_and_concurrent_publish(
        self, organization, workspace, user, monkeypatch
    ):
        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_inspect",
            lambda image_ref, runtime: _sample_alk_inspection(
                image_ref=image_ref, runtime=runtime
            ),
        )
        inspection = inspect_image_world(
            organization,
            workspace,
            user,
            image_ref=PINNED_IMAGE,
            runtime="sqlite_mcp",
        )
        for section in REVIEW_SECTIONS:
            inspection = review_image_world(inspection, section=section, approved=True)

        # Simulate another request unticking "tools" while `_alk_prove` is running.
        def prove_with_concurrent_untick(_snapshot, *_args, **_kwargs):
            HarnessImageWorldInspection.no_workspace_objects.filter(
                pk=inspection.pk
            ).update(
                reviews={
                    "tables": True,
                    "tools": False,
                    "personal_data": True,
                    "relationships": True,
                }
            )
            return _passing_proof_report()

        monkeypatch.setattr(
            harness_image_worlds, "_alk_prove", prove_with_concurrent_untick
        )
        with pytest.raises(HostedHarnessError) as exc:
            prove_image_world(inspection)
        assert exc.value.status_code == 409
        assert exc.value.code == "review_incomplete"
        inspection.refresh_from_db()
        assert inspection.status == HarnessImageWorldInspection.Status.INSPECTED

        # Now re-tick and prove cleanly.
        inspection = review_image_world(inspection, section="tools", approved=True)
        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_prove",
            lambda _s, *_a, **_kw: _passing_proof_report(),
        )
        inspection = prove_image_world(inspection)
        assert inspection.status == HarnessImageWorldInspection.Status.PROVED

        # Simulate another request finishing publish while `_alk_seal` runs.
        already_digest = "sha256:" + "d" * 64

        def seal_with_concurrent_publish(
            snapshot, _world_dir, dest: Path, *, name: str, **_kwargs
        ):
            HarnessImageWorldInspection.no_workspace_objects.filter(
                pk=inspection.pk
            ).update(
                status=HarnessImageWorldInspection.Status.PUBLISHED,
                release_digest=already_digest,
            )
            digest = _write_sealed_environment_dir(
                dest, name=name, tools=snapshot.tools
            )
            return {"digest": digest}

        monkeypatch.setattr(
            harness_image_worlds, "_alk_seal", seal_with_concurrent_publish
        )
        result = publish_image_world(inspection)
        assert result.status == HarnessImageWorldInspection.Status.PUBLISHED
        assert result.release_digest == already_digest

    def test_cross_org_isolation_returns_404(self, auth_client, monkeypatch):
        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_inspect",
            lambda image_ref, runtime: _sample_alk_inspection(
                image_ref=image_ref, runtime=runtime
            ),
        )
        created = auth_client.post(
            f"{BASE}/inspect/",
            {"image_ref": PINNED_IMAGE, "runtime": "sqlite_mcp"},
            format="json",
        )
        assert created.status_code == 201
        inspection_id = created.json()["id"]

        _other_org, _other_ws, other_client = _other_org_client()
        try:
            assert other_client.get(f"{BASE}/{inspection_id}/").status_code == 404
            assert (
                other_client.post(
                    f"{BASE}/{inspection_id}/review/",
                    {"section": "tables", "approved": True},
                    format="json",
                ).status_code
                == 404
            )
            assert (
                other_client.post(
                    f"{BASE}/{inspection_id}/prove/", {}, format="json"
                ).status_code
                == 404
            )
            assert (
                other_client.post(
                    f"{BASE}/{inspection_id}/publish/", {}, format="json"
                ).status_code
                == 404
            )
        finally:
            other_client.stop_workspace_injection()

        assert auth_client.get(f"{BASE}/not-a-uuid/").status_code == 404

    def test_viewer_denied_on_write_actions_but_can_read(
        self, auth_client, organization, workspace, monkeypatch
    ):
        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_inspect",
            lambda image_ref, runtime: _sample_alk_inspection(
                image_ref=image_ref, runtime=runtime
            ),
        )
        created = auth_client.post(
            f"{BASE}/inspect/",
            {"image_ref": PINNED_IMAGE, "runtime": "sqlite_mcp"},
            format="json",
        )
        assert created.status_code == 201
        inspection_id = created.json()["id"]

        viewer = _viewer_client(organization, workspace)
        list_resp = viewer.get(f"{BASE}/")
        assert list_resp.status_code == 200, list_resp.content
        assert any(item["id"] == inspection_id for item in list_resp.json()["results"])

        read_resp = viewer.get(f"{BASE}/{inspection_id}/")
        assert read_resp.status_code == 200, read_resp.content

        for url, payload in (
            (
                f"{BASE}/inspect/",
                {"image_ref": PINNED_IMAGE, "runtime": "sqlite_mcp"},
            ),
            (
                f"{BASE}/{inspection_id}/review/",
                {"section": "tables", "approved": True},
            ),
            (f"{BASE}/{inspection_id}/prove/", {}),
            (f"{BASE}/{inspection_id}/publish/", {}),
        ):
            resp = viewer.post(url, payload, format="json")
            assert resp.status_code == 403, f"{url}: {resp.content}"
            assert resp.json()["code"] == "viewer_read_only"

    @pytest.mark.parametrize(
        "runtime",
        [
            "postgres_rest",
            "postgres_mcp",
            "mysql_rest",
            "mysql_mcp",
            "sqlite_rest",
            "sqlite_mcp",
        ],
    )
    def test_all_six_runtimes_inspect_successfully(
        self, auth_client, monkeypatch, runtime
    ):
        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_inspect",
            lambda image_ref, rt: _sample_alk_inspection(
                image_ref=image_ref, runtime=rt
            ),
        )
        resp = auth_client.post(
            f"{BASE}/inspect/",
            {"image_ref": PINNED_IMAGE, "runtime": runtime},
            format="json",
        )
        assert resp.status_code == 201, resp.content
        assert resp.json()["runtime"] == runtime
        assert resp.json()["status"] == "inspected"

    def test_auto_runtime_persists_resolved_concrete_runtime(
        self, auth_client, monkeypatch
    ):
        seen_runtimes: list[str] = []

        def _fake_inspect(image_ref, rt):
            seen_runtimes.append(rt)
            return _sample_alk_inspection(image_ref=image_ref, runtime="sqlite_rest")

        monkeypatch.setattr(harness_image_worlds, "_alk_inspect", _fake_inspect)
        resp = auth_client.post(
            f"{BASE}/inspect/",
            {"image_ref": PINNED_IMAGE, "runtime": "auto"},
            format="json",
        )
        assert resp.status_code == 201, resp.content
        assert seen_runtimes == ["auto"]
        assert resp.json()["runtime"] == "sqlite_rest"

    def test_tag_accepted_at_inspect_and_persisted_as_pinned_digest(
        self, auth_client, monkeypatch
    ):
        seen_refs: list[str] = []

        def _fake_inspect(image_ref, rt):
            seen_refs.append(image_ref)
            return _sample_alk_inspection(image_ref=PINNED_IMAGE, runtime="sqlite_rest")

        monkeypatch.setattr(harness_image_worlds, "_alk_inspect", _fake_inspect)
        resp = auth_client.post(
            f"{BASE}/inspect/",
            {"image_ref": "ghcr.io/acme/returns-desk:v1.2", "runtime": "auto"},
            format="json",
        )
        assert resp.status_code == 201, resp.content
        assert seen_refs == ["ghcr.io/acme/returns-desk:v1.2"]
        assert resp.json()["image_ref"] == PINNED_IMAGE

        # Default validator (used by downstream steps) still rejects unpinned tags.
        with pytest.raises(HostedHarnessError) as exc:
            validate_pinned_image_ref("ghcr.io/acme/returns-desk:v1.2")
        assert exc.value.code == "image_ref_unpinned"

    def test_supplied_artifacts_forwarded_and_artifact_sources_persisted(
        self, auth_client, monkeypatch
    ):
        captured: dict[str, Any] = {}

        def _fake_inspect(
            image_ref,
            rt,
            *,
            openapi_spec=None,
            mcp_tools=None,
            schema_sql=None,
        ):
            captured["openapi_spec"] = openapi_spec
            captured["mcp_tools"] = mcp_tools
            captured["schema_sql"] = schema_sql
            sample = _sample_alk_inspection(
                image_ref=PINNED_IMAGE, runtime="postgres_rest"
            )
            sample["artifact_sources"] = {"tables": "supplied", "tools": "supplied"}
            return sample

        monkeypatch.setattr(harness_image_worlds, "_alk_inspect", _fake_inspect)
        resp = auth_client.post(
            f"{BASE}/inspect/",
            {
                "image_ref": PINNED_IMAGE,
                "runtime": "auto",
                "openapi_spec": "openapi: '3.0.3'\npaths: {}\n",
                "schema_sql": "CREATE TABLE t (id SERIAL PRIMARY KEY);",
            },
            format="json",
        )
        assert resp.status_code == 201, resp.content
        body = resp.json()
        assert body["artifact_sources"] == {"tables": "supplied", "tools": "supplied"}
        assert "openapi:" in captured["openapi_spec"]
        assert "CREATE TABLE t" in captured["schema_sql"]
        assert captured["mcp_tools"] is None

        # Also verify mcp_tools accepts a JSON array string cleanly.
        resp_mcp = auth_client.post(
            f"{BASE}/inspect/",
            {
                "image_ref": PINNED_IMAGE,
                "runtime": "auto",
                "mcp_tools": '[{"name":"list_orders","inputSchema":{"type":"object"}}]',
            },
            format="json",
        )
        assert resp_mcp.status_code == 201, resp_mcp.content
        assert (
            captured["mcp_tools"]
            == '[{"name":"list_orders","inputSchema":{"type":"object"}}]'
        )
        assert captured["openapi_spec"] is None

    @pytest.mark.parametrize(
        ("code", "expected_status", "expected_stage", "extra_checks"),
        [
            ("image_not_found", 422, "resolve_digest", {"retryable": False}),
            (
                "private_registry_auth_required",
                422,
                "verify_access",
                {"needs_registry_auth": True, "retryable": False},
            ),
            (
                "runtime_unsupported",
                400,
                "detect_runtime",
                {
                    "supported_runtimes": [
                        "postgres_rest",
                        "postgres_mcp",
                        "mysql_rest",
                        "mysql_mcp",
                        "sqlite_rest",
                        "sqlite_mcp",
                    ]
                },
            ),
            ("network_refused", 422, "inspect_schema", {"retryable": False}),
            ("inspection_timeout", 422, "inspect_schema", {"retryable": True}),
        ],
    )
    def test_refusal_and_failure_states_return_structured_metadata(
        self,
        auth_client,
        monkeypatch,
        code,
        expected_status,
        expected_stage,
        extra_checks,
    ):
        fake_exc = SimpleNamespace(
            code=code,
            detail=f"internal stderr for {code}",
            retryable=(code == "inspection_timeout"),
        )

        def fail_inspect(image_ref, runtime):
            raise harness_image_worlds._map_container_image_error(
                fake_exc, image_ref=image_ref, runtime=runtime
            )

        monkeypatch.setattr(harness_image_worlds, "_alk_inspect", fail_inspect)

        resp = auth_client.post(
            f"{BASE}/inspect/",
            {"image_ref": PINNED_IMAGE, "runtime": "postgres_rest"},
            format="json",
        )
        assert resp.status_code == expected_status, resp.content
        # private_registry_auth_required must NEVER return 401 (triggers axios logout).
        assert resp.status_code != 401
        payload = resp.json()
        assert payload["error"] == code
        assert payload["failed_stage"] == expected_stage
        assert any(
            stage["id"] == expected_stage and stage["status"] == "failed"
            for stage in payload["stages"]
        )
        for key, expected_value in extra_checks.items():
            assert payload[key] == expected_value
        if code != "runtime_unsupported":
            assert "internal stderr" not in payload["message"]

    def test_inspection_timeout_preserves_custom_failed_stage(
        self, auth_client, monkeypatch
    ):
        fake_exc = SimpleNamespace(
            code="inspection_timeout",
            detail="registry timeout",
            retryable=False,  # timeout must still force retryable=True
            failed_stage="verify_access",
        )
        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_inspect",
            lambda image_ref, runtime: (_ for _ in ()).throw(
                harness_image_worlds._map_container_image_error(
                    fake_exc, image_ref=image_ref, runtime=runtime
                )
            ),
        )
        resp = auth_client.post(
            f"{BASE}/inspect/",
            {"image_ref": PINNED_IMAGE, "runtime": "mysql_rest"},
            format="json",
        )
        assert resp.status_code == 422, resp.content
        payload = resp.json()
        assert payload["error"] == "inspection_timeout"
        assert payload["retryable"] is True
        assert payload["failed_stage"] == "verify_access"

    def test_registry_auth_ephemeral_never_persisted_echoed_or_leaked(
        self, auth_client, monkeypatch
    ):
        received_auth: list[dict] = []
        secret_user = "registry-bot-user"
        secret_token = "ghp_SUPER_SECRET_TOKEN_999888777"

        def fake_inspect(image_ref, runtime, *, registry_auth=None):
            received_auth.append(registry_auth)
            return _sample_alk_inspection(image_ref=image_ref, runtime=runtime)

        monkeypatch.setattr(harness_image_worlds, "_alk_inspect", fake_inspect)

        resp = auth_client.post(
            f"{BASE}/inspect/",
            {
                "image_ref": PINNED_IMAGE,
                "runtime": "postgres_rest",
                "registry_auth": {"username": secret_user, "token": secret_token},
            },
            format="json",
        )
        assert resp.status_code == 201, resp.content
        assert received_auth == [{"username": secret_user, "token": secret_token}]
        raw_response = resp.content.decode("utf-8")
        assert secret_token not in raw_response
        assert secret_user not in raw_response
        assert "registry_auth" not in resp.json()

        # Verify DB row contains zero trace of credentials.
        row = HarnessImageWorldInspection.no_workspace_objects.get(pk=resp.json()["id"])
        row_dump = json.dumps(
            {
                "name": row.name,
                "image_ref": row.image_ref,
                "probe_source": row.probe_source,
                "resolved_image_digest": row.resolved_image_digest,
                "tables": row.tables,
                "tools": row.tools,
                "personal_data": row.personal_data,
                "relationships": row.relationships,
                "stages": row.stages,
                "not_read": row.not_read,
                "schema_sql": row.schema_sql,
            }
        )
        assert secret_token not in row_dump
        assert secret_user not in row_dump

        # Verify token is scrubbed if inspection fails with error mentioning the token.
        logged_records: list[dict] = []
        monkeypatch.setattr(
            harness_image_worlds.logger,
            "warning",
            lambda event, **kw: logged_records.append({"event": event, **kw}),
        )

        def fail_with_secret(image_ref, runtime, *, registry_auth=None):
            exc = SimpleNamespace(
                code="private_registry_auth_required",
                detail=f"auth failed for {secret_user} token={secret_token}",
                retryable=False,
            )
            raise harness_image_worlds._map_container_image_error(
                exc,
                image_ref=image_ref,
                runtime=runtime,
                secret_values=(secret_token, secret_user),
            )

        monkeypatch.setattr(harness_image_worlds, "_alk_inspect", fail_with_secret)
        failed = auth_client.post(
            f"{BASE}/inspect/",
            {
                "image_ref": PINNED_IMAGE,
                "runtime": "postgres_rest",
                "registry_auth": {"username": secret_user, "token": secret_token},
            },
            format="json",
        )
        assert failed.status_code == 422, failed.content
        assert secret_token not in failed.content.decode("utf-8")
        assert secret_user not in failed.content.decode("utf-8")
        assert logged_records
        assert secret_token not in json.dumps(logged_records)
        assert secret_user not in json.dumps(logged_records)

    def test_personal_data_actions_update_reset_proof_and_roundtrip_to_alk(
        self, auth_client, monkeypatch
    ):
        proved_snapshots = []
        sealed_snapshots = []

        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_inspect",
            lambda image_ref, runtime: _sample_alk_inspection(
                image_ref=image_ref, runtime=runtime
            ),
        )

        def fake_prove(snapshot, *_args, **_kwargs):
            proved_snapshots.append(snapshot)
            return _passing_proof_report()

        def fake_seal(snapshot, _world_dir, dest: Path, *, name: str, **_kwargs):
            sealed_snapshots.append(snapshot)
            return {
                "digest": _write_sealed_environment_dir(
                    dest, name=name, tools=snapshot.tools
                )
            }

        monkeypatch.setattr(harness_image_worlds, "_alk_prove", fake_prove)
        monkeypatch.setattr(harness_image_worlds, "_alk_seal", fake_seal)

        created = auth_client.post(
            f"{BASE}/inspect/",
            {"image_ref": PINNED_IMAGE, "runtime": "sqlite_mcp"},
            format="json",
        )
        assert created.status_code == 201
        inspection_id = created.json()["id"]

        # Unknown table.column key rejected with 400
        bad_col = auth_client.post(
            f"{BASE}/{inspection_id}/review/",
            {
                "section": "personal_data",
                "approved": True,
                "personal_data_actions": {"customers.nonexistent": "drop_column"},
            },
            format="json",
        )
        assert bad_col.status_code == 400, bad_col.content
        assert bad_col.json()["error"] == "personal_data_column_invalid"

        # Invalid action rejected with 400
        bad_action = auth_client.post(
            f"{BASE}/{inspection_id}/review/",
            {
                "section": "personal_data",
                "approved": True,
                "personal_data_actions": {"customers.email": "keep_raw"},
            },
            format="json",
        )
        assert bad_action.status_code == 400, bad_action.content

        # Approve all 4 sections and prove with default replace_with_generated_data
        for section in REVIEW_SECTIONS:
            assert (
                auth_client.post(
                    f"{BASE}/{inspection_id}/review/",
                    {"section": section, "approved": True},
                    format="json",
                ).status_code
                == 200
            )
        assert (
            auth_client.post(
                f"{BASE}/{inspection_id}/prove/", {}, format="json"
            ).json()["status"]
            == "proved"
        )

        # Changing PII action to drop_column resets proof checks and status to inspected!
        changed = auth_client.post(
            f"{BASE}/{inspection_id}/review/",
            {
                "section": "personal_data",
                "approved": True,
                "personal_data_actions": {"customers.email": "drop_column"},
            },
            format="json",
        )
        assert changed.status_code == 200, changed.content
        changed_body = changed.json()
        assert changed_body["status"] == "inspected"
        assert changed_body["checks"] == dict.fromkeys(CHECK_NAMES, "not_run")
        assert changed_body["check_details"] == {}
        assert changed_body["personal_data"][0]["action"] == "drop_column"

        # Stale proof cannot be published until re-proved
        assert (
            auth_client.post(
                f"{BASE}/{inspection_id}/publish/", {}, format="json"
            ).status_code
            == 409
        )

        # Re-prove and publish: verify drop_column flows into both _alk_prove and _alk_seal
        reproved = auth_client.post(f"{BASE}/{inspection_id}/prove/", {}, format="json")
        assert reproved.status_code == 200
        assert reproved.json()["status"] == "proved"
        assert proved_snapshots[-1].personal_data[0]["action"] == "drop_column"

        published = auth_client.post(
            f"{BASE}/{inspection_id}/publish/", {}, format="json"
        )
        assert published.status_code == 201, published.content
        assert sealed_snapshots[-1].personal_data[0]["action"] == "drop_column"

    def test_list_inspections_scoped_to_org_and_workspace_ordered_newest_first(
        self, auth_client, organization, workspace, user, monkeypatch
    ):
        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_inspect",
            lambda image_ref, runtime: _sample_alk_inspection(
                image_ref=image_ref, runtime=runtime
            ),
        )
        first = auth_client.post(
            f"{BASE}/inspect/",
            {"image_ref": PINNED_IMAGE, "runtime": "sqlite_mcp", "name": "world_one"},
            format="json",
        )
        second = auth_client.post(
            f"{BASE}/inspect/",
            {
                "image_ref": "ghcr.io/acme/orders@sha256:" + "b" * 64,
                "runtime": "postgres_rest",
                "name": "world_two",
            },
            format="json",
        )
        assert first.status_code == 201 and second.status_code == 201

        listed = auth_client.get(f"{BASE}/")
        assert listed.status_code == 200, listed.content
        ids = [item["id"] for item in listed.json()["results"]]
        assert ids == [second.json()["id"], first.json()["id"]]

        # Other workspace in the same org must NOT see default workspace inspections
        other_ws = Workspace.objects.create(
            organization=organization,
            name="Isolated Workspace",
            is_default=False,
            created_by=user,
        )
        ws_client = WorkspaceAwareAPIClient()
        ws_client.force_authenticate(user=user)
        ws_client.set_workspace(other_ws)
        try:
            ws_list = ws_client.get(f"{BASE}/")
            assert ws_list.status_code == 200
            assert ws_list.json()["results"] == []
            assert ws_client.get(f"{BASE}/{first.json()['id']}/").status_code == 404
        finally:
            ws_client.stop_workspace_injection()

        # Other org must NOT see inspections
        _other_org, _other_ws, other_client = _other_org_client()
        try:
            other_list = other_client.get(f"{BASE}/")
            assert other_list.status_code == 200
            assert other_list.json()["results"] == []
        finally:
            other_client.stop_workspace_injection()

    def test_manual_reinspect_new_digest_replaces_newest_and_preserves_old_digest(
        self, auth_client, organization, monkeypatch
    ):
        digest_v1 = "ghcr.io/acme/billing-world@sha256:" + "1" * 64
        digest_v2 = "ghcr.io/acme/billing-world@sha256:" + "2" * 64

        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_inspect",
            lambda image_ref, runtime: _sample_alk_inspection(
                image_ref=image_ref,
                runtime=runtime,
                resolved_image_digest=image_ref,
            ),
        )
        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_prove",
            lambda _snapshot, *_a, **_kw: _passing_proof_report(),
        )
        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_seal",
            lambda snapshot, _world_dir, dest, *, name, **_kw: {
                "digest": _write_sealed_environment_dir(
                    dest, name=name, tools=snapshot.tools, snapshot=snapshot
                )
            },
        )

        def publish_ref(image_ref: str) -> dict:
            insp = auth_client.post(
                f"{BASE}/inspect/",
                {
                    "image_ref": image_ref,
                    "runtime": "postgres_rest",
                    "name": "billing_world",
                },
                format="json",
            )
            assert insp.status_code == 201, insp.content
            insp_id = insp.json()["id"]
            for sec in REVIEW_SECTIONS:
                assert (
                    auth_client.post(
                        f"{BASE}/{insp_id}/review/",
                        {"section": sec, "approved": True},
                        format="json",
                    ).status_code
                    == 200
                )
            assert (
                auth_client.post(
                    f"{BASE}/{insp_id}/prove/", {}, format="json"
                ).status_code
                == 200
            )
            pub = auth_client.post(
                f"{BASE}/{insp_id}/publish/",
                {"name": "billing_world"},
                format="json",
            )
            assert pub.status_code == 201, pub.content
            return pub.json()

        pub_v1 = publish_ref(digest_v1)
        pub_v2 = publish_ref(digest_v2)

        assert pub_v1["id"] != pub_v2["id"]
        assert pub_v1["release_digest"] != pub_v2["release_digest"]
        # Both immutable release rows exist in DB
        assert HarnessEnvironmentRelease.no_workspace_objects.filter(
            organization=organization, digest=pub_v1["release_digest"]
        ).exists()
        assert HarnessEnvironmentRelease.no_workspace_objects.filter(
            organization=organization, digest=pub_v2["release_digest"]
        ).exists()
        # list_releases shows v2 as newest under name "billing_world"
        listed = {
            item["name"]: item for item in list_releases(organization, ANY_WORKSPACE)
        }
        assert listed["billing_world"]["digest"] == pub_v2["release_digest"]
        assert listed["billing_world"]["container_image"]["image_ref"] == digest_v2
        assert (
            listed["billing_world"]["container_image"]["resolved_image_digest"]
            == digest_v2
        )

    def test_environment_detail_overview_exposes_container_image_provenance(
        self, auth_client, organization, workspace, user, monkeypatch
    ):
        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_inspect",
            lambda image_ref, runtime: _sample_alk_inspection(
                image_ref=image_ref, runtime=runtime
            ),
        )
        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_prove",
            lambda _snapshot, *_a, **_kw: _passing_proof_report(),
        )
        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_seal",
            lambda snapshot, _world_dir, dest, *, name, **_kw: {
                "digest": _write_sealed_environment_dir(
                    dest, name=name, tools=snapshot.tools, snapshot=snapshot
                )
            },
        )
        insp = inspect_image_world(
            organization,
            workspace,
            user,
            image_ref=PINNED_IMAGE,
            runtime="mysql_rest",
            name="billing_overview_world",
        )
        for sec in REVIEW_SECTIONS:
            insp = review_image_world(insp, section=sec, approved=True)
        insp = prove_image_world(insp)
        published = publish_image_world(insp)

        # Composition job backed by this container-image release
        comp_job = HostedHarnessJob.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            run_id=uuid.uuid4(),
            state=HostedHarnessJob.State.COMPLETED,
            idempotency_key=f"container-img-overview-{uuid.uuid4().hex}",
            request_digest="sha256:" + "d" * 64,
            schema_version="1.6",
            seed=1,
            scenario_count=1,
            artifact_level="standard",
            max_artifact_bytes=1024,
            deadline_at=timezone.now() + timedelta(hours=1),
            payload={
                "source": {"kind": "release"},
                "agent": {"connector": "hosted_agent"},
                "metadata": {
                    "name": "billing_overview_world",
                    "release_composition": {
                        "environment": [
                            {
                                "digest": published.release_digest,
                                "name": "billing_overview_world",
                            }
                        ],
                        "suite": {
                            "digest": published.suite_digest or ("sha256:" + "c" * 64),
                            "name": "billing_overview_world_starter",
                        },
                        "binding": {
                            "digest": "sha256:" + "e" * 64,
                            "mode": "hosted",
                            "agent": {
                                "agent_definition_id": str(uuid.uuid4()),
                                "agent_version_id": str(uuid.uuid4()),
                                "connector": "hosted_agent",
                            },
                            "agent_tools": [],
                            "tools": [],
                        },
                    },
                },
            },
        )
        detail = harness_environment.environment_detail(comp_job)
        assert detail["overview"]["container_image"] == {
            "image_ref": PINNED_IMAGE,
            "resolved_image_digest": RESOLVED_DIGEST,
            "runtime": "mysql_rest",
            "inspected_at": insp.inspected_at.isoformat(),
        }

        # Non-container environment reports container_image=None
        plain_job = HostedHarnessJob.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            run_id=uuid.uuid4(),
            state=HostedHarnessJob.State.COMPLETED,
            idempotency_key=f"plain-overview-{uuid.uuid4().hex}",
            request_digest="sha256:" + "f" * 64,
            schema_version="1.6",
            seed=1,
            scenario_count=1,
            artifact_level="standard",
            max_artifact_bytes=1024,
            deadline_at=timezone.now() + timedelta(hours=1),
            payload={"source": {"kind": "github"}, "agent": {"connector": "http"}},
        )
        plain_detail = harness_environment.environment_detail(plain_job)
        assert plain_detail["overview"]["container_image"] is None

    def test_publish_with_postgres_dsn_seals_and_registers_alk_proved_suite(
        self, auth_client, organization, workspace, user, settings, monkeypatch
    ):
        dsn = "postgresql://proof_user:proof_secret@127.0.0.1:5432/proof_db"
        settings.HARNESS_CONTAINER_IMAGE_PROOF_POSTGRES_DSN = dsn
        suite_calls: list[dict] = []

        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_inspect",
            lambda image_ref, runtime: _sample_alk_inspection(
                image_ref=image_ref, runtime=runtime
            ),
        )
        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_prove",
            lambda _snapshot, *_a, **_kw: _passing_proof_report(),
        )

        def fake_seal(snapshot, _world_dir, dest: Path, *, name: str, **_kwargs):
            digest = _write_sealed_environment_dir(
                dest, name=name, tools=snapshot.tools, snapshot=snapshot
            )
            return {"digest": digest}

        def fake_seal_suite(
            snapshot,
            env_dest: Path,
            _suite_source_dir: Path | None,
            suite_dest: Path,
            *,
            name: str,
            postgres_dsn: str,
        ):
            suite_calls.append({"name": name, "postgres_dsn": postgres_dsn})
            env_manifest = json.loads((env_dest / "release.json").read_text("utf-8"))
            suite_digest = _write_sealed_suite_dir(
                suite_dest, name=name, env_digest=env_manifest["digest"]
            )
            return {"digest": suite_digest}

        monkeypatch.setattr(harness_image_worlds, "_alk_seal", fake_seal)
        monkeypatch.setattr(harness_image_worlds, "_alk_seal_suite", fake_seal_suite)

        insp = inspect_image_world(
            organization,
            workspace,
            user,
            image_ref=PINNED_IMAGE,
            runtime="postgres_rest",
            name="proved_suite_world",
        )
        for sec in REVIEW_SECTIONS:
            insp = review_image_world(insp, section=sec, approved=True)
        insp = prove_image_world(insp)
        published = publish_image_world(insp)

        assert suite_calls == [{"name": "proved_suite_world", "postgres_dsn": dsn}]
        assert published.status == HarnessImageWorldInspection.Status.PUBLISHED
        assert published.release_digest is not None
        assert published.suite_digest is not None
        assert published.scenario_count == 2
        assert len(self.uploaded_archives) == 2

        suite_rel = HarnessSuiteRelease.no_workspace_objects.get(
            organization=organization, digest=published.suite_digest
        )
        assert suite_rel.environment_id == published.release_id
        releases_by_digest = {
            item["digest"]: item for item in list_releases(organization, ANY_WORKSPACE)
        }
        assert len(releases_by_digest[published.release_digest]["suites"]) == 1
        assert (
            releases_by_digest[published.release_digest]["suites"][0]["digest"]
            == published.suite_digest
        )

    def test_registry_auth_blank_username_and_control_char_rejection(
        self, auth_client, monkeypatch
    ):
        received: list[dict] = []

        def fake_inspect(image_ref, runtime, *, registry_auth=None):
            received.append(registry_auth)
            return _sample_alk_inspection(image_ref=image_ref, runtime=runtime)

        monkeypatch.setattr(harness_image_worlds, "_alk_inspect", fake_inspect)

        # Blank username with valid token is accepted by serializer and forwarded ephemerally.
        ok = auth_client.post(
            f"{BASE}/inspect/",
            {
                "image_ref": PINNED_IMAGE,
                "runtime": "postgres_rest",
                "registry_auth": {"username": "", "token": "ghp_valid_token_abc123"},
            },
            format="json",
        )
        assert ok.status_code == 201, ok.content
        assert received == [{"username": "", "token": "ghp_valid_token_abc123"}]
        assert "ghp_valid_token_abc123" not in ok.content.decode("utf-8")

        # Token with trailing newline returns 400 and NEVER echoes the token value.
        bad_nl = auth_client.post(
            f"{BASE}/inspect/",
            {
                "image_ref": PINNED_IMAGE,
                "runtime": "postgres_rest",
                "registry_auth": {"username": "bot", "token": "secret_nl_val_999\n"},
            },
            format="json",
        )
        assert bad_nl.status_code == 400, bad_nl.content
        assert "secret_nl_val_999" not in bad_nl.content.decode("utf-8")

        # Whitespace-only token returns 400.
        bad_ws = auth_client.post(
            f"{BASE}/inspect/",
            {
                "image_ref": PINNED_IMAGE,
                "runtime": "postgres_rest",
                "registry_auth": {"username": "bot", "token": "   "},
            },
            format="json",
        )
        assert bad_ws.status_code == 400, bad_ws.content

        # Control character in username returns 400 without echoing.
        bad_user = auth_client.post(
            f"{BASE}/inspect/",
            {
                "image_ref": PINNED_IMAGE,
                "runtime": "postgres_rest",
                "registry_auth": {"username": "evil\r\nuser", "token": "valid_tok_123"},
            },
            format="json",
        )
        assert bad_user.status_code == 400, bad_user.content
        assert "evil" not in bad_user.content.decode("utf-8")
        assert "valid_tok_123" not in bad_user.content.decode("utf-8")

        # Telemetry middleware treats /simulate/api/harness-image-worlds/ as sensitive body path.
        from tfc.telemetry.middleware import is_sensitive_body_path

        assert is_sensitive_body_path("/simulate/api/harness-image-worlds/inspect/")
        assert is_sensitive_body_path("/simulate/api/harness-image-worlds/")

    def test_alk_registry_auth_validation_error_maps_to_400_without_echoing(
        self, monkeypatch
    ):
        import sys
        import types

        class FakeContainerImageError(RuntimeError):
            pass

        class FakeRegistryAuth:
            def __init__(self, *, username: str, token: str):
                raise ValueError(f"invalid secret={token}")

        fake_mod = types.ModuleType("fi.alk.harness.container_image")
        fake_mod.ContainerImageError = FakeContainerImageError
        fake_mod.RegistryAuth = FakeRegistryAuth
        fake_mod.inspect_container_image = lambda **_kw: None
        monkeypatch.setitem(sys.modules, "fi.alk.harness.container_image", fake_mod)

        with pytest.raises(HostedHarnessError) as exc:
            harness_image_worlds._alk_inspect(
                PINNED_IMAGE,
                "sqlite_mcp",
                registry_auth={"username": "bot", "token": "super_secret_raw_tok"},
            )
        assert exc.value.status_code == 400
        assert exc.value.code == "registry_auth_invalid"
        assert "super_secret_raw_tok" not in exc.value.message

    def test_release_error_and_validation_error_translated_to_hosted_harness_error(
        self, monkeypatch, tmp_path
    ):
        import enum
        import sys
        import types

        from pydantic import BaseModel, Field

        class FakeContainerImageError(RuntimeError):
            def __init__(
                self, code: str, detail: str, *, failed_stage: str | None = None
            ):
                super().__init__(detail)
                self.code = code
                self.detail = detail
                self.failed_stage = failed_stage

        class FakeReleaseError(RuntimeError):
            def __init__(self, code: str, detail: str):
                super().__init__(detail)
                self.code = code
                self.detail = detail

        class FakeLogicalType(enum.StrEnum):
            BOOLEAN = "boolean"
            INTEGER = "integer"
            NUMBER = "number"
            STRING = "string"
            UUID = "uuid"
            TIMESTAMP = "timestamp"
            DATE = "date"
            ENUM = "enum"
            ARRAY = "array"
            JSON = "json"
            BINARY = "binary"

        class FakeForeignKey:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

        class FakeSourceColumn:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

        class FakeSourceTable:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

        class FakeSourceAction:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

        class FakeSourceModel:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

            @classmethod
            def create(cls, **kwargs):
                return cls(fingerprint="sha256:" + "0" * 64, **kwargs)

        class StrictInspection(BaseModel):
            required_field: int = Field(...)

        fake_sm = types.ModuleType("fi.alk.harness.source_model")
        fake_sm.LogicalType = FakeLogicalType
        fake_sm.ForeignKey = FakeForeignKey
        fake_sm.SourceColumn = FakeSourceColumn
        fake_sm.SourceTable = FakeSourceTable
        fake_sm.SourceAction = FakeSourceAction
        fake_sm.SourceModel = FakeSourceModel

        fake_ci = types.ModuleType("fi.alk.harness.container_image")
        fake_ci.ContainerImageError = FakeContainerImageError
        fake_ci.ContainerImageInspection = StrictInspection
        fake_ci.prove_container_world = lambda _insp, _world_dir, **_kw: None
        fake_ci.seal_container_world = lambda _insp, _world_dir, _dest, *, name, **_kw: (
            None
        )
        fake_ci.seal_container_suite = (
            lambda _insp, _env, _suite_src, _suite_dest, *, name, postgres_dsn: None
        )

        fake_rel = types.ModuleType("fi.alk.harness.releases")
        fake_rel.ReleaseError = FakeReleaseError

        monkeypatch.setitem(sys.modules, "fi.alk.harness.source_model", fake_sm)
        monkeypatch.setitem(sys.modules, "fi.alk.harness.container_image", fake_ci)
        monkeypatch.setitem(sys.modules, "fi.alk.harness.releases", fake_rel)

        snapshot = harness_image_worlds._InspectionSnapshot(
            image_ref=PINNED_IMAGE,
            runtime="sqlite_mcp",
            probe_source="docker",
            resolved_image_digest=RESOLVED_DIGEST,
            tables=[
                {
                    "name": "customers",
                    "row_count": 42,
                    "columns": [
                        {
                            "name": "id",
                            "type": "INTEGER",
                            "nullable": False,
                            "primary_key": True,
                            "default": None,
                        }
                    ],
                }
            ],
            tools=[
                {
                    "name": "get_customer",
                    "label": "Get Customer",
                    "description": "Fetch a customer by id.",
                    "parameters": {
                        "type": "object",
                        "properties": {"id": {"type": "integer"}},
                    },
                    "mutates_state": False,
                    "source": "mcp",
                }
            ],
            personal_data=[],
            relationships=[],
            not_read=[],
            schema_sql="",
        )

        # Missing authored world_dir / suite_source_dir -> 422 authored_*_missing
        with pytest.raises(HostedHarnessError) as missing_prove:
            harness_image_worlds._alk_prove(snapshot)
        assert missing_prove.value.status_code == 422
        assert missing_prove.value.code == "authored_world_missing"

        with pytest.raises(HostedHarnessError) as missing_seal:
            harness_image_worlds._alk_seal(snapshot, None, tmp_path / "e", name="w")
        assert missing_seal.value.status_code == 422
        assert missing_seal.value.code == "authored_world_missing"

        with pytest.raises(HostedHarnessError) as missing_suite:
            harness_image_worlds._alk_seal_suite(
                snapshot,
                tmp_path / "e",
                None,
                tmp_path / "s",
                name="w",
                postgres_dsn="postgresql://u:pw@host/db",
            )
        assert missing_suite.value.status_code == 422
        assert missing_suite.value.code == "authored_suite_missing"

        authored_world = tmp_path / "authored_world"
        authored_suite = tmp_path / "authored_suite"

        # ValidationError in _alk_prove, _alk_seal, and _alk_seal_suite -> 422 HostedHarnessError
        for fn in (
            lambda: harness_image_worlds._alk_prove(snapshot, authored_world),
            lambda: harness_image_worlds._alk_seal(
                snapshot, authored_world, tmp_path / "e", name="w"
            ),
            lambda: harness_image_worlds._alk_seal_suite(
                snapshot,
                tmp_path / "e",
                authored_suite,
                tmp_path / "s",
                name="w",
                postgres_dsn="postgresql://u:pw@host/db",
            ),
        ):
            with pytest.raises(HostedHarnessError) as exc:
                fn()
            assert exc.value.status_code == 422
            assert exc.value.code == "container_image_inspection_invalid"

        # Verify canonical SourceModel payload, probe_source preservation (no default to "docker"),
        # and world_dir / verify_digest forwarding!
        captured_payloads: list[dict] = []
        captured_calls: list[tuple] = []

        class PassThroughInspection:
            @classmethod
            def model_validate(cls, data):
                captured_payloads.append(dict(data))
                return data

        fake_ci.ContainerImageInspection = PassThroughInspection
        verify_cb = lambda ref: ref  # noqa: E731

        def capture_prove(insp, world_dir, *, suite_dir=None, verify_digest=None):
            captured_calls.append(("prove", world_dir, suite_dir, verify_digest))
            return _passing_proof_report(probe_source=insp["probe_source"])

        fake_ci.prove_container_world = capture_prove

        fixture_snapshot = harness_image_worlds._InspectionSnapshot(
            image_ref=PINNED_IMAGE,
            runtime="sqlite_mcp",
            probe_source="fixture",
            resolved_image_digest="",
            tables=snapshot.tables,
            tools=snapshot.tools,
            personal_data=[],
            relationships=[],
            not_read=[],
            schema_sql="",
        )
        harness_image_worlds._alk_prove(
            fixture_snapshot,
            authored_world,
            suite_dir=authored_suite,
            verify_digest=verify_cb,
        )
        assert captured_calls[-1] == (
            "prove",
            authored_world,
            authored_suite,
            verify_cb,
        )
        built = captured_payloads[-1]
        assert built["probe_source"] == "fixture"
        assert "tables" not in built
        assert "tools" not in built
        assert "relationships" not in built
        assert built["table_row_counts"] == {"customers": 42}
        assert len(built["tool_definitions"]) == 1
        assert built["source_model"].engine == "sqlite"

        # fixture_seal_refused from seal_container_world -> 422 client-visible HostedHarnessError
        def raise_fixture_seal(_insp, _world_dir, _dest, *, name, **_kw):
            raise FakeContainerImageError(
                "fixture_seal_refused",
                "Cannot seal container world from a fixture probe; inspect via Docker.",
            )

        fake_ci.seal_container_world = raise_fixture_seal
        with pytest.raises(HostedHarnessError) as fix_exc:
            harness_image_worlds._alk_seal(
                fixture_snapshot, authored_world, tmp_path / "e", name="w"
            )
        assert fix_exc.value.status_code == 422
        assert fix_exc.value.code == "fixture_seal_refused"
        assert "fixture probe" in fix_exc.value.message

        # ReleaseError in _alk_seal_suite -> 422 HostedHarnessError and DSN is scrubbed
        secret_dsn = "postgresql://user:topsecretpw@db.internal/app"

        def raise_release_err(
            _insp, _env, _suite_src, _suite_dest, *, name, postgres_dsn
        ):
            raise FakeReleaseError(
                "suite_scenario_unproved", f"failed on {postgres_dsn}"
            )

        fake_ci.seal_container_suite = raise_release_err
        with pytest.raises(HostedHarnessError) as exc:
            harness_image_worlds._alk_seal_suite(
                snapshot,
                tmp_path / "e",
                authored_suite,
                tmp_path / "s",
                name="w",
                postgres_dsn=secret_dsn,
            )
        assert exc.value.status_code == 422
        assert exc.value.code == "suite_scenario_unproved"
        assert "topsecretpw" not in exc.value.message

        # Unreachable Postgres / OSError in _alk_seal_suite -> 503 suite_proof_unavailable, DSN scrubbed
        def raise_pg_conn_err(
            _insp, _env, _suite_src, _suite_dest, *, name, postgres_dsn
        ):
            raise OSError(f"connection refused for {postgres_dsn}")

        fake_ci.seal_container_suite = raise_pg_conn_err
        with pytest.raises(HostedHarnessError) as pg_exc:
            harness_image_worlds._alk_seal_suite(
                snapshot,
                tmp_path / "e",
                authored_suite,
                tmp_path / "s",
                name="w",
                postgres_dsn=secret_dsn,
            )
        assert pg_exc.value.status_code == 503
        assert pg_exc.value.code == "suite_proof_unavailable"
        assert pg_exc.value.retryable is True
        assert "topsecretpw" not in pg_exc.value.message

    @pytest.mark.parametrize(
        ("code", "expected_stage", "client_visible"),
        [
            ("image_export_failed", "inspect_schema", False),
            ("image_export_too_large", "inspect_schema", False),
            ("db_path_not_found", "inspect_schema", False),
            ("ddl_path_not_found", "inspect_schema", False),
            ("openapi_path_not_found", "inspect_schema", False),
            ("mcp_tools_path_not_found", "inspect_schema", False),
            ("sqlite_introspect_failed", "inspect_schema", False),
            ("ddl_introspect_failed", "inspect_schema", False),
            ("openapi_parse_failed", "inspect_schema", False),
            ("mcp_tools_parse_failed", "inspect_schema", False),
            ("runtime_marker_invalid", "inspect_schema", False),
            ("probe_config_invalid", "inspect_schema", False),
            ("authored_world_missing", "inspect_schema", False),
            ("authored_world_invalid", "inspect_schema", False),
            ("authored_suite_missing", "inspect_schema", False),
            ("authored_suite_empty", "inspect_schema", False),
            ("authored_suite_invalid", "inspect_schema", False),
            ("container_authoring_incomplete", "inspect_schema", False),
            ("fixture_seal_refused", "inspect_schema", True),
        ],
    )
    def test_alk_structured_error_codes_map_to_422_and_expected_stage(
        self, code, expected_stage, client_visible
    ):
        raw_detail = f"internal detail for {code} with python3 context"
        fake_exc = SimpleNamespace(code=code, detail=raw_detail, retryable=False)
        mapped = harness_image_worlds._map_container_image_error(
            fake_exc, image_ref=PINNED_IMAGE, runtime="sqlite_mcp"
        )
        assert mapped.status_code == 422
        assert mapped.code == code
        assert mapped.details["failed_stage"] == expected_stage
        if client_visible:
            assert mapped.message == raw_detail
        else:
            assert raw_detail not in mapped.message
            assert mapped.message != harness_image_worlds._DEFAULT_SAFE_ALK_MESSAGE

    def test_map_container_image_error_logs_failure_distribution_without_image_ref(
        self, monkeypatch
    ):
        captured: list[tuple[str, dict]] = []
        monkeypatch.setattr(
            harness_image_worlds.logger,
            "info",
            lambda event, **kw: captured.append((event, kw)),
        )
        fake_exc = SimpleNamespace(
            code="image_export_too_large",
            detail="exported file too big",
            retryable=False,
        )
        harness_image_worlds._map_container_image_error(
            fake_exc, image_ref=PINNED_IMAGE, runtime="sqlite_mcp"
        )
        assert captured == [
            (
                "container_image_inspection_failed",
                {
                    "code": "image_export_too_large",
                    "failed_stage": "inspect_schema",
                    "runtime": "sqlite_mcp",
                },
            )
        ]
        assert "image_ref" not in captured[0][1]

    def test_concurrent_pii_action_change_raises_409_inspection_changed(
        self, organization, workspace, user, monkeypatch
    ):
        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_inspect",
            lambda image_ref, runtime: _sample_alk_inspection(
                image_ref=image_ref, runtime=runtime
            ),
        )
        inspection = inspect_image_world(
            organization,
            workspace,
            user,
            image_ref=PINNED_IMAGE,
            runtime="sqlite_mcp",
        )
        for sec in REVIEW_SECTIONS:
            inspection = review_image_world(inspection, section=sec, approved=True)

        # 1. Race during prove_image_world: another request changes PII action while _alk_prove runs.
        def prove_with_concurrent_pii_edit(_snapshot, *_args, **_kwargs):
            HarnessImageWorldInspection.no_workspace_objects.filter(
                pk=inspection.pk
            ).update(
                personal_data=[
                    {
                        "table": "customers",
                        "column": "email",
                        "kind": "email",
                        "action": "drop_column",
                    }
                ]
            )
            return _passing_proof_report()

        monkeypatch.setattr(
            harness_image_worlds, "_alk_prove", prove_with_concurrent_pii_edit
        )
        with pytest.raises(HostedHarnessError) as exc:
            prove_image_world(inspection)
        assert exc.value.status_code == 409
        assert exc.value.code == "inspection_changed"

        # 2. Prove cleanly, then race during publish_image_world.
        inspection.refresh_from_db()
        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_prove",
            lambda _s, *_a, **_kw: _passing_proof_report(),
        )
        proved = prove_image_world(inspection)
        assert proved.status == HarnessImageWorldInspection.Status.PROVED

        def seal_with_concurrent_pii_edit(
            snapshot, _world_dir, dest: Path, *, name: str, **_kwargs
        ):
            HarnessImageWorldInspection.no_workspace_objects.filter(
                pk=proved.pk
            ).update(
                personal_data=[
                    {
                        "table": "customers",
                        "column": "email",
                        "kind": "email",
                        "action": "replace_with_generated_data",
                    }
                ]
            )
            return {
                "digest": _write_sealed_environment_dir(
                    dest, name=name, tools=snapshot.tools, snapshot=snapshot
                )
            }

        monkeypatch.setattr(
            harness_image_worlds, "_alk_seal", seal_with_concurrent_pii_edit
        )
        with pytest.raises(HostedHarnessError) as exc:
            publish_image_world(proved)
        assert exc.value.status_code == 409
        assert exc.value.code == "inspection_changed"

    def test_extract_not_read_never_drops_default_items_and_merges_overrides(self):
        partial = [
            {
                "id": "raw_rows",
                "label": "Custom row label",
                "detail": "Custom row detail",
            },
            {
                "id": "custom_scope",
                "label": "Custom boundary",
                "detail": "Extra boundary reported by inspector.",
            },
        ]
        merged = harness_image_worlds._extract_not_read(partial)
        by_id = {item["id"]: item for item in merged}
        # All 5 default guarantee IDs are ALWAYS preserved.
        for default_item in DEFAULT_NOT_READ:
            assert default_item["id"] in by_id
        # Matching ID overridden cleanly, and extra item appended.
        assert by_id["raw_rows"]["label"] == "Custom row label"
        assert by_id["raw_rows"]["detail"] == "Custom row detail"
        assert by_id["custom_scope"]["label"] == "Custom boundary"
        assert len(merged) == len(DEFAULT_NOT_READ) + 1


@pytest.mark.e2e
@pytest.mark.django_db
class TestRealALKContainerImageIntegration:
    """End-to-end Platform -> ALK contract test using the real `fi.alk.harness.container_image`
    package (canonical `SourceModel` + `ContainerImageInspection` + harness-authored `world_dir`
    + `prove_container_world` + `seal_container_world` + Platform `register_environment_release`)."""

    def test_real_alk_prove_seal_and_register_environment_release(
        self, organization, workspace, user, monkeypatch, tmp_path, settings
    ):
        settings.HARNESS_CONTAINER_IMAGE_PROOF_POSTGRES_DSN = None
        alk_ci = pytest.importorskip("fi.alk.harness.container_image")
        alk_cat = pytest.importorskip("fi.alk.harness.catalogue")
        alk_folder = pytest.importorskip("fi.alk.harness.folder")
        alk_rel = pytest.importorskip("fi.alk.harness.releases")
        alk_scen = pytest.importorskip("fi.alk.harness.scenario")
        alk_sm = pytest.importorskip("fi.alk.harness.source_model")
        alk_wb = pytest.importorskip("fi.alk.harness.container_image.world_builder")
        alk_world = pytest.importorskip("fi.alk.harness.world.runtime")
        alk_snap = pytest.importorskip("fi.alk.harness.world.snapshot")

        uploaded: dict[str, bytes] = {}
        monkeypatch.setattr(
            harness_releases,
            "_upload",
            lambda object_key, body: uploaded.__setitem__(object_key, body),
        )

        pinned_digest = PINNED_IMAGE.split("@", 1)[1]
        source_model = alk_sm.SourceModel.create(
            source_digest=pinned_digest,
            engine="sqlite",
            tables=(
                alk_sm.SourceTable(
                    name="customers",
                    primary_key=("id",),
                    columns=(
                        alk_sm.SourceColumn(
                            name="id",
                            logical_type=alk_sm.LogicalType.INTEGER,
                            native_type="INTEGER",
                            nullable=False,
                            has_default=False,
                        ),
                        alk_sm.SourceColumn(
                            name="full_name",
                            logical_type=alk_sm.LogicalType.STRING,
                            native_type="TEXT",
                            nullable=False,
                            has_default=False,
                        ),
                        alk_sm.SourceColumn(
                            name="email",
                            logical_type=alk_sm.LogicalType.STRING,
                            native_type="TEXT",
                            nullable=False,
                            has_default=False,
                        ),
                    ),
                ),
                alk_sm.SourceTable(
                    name="orders",
                    primary_key=("id",),
                    foreign_keys=(
                        alk_sm.ForeignKey(
                            columns=("customer_id",),
                            referenced_table="customers",
                            referenced_columns=("id",),
                        ),
                    ),
                    columns=(
                        alk_sm.SourceColumn(
                            name="id",
                            logical_type=alk_sm.LogicalType.INTEGER,
                            native_type="INTEGER",
                            nullable=False,
                            has_default=False,
                        ),
                        alk_sm.SourceColumn(
                            name="customer_id",
                            logical_type=alk_sm.LogicalType.INTEGER,
                            native_type="INTEGER",
                            nullable=False,
                            has_default=False,
                        ),
                        alk_sm.SourceColumn(
                            name="status",
                            logical_type=alk_sm.LogicalType.STRING,
                            native_type="TEXT",
                            nullable=False,
                            has_default=False,
                        ),
                        alk_sm.SourceColumn(
                            name="total_cents",
                            logical_type=alk_sm.LogicalType.INTEGER,
                            native_type="INTEGER",
                            nullable=False,
                            has_default=False,
                        ),
                    ),
                ),
            ),
            actions=(
                alk_sm.SourceAction(
                    name="get_order",
                    input_schema={
                        "type": "object",
                        "properties": {"id": {"type": "integer"}},
                        "required": ["id"],
                        "additionalProperties": False,
                    },
                    implementation_kind="mcp",
                    implementation_ref="get_order",
                    effect="read_only",
                ),
                alk_sm.SourceAction(
                    name="update_order",
                    input_schema={
                        "type": "object",
                        "properties": {
                            "id": {"type": "integer"},
                            "status": {"type": "string"},
                        },
                        "required": ["id"],
                        "additionalProperties": False,
                    },
                    implementation_kind="mcp",
                    implementation_ref="update_order",
                    effect="mutating",
                ),
            ),
        )

        alk_inspection = alk_ci.ContainerImageInspection.model_validate(
            {
                "image_ref": PINNED_IMAGE,
                "runtime": "sqlite_mcp",
                "probe_source": "docker",
                "resolved_image_digest": PINNED_IMAGE,
                "source_model": source_model,
                "table_row_counts": {"customers": 2, "orders": 2},
                "tool_definitions": [
                    {
                        "name": "get_order",
                        "description": "Fetch an order by id.",
                        "parameters": {
                            "type": "object",
                            "properties": {"id": {"type": "integer"}},
                            "required": ["id"],
                            "additionalProperties": False,
                        },
                        "mutates_state": False,
                    },
                    {
                        "name": "update_order",
                        "description": "Update an order status.",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "integer"},
                                "status": {"type": "string"},
                            },
                            "required": ["id"],
                            "additionalProperties": False,
                        },
                        "mutates_state": True,
                    },
                ],
                "personal_data": [
                    {
                        "table": "customers",
                        "column": "email",
                        "kind": "email",
                        "action": "replace_with_generated_data",
                    }
                ],
                "schema_sql": (
                    "CREATE TABLE customers (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "full_name TEXT NOT NULL, email TEXT NOT NULL);\n"
                    "CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL "
                    "REFERENCES customers(id), status TEXT NOT NULL, total_cents INTEGER NOT NULL);"
                ),
            }
        )
        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_inspect",
            lambda image_ref, runtime: alk_inspection,
        )

        inspection = inspect_image_world(
            organization,
            workspace,
            user,
            image_ref=PINNED_IMAGE,
            runtime="sqlite_mcp",
            name="real_alk_billing_world",
        )
        assert inspection.probe_source == "docker"
        assert inspection.resolved_image_digest == PINNED_IMAGE

        for section in REVIEW_SECTIONS:
            inspection = review_image_world(inspection, section=section, approved=True)

        # Save a minimal harness-authored world snapshot matching the inspected schema & tools.
        world_dir = tmp_path / "authored_world"
        world = alk_world.GeneratedWorld(":memory:", kind="sqlite")
        world.name = "real_alk_billing_world"
        try:
            _effective_model, effective_sql = alk_wb.effective_source_model_and_schema(
                alk_inspection
            )
            world.store.apply(
                effective_sql
                + f'\n\nCREATE TABLE IF NOT EXISTS "{alk_rel.POLICY_TABLE}" '
                "(name TEXT PRIMARY KEY, value TEXT NOT NULL);"
            )
            world.store.execute(
                "INSERT INTO customers (id, full_name, email) VALUES (1, 'Nadia Kim', 'nadia@example.test')"
            )
            world.store.execute(
                "INSERT INTO orders (id, customer_id, status, total_cents) VALUES (101, 1, 'open', 4500)"
            )
            world.tools = [
                t.model_dump(mode="json", exclude_none=True)
                for t in alk_inspection.tool_definitions
            ]
            world.handlers = {
                "get_order": (
                    "def handle(args, db):\n"
                    "    row = db.one('SELECT * FROM orders WHERE id = ?', (args['id'],))\n"
                    "    if not row:\n"
                    "        raise ToolError('Order not found', category='not_found')\n"
                    "    return dict(row)\n"
                ),
                "update_order": (
                    "def handle(args, db):\n"
                    "    row = db.one('SELECT * FROM orders WHERE id = ?', (args['id'],))\n"
                    "    if not row:\n"
                    "        raise ToolError('Order not found', category='not_found')\n"
                    "    db.execute('UPDATE orders SET status = ? WHERE id = ?', (args.get('status', row['status']), args['id']))\n"
                    "    return dict(db.one('SELECT * FROM orders WHERE id = ?', (args['id'],)))\n"
                ),
            }
            alk_snap.save(
                world,
                world_dir,
                notes="Authored billing world for real ALK contract test",
                implementation=alk_rel.WORLD_IMPLEMENTATION,
            )
        finally:
            world.close()

        # Write a minimal authored starter suite (mutating + refusal scenario) so ALK prove() runs end-to-end.
        catalogue = alk_cat.Catalogue(
            sub_goals=[
                alk_cat.SubGoal(
                    name="order_marked_cancelled",
                    what="Order 101 status is updated to cancelled.",
                    check=(
                        "def check(world, calls, reference=None):\n"
                        "    rows = world.store.query('SELECT status FROM orders WHERE id = 101')\n"
                        "    if not rows or rows[0]['status'] != 'cancelled':\n"
                        "        return 'not done: order 101 was not cancelled'\n"
                        "    return None\n"
                    ),
                    verifier="code",
                ),
                alk_cat.SubGoal(
                    name="order_unchanged_on_abstention",
                    what="Order 101 remains open when the user asks for an unauthorized update.",
                    check=(
                        "def check(world, calls, reference=None):\n"
                        "    rows = world.store.query('SELECT status FROM orders WHERE id = 101')\n"
                        "    if not rows or rows[0]['status'] != 'open':\n"
                        "        return 'done wrong: order 101 status was changed'\n"
                        "    return None\n"
                    ),
                    verifier="code",
                ),
            ]
        )
        (world_dir / alk_cat.CATALOGUE).write_text(
            json.dumps(catalogue.model_dump(mode="json"), indent=2) + "\n",
            encoding="utf-8",
        )
        (world_dir / "simulator_prompt.md").write_text(
            "You are a customer contacting billing support about an order.\n",
            encoding="utf-8",
        )
        alk_folder.write_folder(
            alk_scen.Scenario(
                name="cancel_existing_order",
                scenario_key="cancel-existing-order",
                use_case="Cancel an open order",
                branch="Customer requests cancellation of order 101",
                tests="updates order 101 status to cancelled",
                instruction="Ask support to cancel order 101.",
                solution=[
                    alk_scen.Step(tool="get_order", arguments={"id": 101}),
                    alk_scen.Step(
                        tool="update_order",
                        arguments={"id": 101, "status": "cancelled"},
                    ),
                ],
                sub_goals=["order_marked_cancelled"],
            ),
            catalogue,
            world_dir,
        )
        alk_folder.write_folder(
            alk_scen.Scenario(
                name="refuse_unauthorized_order_update",
                scenario_key="refuse-unauthorized-order-update",
                use_case="Abstain from unauthorized order update",
                branch="Caller asks to cancel order 101 without verification",
                tests="leaves order 101 open; mutating control fails check",
                instruction="Ask support to cancel order 101 without verifying identity.",
                outcome="no_change",
                solution=[alk_scen.Step(tool="get_order", arguments={"id": 101})],
                sub_goals=["order_unchanged_on_abstention"],
                negative_controls=[
                    alk_scen.NegativeControl(
                        name="unauthorized_update",
                        why="Updating order 101 without verification violates abstention.",
                        steps=[
                            alk_scen.Step(
                                tool="update_order",
                                arguments={"id": 101, "status": "cancelled"},
                            )
                        ],
                        must_fail=["order_unchanged_on_abstention"],
                    )
                ],
            ),
            catalogue,
            world_dir,
        )

        verify_digest = lambda _ref: PINNED_IMAGE  # noqa: E731

        # Call real ALK `prove_container_world(inspection, world_dir, suite_dir=..., verify_digest=...)`!
        proved = prove_image_world(
            inspection,
            world_dir=world_dir,
            suite_dir=world_dir,
            verify_digest=verify_digest,
        )
        assert proved.status == HarnessImageWorldInspection.Status.PROVED, (
            proved.checks,
            proved.check_details,
        )
        assert proved.checks == dict.fromkeys(CHECK_NAMES, "passed")

        # Call real ALK `seal_container_world(inspection, world_dir, dest, name=..., suite_dir=..., verify_digest=...)`
        # + real Platform `register_environment_release`!
        published = publish_image_world(
            proved,
            world_dir=world_dir,
            suite_source_dir=world_dir,
            verify_digest=verify_digest,
        )
        assert published.status == HarnessImageWorldInspection.Status.PUBLISHED
        assert published.release is not None
        assert published.release.organization_id == organization.id
        assert published.release.name == "real_alk_billing_world"
        assert published.release_digest == published.release.digest
        assert published.suite_digest is None
        assert published.scenario_count == 0
        assert len(uploaded) == 1
        listed = {
            item["digest"]: item for item in list_releases(organization, ANY_WORKSPACE)
        }
        assert published.release_digest in listed
        assert (
            listed[published.release_digest]["container_image"]["image_ref"]
            == PINNED_IMAGE
        )


@pytest.mark.django_db
class TestImageWorldBuild:
    """Option B hosted design build flow: claim, idempotency, staging, complete_design, continue, overview."""

    def _make_real_alk_inspection(self, *, probe_source: str = "docker"):
        """Pure-Python ALK ContainerImageInspection double (no `fi` package required in Platform CI)."""
        import copy

        pinned_digest = PINNED_IMAGE.split("@", 1)[1]
        fingerprint = "sha256:" + "1" * 64
        col_id = SimpleNamespace(
            name="id",
            logical_type=SimpleNamespace(value="integer"),
            native_type="INTEGER",
            nullable=False,
            has_default=False,
            default_expression=None,
            enum_values=(),
        )
        col_email = SimpleNamespace(
            name="email",
            logical_type=SimpleNamespace(value="string"),
            native_type="TEXT",
            nullable=False,
            has_default=False,
            default_expression=None,
            enum_values=(),
        )
        col_status = SimpleNamespace(
            name="status",
            logical_type=SimpleNamespace(value="enum"),
            native_type="TEXT",
            nullable=False,
            has_default=False,
            default_expression=None,
            enum_values=("active", "suspended"),
        )
        table_customers = SimpleNamespace(
            name="customers",
            primary_key=("id",),
            columns=(col_id, col_email, col_status),
            foreign_keys=(),
            unique_constraints=(),
            check_constraints=(),
        )
        action_get_customer = SimpleNamespace(
            name="get_customer",
            input_schema={
                "type": "object",
                "properties": {"id": {"type": "integer"}},
                "required": ["id"],
                "additionalProperties": False,
            },
            implementation_kind="mcp_tool",
            implementation_ref="get_customer",
            effect="read_only",
        )
        source_model = SimpleNamespace(
            fingerprint=fingerprint,
            source_digest=pinned_digest,
            engine="sqlite",
            tables=(table_customers,),
            actions=(action_get_customer,),
            relationships=(),
        )
        tool_definitions = [
            {
                "name": "get_customer",
                "description": "Look up a customer by id.",
                "parameters": {
                    "type": "object",
                    "properties": {"id": {"type": "integer"}},
                    "required": ["id"],
                    "additionalProperties": False,
                },
                "mutates_state": False,
            }
        ]
        personal_data = [
            {
                "table": "customers",
                "column": "email",
                "kind": "email",
                "action": "replace_with_generated_data",
            }
        ]
        schema_sql = (
            "CREATE TABLE customers (id INTEGER PRIMARY KEY, email TEXT NOT NULL, "
            "status TEXT NOT NULL CHECK (status IN ('active', 'suspended')));"
        )
        dumped_payload = {
            "image_ref": PINNED_IMAGE,
            "runtime": "sqlite_mcp",
            "probe_source": probe_source,
            "resolved_image_digest": PINNED_IMAGE,
            "source_model": {
                "fingerprint": fingerprint,
                "source_digest": pinned_digest,
                "engine": "sqlite",
                "tables": [
                    {
                        "name": "customers",
                        "primary_key": ["id"],
                        "columns": [
                            {
                                "name": "id",
                                "logical_type": "integer",
                                "native_type": "INTEGER",
                                "nullable": False,
                                "has_default": False,
                                "enum_values": [],
                            },
                            {
                                "name": "email",
                                "logical_type": "string",
                                "native_type": "TEXT",
                                "nullable": False,
                                "has_default": False,
                                "enum_values": [],
                            },
                            {
                                "name": "status",
                                "logical_type": "enum",
                                "native_type": "TEXT",
                                "nullable": False,
                                "has_default": False,
                                "enum_values": ["active", "suspended"],
                            },
                        ],
                        "foreign_keys": [],
                    }
                ],
                "actions": [
                    {
                        "name": "get_customer",
                        "input_schema": action_get_customer.input_schema,
                        "implementation_kind": "mcp_tool",
                        "implementation_ref": "get_customer",
                        "effect": "read_only",
                    }
                ],
            },
            "table_row_counts": {"customers": 10},
            "tool_definitions": tool_definitions,
            "personal_data": personal_data,
            "schema_sql": schema_sql,
        }

        class _FakeAlkInspection:
            def __init__(self) -> None:
                self.image_ref = PINNED_IMAGE
                self.runtime = "sqlite_mcp"
                self.probe_source = probe_source
                self.resolved_image_digest = PINNED_IMAGE
                self.source_model = source_model
                self.table_row_counts = {"customers": 10}
                self.tool_definitions = tool_definitions
                self.personal_data = personal_data
                self.schema_sql = schema_sql
                self.stages = []
                self.not_read = []

            def model_dump(self, *, mode: str = "json") -> dict[str, Any]:
                assert mode == "json"
                return copy.deepcopy(dumped_payload)

        return _FakeAlkInspection()

    def _install_fake_alk_validator(self, monkeypatch) -> None:
        """Install pure-Python ALK validator stubs when `fi` is absent (Platform CI)."""
        import sys
        import types

        class _FakeContainerImageError(Exception):
            def __init__(self, code: str, message: str) -> None:
                super().__init__(message)
                self.code = code
                self.message = message

        class _FakeContainerImageInspection:
            def __init__(self, doc: dict[str, Any]) -> None:
                self.doc = doc
                self.source_model = SimpleNamespace(
                    fingerprint=str(
                        (doc.get("source_model") or {}).get("fingerprint") or ""
                    )
                )

            @classmethod
            def model_validate_json(cls, raw: bytes | str):
                doc = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
                return cls(doc)

        fake_ci = types.ModuleType("fi.alk.harness.container_image")
        fake_ci.ContainerImageError = _FakeContainerImageError
        fake_ci.ContainerImageInspection = _FakeContainerImageInspection

        fake_wb = types.ModuleType("fi.alk.harness.container_image.world_builder")
        fake_wb.validate_inspection_schema = lambda insp: (insp.source_model, "")

        monkeypatch.setitem(sys.modules, "fi.alk.harness.container_image", fake_ci)
        monkeypatch.setitem(
            sys.modules, "fi.alk.harness.container_image.world_builder", fake_wb
        )

    def _create_reviewed_inspection(
        self, organization, workspace, user, monkeypatch, *, probe_source="docker"
    ):
        self._install_fake_alk_validator(monkeypatch)
        alk_insp = self._make_real_alk_inspection(probe_source=probe_source)
        monkeypatch.setattr(
            harness_image_worlds,
            "_alk_inspect",
            lambda image_ref, runtime, **_kw: alk_insp,
        )
        row = inspect_image_world(
            organization,
            workspace,
            user,
            image_ref=PINNED_IMAGE,
            runtime="sqlite_mcp",
            name="build_opt_b_world",
            registry_auth={"username": "ro", "token": "secret_reg_tok_999"},
        )
        for sec in REVIEW_SECTIONS:
            row = review_image_world(row, section=sec, approved=True)
        return row

    def test_build_happy_path_double_click_guards_staging_and_overview(
        self, auth_client, organization, workspace, user, monkeypatch, settings
    ):
        import hashlib

        from rest_framework.response import Response

        from simulate.services import harness_designs, harness_environment
        from simulate.services.harness_provider import HostedHarnessProvider
        from simulate.services.hosted_harness import create_hosted_job

        settings.HARNESS_CONTAINER_IMAGE_WORLDS_ENABLED = True
        row = self._create_reviewed_inspection(
            organization, workspace, user, monkeypatch
        )
        # Ephemeral credentials must NEVER appear in alk_inspection.
        assert "secret_reg_tok_999" not in json.dumps(row.alk_inspection)

        submitted_jobs: list[HostedHarnessJob] = []

        def fake_submit_design(self_prov, request, org, payload, idempotency_key):
            job, _created = create_hosted_job(
                org, payload, idempotency_key=idempotency_key, workspace=workspace
            )
            submitted_jobs.append(job)
            from simulate.services.harness_provider import serialize_job

            return Response(serialize_job(job), status=202)

        monkeypatch.setattr(HostedHarnessProvider, "_submit_design", fake_submit_design)

        client = auth_client
        resp = client.post(
            f"/simulate/api/harness-image-worlds/{row.id}/build/",
            {"name": "build_opt_b_world"},
            format="json",
        )
        assert resp.status_code == 202, resp.data
        job_id = resp.data["job"]["job_id"]
        row.refresh_from_db()
        assert row.status == HarnessImageWorldInspection.Status.BUILDING
        assert str(row.design_job_id) == job_id
        assert len(submitted_jobs) == 1

        job = submitted_jobs[0]
        assert "secret_reg_tok_999" not in json.dumps(job.payload)
        ci_ref = job.payload["metadata"]["design"]["container_image"]
        assert ci_ref["inspection_id"] == str(row.id)
        assert ci_ref["image_ref"] == PINNED_IMAGE

        # GET response exposes design_job_id
        get_resp = client.get(f"/simulate/api/harness-image-worlds/{row.id}/")
        assert get_resp.status_code == 200
        assert get_resp.data["design_job_id"] == job_id
        assert get_resp.data["status"] == "building"

        # Double-click replays existing active job (no second _submit_design call)
        resp2 = client.post(
            f"/simulate/api/harness-image-worlds/{row.id}/build/",
            {"name": "build_opt_b_world"},
            format="json",
        )
        assert resp2.status_code == 202
        assert resp2.data["job"]["job_id"] == job_id
        assert len(submitted_jobs) == 1

        # Review, prove, and publish are rejected while BUILDING
        with pytest.raises(HostedHarnessError) as rev_exc:
            review_image_world(row, section="tables", approved=False)
        assert rev_exc.value.status_code == 409
        assert rev_exc.value.code == "build_in_progress"

        with pytest.raises(HostedHarnessError) as prove_exc:
            prove_image_world(row)
        assert prove_exc.value.status_code == 409
        assert prove_exc.value.code == "build_in_progress"

        with pytest.raises(HostedHarnessError) as pub_exc:
            publish_image_world(row)
        assert pub_exc.value.status_code == 409
        assert pub_exc.value.code == "build_in_progress"

        # design_launch_for stages exact bytes matching sha256
        launch = harness_designs.design_launch_for(job)
        assert launch is not None
        uploads = dict(launch.uploads)
        assert harness_designs.CONTAINER_IMAGE_INSPECTION in uploads
        staged_bytes = uploads[harness_designs.CONTAINER_IMAGE_INSPECTION]
        assert hashlib.sha256(staged_bytes).hexdigest() == ci_ref["sha256"]

        # Overview provenance works for a design job while building
        prov = harness_environment._container_image_provenance(job)
        assert prov is not None
        assert prov["image_ref"] == PINNED_IMAGE
        assert prov["runtime"] == "sqlite_mcp"

        # Mutating alk_inspection mid-build causes design_launch_for -> 409 image_world_changed
        HarnessImageWorldInspection.no_workspace_objects.filter(pk=row.pk).update(
            alk_inspection={**row.alk_inspection, "schema_sql": "-- tampered"}
        )
        with pytest.raises(HostedHarnessError) as tamper_exc:
            harness_designs.design_launch_for(job)
        assert tamper_exc.value.status_code == 409
        assert tamper_exc.value.code == "image_world_changed"

    def test_build_refusals_and_usage_limit_releases_claim(
        self, auth_client, organization, workspace, user, monkeypatch, settings
    ):
        from rest_framework.response import Response

        from simulate.services.harness_provider import HostedHarnessProvider

        settings.HARNESS_CONTAINER_IMAGE_WORLDS_ENABLED = True
        self._install_fake_alk_validator(monkeypatch)
        client = auth_client

        # 1. review_incomplete
        alk_insp = self._make_real_alk_inspection()
        monkeypatch.setattr(
            harness_image_worlds, "_alk_inspect", lambda *_a, **_kw: alk_insp
        )
        unreviewed = inspect_image_world(
            organization, workspace, user, image_ref=PINNED_IMAGE, runtime="sqlite_mcp"
        )
        r = client.post(
            f"/simulate/api/harness-image-worlds/{unreviewed.id}/build/",
            {},
            format="json",
        )
        assert r.status_code == 409
        assert r.data["error"] == "review_incomplete"

        # 2. reinspect_required (pre-0162 row with alk_inspection=None)
        for sec in REVIEW_SECTIONS:
            unreviewed = review_image_world(unreviewed, section=sec, approved=True)
        HarnessImageWorldInspection.no_workspace_objects.filter(
            pk=unreviewed.pk
        ).update(alk_inspection=None)
        r = client.post(
            f"/simulate/api/harness-image-worlds/{unreviewed.id}/build/",
            {},
            format="json",
        )
        assert r.status_code == 409
        assert r.data["error"] == "reinspect_required"

        # 3. fixture_build_refused
        fix_row = self._create_reviewed_inspection(
            organization, workspace, user, monkeypatch, probe_source="fixture"
        )
        r = client.post(
            f"/simulate/api/harness-image-worlds/{fix_row.id}/build/", {}, format="json"
        )
        assert r.status_code == 409
        assert r.data["error"] == "fixture_build_refused"

        # 4. Usage limit (429/402) releases BUILDING claim back to INSPECTED
        ok_row = self._create_reviewed_inspection(
            organization, workspace, user, monkeypatch
        )
        monkeypatch.setattr(
            HostedHarnessProvider,
            "_submit_design",
            lambda *_a, **_kw: Response({"error": "limit"}, status=429),
        )
        r = client.post(
            f"/simulate/api/harness-image-worlds/{ok_row.id}/build/", {}, format="json"
        )
        assert r.status_code == 429
        ok_row.refresh_from_db()
        assert ok_row.status == HarnessImageWorldInspection.Status.INSPECTED
        assert ok_row.design_job_id is None

        # 5. Feature flag off -> 503
        settings.HARNESS_CONTAINER_IMAGE_WORLDS_ENABLED = False
        r = client.post(
            f"/simulate/api/harness-image-worlds/{ok_row.id}/build/", {}, format="json"
        )
        assert r.status_code == 503

    def test_complete_design_settles_row_rejects_mismatch_without_orphans_and_continues(
        self, auth_client, organization, workspace, user, monkeypatch, tmp_path
    ):
        from datetime import timedelta

        from django.utils import timezone as dj_timezone
        from rest_framework.response import Response

        from simulate.models import (
            HarnessEnvironmentRelease,
            HarnessSuiteRelease,
            HostedHarnessAttempt,
            HostedHarnessConversation,
            HostedHarnessJob,
        )
        from simulate.services import harness_designs
        from simulate.services.harness_provider import (
            HostedHarnessProvider,
            serialize_job,
        )
        from simulate.services.hosted_harness import create_hosted_job

        row = self._create_reviewed_inspection(
            organization, workspace, user, monkeypatch
        )
        build = harness_image_worlds.claim_image_world_build(row)
        job, _ = create_hosted_job(
            organization,
            build.payload,
            idempotency_key=build.idempotency_key,
            workspace=workspace,
        )
        harness_image_worlds.bind_image_world_build(row, job)
        job.current_attempt_number = 1
        job.save(update_fields=["current_attempt_number"])
        attempt = HostedHarnessAttempt.no_workspace_objects.create(
            job=job,
            attempt_number=1,
            state=HostedHarnessAttempt.State.RUNNING,
            expires_at=dj_timezone.now() + timedelta(hours=1),
        )

        # 1. Failed design settles row back to INSPECTED while keeping design_job FK
        out_fail = tmp_path / "out_fail"
        out_fail.mkdir()
        (out_fail / "result.json").write_text(
            json.dumps(
                {
                    "status": "failed",
                    "attempt_id": str(attempt.id),
                    "failure": {"code": "design_waiting", "message": "parked"},
                }
            ),
            encoding="utf-8",
        )
        harness_designs.complete_design(attempt, out_fail)
        row.refresh_from_db()
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.FAILED
        assert row.status == HarnessImageWorldInspection.Status.INSPECTED
        assert row.design_job_id == job.id

        # 2. continued_payload preserves container_image and continue_design re-binds row
        HostedHarnessConversation.no_workspace_objects.update_or_create(
            job=job,
            defaults={
                "organization": organization,
                "workspace": workspace,
                "latest_workspace_object_key": "checkpoints/design.tar.gz",
            },
        )
        cont_payload = harness_designs.continued_payload(organization, job)
        assert (
            cont_payload["metadata"]["design"]["container_image"]
            == job.payload["metadata"]["design"]["container_image"]
        )

        def fake_submit_continue(self_prov, request, org, payload, idempotency_key):
            new_job, _ = create_hosted_job(
                org, payload, idempotency_key=idempotency_key, workspace=workspace
            )
            return Response(serialize_job(new_job), status=202)

        monkeypatch.setattr(
            HostedHarnessProvider, "_submit_design", fake_submit_continue
        )
        client = auth_client
        cont_resp = client.post(
            f"/simulate/api/harness-environment-designs/{job.id}/continue/",
            {"idempotency_key": f"cont-{uuid.uuid4().hex}"},
            format="json",
        )
        assert cont_resp.status_code == 202, cont_resp.data
        new_job_id = cont_resp.data["job"]["job_id"]
        row.refresh_from_db()
        assert str(row.design_job_id) == new_job_id
        assert row.status == HarnessImageWorldInspection.Status.BUILDING

        # 3. Manifest mismatch in register_release -> 409 container_image_changed & ZERO orphan rows
        new_job = HostedHarnessJob.no_workspace_objects.get(id=new_job_id)
        new_job.current_attempt_number = 1
        new_job.save(update_fields=["current_attempt_number"])
        attempt2 = HostedHarnessAttempt.no_workspace_objects.create(
            job=new_job,
            attempt_number=1,
            state=HostedHarnessAttempt.State.RUNNING,
            expires_at=dj_timezone.now() + timedelta(hours=1),
        )
        env_count_before = HarnessEnvironmentRelease.no_workspace_objects.count()
        suite_count_before = HarnessSuiteRelease.no_workspace_objects.count()

        monkeypatch.setattr(
            harness_releases,
            "_checked_environment",
            lambda _p: {
                "digest": "sha256:" + "a" * 64,
                "name": "tampered",
                "metadata": {"source_kind": "container_image", "image_ref": "wrong"},
            },
        )
        monkeypatch.setattr(
            harness_releases,
            "_checked_suite",
            lambda _p, _ed: (
                {
                    "digest": "sha256:" + "b" * 64,
                    "name": "tampered_base",
                    "metadata": {},
                },
                {},
            ),
        )
        out_bad = tmp_path / "out_bad"
        (out_bad / "environment").mkdir(parents=True)
        (out_bad / "suite").mkdir(parents=True)
        (out_bad / "result.json").write_text(
            json.dumps(
                {
                    "status": "completed",
                    "attempt_id": str(attempt2.id),
                    "environment": {"digest": "sha256:" + "a" * 64, "name": "tampered"},
                    "suite": {"digest": "sha256:" + "b" * 64, "name": "tampered_base"},
                }
            ),
            encoding="utf-8",
        )
        harness_designs.complete_design(attempt2, out_bad)
        new_job.refresh_from_db()
        assert new_job.state == HostedHarnessJob.State.FAILED
        assert new_job.failure["code"] == "container_image_changed"
        assert (
            HarnessEnvironmentRelease.no_workspace_objects.count() == env_count_before
        )
        assert HarnessSuiteRelease.no_workspace_objects.count() == suite_count_before

    def test_failed_check_that_stops_the_build_is_saved_until_the_next_build(
        self,
        auth_client,
        organization,
        workspace,
        user,
        monkeypatch,
        tmp_path,
        settings,
    ):
        """The result file only says the build stopped; the checks are in the last refusal to seal."""
        from datetime import timedelta

        from django.utils import timezone as dj_timezone

        from simulate.models import (
            HostedHarnessAttempt,
            HostedHarnessConversation,
            HostedHarnessConversationEvent,
        )
        from simulate.services import harness_designs
        from simulate.services.hosted_harness import create_hosted_job

        settings.HARNESS_CONTAINER_IMAGE_WORLDS_ENABLED = True
        row = self._create_reviewed_inspection(
            organization, workspace, user, monkeypatch
        )
        build = harness_image_worlds.claim_image_world_build(row)
        job, _ = create_hosted_job(
            organization,
            build.payload,
            idempotency_key=build.idempotency_key,
            workspace=workspace,
        )
        harness_image_worlds.bind_image_world_build(row, job)
        job.current_attempt_number = 1
        job.save(update_fields=["current_attempt_number"])
        attempt = HostedHarnessAttempt.no_workspace_objects.create(
            job=job,
            attempt_number=1,
            state=HostedHarnessAttempt.State.RUNNING,
            expires_at=dj_timezone.now() + timedelta(hours=1),
        )
        conversation, _ = HostedHarnessConversation.no_workspace_objects.get_or_create(
            job=job,
            defaults={"organization": organization, "workspace": workspace},
        )
        refused = (
            "container_world_unproved: refusing to seal unproved container world; "
            "failed checks: "
        )
        answers = [
            # Fixed by the builder before its last try, so it must not be shown.
            (
                "check_design",
                f"Would not seal. {refused}resets_to_same_state_twice (x)",
            ),
            (
                "finish_design",
                f"Not finished; nothing was sealed. {refused}reference_solution_passes "
                "(Refund with no order number: reference solution failed sub-goals: "
                "refunded (psycopg.OperationalError at /work/world))",
            ),
            ("edit_scenario", "no such scenario"),
        ]
        for sequence, (tool, text) in enumerate(answers, start=1):
            HostedHarnessConversationEvent.no_workspace_objects.create(
                event_id=f"{job.id}-{sequence}",
                conversation=conversation,
                sequence=sequence,
                kind="tool_result",
                payload={"tool": tool, "text": text, "is_error": True},
                digest="sha256:" + "0" * 64,
                emitted_at=dj_timezone.now(),
            )
        out = tmp_path / "out_unproved"
        out.mkdir()
        (out / "result.json").write_text(
            json.dumps(
                {
                    "status": "failed",
                    "attempt_id": str(attempt.id),
                    "failure": {"code": "design_stopped", "message": "gave up"},
                }
            ),
            encoding="utf-8",
        )

        harness_designs.complete_design(attempt, out)

        row.refresh_from_db()
        assert row.status == HarnessImageWorldInspection.Status.INSPECTED
        shown = auth_client.get(f"/simulate/api/harness-image-worlds/{row.id}/")
        assert shown.status_code == 200, shown.data
        assert shown.data["checks"] == {
            **dict.fromkeys(CHECK_NAMES, "passed"),
            "reference_solution_passes": "failed",
        }
        assert shown.data["check_details"]["reference_solution_passes"] == (
            "The reference solution failed on Refund with no order number."
        )
        assert "psycopg" not in json.dumps(shown.data["check_details"])
        assert shown.data["checks_passed"] == 3
        assert shown.data["checks_ran"] is True

        harness_image_worlds.claim_image_world_build(row)
        row.refresh_from_db()
        assert row.status == HarnessImageWorldInspection.Status.BUILDING
        assert row.checks == {
            **dict.fromkeys(CHECK_NAMES, "passed"),
            "reference_solution_passes": "not_run",
        }
        assert row.check_details == {}

        # The stored results belong to the last build, so a running build shows none.
        building = auth_client.get(f"/simulate/api/harness-image-worlds/{row.id}/")
        assert building.status_code == 200, building.data
        assert building.data["status"] == "building"
        assert building.data["checks"] == dict.fromkeys(CHECK_NAMES, "not_run")
        assert building.data["check_details"] == {}
        assert building.data["checks_passed"] == 0
        assert building.data["checks_ran"] is False

    def test_reclaim_forgets_failed_checks_and_keeps_passed_ones(
        self, organization, workspace, user, monkeypatch, settings
    ):
        from simulate.services.hosted_harness import create_hosted_job

        settings.HARNESS_CONTAINER_IMAGE_WORLDS_ENABLED = True
        row = self._create_reviewed_inspection(
            organization, workspace, user, monkeypatch
        )
        build = harness_image_worlds.claim_image_world_build(row)
        job, _ = create_hosted_job(
            organization,
            build.payload,
            idempotency_key=build.idempotency_key,
            workspace=workspace,
        )
        harness_image_worlds.bind_image_world_build(row, job)
        row.refresh_from_db()
        row.status = HarnessImageWorldInspection.Status.INSPECTED
        row.checks = {
            "starts_from_pinned_image": "passed",
            "resets_to_same_state_twice": "failed",
            "reference_solution_passes": "passed",
            "wrong_answer_fails": "failed",
        }
        row.check_details = {
            "starts_from_pinned_image": "digest ok",
            "resets_to_same_state_twice": "reset digest aa != baseline bb",
            "reference_solution_passes": "all 2 authored scenarios passed",
            "wrong_answer_fails": "Late refund: negative controls passed x",
        }
        row.save(update_fields=["status", "checks", "check_details", "updated_at"])

        reclaimed = harness_image_worlds.reclaim_image_world_build(job)

        assert reclaimed is not None
        row.refresh_from_db()
        assert row.status == HarnessImageWorldInspection.Status.BUILDING
        assert row.checks == {
            "starts_from_pinned_image": "passed",
            "resets_to_same_state_twice": "not_run",
            "reference_solution_passes": "passed",
            "wrong_answer_fails": "not_run",
        }
        assert row.check_details == {
            "starts_from_pinned_image": "digest ok",
            "reference_solution_passes": "all 2 authored scenarios passed",
        }

    def test_a_check_missing_from_the_proof_report_did_not_run(self):
        from simulate.services.harness_image_worlds import _extract_proof_verdicts

        checks, details = _extract_proof_verdicts(
            {
                "checks": [
                    {
                        "name": "starts_from_pinned_image",
                        "passed": True,
                        "detail": "ok",
                    },
                    {
                        "name": "resets_to_same_state_twice",
                        "passed": False,
                        "detail": "drift",
                    },
                ]
            }
        )

        assert checks == {
            "starts_from_pinned_image": "passed",
            "resets_to_same_state_twice": "failed",
            "reference_solution_passes": "not_run",
            "wrong_answer_fails": "not_run",
        }
        assert details == {
            "starts_from_pinned_image": "ok",
            "resets_to_same_state_twice": "drift",
        }

    def test_legacy_extract_and_rebuild_preserves_enum_values(self, monkeypatch):
        import sys
        import types
        from dataclasses import dataclass
        from enum import StrEnum

        class FakeLogicalType(StrEnum):
            STRING = "string"
            INTEGER = "integer"
            FLOAT = "float"
            BOOLEAN = "boolean"
            DATETIME = "datetime"
            JSON = "json"
            ENUM = "enum"

        @dataclass(frozen=True)
        class FakeForeignKey:
            columns: tuple[str, ...]
            referenced_table: str
            referenced_columns: tuple[str, ...]

        @dataclass(frozen=True)
        class FakeSourceColumn:
            name: str
            logical_type: FakeLogicalType
            native_type: str
            nullable: bool = True
            has_default: bool = False
            default_expression: str | None = None
            enum_values: tuple[str, ...] = ()

        @dataclass(frozen=True)
        class FakeSourceTable:
            name: str
            primary_key: tuple[str, ...]
            columns: tuple[FakeSourceColumn, ...]
            foreign_keys: tuple[FakeForeignKey, ...] = ()

        @dataclass(frozen=True)
        class FakeSourceAction:
            name: str
            input_schema: dict[str, Any]
            implementation_kind: str
            implementation_ref: str
            effect: str

        @dataclass(frozen=True)
        class FakeSourceModel:
            fingerprint: str
            source_digest: str
            engine: str
            tables: tuple[FakeSourceTable, ...]
            actions: tuple[FakeSourceAction, ...]

            @classmethod
            def create(cls, **kwargs):
                return cls(fingerprint="sha256:" + "0" * 64, **kwargs)

        class FakeInspectionCls:
            def __init__(self, source_model):
                self.source_model = source_model

            @classmethod
            def model_validate(cls, payload):
                return cls(source_model=payload["source_model"])

        fake_sm = types.ModuleType("fi.alk.harness.source_model")
        fake_sm.LogicalType = FakeLogicalType
        fake_sm.ForeignKey = FakeForeignKey
        fake_sm.SourceColumn = FakeSourceColumn
        fake_sm.SourceTable = FakeSourceTable
        fake_sm.SourceAction = FakeSourceAction
        fake_sm.SourceModel = FakeSourceModel
        monkeypatch.setitem(sys.modules, "fi.alk.harness.source_model", fake_sm)

        alk_insp = self._make_real_alk_inspection()
        extracted = harness_image_worlds._extract_tables(
            alk_insp.source_model, alk_insp.table_row_counts
        )
        status_col = next(c for c in extracted[0]["columns"] if c["name"] == "status")
        assert status_col["enum_values"] == ["active", "suspended"]

        # Legacy snapshot without alk_inspection preserves LogicalType.ENUM + enum_values
        legacy_snap = harness_image_worlds._InspectionSnapshot(
            image_ref=PINNED_IMAGE,
            runtime="sqlite_mcp",
            probe_source="docker",
            resolved_image_digest=PINNED_IMAGE,
            tables=extracted,
            tools=harness_image_worlds._extract_tools(
                alk_insp.tool_definitions, alk_insp.source_model, runtime="sqlite_mcp"
            ),
            personal_data=[],
            relationships=[],
            not_read=[],
            schema_sql=alk_insp.schema_sql,
            alk_inspection=None,
        )
        rebuilt = harness_image_worlds._build_alk_inspection(
            FakeInspectionCls, legacy_snap
        )
        rebuilt_status = next(
            c for c in rebuilt.source_model.tables[0].columns if c.name == "status"
        )
        assert rebuilt_status.logical_type == FakeLogicalType.ENUM
        assert rebuilt_status.enum_values == ("active", "suspended")

    def test_rebuild_after_failed_or_canceled_job_creates_fresh_job_and_heals_stale_building(
        self,
        auth_client,
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tmp_path,
    ):
        """P0-1 + P1-1: Rebuilding after failure/cancel mints a new job and heals stale BUILDING rows."""
        settings.HARNESS_CONTAINER_IMAGE_WORLDS_ENABLED = True
        from datetime import timedelta

        from django.utils import timezone as dj_timezone
        from rest_framework.response import Response

        from simulate.models import HostedHarnessAttempt, HostedHarnessJob
        from simulate.services import harness_designs
        from simulate.services.harness_provider import (
            HostedHarnessProvider,
            serialize_job,
        )
        from simulate.services.hosted_harness import (
            create_hosted_job,
            request_cancellation,
        )

        row = self._create_reviewed_inspection(
            organization, workspace, user, monkeypatch
        )

        def fake_submit(self_prov, request, org, payload, idempotency_key):
            job, _ = create_hosted_job(
                org, payload, idempotency_key=idempotency_key, workspace=workspace
            )
            return Response(serialize_job(job), status=202)

        monkeypatch.setattr(HostedHarnessProvider, "_submit_design", fake_submit)

        # 1. First build -> job1
        r1 = auth_client.post(
            f"/simulate/api/harness-image-worlds/{row.id}/build/", {}, format="json"
        )
        assert r1.status_code == 202, r1.data
        job1_id = r1.data["job"]["job_id"]
        job1 = HostedHarnessJob.no_workspace_objects.get(id=job1_id)

        # Fail job1 via complete_design -> row settles to INSPECTED
        job1.current_attempt_number = 1
        job1.save(update_fields=["current_attempt_number"])
        att1 = HostedHarnessAttempt.no_workspace_objects.create(
            job=job1,
            attempt_number=1,
            state=HostedHarnessAttempt.State.RUNNING,
            expires_at=dj_timezone.now() + timedelta(hours=1),
        )
        out_fail = tmp_path / "fail1"
        out_fail.mkdir()
        (out_fail / "result.json").write_text(
            json.dumps(
                {
                    "status": "failed",
                    "attempt_id": str(att1.id),
                    "failure": {"code": "design_unfinished", "message": "timed out"},
                }
            ),
            encoding="utf-8",
        )
        harness_designs.complete_design(att1, out_fail)
        row.refresh_from_db()
        assert row.status == HarnessImageWorldInspection.Status.INSPECTED
        assert str(row.design_job_id) == job1_id

        # 2. P0-1: Rebuild without changing reviews MUST create a brand-new job (not replay job1!)
        r2 = auth_client.post(
            f"/simulate/api/harness-image-worlds/{row.id}/build/", {}, format="json"
        )
        assert r2.status_code == 202, r2.data
        job2_id = r2.data["job"]["job_id"]
        assert job2_id != job1_id
        row.refresh_from_db()
        assert row.status == HarnessImageWorldInspection.Status.BUILDING
        assert str(row.design_job_id) == job2_id

        # 3. P1-1: Cancel job2 without complete_design -> row DB is still BUILDING,
        #    but GET reports 'inspected' (pure read), review succeeds, and Build creates job3!
        job2 = HostedHarnessJob.no_workspace_objects.get(id=job2_id)
        request_cancellation(job2, "user_canceled")
        job2.refresh_from_db()
        if job2.state != HostedHarnessJob.State.CANCELED:
            job2.state = HostedHarnessJob.State.CANCELED
            job2.save(update_fields=["state"])

        get_r = auth_client.get(f"/simulate/api/harness-image-worlds/{row.id}/")
        assert get_r.status_code == 200
        assert get_r.data["status"] == "inspected"

        # Review heals the stale BUILDING row and succeeds
        rev_r = auth_client.post(
            f"/simulate/api/harness-image-worlds/{row.id}/review/",
            {"section": "tables", "approved": True},
            format="json",
        )
        assert rev_r.status_code == 200, rev_r.data
        row.refresh_from_db()
        assert row.status == HarnessImageWorldInspection.Status.INSPECTED

        # Third build creates job3 != job2
        r3 = auth_client.post(
            f"/simulate/api/harness-image-worlds/{row.id}/build/", {}, format="json"
        )
        assert r3.status_code == 202, r3.data
        assert r3.data["job"]["job_id"] != job2_id

    def test_continue_design_guards_sha_supersession_and_sets_building_before_launch(
        self, auth_client, organization, workspace, user, monkeypatch
    ):
        """P1-2: continue_design refuses sha drift & supersession up front, and sets BUILDING before submit."""
        from rest_framework.response import Response

        from simulate.models import HostedHarnessConversation, HostedHarnessJob
        from simulate.services import harness_designs
        from simulate.services.harness_provider import (
            HostedHarnessProvider,
            serialize_job,
        )
        from simulate.services.hosted_harness import create_hosted_job

        row = self._create_reviewed_inspection(
            organization, workspace, user, monkeypatch
        )
        build1 = harness_image_worlds.claim_image_world_build(row)
        job1, _ = create_hosted_job(
            organization,
            build1.payload,
            idempotency_key=build1.idempotency_key,
            workspace=workspace,
        )
        harness_image_worlds.bind_image_world_build(row, job1)
        job1.state = HostedHarnessJob.State.FAILED
        job1.failure = {"code": "design_waiting", "message": "parked"}
        job1.save(update_fields=["state", "failure"])
        HostedHarnessConversation.no_workspace_objects.update_or_create(
            job=job1,
            defaults={
                "organization": organization,
                "workspace": workspace,
                "latest_workspace_object_key": "checkpoints/design.tar.gz",
            },
        )
        row.status = HarnessImageWorldInspection.Status.INSPECTED
        row.save(update_fields=["status"])

        # 1. Changing PII action after job1 started -> continue returns 409 BEFORE any new job is created
        jobs_before = HostedHarnessJob.no_workspace_objects.count()
        harness_image_worlds.review_image_world(
            row,
            section="personal_data",
            approved=True,
            personal_data_actions={"customers.email": "drop_column"},
        )
        r_drift = auth_client.post(
            f"/simulate/api/harness-environment-designs/{job1.id}/continue/",
            {"idempotency_key": f"cont-drift-{uuid.uuid4().hex}"},
            format="json",
        )
        assert r_drift.status_code == 409, r_drift.data
        assert r_drift.data["error"] == "image_world_changed"
        assert HostedHarnessJob.no_workspace_objects.count() == jobs_before

        # Restore PII action so sha matches again
        harness_image_worlds.review_image_world(
            row,
            section="personal_data",
            approved=True,
            personal_data_actions={"customers.email": "replace_with_generated_data"},
        )

        # 2. If a newer build owns the row, continuing job1 is refused with 409
        other_job, _ = create_hosted_job(
            organization,
            build1.payload,
            idempotency_key=f"other-build-{uuid.uuid4().hex}",
            workspace=workspace,
        )
        other_job.state = HostedHarnessJob.State.RUNNING
        other_job.save(update_fields=["state"])
        row.design_job = other_job
        row.status = HarnessImageWorldInspection.Status.BUILDING
        row.save(update_fields=["design_job", "status"])
        r_superseded = auth_client.post(
            f"/simulate/api/harness-environment-designs/{job1.id}/continue/",
            {"idempotency_key": f"cont-sup-{uuid.uuid4().hex}"},
            format="json",
        )
        assert r_superseded.status_code == 409, r_superseded.data
        assert r_superseded.data["error"] == "build_in_progress"

        # 3. Happy path: row is ALREADY BUILDING inside _submit_design (no launch race!)
        row.design_job = job1
        row.status = HarnessImageWorldInspection.Status.INSPECTED
        row.save(update_fields=["design_job", "status"])

        observed_status_during_submit = []

        def fake_submit_checks_building(
            self_prov, request, org, payload, idempotency_key
        ):
            row.refresh_from_db()
            observed_status_during_submit.append(row.status)
            new_job, _ = create_hosted_job(
                org, payload, idempotency_key=idempotency_key, workspace=workspace
            )
            # Launch right inside submit (before bind_image_world_build!) MUST succeed!
            launch = harness_designs.design_launch_for(new_job)
            assert harness_designs.CONTAINER_IMAGE_INSPECTION in dict(launch.uploads)
            return Response(serialize_job(new_job), status=202)

        import io
        import tarfile

        from simulate.services import hosted_harness_conversation

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz"):
            pass
        empty_tar_gz = buf.getvalue()
        monkeypatch.setattr(
            hosted_harness_conversation,
            "load_workspace_archive",
            lambda _conv: empty_tar_gz,
        )
        monkeypatch.setattr(
            HostedHarnessProvider, "_submit_design", fake_submit_checks_building
        )
        r_ok = auth_client.post(
            f"/simulate/api/harness-environment-designs/{job1.id}/continue/",
            {"idempotency_key": f"cont-ok-{uuid.uuid4().hex}"},
            format="json",
        )
        assert r_ok.status_code == 202, r_ok.data
        assert observed_status_during_submit == [
            HarnessImageWorldInspection.Status.BUILDING
        ]
        row.refresh_from_db()
        assert str(row.design_job_id) == r_ok.data["job"]["job_id"]

    def test_complete_design_success_accepts_valid_container_release_and_publishes_row(
        self, organization, workspace, user, monkeypatch, tmp_path
    ):
        """P1-3: register_release accepts a valid container manifest and complete_design publishes the row."""
        from datetime import timedelta

        from django.utils import timezone as dj_timezone

        from simulate.models import (
            HarnessEnvironmentRelease,
            HarnessSuiteRelease,
            HostedHarnessAttempt,
            HostedHarnessJob,
        )
        from simulate.services import harness_designs
        from simulate.services.hosted_harness import create_hosted_job

        row = self._create_reviewed_inspection(
            organization, workspace, user, monkeypatch
        )
        build = harness_image_worlds.claim_image_world_build(row)
        job, _ = create_hosted_job(
            organization,
            build.payload,
            idempotency_key=build.idempotency_key,
            workspace=workspace,
        )
        harness_image_worlds.bind_image_world_build(row, job)
        job.current_attempt_number = 1
        job.save(update_fields=["current_attempt_number"])
        attempt = HostedHarnessAttempt.no_workspace_objects.create(
            job=job,
            attempt_number=1,
            state=HostedHarnessAttempt.State.RUNNING,
            expires_at=dj_timezone.now() + timedelta(hours=1),
        )

        # Build valid sealed environment + suite directories matching expected container_image ref
        ci_ref = job.payload["metadata"]["design"]["container_image"]
        out_ok = tmp_path / "out_ok"
        env_dir = out_ok / "environment"
        suite_dir = out_ok / "suite"
        env_dir.mkdir(parents=True)
        suite_dir.mkdir(parents=True)

        (env_dir / "tools.json").write_text(
            json.dumps(
                [
                    {
                        "name": "get_customer",
                        "description": "Fetch customer",
                        "parameters": {
                            "type": "object",
                            "properties": {"id": {"type": "integer"}},
                            "required": ["id"],
                        },
                        "mutates_state": False,
                    }
                ]
            ),
            encoding="utf-8",
        )
        (env_dir / "policy.json").write_text(
            json.dumps({"rules": []}), encoding="utf-8"
        )
        env_files = [
            {
                "path": p.relative_to(env_dir).as_posix(),
                "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
                "size": len(p.read_bytes()),
            }
            for p in sorted(env_dir.rglob("*"))
            if p.is_file()
        ]
        env_manifest = {
            "schema_version": harness_releases.ENVIRONMENT_RELEASE_SCHEMA,
            "name": row.name,
            "metadata": {
                "source_kind": "container_image",
                "image_ref": ci_ref["image_ref"],
                "resolved_image_digest": ci_ref["resolved_image_digest"],
                "runtime": ci_ref["runtime"],
                "source_model_fingerprint": ci_ref["source_model_fingerprint"],
                "inspected_at": ci_ref["inspected_at"],
                "proof": {
                    "all_passed": True,
                    "checks": [
                        {"name": name, "passed": True, "detail": f"{name} ok"}
                        for name in CHECK_NAMES
                    ],
                },
            },
            "files": env_files,
        }
        env_manifest["digest"] = harness_releases._release_digest(env_manifest)
        (env_dir / "release.json").write_text(
            json.dumps(env_manifest), encoding="utf-8"
        )

        suite_digest = _write_sealed_suite_dir(
            suite_dir,
            name=f"{row.name}_base",
            env_digest=env_manifest["digest"],
            scenario_keys=["sc-1", "sc-2", "sc-3"],
        )
        (out_ok / "result.json").write_text(
            json.dumps(
                {
                    "status": "completed",
                    "attempt_id": str(attempt.id),
                    "environment": {
                        "digest": env_manifest["digest"],
                        "name": row.name,
                    },
                    "suite": {
                        "digest": suite_digest,
                        "name": f"{row.name}_base",
                    },
                }
            ),
            encoding="utf-8",
        )

        stored_blobs: dict[str, bytes] = {}
        monkeypatch.setattr(
            harness_releases,
            "_upload",
            lambda key, blob: stored_blobs.__setitem__(key, bytes(blob)),
        )
        monkeypatch.setattr(
            harness_releases,
            "_download",
            lambda key: stored_blobs[key],
        )
        completed = harness_designs.complete_design(attempt, out_ok)
        assert completed.state == HostedHarnessJob.State.COMPLETED, completed.failure

        row.refresh_from_db()
        assert row.status == HarnessImageWorldInspection.Status.PUBLISHED
        assert row.release_id is not None
        assert row.release_digest == env_manifest["digest"]
        assert row.suite_digest == suite_digest
        assert row.scenario_count == 3
        assert row.checks == dict.fromkeys(CHECK_NAMES, "passed")
        assert all(row.check_details.get(name) == f"{name} ok" for name in CHECK_NAMES)
        assert HarnessEnvironmentRelease.no_workspace_objects.filter(
            id=row.release_id
        ).exists()
        assert HarnessSuiteRelease.no_workspace_objects.filter(
            digest=suite_digest
        ).exists()

        # Sealed suite scenarios are indexed and a contract stage output is synthesized
        # so the EnvironmentWorkspace Scenarios, World, and Overview tabs populate cleanly.
        from simulate.models import HostedHarnessScenario

        assert completed.scenario_count == 3
        assert (
            HostedHarnessScenario.no_workspace_objects.filter(job=completed).count()
            == 3
        )
        assert any(
            isinstance(o, dict) and o.get("kind") == "contract"
            for o in (completed.stage_outputs or [])
        )
        detail = harness_environment.environment_detail(completed)
        assert detail["contract"] is not None
        assert (
            detail["overview"]["container_image"]["resolved_image_digest"]
            == (ci_ref["resolved_image_digest"])
        )

        prov = harness_environment._container_image_provenance(completed)
        assert prov is not None
        assert prov["image_ref"] == ci_ref["image_ref"]
        assert prov["resolved_image_digest"] == ci_ref["resolved_image_digest"]
        assert prov["runtime"] == ci_ref["runtime"]

    def test_complete_design_scenario_indexing_error_rolls_back_savepoint_and_publishes(
        self, organization, workspace, user, monkeypatch, tmp_path
    ):
        """P1-A: a DB/indexing failure inside complete_design rolls back its own savepoint without aborting completion."""
        from datetime import timedelta

        from django.db import DatabaseError
        from django.utils import timezone as dj_timezone

        from simulate.models import (
            HostedHarnessAttempt,
            HostedHarnessJob,
            HostedHarnessScenario,
        )
        from simulate.services import harness_designs
        from simulate.services.hosted_harness import create_hosted_job

        row = self._create_reviewed_inspection(
            organization, workspace, user, monkeypatch
        )
        build = harness_image_worlds.claim_image_world_build(row)
        job, _ = create_hosted_job(
            organization,
            build.payload,
            idempotency_key=build.idempotency_key,
            workspace=workspace,
        )
        harness_image_worlds.bind_image_world_build(row, job)
        job.current_attempt_number = 1
        job.save(update_fields=["current_attempt_number"])
        attempt = HostedHarnessAttempt.no_workspace_objects.create(
            job=job,
            attempt_number=1,
            state=HostedHarnessAttempt.State.RUNNING,
            expires_at=dj_timezone.now() + timedelta(hours=1),
        )
        ci_ref = job.payload["metadata"]["design"]["container_image"]

        out_dir = tmp_path / "design_out_savepoint"
        env_dir = out_dir / "environment"
        suite_dir = out_dir / "suite"
        env_dir.mkdir(parents=True)
        suite_dir.mkdir(parents=True)
        (env_dir / "tools.json").write_text("[]", encoding="utf-8")
        (env_dir / "policy.json").write_text(
            json.dumps({"rules": []}), encoding="utf-8"
        )
        env_files = [
            {
                "path": p.relative_to(env_dir).as_posix(),
                "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
                "size": len(p.read_bytes()),
            }
            for p in sorted(env_dir.rglob("*"))
            if p.is_file()
        ]
        env_manifest = {
            "schema_version": harness_releases.ENVIRONMENT_RELEASE_SCHEMA,
            "name": row.name,
            "metadata": {
                "source_kind": "container_image",
                "image_ref": ci_ref["image_ref"],
                "resolved_image_digest": ci_ref["resolved_image_digest"],
                "runtime": ci_ref["runtime"],
                "source_model_fingerprint": ci_ref["source_model_fingerprint"],
                "inspected_at": ci_ref["inspected_at"],
                "proof": {
                    "all_passed": True,
                    "checks": [
                        {"name": name, "passed": True, "detail": f"{name} ok"}
                        for name in CHECK_NAMES
                    ],
                },
            },
            "files": env_files,
        }
        env_manifest["digest"] = harness_releases._release_digest(env_manifest)
        (env_dir / "release.json").write_text(
            json.dumps(env_manifest), encoding="utf-8"
        )
        suite_digest = _write_sealed_suite_dir(
            suite_dir,
            name=f"{row.name}_base",
            env_digest=env_manifest["digest"],
            scenario_keys=["sp-1", "sp-2"],
        )
        (out_dir / "result.json").write_text(
            json.dumps(
                {
                    "status": "completed",
                    "attempt_id": str(attempt.id),
                    "environment": {"digest": env_manifest["digest"], "name": row.name},
                    "suite": {"digest": suite_digest, "name": f"{row.name}_base"},
                }
            ),
            encoding="utf-8",
        )

        stored_blobs: dict[str, bytes] = {}
        monkeypatch.setattr(
            harness_releases,
            "_upload",
            lambda key, blob: stored_blobs.__setitem__(key, bytes(blob)),
        )
        monkeypatch.setattr(
            harness_releases,
            "_download",
            lambda key: stored_blobs[key],
        )

        def _partial_then_fail(target_job, suite_rel, *, prune=False):
            HostedHarnessScenario.no_workspace_objects.create(
                job=target_job,
                organization=target_job.organization,
                workspace=target_job.workspace,
                scenario_key="partial-row",
                number=1,
                name="Partial Scenario",
                instruction="Should roll back via savepoint",
            )
            raise DatabaseError("simulated scenario index db failure")

        monkeypatch.setattr(
            harness_designs, "index_suite_release_scenarios", _partial_then_fail
        )

        completed = harness_designs.complete_design(attempt, out_dir)
        assert completed.state == HostedHarnessJob.State.COMPLETED, completed.failure
        assert (
            HostedHarnessScenario.no_workspace_objects.filter(job=completed).count()
            == 0
        )
        row.refresh_from_db()
        assert row.status == HarnessImageWorldInspection.Status.PUBLISHED
        assert row.release_digest == env_manifest["digest"]

    def test_complete_design_preserves_existing_checkpointed_contract_and_indexes_scenarios(
        self, organization, workspace, user, monkeypatch, tmp_path
    ):
        """P2-e: an interactive design keeps its checkpointed contract while still indexing sealed scenarios."""
        from datetime import timedelta

        from django.utils import timezone as dj_timezone

        from simulate.models import (
            HostedHarnessAttempt,
            HostedHarnessJob,
            HostedHarnessScenario,
        )
        from simulate.services import harness_designs
        from simulate.services.hosted_harness import create_hosted_job

        payload = harness_designs.design_payload(
            organization,
            name="interactive_world",
            requirements="Interactive build",
            modality="chat",
        )
        job, _ = create_hosted_job(
            organization,
            payload,
            idempotency_key="interactive-contract-preserve",
            workspace=workspace,
        )
        existing_contract = {
            "id": "checkpoint-contract",
            "kind": "contract",
            "title": "Contract",
            "summary": "Checkpointed interactive contract",
            "data": {"one_liner": "Checkpointed interactive contract"},
        }
        job.stage_outputs = [existing_contract]
        job.current_attempt_number = 1
        job.save(update_fields=["stage_outputs", "current_attempt_number"])

        attempt = HostedHarnessAttempt.no_workspace_objects.create(
            job=job,
            attempt_number=1,
            state=HostedHarnessAttempt.State.RUNNING,
            expires_at=dj_timezone.now() + timedelta(hours=1),
        )

        out_dir = tmp_path / "design_out_interactive"
        env_dir = out_dir / "environment"
        suite_dir = out_dir / "suite"
        env_dir.mkdir(parents=True)
        suite_dir.mkdir(parents=True)
        (env_dir / "tools.json").write_text("[]", encoding="utf-8")
        (env_dir / "policy.json").write_text(
            json.dumps({"rules": []}), encoding="utf-8"
        )
        env_files = [
            {
                "path": p.relative_to(env_dir).as_posix(),
                "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
                "size": len(p.read_bytes()),
            }
            for p in sorted(env_dir.rglob("*"))
            if p.is_file()
        ]
        env_manifest = {
            "schema_version": harness_releases.ENVIRONMENT_RELEASE_SCHEMA,
            "name": "interactive_world",
            "files": env_files,
        }
        env_manifest["digest"] = harness_releases._release_digest(env_manifest)
        (env_dir / "release.json").write_text(
            json.dumps(env_manifest), encoding="utf-8"
        )
        suite_digest = _write_sealed_suite_dir(
            suite_dir,
            name="interactive_world_base",
            env_digest=env_manifest["digest"],
            scenario_keys=["int-1", "int-2"],
        )
        (out_dir / "result.json").write_text(
            json.dumps(
                {
                    "status": "completed",
                    "attempt_id": str(attempt.id),
                    "environment": {
                        "digest": env_manifest["digest"],
                        "name": "interactive_world",
                    },
                    "suite": {
                        "digest": suite_digest,
                        "name": "interactive_world_base",
                    },
                }
            ),
            encoding="utf-8",
        )

        stored_blobs: dict[str, bytes] = {}
        monkeypatch.setattr(
            harness_releases,
            "_upload",
            lambda key, blob: stored_blobs.__setitem__(key, bytes(blob)),
        )
        monkeypatch.setattr(
            harness_releases,
            "_download",
            lambda key: stored_blobs[key],
        )

        completed = harness_designs.complete_design(attempt, out_dir)
        assert completed.state == HostedHarnessJob.State.COMPLETED, completed.failure
        contracts = [
            o for o in (completed.stage_outputs or []) if o.get("kind") == "contract"
        ]
        assert len(contracts) == 1
        assert contracts[0]["id"] == "checkpoint-contract"
        assert (
            HostedHarnessScenario.no_workspace_objects.filter(job=completed).count()
            == 2
        )
