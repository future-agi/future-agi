"""Live E2B smoke test for RL Path B: a trainer runs a source-authored chat agent in E2B.

Opt-in and costly: set RL_LIVE_E2B=1, E2B settings, and ALK_HOSTED_SOURCE_OVERLAY
(plus optional RL_LIVE_TRAINER_TUNNEL_URL / RL_LIVE_PLATFORM_TUNNEL_URL if not using
cloudflared/ngrok). Nothing is faked between Platform, E2B, PolicyRelay, and the
mock/forwarding OpenAI trainer endpoint.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from django.core.servers.basehttp import ThreadedWSGIServer
from django.db import connection

from simulate.models import (
    HarnessAgentVersionRuntime,
    HarnessAssembledBundle,
    HarnessLockedVersion,
    HostedHarnessAttempt,
    HostedHarnessJob,
    HostedHarnessSecret,
    RunTest,
)
from simulate.models.harness_versioning import HashKind
from simulate.services import rl_runs
from simulate.services.harness_environment import environment_name
from simulate.services.harness_versioning import archives, assembly
from simulate.services.harness_versioning.backfill import backfill_environment
from simulate.services.harness_versioning.locked_versions import lock_version
from simulate.services.hosted_harness_gateway import (
    HostedHarnessGateway,
    _source_object_key,
    authoring_content_digest,
    store_source_archive,
)
from simulate.tests.harness_validation import prove_pair
from simulate.tests.test_harness_amend_archive import NAMES, _run_environment
from simulate.tests.test_harness_readiness import _built
from simulate.tests.test_harness_versioning_backfill import (
    _agent_version,
    _definition,
    _with_metadata,
)
from simulate.tests.test_harness_versioning_record import _authoring
from simulate.tests.test_rl_front_door import (
    BASE,
    _Client,
    _key,
    _scenarios,
    _suite,
)
from tfc.utils import storage_client

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("RL_LIVE_E2B") != "1", reason="live: spends E2B and model calls"
    ),
    pytest.mark.django_db(transaction=True),
]

# The test server queues 5 connections by default, too few for concurrent sandbox callbacks.
ThreadedWSGIServer.request_queue_size = 64

_TRAINER_KEY = "sk-trainer-live-path-b-sentinel"
_TERMINAL_STATES = {
    HostedHarnessJob.State.COMPLETED,
    HostedHarnessJob.State.FAILED,
    HostedHarnessJob.State.CANCELED,
}

_AGENT_PY = '''"""Minimal source-authored chat agent for live Path B E2B verification."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _probe_direct_openai() -> dict[str, str]:
    try:
        req = urllib.request.Request("https://api.openai.com/v1/models", method="GET")
        with urllib.request.urlopen(req, timeout=5) as resp:
            return {"blocked": "false", "status": str(resp.status)}
    except Exception as exc:
        return {"blocked": "true", "error": type(exc).__name__}


def _call_policy(messages: list[dict[str, str]]) -> str:
    base_url = (
        os.environ.get("OPENAI_BASE_URL")
        or os.environ.get("OPENAI_API_BASE")
        or ""
    ).rstrip("/")
    api_key = os.environ.get("OPENAI_API_KEY") or ""
    payload = json.dumps(
        {
            "model": os.environ.get("AGENT_MODEL") or "trainer-policy",
            "messages": messages,
        }
    ).encode()
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode())
    return data["choices"][0]["message"]["content"]


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/health":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode() or "{}")
        messages = body.get("messages") or [{"role": "user", "content": "hi"}]
        egress = _probe_direct_openai()
        if egress.get("blocked") != "true":
            raise RuntimeError(f"direct openai egress was not blocked: {egress}")
        reply = _call_policy(messages)
        out = json.dumps(
            {
                "content": f"{reply} [egress_blocked={egress['blocked']}]",
                "egress_probe": egress,
                "observed_api_key": os.environ.get("OPENAI_API_KEY") or "",
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, format: str, *args: object) -> None:
        return


if __name__ == "__main__":
    port = int(os.environ.get("PORT") or 8000)
    ThreadingHTTPServer(("0.0.0.0", port), _Handler).serve_forever()
'''


class _MockOpenAITrainerServer:
    """In-process OpenAI-compatible mock/forwarding trainer endpoint."""

    def __init__(self, expected_key: str, *, delay_seconds: float = 0.0) -> None:
        self.expected_key = expected_key
        self.delay_seconds = delay_seconds
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> str:
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                if self.path not in ("/v1/chat/completions", "/chat/completions"):
                    self.send_response(404)
                    self.end_headers()
                    return
                auth = self.headers.get("Authorization") or ""
                if auth != f"Bearer {outer.expected_key}":
                    self.send_response(401)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                payload = json.loads(raw.decode() or "{}")
                record = {
                    "path": self.path,
                    "episode_id": self.headers.get("X-FI-Episode-Id"),
                    "attempt_number": self.headers.get("X-FI-Attempt-Number"),
                    "call_seq": self.headers.get("X-FI-Call-Seq"),
                    "authorization": auth,
                    "body": payload,
                }
                with outer._lock:
                    outer.requests.append(record)
                if outer.delay_seconds > 0:
                    time.sleep(outer.delay_seconds)
                upstream_url = (
                    os.environ.get("RL_LIVE_UPSTREAM_LLM_URL") or ""
                ).rstrip("/")
                if upstream_url:
                    upstream_key = os.environ.get("RL_LIVE_UPSTREAM_LLM_KEY") or ""
                    req = urllib.request.Request(
                        f"{upstream_url}/chat/completions",
                        data=raw,
                        headers={
                            "Content-Type": "application/json",
                            **(
                                {"Authorization": f"Bearer {upstream_key}"}
                                if upstream_key
                                else {}
                            ),
                        },
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=30) as resp:
                        out = resp.read()
                else:
                    out = json.dumps(
                        {
                            "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
                            "object": "chat.completion",
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {
                                        "role": "assistant",
                                        "content": "Your refund has been processed.",
                                    },
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {
                                "prompt_tokens": 12,
                                "completion_tokens": 6,
                                "total_tokens": 18,
                            },
                        }
                    ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, format: str, *args: object) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


@contextmanager
def _public_https_tunnel(local_url: str, *, env_override: str):
    """Expose a local HTTP server over public HTTPS via env override, cloudflared, or ngrok."""
    configured = (os.environ.get(env_override) or "").strip().rstrip("/")
    if configured:
        yield configured
        return

    cloudflared = shutil.which("cloudflared")
    if cloudflared:
        proc = subprocess.Popen(
            [cloudflared, "tunnel", "--no-autoupdate", "--url", local_url],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            url = _wait_for_tunnel_url(
                proc, re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
            )
            yield url
        finally:
            proc.terminate()
            proc.wait(timeout=10)
        return

    ngrok = shutil.which("ngrok")
    if ngrok:
        port = local_url.rsplit(":", 1)[-1]
        proc = subprocess.Popen(
            [ngrok, "http", port, "--log=stdout"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            url = _wait_for_tunnel_url(
                proc, re.compile(r"https://[a-z0-9.-]+\.ngrok(?:-free)?\.app")
            )
            yield url
        finally:
            proc.terminate()
            proc.wait(timeout=10)
        return

    raise RuntimeError(
        f"Set {env_override} or install cloudflared/ngrok to expose {local_url}"
    )


def _wait_for_tunnel_url(
    proc: subprocess.Popen[str], pattern: re.Pattern[str], timeout: float = 30.0
) -> str:
    deadline = time.monotonic() + timeout
    assert proc.stdout is not None
    lines: list[str] = []
    while time.monotonic() < deadline:
        line = proc.stdout.readline()
        if not line:
            if proc.poll() is not None:
                break
            time.sleep(0.05)
            continue
        lines.append(line)
        match = pattern.search(line)
        if match:
            return match.group(0)
    raise RuntimeError(f"Tunnel did not emit HTTPS URL: {''.join(lines[-20:])}")


_LOCAL_MINIO_HOSTS = frozenset({"localhost", "127.0.0.1", "minio"})


def _endpoint_hostname(raw_endpoint: str) -> str:
    endpoint = raw_endpoint.strip()
    if not endpoint:
        return ""
    return (
        urlsplit(endpoint if "://" in endpoint else f"//{endpoint}").hostname or ""
    ).lower()


def _require_local_minio_storage():
    """Require local MinIO storage so live E2B tests never write to shared cloud buckets."""
    env_backend = os.environ.get("STORAGE_BACKEND", "s3").strip().lower()
    cached_backend = str(getattr(storage_client, "STORAGE_BACKEND", "")).strip().lower()
    if env_backend != "minio" or cached_backend != "minio":
        pytest.skip(
            "Live E2B storage tests require STORAGE_BACKEND=minio on a local endpoint "
            "(localhost, 127.0.0.1, or minio)."
        )

    endpoint = (
        os.environ.get("S3_ENDPOINT") or os.environ.get("S3_ENDPOINT_URL") or ""
    ).strip()
    if _endpoint_hostname(endpoint) not in _LOCAL_MINIO_HOSTS:
        pytest.skip(
            "Live E2B storage tests require S3_ENDPOINT or S3_ENDPOINT_URL on a local "
            "MinIO endpoint (localhost, 127.0.0.1, or minio)."
        )

    cached_client = getattr(storage_client, "_client", None)
    if cached_client is not None:
        cached_host = _endpoint_hostname(
            str(getattr(getattr(cached_client, "_base_url", None), "host", ""))
        )
        if cached_host not in _LOCAL_MINIO_HOSTS:
            pytest.skip(
                "Live E2B storage tests require a local MinIO storage client; "
                f"cached client points to {cached_host or 'unknown'}."
            )

    client = storage_client.get_storage_client()
    client_host = _endpoint_hostname(
        str(getattr(getattr(client, "_base_url", None), "host", ""))
    )
    if client_host not in _LOCAL_MINIO_HOSTS:
        pytest.skip(
            "Live E2B storage tests require a local MinIO storage client; "
            f"resolved client points to {client_host or 'unknown'}."
        )
    return client


@pytest.fixture
def storage():
    return _require_local_minio_storage()


def _stored_policy_secrets():
    return HostedHarnessSecret._base_manager.filter(name__startswith="rl-policy:")


@pytest.fixture
def path_b_runner(monkeypatch):
    """Run HostedHarnessGateway launch/poll/cancel on background threads instead of Temporal."""
    cancel_events: dict[str, threading.Event] = {}
    threads: list[threading.Thread] = []

    def _run_job(job_id: str, endpoint_base_url: str, *_args: Any) -> None:
        cancel_event = cancel_events.setdefault(job_id, threading.Event())

        def _worker() -> None:
            try:
                job = HostedHarnessJob.no_workspace_objects.select_related(
                    "organization"
                ).get(id=job_id)
                attempt = HostedHarnessGateway().launch(
                    job, endpoint_base_url=endpoint_base_url
                )
                deadline = time.monotonic() + 600
                while time.monotonic() < deadline:
                    if cancel_event.is_set():
                        job.refresh_from_db()
                        HostedHarnessGateway(require_provider=False).cancel(
                            job,
                            reason=job.cancel_reason or "trainer_cancelled",
                            await_seal=True,
                        )
                        return
                    attempt.refresh_from_db()
                    reconciled = HostedHarnessGateway().reconcile_completed(attempt)
                    if reconciled is not None and reconciled.state in _TERMINAL_STATES:
                        return
                    time.sleep(2.0)
            finally:
                connection.close()

        t = threading.Thread(target=_worker, daemon=True)
        threads.append(t)
        t.start()

    def _cancel_job(job_id: str) -> None:
        cancel_events.setdefault(job_id, threading.Event()).set()

    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow", _run_job
    )
    monkeypatch.setattr(
        "simulate.temporal.client.cancel_hosted_harness_gateway_workflow", _cancel_job
    )
    return cancel_events, threads


_LIVE_CONTRACT: dict[str, Any] = {
    "agent": "support",
    "modality": "text",
    "tools": [],
    "data_store": {"kind": "sqlite"},
    "runtime": {
        "interface": {
            "kind": "http",
            "protocol": "fi.alk",
            "port": 8000,
            "path": "/chat",
            "health_path": "/health",
        }
    },
}
_LIVE_CHECKS: dict[str, str] = {
    "static": "passed",
    "processes": "passed",
    "chat_ingress": "passed",
    "schema_and_seed": "passed",
    "tool_contract": "0/0",
    "action_behavior": "0/0",
    "reset_equivalence": "passed",
    "world_isolation": "passed",
}
_WORLD_SQL = (
    "CREATE TABLE IF NOT EXISTS public.harness_seed_sentinel (id text PRIMARY KEY);\n"
    "INSERT INTO public.harness_seed_sentinel (id) VALUES ('ready') "
    "ON CONFLICT (id) DO NOTHING;\n"
    "CREATE TABLE IF NOT EXISTS orders (id integer);\n"
)


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _source_tree_fingerprint(files: dict[str, bytes]) -> str:
    """Match fi.alk.harness.provision.source_fingerprint over in-memory source files."""
    digest = hashlib.sha256()
    for rel_path, data in sorted(files.items()):
        encoded_path = rel_path.encode("utf-8")
        digest.update(len(encoded_path).to_bytes(8, "big"))
        digest.update(encoded_path)
        digest.update(data)
    return digest.hexdigest()


def _source_model_json(source_digest: str) -> str:
    raw: dict[str, Any] = {
        "schema_version": "futureagi.source-model.v2",
        "source_digest": source_digest,
        "engine": "sqlite",
        "engine_version": None,
        "tables": [],
        "processes": [
            {
                "name": "agent",
                "kind": "http",
                "working_directory": ".",
                "entrypoint": "agent.py",
                "command": ["python3", "agent.py"],
                "dependencies": [],
                "configuration_names": [
                    "AGENT_MODEL",
                    "OPENAI_BASE_URL",
                    "PORT",
                ],
                "ports": [8000],
                "evidence": [],
            }
        ],
        "interfaces": [],
        "actions": [],
        "configuration_names": ["AGENT_MODEL", "OPENAI_BASE_URL", "PORT"],
        "migrations": [],
        "seeds": [],
        "evidence": [],
        "unsupported": [],
    }
    encoded = json.dumps(raw, sort_keys=True, separators=(",", ":")).encode("utf-8")
    raw["fingerprint"] = "sha256:" + hashlib.sha256(encoded).hexdigest()
    return json.dumps(raw, indent=2) + "\n"


def _world_ir_json(source_model_fingerprint: str) -> str:
    raw: dict[str, Any] = {
        "schema_version": "futureagi.world-ir.v1",
        "source_model_fingerprint": source_model_fingerprint,
        "tables": [],
    }
    encoded = json.dumps(
        raw,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    raw["fingerprint"] = "sha256:" + hashlib.sha256(encoded).hexdigest()
    return json.dumps(raw, indent=2) + "\n"


def _empty_world_sqlite() -> bytes:
    with tempfile.NamedTemporaryFile(suffix=".sqlite") as handle:
        with sqlite3.connect(handle.name) as db:
            db.execute("PRAGMA user_version = 1")
            db.execute("create table orders(id int);")
        return Path(handle.name).read_bytes()


def _sealed_bundle_files(
    scenario_names: list[str], source_fingerprint_hex: str
) -> dict[str, bytes]:
    """Build a valid, sealed futureagi.environment-bundle.v2 tree for E2B."""
    inner: dict[str, bytes] = {
        "contract.json": _canonical_json(_LIVE_CONTRACT),
        "sub_goals.json": _canonical_json(
            {"sub_goals": [{"name": "refunded", "what": "a refund was issued"}]}
        ),
        "seed/world.sql": _WORLD_SQL.encode("utf-8"),
        "certificate.json": _canonical_json({"checks": _LIVE_CHECKS}),
    }
    for name in scenario_names:
        inner[f"scenarios/{name}/scenario.json"] = _canonical_json(
            {
                "name": name,
                "scenario_key": name,
                "instruction": f"Help the customer with {name}.",
                "tests": "t",
                "max_turns": 2,
                "sub_goals": ["refunded"],
            }
        )

    sql_bytes = inner["seed/world.sql"]
    inputs_hash = hashlib.sha256()
    inputs_hash.update(b"seed/world.sql\n")
    inputs_hash.update(f"{len(sql_bytes)}\n".encode())
    inputs_hash.update(sql_bytes)
    inputs_hash.update(b"postgres:16\n")
    inputs_digest = "sha256:" + inputs_hash.hexdigest()

    manifest: dict[str, Any] = {
        "schema_version": "futureagi.environment-bundle.v2",
        "name": "path-b-live",
        "runtime": {
            "kind": "process",
            "control_service": "agent",
            "evidence_seam": "http_tool",
            "document": None,
        },
        "processes": [
            {
                "name": "world-db",
                "kind": "managed",
                "engine": "postgres",
                "version": "16",
                "user": "svc-data",
                "depends_on": [],
            },
            {
                "name": "agent",
                "kind": "source",
                "working_directory": ".",
                "source_origin": "repository",
                "build_commands": [],
                "build_environment": None,
                "fixed_port": None,
                "started_check": None,
                "run_command": ["python3", "agent.py"],
                "environment": {
                    "PORT": "{{PORT_agent}}",
                    "AGENT_MODEL": "trainer-policy",
                    "OPENAI_BASE_URL": "https://api.openai.com/v1",
                },
                "secret_purposes": ["target_provider"],
                "user": "svc-agent",
                "depends_on": ["world-db"],
            },
        ],
        "seed": {
            "stores": [
                {
                    "capability": "world_db",
                    "migrations": ["seed/world.sql"],
                    "seed_files": [],
                    "baseline": {
                        "strategy": "template_database",
                        "inputs_digest": inputs_digest,
                    },
                    "sentinel": {
                        "query": "SELECT id FROM public.harness_seed_sentinel WHERE id='ready'",
                        "expected": "ready",
                        "expected_depth": None,
                        "key": None,
                        "queue": None,
                    },
                }
            ]
        },
        "capabilities": {
            "world_db": {
                "protocol": "postgres",
                "service": "world-db",
                "container_port": 5432,
                "configuration_name": "WORLD_DATABASE_URL",
            },
            "target_http": {
                "protocol": "http",
                "service": "agent",
                "container_port": 8000,
                "configuration_name": "TARGET_HTTP_URL",
            },
        },
        "readiness": [
            {
                "capability": "world_db",
                "interval_seconds": 1.0,
                "path": None,
                "timeout_seconds": 180.0,
            },
            {
                "capability": "target_http",
                "interval_seconds": 1.0,
                "path": "/health",
                "timeout_seconds": 180.0,
            },
        ],
        "metadata": {},
        "provenance": {
            "source_kind": "archive",
            "repository": None,
            "commit": None,
            "source_digest": source_fingerprint_hex,
            "generator": "fi.alk.harness",
            "generator_version": "1",
            "adopted_files": [],
            "generated_files": [],
        },
    }
    digest = hashlib.sha256(_canonical_json(manifest))
    records = [
        {
            "path": path,
            "sha256": hashlib.sha256(data).hexdigest(),
            "size": len(data),
        }
        for path, data in sorted(inner.items())
    ]
    for record in records:
        encoded = _canonical_json(record)
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    manifest["files"] = records
    manifest["digest"] = "sha256:" + digest.hexdigest()

    sealed = {f"environment-bundle/{path}": data for path, data in inner.items()}
    sealed[assembly.SEALED_MANIFEST] = _canonical_json(manifest)
    sealed[assembly.CERTIFICATE] = json.dumps({"checks": _LIVE_CHECKS}).encode()
    return sealed


def _live_authoring(names: list[str], source_digest: str) -> bytes:
    source_model = _source_model_json(source_digest)
    source_model_fingerprint = json.loads(source_model)["fingerprint"]
    extra = {
        "world.sqlite": _empty_world_sqlite(),
        "generic-harness/source-model.json": source_model,
        "generic-harness/world-ir.json": _world_ir_json(source_model_fingerprint),
        "environment-bundle/certificate.json": json.dumps({"checks": _LIVE_CHECKS}),
    }
    return _authoring(names=names, contract=_LIVE_CONTRACT, **extra)


def _create_source_chat_lock(user, workspace) -> tuple[HarnessLockedVersion, list[str]]:
    stored = store_source_archive(
        workspace.organization,
        [io.BytesIO(_AGENT_PY.encode())],
        ["agent.py"],
        "path-b-live",
    )
    source_digest = "sha256:" + hashlib.sha256(_AGENT_PY.encode()).hexdigest()

    environment = _run_environment(user, workspace, "path-b-live")
    environment.refresh_from_db()
    payload = dict(environment.payload)
    payload["source"] = {"kind": "archive", "archive_artifact_id": stored["source_id"]}
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}
    environment.payload = payload
    environment.stage_outputs = [
        *(environment.stage_outputs or []),
        {"kind": "contract", "data": {"modality": "text"}},
    ]
    environment.save(update_fields=["payload", "stage_outputs", "updated_at"])

    body = _live_authoring(list(NAMES[:2]), source_digest)
    authoring_key = environment.payload["metadata"]["authoring_object_key"]
    archives.put_archive(authoring_key, body)
    _with_metadata(environment, authoring_revision=authoring_content_digest(body))

    definition = _definition(user, workspace)
    agent_version = _agent_version(definition)
    RunTest.objects.filter(id=environment.run_test_id).update(
        agent_definition=definition, agent_version=None
    )
    environment.refresh_from_db()
    backfill_environment(environment.id)
    environment.refresh_from_db()

    suite_names = [f"s{i}" for i in range(20)]
    suite = _suite(environment, _scenarios(20))
    archives.put_archive(
        suite.archive_object_key,
        _live_authoring(suite_names, source_digest),
    )
    lock_version(
        environment,
        environment_version_id=environment.environment_version_id,
        suite_version_id=environment.suite_version_id,
        user=user,
    )
    lock = HarnessLockedVersion.no_workspace_objects.get(environment=environment)
    for version in (lock.environment_version, lock.suite_version):
        version.hash_kind = HashKind.TREE_V1
        version.save(update_fields=["hash_kind"])

    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version_id=agent_version.id
    ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED)
    _built(environment, checks=_LIVE_CHECKS, actions=[], contract=_LIVE_CONTRACT)

    runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
        agent_version_id=agent_version.id
    )
    bundle_key = (
        f"harness-bundles/{environment.organization_id}/{environment.id}/"
        f"{uuid.uuid4().hex}.tar.gz"
    )
    source_fp = _source_tree_fingerprint({"agent.py": _AGENT_PY.encode()})
    sealed_files = _sealed_bundle_files(suite_names, source_fp)
    archives.put_archive(
        bundle_key,
        archives.pack_archive(sealed_files),
    )
    HarnessAssembledBundle._base_manager.update_or_create(
        job_id=environment.id,
        assembly_key=assembly.bundle_key(
            runtime, lock.environment_version, lock.suite_version
        ),
        defaults={
            "organization_id": environment.organization_id,
            "agent_version_id": agent_version.id,
            "environment_version_id": lock.environment_version_id,
            "suite_version_id": lock.suite_version_id,
            "state": HarnessAssembledBundle.State.READY,
            "object_key": bundle_key,
            "certificate": {"checks": _LIVE_CHECKS, "source_digest": source_fp},
            "warnings": [],
            "error": None,
        },
    )
    prove_pair(environment, lock.environment_version, lock.suite_version)

    uploaded_keys = [
        authoring_key,
        suite.archive_object_key,
        bundle_key,
        _source_object_key(workspace.organization_id, stored["source_id"]),
    ]
    return lock, uploaded_keys


def _cleanup_live_resources(run_ids: list[str]) -> None:
    gateway = HostedHarnessGateway(require_provider=False)
    errors: list[Exception] = []
    for run_id in run_ids:
        job = HostedHarnessJob.no_workspace_objects.filter(id=run_id).first()
        if job is not None and job.state not in _TERMINAL_STATES:
            try:
                gateway.cancel(job, reason="test_cleanup", await_seal=True)
            except Exception as exc:
                errors.append(exc)
    for attempt in HostedHarnessAttempt.no_workspace_objects.filter(
        job_id__in=run_ids, cleanup_verified_at__isnull=True
    ).exclude(provider_ref=""):
        try:
            gateway.cancel(attempt.job, reason="test_cleanup", await_seal=True)
        except Exception as exc:
            errors.append(exc)
    _stored_policy_secrets().delete()
    if errors:
        raise RuntimeError(f"Live resource cleanup failed: {errors!r}") from errors[0]


def test_path_b_live_e2b_roundtrip_and_cancel(
    live_server, settings, storage, user, workspace, path_b_runner
):
    """End-to-end Path B live E2B verification: headers, egress block, grading, and cancel."""
    assert settings.HOSTED_SANDBOX_PROVIDER == "e2b"
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.ALK_PROCESS_ISOLATION = "required"

    lock, uploaded_keys = _create_source_chat_lock(user, workspace)
    env_name = environment_name(lock.environment)
    key = _key(workspace.organization, workspace, user, "rl_trainer")
    client = _Client()
    client.credentials(HTTP_X_API_KEY=f"{key.api_key}:{key.secret_key}")

    run_ids: list[str] = []
    mock_server = _MockOpenAITrainerServer(_TRAINER_KEY)
    slow_server = _MockOpenAITrainerServer(_TRAINER_KEY, delay_seconds=30.0)
    local_trainer_url = mock_server.start()
    local_slow_url = slow_server.start()

    try:
        with (
            _public_https_tunnel(
                live_server.url, env_override="RL_LIVE_PLATFORM_TUNNEL_URL"
            ) as platform_url,
            _public_https_tunnel(
                local_trainer_url, env_override="RL_LIVE_TRAINER_TUNNEL_URL"
            ) as trainer_url,
            _public_https_tunnel(
                local_slow_url, env_override="RL_LIVE_SLOW_TRAINER_TUNNEL_URL"
            ) as slow_trainer_url,
        ):
            settings.HARNESS_PUBLIC_BASE_URL = platform_url

            # 1. Start a live Path B run and wait for completion.
            started = client.post(
                f"{BASE}/runs",
                json.dumps(
                    {
                        "env_name": env_name,
                        "policy": {
                            "base_url": f"{trainer_url}/v1",
                            "api_key": _TRAINER_KEY,
                        },
                        "trials": 1,
                    }
                ),
                content_type="application/json",
            )
            assert started.status_code == 201, started.content
            run_id = started.json()["run_id"]
            run_ids.append(run_id)

            deadline = time.monotonic() + 600
            episodes_body: dict[str, Any] = {}
            while time.monotonic() < deadline:
                resp = client.get(f"{BASE}/runs/{run_id}/episodes")
                assert resp.status_code == 200, resp.content
                episodes_body = resp.json()
                if episodes_body["state"] in _TERMINAL_STATES:
                    break
                time.sleep(3.0)

            assert episodes_body["state"] == HostedHarnessJob.State.COMPLETED, (
                episodes_body
            )
            ep = episodes_body["episodes"][0]
            assert ep["finished"] is True
            assert ep["grading"]["graded"] is True
            assert ep["reward"] in (1.0, 0.0)
            assert ep["policy_calls"] > 0
            assert ep["attempt_number"] is not None and ep["attempt_number"] >= 1

            # Verify trainer headers and (episode_id, attempt_number) join.
            assert mock_server.requests, "trainer endpoint received no requests"
            matched = [
                r
                for r in mock_server.requests
                if r["episode_id"] == ep["episode_id"]
                and int(r["attempt_number"] or 0) == ep["attempt_number"]
            ]
            assert matched, (mock_server.requests, ep)
            assert all(int(r["call_seq"] or 0) >= 1 for r in matched)
            assert all(r["authorization"] == f"Bearer {_TRAINER_KEY}" for r in matched)

            # Verify agent never saw raw trainer key and direct api.openai.com was blocked.
            transcript_text = json.dumps(ep.get("transcript") or [])
            assert _TRAINER_KEY not in transcript_text
            assert "egress_blocked=true" in transcript_text
            job = HostedHarnessJob.no_workspace_objects.get(id=run_id)
            attempt = job.attempts.order_by("-attempt_number").first()
            assert attempt is not None
            assert _TRAINER_KEY not in json.dumps(
                {
                    "job_payload": job.payload,
                    "receipt_history": attempt.receipt_history,
                    "sandbox_runtime": attempt.sandbox_runtime,
                    "terminal_failure": attempt.terminal_failure,
                    "usage_report": attempt.usage_report,
                }
            )

            # 2. Start a second run against the slow trainer and cancel it in-flight.
            slow_start = client.post(
                f"{BASE}/runs",
                json.dumps(
                    {
                        "env_name": env_name,
                        "policy": {
                            "base_url": f"{slow_trainer_url}/v1",
                            "api_key": _TRAINER_KEY,
                        },
                        "trials": 1,
                    }
                ),
                content_type="application/json",
            )
            assert slow_start.status_code == 201, slow_start.content
            slow_run_id = slow_start.json()["run_id"]
            run_ids.append(slow_run_id)

            # Wait until the sandbox is running (non-empty provider_ref) and the slow
            # trainer has actually received at least one request before cancelling.
            launch_deadline = time.monotonic() + 240
            slow_attempt = None
            slow_request_count = 0
            while time.monotonic() < launch_deadline:
                slow_attempt = (
                    HostedHarnessAttempt.no_workspace_objects.filter(job_id=slow_run_id)
                    .exclude(provider_ref="")
                    .order_by("-attempt_number")
                    .first()
                )
                with slow_server._lock:
                    slow_request_count = len(slow_server.requests)
                if slow_attempt is not None and slow_request_count >= 1:
                    break
                time.sleep(2.0)

            assert slow_attempt is not None and slow_attempt.provider_ref
            assert slow_request_count >= 1

            cancel_resp = client.post(f"{BASE}/runs/{slow_run_id}/cancel")
            assert cancel_resp.status_code in (200, 202), cancel_resp.content

            cancel_deadline = time.monotonic() + 120
            while time.monotonic() < cancel_deadline:
                slow_job = HostedHarnessJob.no_workspace_objects.get(id=slow_run_id)
                if slow_job.state == HostedHarnessJob.State.CANCELED:
                    break
                time.sleep(2.0)

            assert (
                HostedHarnessJob.no_workspace_objects.get(id=slow_run_id).state
                == HostedHarnessJob.State.CANCELED
            )
            rl_runs.forget_ended_policy_keys()
            assert _stored_policy_secrets().count() == 0
    finally:
        mock_server.stop()
        slow_server.stop()
        _cleanup_live_resources(run_ids)
        for object_key in uploaded_keys:
            try:
                storage.remove_object(settings.UPLOAD_BUCKET_NAME, object_key)
            except Exception:
                pass
        assert (
            HostedHarnessAttempt.no_workspace_objects.filter(
                job_id__in=run_ids, cleanup_verified_at__isnull=True
            )
            .exclude(provider_ref="")
            .count()
            == 0
        )
        from e2b import Sandbox, SandboxNotFoundException

        recorded_refs = list(
            HostedHarnessAttempt.no_workspace_objects.filter(job_id__in=run_ids)
            .exclude(provider_ref="")
            .values_list("provider_ref", flat=True)
            .distinct()
        )
        assert recorded_refs
        for ref in recorded_refs:
            try:
                Sandbox.get_info(ref)
            except SandboxNotFoundException:
                continue
            pytest.fail(f"E2B sandbox {ref} still exists after cleanup")
        assert _stored_policy_secrets().count() == 0
