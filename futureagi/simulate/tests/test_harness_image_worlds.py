"""Tests for "World from your image" (container-image world inspection, proof, and publish)."""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import _viewer_client
from conftest import WorkspaceAwareAPIClient
from simulate.models import (
    HarnessEnvironmentRelease,
    HarnessImageWorldInspection,
)
from simulate.services import harness_image_worlds, harness_releases
from simulate.services.harness_image_worlds import (
    CHECK_NAMES,
    REVIEW_SECTIONS,
    _default_name_for_image,
    inspect_image_world,
    prove_image_world,
    publish_image_world,
    review_image_world,
    validate_pinned_image_ref,
    validate_release_name,
    validate_runtime,
)
from simulate.services.harness_releases import list_releases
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
    """Return an ALK `ContainerImageInspection`-shaped payload plus disallowed extra keys
    to verify strict allowlist extraction strips raw data and JSON schema examples."""
    return {
        "image_ref": image_ref,
        "runtime": runtime,
        "probe_source": probe_source,
        "resolved_image_digest": resolved_image_digest,
        "tables": [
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
                        "raw_sample": "should-be-stripped",
                    },
                    {
                        "name": "email",
                        "type": "TEXT",
                        "nullable": False,
                        "primary_key": False,
                        "default": None,
                    },
                ],
                "sample_rows": [{"id": 1, "email": "alice@secret.example"}],
            },
            {
                "name": "invoices",
                "row_count": 120,
                "columns": [
                    {
                        "name": "id",
                        "type": "INTEGER",
                        "nullable": False,
                        "primary_key": True,
                        "default": None,
                    },
                    {
                        "name": "customer_id",
                        "type": "INTEGER",
                        "nullable": False,
                        "primary_key": False,
                        "default": None,
                    },
                    {
                        "name": "amount_cents",
                        "type": "INTEGER",
                        "nullable": False,
                        "primary_key": False,
                        "default": None,
                    },
                ],
            },
        ],
        "tools": [
            {
                "name": "get_invoice",
                "label": "Get Invoice",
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
                "source": "mcp",
                "extra_secret": "drop-me",
            },
            {
                "name": "update_invoice",
                "label": "Update Invoice",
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
                "source": "mcp",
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
        "relationships": [
            {
                "from_table": "invoices",
                "from_column": "customer_id",
                "to_table": "customers",
                "to_column": "id",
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
    destination: Path, *, name: str, tools: list[dict]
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
    manifest = {
        "schema_version": harness_releases.ENVIRONMENT_RELEASE_SCHEMA,
        "name": name,
        "files": files,
        "metadata": {
            "source_kind": "container_image",
            "catalogue": {
                "title": name,
                "summary": "Sealed container world",
                "channel": "chat",
                "records": {"customers": 42},
                "apps": [],
                "example_requests": [],
            },
        },
    }
    manifest["digest"] = harness_releases._release_digest(manifest)
    (destination / "release.json").write_text(json.dumps(manifest), encoding="utf-8")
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


class TestImageRefRuntimeAndSlugValidation:
    @pytest.mark.parametrize(
        "ref",
        [
            PINNED_IMAGE,
            "postgres@sha256:" + "0" * 64,
            "localhost:5000/org/app:v1.2@sha256:" + "f" * 64,
            "us-central1-docker.pkg.dev/proj/repo/img@sha256:" + "9" * 64,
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
            "localhost:5000/org/app:v1",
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
        ],
    )
    def test_bad_or_unsafe_refs_raise_400(self, ref):
        with pytest.raises(HostedHarnessError) as exc:
            validate_pinned_image_ref(ref)
        assert exc.value.status_code == 400
        assert exc.value.code == "image_ref_invalid"

    def test_only_sqlite_mcp_runtime_is_supported(self):
        assert validate_runtime("sqlite_mcp") == "sqlite_mcp"

    @pytest.mark.parametrize(
        "runtime", ["postgres_rest", "mysql_rest", "oracle_rest", "mongo", "", "sqlite"]
    )
    def test_unsupported_runtimes_raise_400(self, runtime):
        with pytest.raises(HostedHarnessError) as exc:
            validate_runtime(runtime)
        assert exc.value.status_code == 400
        assert exc.value.code == "runtime_unsupported"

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
    def test_disabled_by_default_returns_503(self, auth_client, settings):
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


@pytest.mark.django_db
class TestHarnessImageWorldAPI:
    @pytest.fixture(autouse=True)
    def _enable_feature(self, settings, monkeypatch):
        settings.HARNESS_CONTAINER_IMAGE_WORLDS_ENABLED = True
        self.uploaded_archives: dict[str, bytes] = {}
        monkeypatch.setattr(
            harness_releases,
            "_upload",
            lambda object_key, body: self.uploaded_archives.__setitem__(
                object_key, body
            ),
        )

    def test_validation_errors_return_400(self, auth_client):
        unpinned = auth_client.post(
            f"{BASE}/inspect/",
            {"image_ref": "ghcr.io/acme/app:latest", "runtime": "sqlite_mcp"},
            format="json",
        )
        assert unpinned.status_code == 400, unpinned.content
        assert unpinned.json()["error"] == "image_ref_unpinned"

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

        for unsupported_runtime in ("postgres_rest", "mysql_rest", "oracle_rest"):
            bad_runtime = auth_client.post(
                f"{BASE}/inspect/",
                {"image_ref": PINNED_IMAGE, "runtime": unsupported_runtime},
                format="json",
            )
            assert bad_runtime.status_code == 400, bad_runtime.content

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

        def fake_prove(snapshot):
            proved_snapshots.append(snapshot)
            return _passing_proof_report(probe_source=snapshot.probe_source)

        def fake_seal(snapshot, destination: Path, *, name: str):
            sealed_calls.append((snapshot, name))
            digest = _write_sealed_environment_dir(
                destination, name=name, tools=snapshot.tools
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
        assert body["error"] is None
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

        # 5. Publish with valid slug name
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
        assert len(sealed_calls) == 1
        assert sealed_calls[0][0].probe_source == "docker"
        assert sealed_calls[0][0].resolved_image_digest == RESOLVED_DIGEST
        assert len(self.uploaded_archives) == 1

        # Idempotent publish returns the same published record without re-sealing.
        published_again = auth_client.post(
            f"{BASE}/{inspection_id}/publish/",
            {"name": "other_slug_ignored"},
            format="json",
        )
        assert published_again.status_code == 201, published_again.content
        assert published_again.json()["release_digest"] == release_digest
        assert len(sealed_calls) == 1

        # Verify org-private HarnessEnvironmentRelease exists and is scoped strictly to owner org.
        release = HarnessEnvironmentRelease.no_workspace_objects.get(
            organization=organization, digest=release_digest
        )
        assert release.name == "billing_world_v1"
        assert release.organization_id == organization.id

        owner_releases = list_releases(organization)
        owner_digests = {item["digest"]: item for item in owner_releases}
        assert release_digest in owner_digests
        assert owner_digests[release_digest]["system"] is False

        other_org, _other_ws, other_client = _other_org_client()
        try:
            other_releases = list_releases(other_org)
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
            lambda snapshot, dest, *, name: {
                "digest": _write_sealed_environment_dir(
                    dest, name=name, tools=snapshot.tools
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
            lambda _snapshot: {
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
            lambda _snapshot: _passing_proof_report(),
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
        def prove_with_concurrent_untick(_snapshot):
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
            harness_image_worlds, "_alk_prove", lambda _s: _passing_proof_report()
        )
        inspection = prove_image_world(inspection)
        assert inspection.status == HarnessImageWorldInspection.Status.PROVED

        # Simulate another request finishing publish while `_alk_seal` runs.
        already_digest = "sha256:" + "d" * 64

        def seal_with_concurrent_publish(snapshot, dest: Path, *, name: str):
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


@pytest.mark.django_db
class TestRealALKContainerImageIntegration:
    """End-to-end Platform -> ALK contract test using the real `fi.alk.harness.container_image`
    package (ContainerImageInspection + prove_container_world + seal_container_world +
    Platform register_environment_release)."""

    def test_real_alk_prove_seal_and_register_environment_release(
        self, organization, workspace, user, monkeypatch
    ):
        alk_ci = pytest.importorskip("fi.alk.harness.container_image")

        uploaded: dict[str, bytes] = {}
        monkeypatch.setattr(
            harness_releases,
            "_upload",
            lambda object_key, body: uploaded.__setitem__(object_key, body),
        )

        alk_inspection = alk_ci.ContainerImageInspection.model_validate(
            {
                "image_ref": PINNED_IMAGE,
                "runtime": "sqlite_mcp",
                "probe_source": "docker",
                "resolved_image_digest": PINNED_IMAGE,
                "tables": [
                    {
                        "name": "customers",
                        "row_count": 3,
                        "columns": [
                            {
                                "name": "id",
                                "type": "INTEGER",
                                "nullable": False,
                                "primary_key": True,
                                "default": None,
                            },
                            {
                                "name": "full_name",
                                "type": "TEXT",
                                "nullable": False,
                                "primary_key": False,
                                "default": None,
                            },
                            {
                                "name": "email",
                                "type": "TEXT",
                                "nullable": False,
                                "primary_key": False,
                                "default": None,
                            },
                        ],
                    },
                    {
                        "name": "orders",
                        "row_count": 3,
                        "columns": [
                            {
                                "name": "id",
                                "type": "INTEGER",
                                "nullable": False,
                                "primary_key": True,
                                "default": None,
                            },
                            {
                                "name": "customer_id",
                                "type": "INTEGER",
                                "nullable": False,
                                "primary_key": False,
                                "default": None,
                            },
                            {
                                "name": "status",
                                "type": "TEXT",
                                "nullable": False,
                                "primary_key": False,
                                "default": None,
                            },
                            {
                                "name": "total_cents",
                                "type": "INTEGER",
                                "nullable": False,
                                "primary_key": False,
                                "default": None,
                            },
                        ],
                    },
                ],
                "tools": [
                    {
                        "name": "get_order",
                        "label": "Get Order",
                        "description": "Fetch an order by id.",
                        "parameters": {
                            "type": "object",
                            "properties": {"id": {"type": "integer"}},
                            "required": ["id"],
                            "additionalProperties": False,
                        },
                        "mutates_state": False,
                        "source": "mcp",
                    },
                    {
                        "name": "update_order",
                        "label": "Update Order",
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
                        "source": "mcp",
                    },
                    {
                        "name": "create_order",
                        "label": "Create Order",
                        "description": "Create a new order.",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "customer_id": {"type": "integer"},
                                "status": {"type": "string"},
                                "total_cents": {"type": "integer"},
                            },
                            "additionalProperties": False,
                        },
                        "mutates_state": True,
                        "source": "mcp",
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
                "relationships": [
                    {
                        "from_table": "orders",
                        "from_column": "customer_id",
                        "to_table": "customers",
                        "to_column": "id",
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

        # Call real ALK `prove_container_world` (verifies Docker RepoDigest provenance too)!
        proved = prove_image_world(inspection)
        assert proved.status == HarnessImageWorldInspection.Status.PROVED, (
            proved.checks,
            proved.check_details,
        )
        assert proved.checks == dict.fromkeys(CHECK_NAMES, "passed")
        assert (
            "verified Docker RepoDigest"
            in proved.check_details["starts_from_pinned_image"]
        )

        # Call real ALK `seal_container_world(alk_inspection, dest, name=...)` +
        # real Platform `register_environment_release`!
        published = publish_image_world(proved)
        assert published.status == HarnessImageWorldInspection.Status.PUBLISHED
        assert published.release is not None
        assert published.release.organization_id == organization.id
        assert published.release.name == "real_alk_billing_world"
        assert published.release_digest == published.release.digest
        assert len(uploaded) == 1
        assert published.release_digest in {
            item["digest"] for item in list_releases(organization)
        }
