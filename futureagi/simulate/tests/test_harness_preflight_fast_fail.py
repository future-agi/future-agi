"""Fast-fail static preflight, unverifiable credentials, and scan gate tests (PLAT-2)."""

from __future__ import annotations

import io
import logging
import tarfile
import time
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

import pytest

from simulate.models import AgentScan, HostedHarnessJob
from simulate.serializers.harness_job import HarnessPreflightResponseSerializer
from simulate.services.harness_provider import (
    _connector_credential_readiness,
    _preflight_source_connectors,
    run_preflight_checks,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.test_harness_agent_creation import (
    PREFLIGHT_URL,
    _body,
    _post,
    _repo,
)
from simulate.tests.test_harness_agent_creation import (
    client as client,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_agent_creation import (
    gates as gates,  # noqa: F401 - fixture
)

pytestmark = pytest.mark.django_db


def _tarball(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for rel_path, content in files.items():
            raw = content.encode("utf-8")
            info = tarfile.TarInfo(name=f"source/{rel_path}")
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


@pytest.fixture(autouse=True)
def preflight_inspection_on(settings):
    settings.HARNESS_PROVIDER = "hosted"
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_PREFLIGHT_SOURCE_INSPECTION_ENABLED = True


@pytest.mark.parametrize("subfolder_enabled", [False, True])
def test_blocked_go_repo_fast_fails_under_5s_with_zero_probe_calls(
    client,  # noqa: F811
    workspace,
    settings,
    monkeypatch,
    subfolder_enabled,
):
    settings.HARNESS_SOURCE_SUBFOLDER_ENABLED = subfolder_enabled
    go_archive = _tarball(
        {
            "go.mod": "module example.com/adk-go\n\ngo 1.23\n",
            "main.go": "package main\nfunc main() {}\n",
        }
    )
    probe_calls = 0

    def slow_probe_all(_values):
        nonlocal probe_calls
        probe_calls += 1
        time.sleep(10)
        return []

    monkeypatch.setattr(
        "simulate.services.harness_credential_probes.probe_all", slow_probe_all
    )
    # Warm Django's lazy ROOT_URLCONF import once so wall-clock timing measures
    # preflight execution rather than one-time test-process URL loading.
    from django.urls import resolve

    resolve(PREFLIGHT_URL)
    with (
        patch("simulate.services.harness_provider._validate_known_hosted_egress"),
        patch("simulate.services.harness_provider._validate_phone_connectivity"),
        patch(
            "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
            return_value=(go_archive, "a" * 40),
        ),
    ):
        started = time.monotonic()
        response = client.post(
            PREFLIGHT_URL,
            _repo(values={"OPENAI_API_KEY": "sk-dummy-test-val"}),
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
        elapsed = time.monotonic() - started

    assert response.status_code == 200, response.content
    assert elapsed < 5.0, f"Preflight took {elapsed:.2f}s (expected <5s)"
    assert probe_calls == 0

    body = response.json()
    assert body["ready_to_submit"] is False
    assert body["state"] == "failed"
    assert isinstance(body["elapsed_ms"], int)
    assert body["elapsed_ms"] < 5000
    assert body["source"]["languages"] == ["go"]

    lang_check = next(c for c in body["checks"] if c["id"] == "source.language")
    assert lang_check["status"] == "block"
    assert lang_check["reason_code"] == "language_unsupported"
    assert lang_check["attribution"] == "outside_scope"
    assert {"path": "go.mod", "line": 1} in lang_check["evidence"]

    serializer = HarnessPreflightResponseSerializer(data=body)
    assert serializer.is_valid(), serializer.errors


def test_committed_secret_fast_fails_without_echoing_secret_and_skips_probes(
    client,  # noqa: F811
    workspace,
    monkeypatch,
    caplog,
):
    leaked_secret = "sk-liveSecretValue1234567890abcdef"
    secret_archive = _tarball(
        {
            "pyproject.toml": '[project]\nname = "leaky"\n',
            "agent/config.py": f'API_KEY = "{leaked_secret}"\n',
        }
    )
    probe_calls = 0

    def slow_probe_all(_values):
        nonlocal probe_calls
        probe_calls += 1
        time.sleep(10)
        return []

    monkeypatch.setattr(
        "simulate.services.harness_credential_probes.probe_all", slow_probe_all
    )
    with (
        patch("simulate.services.harness_provider._validate_known_hosted_egress"),
        patch("simulate.services.harness_provider._validate_phone_connectivity"),
        patch(
            "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
            return_value=(secret_archive, "b" * 40),
        ),
    ):
        started = time.monotonic()
        response = client.post(
            PREFLIGHT_URL,
            _repo(values={"OPENAI_API_KEY": "sk-dummy-test-val"}),
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
        elapsed = time.monotonic() - started

    assert response.status_code == 200, response.content
    assert elapsed < 5.0
    assert probe_calls == 0
    assert leaked_secret not in response.content.decode("utf-8")
    assert leaked_secret not in caplog.text

    body = response.json()
    assert body["ready_to_submit"] is False
    sec_check = next(c for c in body["checks"] if c["id"] == "source.secret_in_repo")
    assert sec_check["status"] == "block"
    assert sec_check["reason_code"] == "secret_in_repo"
    assert sec_check["attribution"] == "user_actionable"
    assert sec_check["evidence"] == [{"path": "agent/config.py", "line": 1}]


def test_unverifiable_hard_env_key_emits_warn_instead_of_dropping(
    user, workspace, monkeypatch
):
    archive = _tarball(
        {
            "pyproject.toml": (
                '[project]\nname = "trip"\n'
                "[project.optional-dependencies]\n"
                'maps = ["httpx"]\n'
            ),
            "main_cli.py": 'import os\nKEY = os.environ["AMAP_API_KEY"]\n',
            "main_server.py": "print('server')\n",
        }
    )

    readiness = _connector_credential_readiness(
        {
            "source": {"kind": "archive", "archive_artifact_id": "src-1"},
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        },
        source_api_keys=["AMAP_API_KEY"],
    )
    amap_req = next(
        item
        for item in readiness["report"]["requirements"]
        if item["environment_name"] == "AMAP_API_KEY"
    )
    assert amap_req["status"] == "warn"
    assert amap_req["reason_code"] == "credential_unverifiable"
    assert readiness["missing"] == []

    monkeypatch.setattr(
        "simulate.services.harness_credential_probes.probe_all", lambda _v: []
    )
    with patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(archive, "c" * 40),
    ):
        checks, full_readiness, _probe, source_error, _analysis = run_preflight_checks(
            user.organization,
            {
                "source": {"kind": "archive", "archive_artifact_id": "src-1"},
                "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
            },
            workspace_id=workspace.id,
        )

    assert source_error is None
    unverifiable_check = next(
        c for c in checks if c["id"] == "credentials_unverifiable"
    )
    assert unverifiable_check["status"] == "warn"
    assert unverifiable_check["reason_code"] == "credential_unverifiable"
    assert not any(c["status"] in ("failed", "block") for c in checks)
    assert full_readiness["source_inspection"].entrypoint_candidates == (
        "main_cli.py",
        "main_server.py",
    )
    assert full_readiness["source_inspection"].python_extras == ("maps",)


@pytest.mark.parametrize(
    "files",
    [
        {
            "requirements.txt": "openai\n",
            "main.py": 'import os\nKEY = os.environ["TAVILY_API_KEY"]\n',
        },
        {
            "package.json": '{"name": "agent", "scripts": {"start": "node index.js"}}',
            "index.js": "const key = process.env.TAVILY_API_KEY;\n",
        },
    ],
    ids=["python", "javascript"],
)
def test_a_service_key_only_the_code_reads_never_fails_a_version_check(
    user, workspace, monkeypatch, files
):
    monkeypatch.setattr(
        "simulate.services.harness_credential_probes.probe_all", lambda _v: []
    )
    with patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(_tarball(files), "c" * 40),
    ):
        checks, readiness, _probe, source_error, _analysis = run_preflight_checks(
            user.organization,
            {
                "source": {"kind": "archive", "archive_artifact_id": "src-1"},
                "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
            },
            workspace_id=workspace.id,
            block_missing_credentials=True,
        )

    by_id = {check["id"]: check for check in checks}
    assert source_error is None
    assert readiness["missing"] == []
    assert readiness["unverifiable"] == ["TAVILY_API_KEY"]
    assert by_id["credentials_present"]["status"] == "passed"
    assert by_id["credentials_unverifiable"]["status"] == "warn"
    assert not any(c["status"] in ("failed", "block") for c in checks)


def test_start_scan_blocks_warm_outside_scope_repo_before_launching_sandbox(
    user, workspace, settings
):
    from simulate.services.agent_connect import start_scan

    settings.HARNESS_AGENT_READING_ENABLED = True
    go_archive = _tarball(
        {
            "go.mod": "module example.com/adk-go\n\ngo 1.23\n",
            "main.go": "package main\nfunc main() {}\n",
        }
    )

    with (
        patch(
            "simulate.services.agent_connect._check_source",
            side_effect=lambda _org, _ws, src: dict(src),
        ),
        patch(
            "simulate.services.code_archives.stored_commit_archive",
            return_value=go_archive,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire"
        ) as cold_acquire,
        patch("simulate.tasks.agent_scans.schedule_agent_scan") as schedule_scan,
    ):
        with pytest.raises(HostedHarnessError) as exc_info:
            start_scan(
                organization=user.organization,
                workspace=workspace,
                user=user,
                source={
                    "kind": "github",
                    "repository": "google/adk-go",
                    "ref": "main",
                    "commit_sha": "d" * 40,
                    "visibility": "public",
                },
            )

    assert exc_info.value.code == "language_unsupported"
    assert exc_info.value.status_code == 422
    assert exc_info.value.details["attribution"] == "outside_scope"
    cold_acquire.assert_not_called()
    schedule_scan.assert_not_called()
    assert AgentScan.no_workspace_objects.count() == 0


def test_start_scan_cold_repo_does_not_clone_synchronously_and_worker_blocks_before_sandbox(
    user, workspace, settings
):
    from simulate.services.agent_connect import start_scan
    from simulate.services.agent_reading_sandbox import scan_source

    settings.HARNESS_AGENT_READING_ENABLED = True
    go_archive = _tarball(
        {
            "go.mod": "module example.com/adk-go\n\ngo 1.23\n",
            "main.go": "package main\nfunc main() {}\n",
        }
    )

    with (
        patch(
            "simulate.services.agent_connect._check_source",
            side_effect=lambda _org, _ws, src: dict(src),
        ),
        patch(
            "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire"
        ) as cold_acquire,
        patch("simulate.tasks.agent_scans.schedule_agent_scan"),
    ):
        scan = start_scan(
            organization=user.organization,
            workspace=workspace,
            user=user,
            source={
                "kind": "github",
                "repository": "google/adk-go",
                "ref": "main",
                "visibility": "public",
            },
        )
    cold_acquire.assert_not_called()

    with (
        patch("simulate.services.agent_reading_sandbox.require_harness_authoring"),
        patch(
            "simulate.services.agent_versions.branch_head_of",
            return_value="e" * 40,
        ),
        patch(
            "simulate.services.agent_reading_sandbox.acquire_source_archive",
            return_value=(go_archive, "e" * 40),
        ),
        patch("simulate.services.agent_reading_sandbox.run_reading") as run_reading,
    ):
        scan_source(scan.id)

    run_reading.assert_not_called()
    scan.refresh_from_db()
    assert scan.status == AgentScan.Status.FAILED
    assert (scan.failure or {}).get("code") == "language_unsupported"


def test_source_inspection_flag_off_keeps_preflight_and_scan_unchanged(
    client,  # noqa: F811
    user,
    workspace,
    settings,
):
    from simulate.services.agent_connect import start_scan

    settings.HARNESS_PREFLIGHT_SOURCE_INSPECTION_ENABLED = False
    settings.HARNESS_AGENT_READING_ENABLED = True
    go_archive = _tarball(
        {"go.mod": "module example.com/go\n", "main.go": "package main\n"}
    )

    with (
        patch("simulate.services.harness_provider._validate_known_hosted_egress"),
        patch("simulate.services.harness_provider._validate_phone_connectivity"),
        patch(
            "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
            return_value=(go_archive, "f" * 40),
        ),
        patch("simulate.services.harness_credential_probes.probe_all", return_value=[]),
    ):
        response = client.post(
            PREFLIGHT_URL,
            _repo(),
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == 200, response.content
    body = response.json()
    assert "elapsed_ms" not in body
    assert "source" not in body
    assert not any(c["id"].startswith("source.") for c in body["checks"])

    with (
        patch(
            "simulate.services.agent_connect._check_source",
            side_effect=lambda _org, _ws, src: dict(src),
        ),
        patch(
            "simulate.services.code_archives.stored_commit_archive",
            return_value=go_archive,
        ),
        patch("simulate.tasks.agent_scans.schedule_agent_scan"),
    ):
        scan = start_scan(
            organization=user.organization,
            workspace=workspace,
            user=user,
            source={
                "kind": "github",
                "repository": "google/adk-go",
                "ref": "main",
                "commit_sha": "f" * 40,
                "visibility": "public",
            },
        )
    assert scan.status == AgentScan.Status.PENDING


def test_monorepo_preflight_surfaces_source_candidates_for_subfolder_picker(
    client,  # noqa: F811
    workspace,
    settings,
    monkeypatch,
):
    monorepo_archive = _tarball(
        {
            "examples/travel/pyproject.toml": '[project]\nname = "travel"\n',
            "examples/travel/agent.py": "print('travel')\n",
            "examples/support/package.json": '{"name": "support"}',
            "examples/support/index.js": "console.log('support');\n",
        }
    )
    monkeypatch.setattr(
        "simulate.services.harness_credential_probes.probe_all", lambda _v: []
    )
    with (
        patch("simulate.services.harness_provider._validate_known_hosted_egress"),
        patch("simulate.services.harness_provider._validate_phone_connectivity"),
        patch(
            "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
            return_value=(monorepo_archive, "9" * 40),
        ),
    ):
        settings.HARNESS_SOURCE_SUBFOLDER_ENABLED = True
        resp_on = client.post(
            PREFLIGHT_URL,
            _repo(),
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
        settings.HARNESS_SOURCE_SUBFOLDER_ENABLED = False
        resp_off = client.post(
            PREFLIGHT_URL,
            _repo(),
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert resp_on.status_code == 200, resp_on.content
    body_on = resp_on.json()
    assert body_on["source"]["candidates"] == [
        "examples/support",
        "examples/travel",
    ]
    serializer = HarnessPreflightResponseSerializer(data=body_on)
    assert serializer.is_valid(), serializer.errors

    assert resp_off.status_code == 200, resp_off.content
    assert resp_off.json()["source"]["candidates"] == []


def _preflight(user, workspace, archive: bytes, agent: dict) -> list[dict]:
    with (
        patch(
            "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
            return_value=(archive, "d" * 40),
        ),
        patch(
            "simulate.services.harness_provider._preflight_credential_probe",
            return_value=[],
        ),
    ):
        checks, *_ = run_preflight_checks(
            user.organization,
            {
                "source": {"kind": "archive", "archive_artifact_id": "src-1"},
                "agent": {"secret_refs": {}, **agent},
            },
            workspace_id=workspace.id,
        )
    return checks


_AGENT_FILES = {
    "pyproject.toml": '[project]\nname = "lifecycle"\n',
    "main.py": "if __name__ == '__main__':\n    pass\n",
}


@pytest.mark.parametrize(
    ("declared", "connector", "blocked"),
    [
        ("retell", "vapi", True),
        ("vapi", "retell", True),
        ("vapi", "vapi", False),
        ("retell", "retell", False),
    ],
)
def test_environment_backed_preflight_checks_the_lifecycle_manifest_provider(
    user, workspace, declared, connector, blocked
):
    archive = _tarball(
        {**_AGENT_FILES, "deploy/alk.yaml": f"provider:\n  type: {declared}\n"}
    )

    checks = _preflight(
        user,
        workspace,
        archive,
        {
            "connector": connector,
            "mode": "environment_backed",
            "config": {"lifecycle_manifest": "deploy/alk.yaml"},
        },
    )

    manifest = [c for c in checks if c["id"] == "source.lifecycle_manifest"]
    if blocked:
        assert [c["status"] for c in manifest] == ["block"]
        assert manifest[0]["reason_code"] == "lifecycle_connector_mismatch"
        names = {"vapi": "Vapi", "retell": "Retell"}
        assert (
            f"declares a {names[declared]} agent, but this build is for "
            f"{names[connector]}" in manifest[0]["detail"]
        )
    else:
        assert [c["status"] for c in manifest] == ["pass"]


def test_lifecycle_manifest_defaults_to_the_repo_root_alk_yaml(user, workspace):
    archive = _tarball({**_AGENT_FILES, "alk.yaml": "provider:\n  type: retell\n"})

    checks = _preflight(
        user,
        workspace,
        archive,
        {"connector": "vapi", "mode": "environment_backed", "config": {}},
    )

    assert any(
        c["id"] == "source.lifecycle_manifest" and c["status"] == "block"
        for c in checks
    )


@pytest.mark.parametrize(
    ("mode", "config", "files"),
    [
        (
            "provider_import",
            {"assistant_id": "asst"},
            {"alk.yaml": "provider:\n  type: retell\n"},
        ),
        ("environment_backed", {}, {}),
        ("environment_backed", {}, {"alk.yaml": "provider: [unclosed\n"}),
        ("environment_backed", {}, {"alk.yaml": "- not a mapping\n"}),
        ("environment_backed", {}, {"alk.yaml": "provider:\n  name: x\n"}),
        (
            "environment_backed",
            {"lifecycle_manifest": "../alk.yaml"},
            {"alk.yaml": "provider:\n  type: retell\n"},
        ),
    ],
    ids=[
        "provider-import",
        "missing",
        "unparseable",
        "not-a-dict",
        "no-type",
        "traversal",
    ],
)
def test_lifecycle_manifest_without_a_declared_mismatch_adds_no_block(
    user, workspace, mode, config, files
):
    archive = _tarball({**_AGENT_FILES, **files})

    checks = _preflight(
        user, workspace, archive, {"connector": "vapi", "mode": mode, "config": config}
    )

    assert not any(c["id"] == "source.lifecycle_manifest" for c in checks)


@pytest.mark.parametrize(
    ("manifest_at", "blocked"), [("alk.yaml", True), ("agents/bot/alk.yaml", False)]
)
def test_lifecycle_manifest_is_read_from_the_repo_root_with_a_subfolder(
    user, workspace, manifest_at, blocked
):
    archive = _tarball(
        {
            **{f"agents/bot/{name}": text for name, text in _AGENT_FILES.items()},
            manifest_at: "provider:\n  type: retell\n",
        }
    )
    with (
        patch(
            "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
            return_value=(archive, "f" * 40),
        ),
        patch(
            "simulate.services.harness_provider._preflight_credential_probe",
            return_value=[],
        ),
    ):
        checks, *_ = run_preflight_checks(
            user.organization,
            {
                "source": {
                    "kind": "archive",
                    "archive_artifact_id": "src-1",
                    "subfolder": "agents/bot",
                },
                "agent": {
                    "connector": "vapi",
                    "mode": "environment_backed",
                    "config": {},
                    "secret_refs": {},
                },
            },
            workspace_id=workspace.id,
        )

    manifest = [c for c in checks if c["id"] == "source.lifecycle_manifest"]
    assert [c["status"] for c in manifest] == (["block"] if blocked else [])


def test_blocked_preflight_reports_the_files_it_read(user, workspace):
    archive = _tarball(
        {
            "pyproject.toml": '[project]\nname = "leaky"\n',
            "main.py": "print('hi')\n",
            "agent/config.py": 'API_KEY = "sk-liveSecretValue1234567890abcdef"\n',
        }
    )
    with patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(archive, "e" * 40),
    ):
        checks, readiness, *_ = run_preflight_checks(
            user.organization,
            {
                "source": {"kind": "archive", "archive_artifact_id": "src-1"},
                "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
            },
            workspace_id=workspace.id,
        )

    secret = next(c for c in checks if c["id"] == "source.secret_in_repo")
    assert secret["status"] == "block"
    assert readiness["report"]["scanned_files"] == 3


_TWO_ENTRYPOINTS = {
    "pyproject.toml": '[project]\nname = "multi"\n',
    "main_cli.py": "print('cli')\n",
    "main_server.py": "print('server')\n",
}


@pytest.mark.parametrize(
    ("agent", "warned"),
    [
        ({"connector": "vapi", "mode": "provider_import"}, False),
        ({"connector": "retell", "mode": "environment_backed"}, False),
        ({"connector": "retell_chat", "mode": "provider_import"}, False),
        ({"connector": "auto"}, True),
    ],
    ids=["vapi", "retell", "retell-chat", "code"],
)
def test_a_hosted_provider_build_has_no_entrypoint_choice(
    user, workspace, agent, warned
):
    checks = _preflight(
        user, workspace, _tarball(_TWO_ENTRYPOINTS), {"config": {}, **agent}
    )

    entry = [c for c in checks if c.get("reason_code") == "entrypoint_ambiguous"]
    assert bool(entry) is warned


@contextmanager
def _submit_gates(archive: bytes, *, commit: str = "a" * 40):
    """Stub non-source submit gates while running real source inspection and validation."""
    with ExitStack() as stack:
        stack.enter_context(
            patch("simulate.services.harness_provider._validate_known_hosted_egress")
        )
        stack.enter_context(
            patch(
                "simulate.services.harness_agent_changes.validate_github_source",
                return_value=None,
            )
        )
        stack.enter_context(
            patch("simulate.services.harness_provider._validate_phone_connectivity")
        )
        stack.enter_context(
            patch(
                "simulate.services.hosted_harness_gateway.platform_dialer_status",
                return_value={"available": True, "missing": []},
            )
        )
        stack.enter_context(
            patch("simulate.services.harness_usage.require_harness_run_usage")
        )
        stack.enter_context(
            patch("simulate.services.harness_usage.require_harness_source_call_usage")
        )
        stack.enter_context(
            patch(
                "simulate.services.harness_provider._preflight_credential_probe",
                return_value=[],
            )
        )
        stack.enter_context(
            patch(
                "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
                return_value=(archive, commit),
            )
        )
        start = stack.enter_context(
            patch("simulate.temporal.client.start_hosted_harness_gateway_workflow")
        )
        yield start


def test_direct_submit_blocks_go_archive_with_422_and_zero_jobs(
    client,  # noqa: F811
    workspace,
):
    go_archive = _tarball(
        {
            "go.mod": "module example.com/adk-go\n\ngo 1.23\n",
            "main.go": "package main\nfunc main() {}\n",
        }
    )
    with _submit_gates(go_archive) as start:
        response = _post(
            client,
            workspace,
            _body(values={"OPENAI_API_KEY": "sk-dummy-test-val"}),
        )

    assert response.status_code == 422, response.content
    body = response.json()
    assert body["error"] == "language_unsupported"
    assert body["reason_code"] == "language_unsupported"
    assert body["attribution"] == "outside_scope"
    assert {"path": "go.mod", "line": 1} in body["evidence"]
    assert HostedHarnessJob.no_workspace_objects.count() == 0
    start.assert_not_called()


def test_direct_submit_blocks_go_archive_before_credential_file_scan(
    client,  # noqa: F811
    workspace,
    settings,
):
    go_with_vertex_archive = _tarball(
        {
            "go.mod": "module example.com/adk-go\n\ngo 1.23\n",
            "main.go": "package main\nfunc main() {}\n",
            ".env.example": "GOOGLE_APPLICATION_CREDENTIALS=./sa.json\n",
        }
    )
    with _submit_gates(go_with_vertex_archive) as start:
        response = _post(
            client,
            workspace,
            _body(values={"OPENAI_API_KEY": "sk-dummy-test-val"}),
        )

    assert response.status_code == 422, response.content
    body = response.json()
    assert body["error"] == "language_unsupported"
    assert body["attribution"] == "outside_scope"
    assert HostedHarnessJob.no_workspace_objects.count() == 0
    start.assert_not_called()

    # Confirm the same archive hits the credential-file gate when static inspection is off.
    settings.HARNESS_PREFLIGHT_SOURCE_INSPECTION_ENABLED = False
    with _submit_gates(go_with_vertex_archive) as start_off:
        response_off = _post(
            client,
            workspace,
            _body(values={"OPENAI_API_KEY": "sk-dummy-test-val"}),
        )

    assert response_off.status_code == 422, response_off.content
    assert response_off.json()["error"] == "credential_file_required"
    assert HostedHarnessJob.no_workspace_objects.count() == 0
    start_off.assert_not_called()


def test_direct_submit_blocks_committed_secret_without_leaking_value(
    client,  # noqa: F811
    workspace,
    caplog,
):
    caplog.set_level(logging.DEBUG)
    leaked_secret = "sk-liveSecretValue1234567890abcdef"
    secret_archive = _tarball(
        {
            "pyproject.toml": '[project]\nname = "leaky"\n',
            "agent/config.py": f'API_KEY = "{leaked_secret}"\n',
        }
    )
    with _submit_gates(secret_archive) as start:
        response = _post(
            client,
            workspace,
            _body(values={"OPENAI_API_KEY": "sk-dummy-test-val"}),
        )

    assert response.status_code == 422, response.content
    assert leaked_secret not in response.content.decode("utf-8")
    assert leaked_secret not in caplog.text
    body = response.json()
    assert body["error"] == "secret_in_repo"
    assert body["reason_code"] == "secret_in_repo"
    assert body["attribution"] == "user_actionable"
    assert body["evidence"] == [{"path": "agent/config.py", "line": 1}]
    assert HostedHarnessJob.no_workspace_objects.count() == 0
    start.assert_not_called()


def test_direct_submit_allows_clean_python_archive(
    client,  # noqa: F811
    workspace,
):
    python_archive = _tarball(
        {
            "pyproject.toml": '[project]\nname = "clean"\n',
            "main.py": "print('ready')\n",
        }
    )
    with _submit_gates(python_archive) as start:
        response = _post(
            client,
            workspace,
            _body(values={"OPENAI_API_KEY": "sk-dummy-test-val"}),
        )

    assert response.status_code == 202, response.content
    assert HostedHarnessJob.no_workspace_objects.count() == 1
    start.assert_called_once()


def test_direct_submit_flag_off_allows_go_archive(
    client,  # noqa: F811
    workspace,
    settings,
):
    settings.HARNESS_PREFLIGHT_SOURCE_INSPECTION_ENABLED = False
    go_archive = _tarball(
        {
            "go.mod": "module example.com/adk-go\n\ngo 1.23\n",
            "main.go": "package main\nfunc main() {}\n",
        }
    )
    with _submit_gates(go_archive) as start:
        response = _post(
            client,
            workspace,
            _body(values={"OPENAI_API_KEY": "sk-dummy-test-val"}),
        )

    assert response.status_code == 202, response.content
    assert HostedHarnessJob.no_workspace_objects.count() == 1
    start.assert_called_once()


def test_direct_submit_idempotency_replay_returns_existing_job_after_flag_enabled(
    client,  # noqa: F811
    workspace,
    settings,
):
    go_archive = _tarball(
        {
            "go.mod": "module example.com/adk-go\n\ngo 1.23\n",
            "main.go": "package main\nfunc main() {}\n",
        }
    )
    payload = _body(values={"OPENAI_API_KEY": "sk-dummy-test-val"})
    idempotency_key = "replay-go-before-flag-on"

    settings.HARNESS_PREFLIGHT_SOURCE_INSPECTION_ENABLED = False
    with _submit_gates(go_archive) as first_start:
        first = _post(client, workspace, payload, key=idempotency_key)

    assert first.status_code == 202, first.content
    first_job_id = first.json()["job"]["job_id"]
    first_start.assert_called_once()

    settings.HARNESS_PREFLIGHT_SOURCE_INSPECTION_ENABLED = True
    with _submit_gates(go_archive) as replay_start:
        replayed = _post(client, workspace, payload, key=idempotency_key)

    assert replayed.status_code == 202, replayed.content
    assert replayed.json()["job"]["job_id"] == first_job_id
    assert HostedHarnessJob.no_workspace_objects.count() == 1
    replay_start.assert_called_once()
    assert replay_start.call_args.args[0] == first_job_id


@pytest.mark.parametrize("source_kind", ["remote", "provider", "website"])
def test_preflight_source_connectors_skips_non_repo_sources_when_refuse_blocked(
    user, workspace, source_kind
):
    payload = {
        "source": {"kind": source_kind},
        "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
    }
    with (
        patch(
            "simulate.services.harness_provider._acquire_preflight_source_archive"
        ) as acquire,
        patch(
            "simulate.services.harness_source_inspection.inspect_source"
        ) as inspect_mock,
    ):
        result = _preflight_source_connectors(
            user.organization, payload, workspace.id, refuse_blocked=True
        )

    assert result == ([], [], 0, [], [], [])
    acquire.assert_not_called()
    inspect_mock.assert_not_called()
