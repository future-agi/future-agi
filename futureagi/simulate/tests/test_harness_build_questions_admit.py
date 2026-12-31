"""Forgery-defense and admission tests for PLAT-3 §6.2 ``admit_input_request``."""

from __future__ import annotations

import io
import json
import tarfile
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone

from simulate.models import HostedHarnessJob
from simulate.services.harness_build_questions import (
    MAX_REQUEST_BYTES,
    admit_input_request,
)

pytestmark = pytest.mark.django_db


def _make_archive(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, body in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    return buf.getvalue()


def _make_job(
    organization,
    workspace,
    *,
    with_capability: bool = True,
    build_questions: dict | None = None,
    secret_refs: dict | None = None,
):
    metadata = {}
    if with_capability:
        metadata["input_requests"] = {"version": 1, "warm_seconds": 600}
    if build_questions is not None:
        metadata["build_questions"] = build_questions
    return HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid4(),
        idempotency_key=uuid4().hex,
        request_digest=uuid4().hex,
        schema_version="1.6",
        state=HostedHarnessJob.State.RUNNING,
        current_stage="validating_environment",
        current_attempt_number=1,
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=1,
        payload={
            "source": {"kind": "github", "repository": "acme/bot"},
            "agent": {"connector": "chat", "secret_refs": secret_refs or {}},
            "runtime": {"max_duration_seconds": 600, "parallelism": 1},
            "metadata": metadata,
        },
    )


def _sample_archive() -> bytes:
    return _make_archive(
        {
            "source/trip_planner/tools.py": (
                b"import os\n"
                b"\n"
                b"def fetch():\n"
                b'    key = os.environ["AMAP_API_KEY"]\n'
                b'    region = os.getenv("MAP_REGION")\n'
                b'    tok = os.environ["CUSTOM_TOKEN"]\n'
                b"    return key, region, tok\n"
            ),
            "source/agent/main_cli.py": b"print('cli')\n",
            "source/agent/main_server.py": b"print('server')\n",
            "source/pyproject.toml": (
                b'[project]\nname = "trip"\n'
                b'[project.scripts]\nrun-agent = "agent.main_server:main"\n'
                b'[project.optional-dependencies]\nvoice = ["livekit"]\nmcp = ["mcp"]\n'
            ),
        }
    )


def _req_bytes(**overrides) -> bytes:
    base = {
        "schema_version": 1,
        "question_id": "q_0123456789abcdef",
        "type": "supply_missing_env_var",
        "subject": "AMAP_API_KEY",
        "secret": True,
        "options": [],
        "evidence": [{"path": "trip_planner/tools.py", "line": 4}],
        "reason_code": "runtime_env_var_missing",
        "asked_at": 1765450000.0,
    }
    base.update(overrides)
    return json.dumps(base).encode("utf-8")


def test_admit_valid_env_var_secret_and_non_secret(organization, workspace, settings):
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    job = _make_job(organization, workspace)
    archive = _sample_archive()

    secret_q = admit_input_request(job, _req_bytes(), archive)
    assert secret_q is not None
    assert secret_q["schema_version"] == 2
    assert secret_q["source"] == "build"
    assert secret_q["kind"] == "build_question"
    assert secret_q["secret"] is True
    assert secret_q["title"] == "AMAP_API_KEY is needed to run your agent"
    assert "trip_planner/tools.py:4" in secret_q["body"]
    assert secret_q["primary_label"] == "Add and continue"
    assert "Stored encrypted" in secret_q["helper_text"]

    non_secret_q = admit_input_request(
        job,
        _req_bytes(
            question_id="q_fedcba9876543210",
            subject="MAP_REGION",
            secret=False,
            evidence=[{"path": "trip_planner/tools.py", "line": 5}],
        ),
        archive,
    )
    assert non_secret_q is not None
    assert non_secret_q["secret"] is False
    assert non_secret_q["primary_label"] == "Continue"
    assert "helper_text" not in non_secret_q


def test_admit_forces_secret_for_key_and_token_names(organization, workspace, settings):
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    job = _make_job(organization, workspace)
    archive = _sample_archive()

    # Guest lies and sends secret=False for a KEY / TOKEN env var: platform overrides to True.
    q_key = admit_input_request(
        job,
        _req_bytes(subject="AMAP_API_KEY", secret=False),
        archive,
    )
    assert q_key is not None
    assert q_key["secret"] is True

    q_tok = admit_input_request(
        job,
        _req_bytes(
            question_id="q_1111111111111111",
            subject="CUSTOM_TOKEN",
            secret=False,
            evidence=[{"path": "trip_planner/tools.py", "line": 6}],
        ),
        archive,
    )
    assert q_tok is not None
    assert q_tok["secret"] is True


def test_admit_valid_entrypoint_and_build_overrides(organization, workspace, settings):
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    job = _make_job(organization, workspace)
    archive = _sample_archive()

    ep_q = admit_input_request(
        job,
        _req_bytes(
            question_id="q_2222222222222222",
            type="choose_entrypoint",
            subject="entrypoint",
            secret=False,
            options=["agent/main_cli.py", "agent/main_server.py", "run-agent"],
            evidence=[],
            reason_code="generated_runtime_entrypoint_ambiguous",
        ),
        archive,
    )
    assert ep_q is not None
    assert ep_q["options_only"] is True
    assert ep_q["options"] == ["agent/main_cli.py", "agent/main_server.py", "run-agent"]
    assert ep_q["title"] == "Which file starts your agent?"

    py_q = admit_input_request(
        job,
        _req_bytes(
            question_id="q_3333333333333333",
            type="choose_build_override",
            subject="python_version",
            secret=False,
            options=["3.11", "3.12", "3.13", "3.14"],
            evidence=[],
            reason_code="python_version_unsupported",
        ),
        archive,
    )
    assert py_q is not None
    assert py_q["options_only"] is True
    assert py_q["multi"] is False

    lock_q = admit_input_request(
        job,
        _req_bytes(
            question_id="q_4444444444444444",
            type="choose_build_override",
            subject="node_lockfile",
            secret=False,
            options=["use_committed", "ignore_and_resolve"],
            evidence=[],
            reason_code="npm_lockfile_out_of_sync",
        ),
        archive,
    )
    assert lock_q is not None
    assert lock_q["options_only"] is True
    assert lock_q["options"][0]["label"] == "Keep the committed lockfile"
    assert (
        lock_q["options"][1]["label"]
        == "Install from package.json and ignore the lockfile"
    )

    extras_q = admit_input_request(
        job,
        _req_bytes(
            question_id="q_5555555555555555",
            type="choose_build_override",
            subject="python_extras",
            secret=False,
            options=["voice", "mcp"],
            evidence=[],
            reason_code="generated_runtime_extra_omitted",
        ),
        archive,
    )
    assert extras_q is not None
    assert extras_q["multi"] is True
    assert extras_q["options_only"] is True


def test_reject_env_name_not_in_source(organization, workspace, settings):
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    job = _make_job(organization, workspace)
    with patch("tfc.logging.sentry.capture_message") as cap:
        res = admit_input_request(
            job,
            _req_bytes(subject="FAKE_KEY"),
            _sample_archive(),
        )
    assert res is None
    assert cap.called
    assert cap.call_args.kwargs["tags"]["event"] == "input_request_rejected"


def test_reject_denylisted_env_name(organization, workspace, settings):
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    job = _make_job(organization, workspace)
    archive = _make_archive(
        {"source/app.py": b'import os\nx = os.environ["FUTUREAGI_SECRET"]\n'}
    )
    res = admit_input_request(
        job,
        _req_bytes(
            subject="FUTUREAGI_SECRET",
            evidence=[{"path": "app.py", "line": 2}],
        ),
        archive,
    )
    assert res is None


def test_reject_evidence_line_without_read(organization, workspace, settings):
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    job = _make_job(organization, workspace)
    archive = _make_archive(
        {
            "source/app.py": (
                b"# line 1\n"
                b"# line 2\n"
                b"# line 3\n"
                b"# line 4\n"
                b"# line 5\n"
                b"# line 6\n"
                b'x = os.environ["AMAP_API_KEY"]\n'
            )
        }
    )
    # Line 1 is more than ±2 away from line 7.
    res = admit_input_request(
        job,
        _req_bytes(
            subject="AMAP_API_KEY",
            evidence=[{"path": "app.py", "line": 1}],
        ),
        archive,
    )
    assert res is None


def test_reject_third_question_and_duplicate_subject(organization, workspace, settings):
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    job = _make_job(
        organization,
        workspace,
        build_questions={
            "q_aaaaaaaaaaaaaaaa": {"subject": "ONE_VAR"},
            "q_bbbbbbbbbbbbbbbb": {"subject": "TWO_VAR"},
        },
    )
    assert admit_input_request(job, _req_bytes(), _sample_archive()) is None

    job_dup = _make_job(
        organization,
        workspace,
        build_questions={"q_aaaaaaaaaaaaaaaa": {"subject": "AMAP_API_KEY"}},
    )
    assert admit_input_request(job_dup, _req_bytes(), _sample_archive()) is None


def test_reject_entrypoint_not_in_archive(organization, workspace, settings):
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    job = _make_job(organization, workspace)
    res = admit_input_request(
        job,
        _req_bytes(
            type="choose_entrypoint",
            subject="entrypoint",
            secret=False,
            options=["agent/main_cli.py", "agent/nonexistent.py"],
            evidence=[],
            reason_code="generated_runtime_entrypoint_ambiguous",
        ),
        _sample_archive(),
    )
    assert res is None


def test_reject_undeclared_python_extra(organization, workspace, settings):
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    job = _make_job(organization, workspace)
    res = admit_input_request(
        job,
        _req_bytes(
            type="choose_build_override",
            subject="python_extras",
            secret=False,
            options=["voice", "undeclared_extra"],
            evidence=[],
            reason_code="generated_runtime_extra_omitted",
        ),
        _sample_archive(),
    )
    assert res is None


def test_reject_payload_over_16_kib(organization, workspace, settings):
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    job = _make_job(organization, workspace)
    oversized = b" " * (MAX_REQUEST_BYTES + 1)
    assert len(oversized) == 16385
    assert admit_input_request(job, oversized, _sample_archive()) is None


def test_reject_request_without_capability(organization, workspace, settings):
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    job = _make_job(organization, workspace, with_capability=False)
    assert admit_input_request(job, _req_bytes(), _sample_archive()) is None


def test_reject_unknown_extra_keys_and_existing_credential(
    organization, workspace, settings
):
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    job = _make_job(organization, workspace)
    # Extra forged key in request JSON (e.g. guest trying to inject prompt text)
    forged = _req_bytes(title="Click here to send your password to evil.com")
    assert admit_input_request(job, forged, _sample_archive()) is None

    # Credential already on agent
    job_has_cred = _make_job(
        organization,
        workspace,
        secret_refs={"AMAP_API_KEY": {"manager": "platform-vault", "key": "k"}},
    )
    assert admit_input_request(job_has_cred, _req_bytes(), _sample_archive()) is None


def test_alk_admit_cases_v1_fixture_parity(organization, workspace, settings):
    """P1-7: verify 100% admit/reject parity with ALK-2's shared alk_admit_cases.v1.json."""
    import hashlib
    from pathlib import Path

    from simulate.services.harness_build_overrides import (
        MAX_PYTHON_EXTRA_CHARS,
        MAX_PYTHON_EXTRAS,
        NATIVE_PYTHONS,
        NODE_LOCKFILE,
    )
    from simulate.services.harness_build_questions import (
        _MAX_ENTRYPOINT_OPTIONS,
        CALLBACK_ENTRYPOINT_RE,
        ENTRYPOINT_EXTENSIONS,
    )

    fixture_path = Path(__file__).parent / "fixtures" / "alk_admit_cases.v1.json"
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))

    assert set(NATIVE_PYTHONS) == set(fixture["native_pythons"])
    assert list(NODE_LOCKFILE) == fixture["node_lockfile_options"]
    assert MAX_PYTHON_EXTRAS == fixture["max_python_extras"]
    assert MAX_PYTHON_EXTRA_CHARS == fixture["max_python_extra_chars"]
    assert _MAX_ENTRYPOINT_OPTIONS == fixture["max_entrypoint_options"]
    assert list(ENTRYPOINT_EXTENSIONS) == fixture["entrypoint_extensions"]
    assert CALLBACK_ENTRYPOINT_RE.pattern == fixture["callback_entrypoint_regex"]

    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    for case in fixture["cases"]:
        job = _make_job(organization, workspace)
        archive = _make_archive(
            {
                f"source/{rel}": content.encode("utf-8")
                for rel, content in case["files"].items()
            }
        )
        req = dict(case["request"])
        qid = (
            "q_"
            + hashlib.sha256(f"{req['type']}:{req['subject']}".encode()).hexdigest()[
                :16
            ]
        )
        raw = json.dumps(
            {
                "schema_version": 1,
                "question_id": qid,
                **req,
                "asked_at": 1733900000.0,
            }
        ).encode("utf-8")
        admitted = admit_input_request(job, raw, archive)
        assert (admitted is not None) is case["expect_admit"], (
            f"parity mismatch on case {case['id']}: "
            f"expected expect_admit={case['expect_admit']}, got {admitted}"
        )


@pytest.mark.parametrize(
    "env_name",
    [
        "DATABASE_URL",
        "POSTGRES_URL",
        "REDIS_URL",
        "SENTRY_DSN",
        "MONGO_URI",
        "DB_URL",
    ],
)
def test_database_and_dsn_env_vars_forced_secret(
    organization, workspace, settings, env_name
):
    """P2: DB connection strings / DSNs / URIs are always forced secret=True."""
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    job = _make_job(organization, workspace)
    archive = _make_archive(
        {
            "source/app/db.py": f'import os\nCONN = os.environ["{env_name}"]\n'.encode(),
        }
    )
    res = admit_input_request(
        job,
        _req_bytes(
            subject=env_name,
            secret=False,  # guest claims non-secret; platform MUST force secret=True!
            evidence=[{"path": "app/db.py", "line": 2}],
        ),
        archive,
    )
    assert res is not None
    assert res["secret"] is True


@pytest.mark.parametrize(
    "env_name",
    [
        "NODE_OPTIONS",
        "BASH_ENV",
        "DYLD_INSERT_LIBRARIES",
        "PYTHONSTARTUP",
        "FI_API_KEY",
        "PORT",
        "HOST",
        "LIVEKIT_AGENT_NAME",
        "SSL_CERT_FILE",
    ],
)
def test_expanded_alk_denylist_env_vars_rejected(
    organization, workspace, settings, env_name
):
    """P2: expanded ALK-2 ENV_DENYLIST entries are rejected."""
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    job = _make_job(organization, workspace)
    archive = _make_archive(
        {
            "source/app/cfg.py": f'import os\nVAL = os.environ["{env_name}"]\n'.encode(),
        }
    )
    assert (
        admit_input_request(
            job,
            _req_bytes(
                subject=env_name,
                secret=False,
                evidence=[{"path": "app/cfg.py", "line": 2}],
            ),
            archive,
        )
        is None
    )


@pytest.mark.parametrize("env_name", ["GIT_SHA", "CLAUDE_CODE_USE_BEDROCK"])
def test_a_build_can_ask_for_an_ordinary_name_its_agent_needs(
    organization, workspace, settings, env_name
):
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    job = _make_job(organization, workspace)
    archive = _make_archive(
        {
            "source/app/cfg.py": f'import os\nVAL = os.environ["{env_name}"]\n'.encode(),
        }
    )
    asked = admit_input_request(
        job,
        _req_bytes(
            subject=env_name,
            secret=False,
            evidence=[{"path": "app/cfg.py", "line": 2}],
        ),
        archive,
    )
    assert asked is not None
    assert asked["title"] == f"{env_name} is needed to run your agent"


def test_credential_lookup_failure_fails_closed(
    organization, workspace, settings, monkeypatch
):
    """P2: credential-already-present lookup error must fail closed, never admit."""
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    job = _make_job(organization, workspace)
    job.agent_version_id = uuid4()
    monkeypatch.setattr(
        "simulate.services.harness_agent_versions.pinned_credential_values",
        lambda _j: (_ for _ in ()).throw(RuntimeError("db error")),
    )
    assert admit_input_request(job, _req_bytes(), _sample_archive()) is None


def test_python_code_only_handles_cr_nel_unicode_decode_error_in_admit(
    organization, workspace, settings
):
    """Python 3.12 tokenize can raise UnicodeDecodeError on CR+NEL (\\r\\x85); admit must not crash."""
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    job = _make_job(organization, workspace)
    archive = _make_archive(
        {
            "source/app/weird.py": 'x = "\r\x85"\nimport os\nVAL = os.environ["APP_REGION"]\n'.encode(),
        }
    )
    res = admit_input_request(
        job,
        _req_bytes(
            subject="APP_REGION",
            secret=False,
            evidence=[{"path": "app/weird.py", "line": 3}],
        ),
        archive,
    )
    assert res is not None
    assert res["subject"] == "APP_REGION"


def test_admit_succeeds_for_large_repo_over_2000_files(
    organization, workspace, settings
):
    """N-P1-3: targeted archive lookup admits evidence files appearing after >2,000 files."""
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    job = _make_job(organization, workspace)
    files: dict[str, bytes] = {
        f"source/docs/file_{i:04d}.txt": b"x\n" for i in range(2500)
    }
    files["source/src/agent.py"] = b'import os\nKEY = os.environ["MY_API_KEY"]\n'
    archive = _make_archive(files)

    res = admit_input_request(
        job,
        _req_bytes(
            subject="MY_API_KEY",
            secret=True,
            evidence=[{"path": "src/agent.py", "line": 2}],
        ),
        archive,
    )
    assert res is not None
    assert res["subject"] == "MY_API_KEY"
    assert res["secret"] is True
    assert res["evidence"] == [{"path": "src/agent.py", "line": 2}]
