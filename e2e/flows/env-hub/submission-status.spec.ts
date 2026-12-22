import { createHash, randomUUID } from 'node:crypto';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import type { Locator, Page, TestInfo } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import type { TestActor } from '../../lib/provisioning';
import { resolveBackendContainer, runSeedScript, seedSuffix } from '../../lib/simulate-seed';
import { POLL, type StateProbe } from '../../lib/state-probe';

// One browser action's first-paint budget (e2e/README.md).
const UI_READY = 60_000;
const THEME_SETTLE_TIMEOUT = 15_000;

const DESKTOP_VIEWPORT = { width: 1440, height: 900 } as const;
const MOBILE_VIEWPORT = { width: 390, height: 844 } as const;
const CAPTURE_COLOR_SCHEMES = ['light', 'dark'] as const;
const CAPTURE_VIEWPORTS = [
  { label: '1440', size: DESKTOP_VIEWPORT },
  { label: '390', size: MOBILE_VIEWPORT },
] as const;

// Pinned from frontend/src/routes/paths.js, futureagi/simulate/urls.py, and futureagi/simulate/views/env_hub.py.
const SUBMISSION_ROUTE_PREFIX = '/dashboard/simulate/environments/submissions/';
const SUBMISSION_API_PREFIX = '/simulate/api/hub/submissions/';
const PUBLISHER_CLAIM_API = '/simulate/api/hub/publishers/';
const UNMEASURED_LABEL = 'not measured';

// Pinned from futureagi/simulate/serializers/env_hub.py (_STATIC_CHECK_SPECS, _CERT_CHECK_SPECS, _CODE_FIX_HINTS).
const STATIC_CHECK_IDS = [
  'S1',
  'S2',
  'S3',
  'S4',
  'S5',
  'S6',
  'S7',
  'S8',
  'S9',
  'S10',
] as const;
const CERTIFICATION_CHECK_IDS = [
  'C1',
  'C2',
  'C3',
  'C4',
  'C5',
  'C6',
  'C7',
  'C8',
] as const;
const REFERENCE_FAILS_BANNER_FIX =
  'Fix the environment or reference solver so three consecutive reference runs pass.';

const CERTIFICATION_STATUS = {
  PENDING: 'pending',
  CERTIFYING: 'certifying',
  CERTIFIED: 'certified',
  REJECTED: 'rejected',
} as const;

// Pinned from futureagi/simulate/services/env_hub/certification.py (CertificationErrorCode).
const CERTIFICATION_ERROR_CODE = {
  CERTIFICATION_IN_PROGRESS: 'env_hub_certification_in_progress',
} as const;

const CHECK_STATUS = {
  WAITING: 'waiting',
  PASSED: 'passed',
  FAILED: 'failed',
  NOT_CHECKED: 'not_checked',
} as const;

// Pinned from frontend/src/sections/simulate/environments/hub/SubmissionStatusPage.jsx and CheckList.jsx.
const TEST_ID = {
  STATUS_PAGE: 'submission-status-page',
  CERTIFICATION_STATUS: 'submission-certification-status',
  SAMPLE_SIZE: 'submission-sample-size',
  FAILURE_BANNER: 'submission-failure-banner',
  FAILURE_REASON: 'submission-failure-reason',
  FAILURE_FIX: 'submission-failure-fix',
  STATIC_CHECKS: 'static-checks-section',
  CERTIFICATION_CHECKS: 'certification-checks-section',
} as const;

const VERSION_NUMBER = '1.0.0';
const VERSION_SEMVER_KEY = '000001.000000.000000';
const LICENSE_SPDX = 'Apache-2.0';
const FORBIDDEN_LICENSE_SPDX = 'CC-BY-ND-4.0';
const LICENSE_NOTICE = 'Copyright E2E Organization. Licensed under Apache-2.0.';
const DIGEST_RE = /^sha256:[0-9a-f]{64}$/;

interface ClaimedPublisherPayload {
  id: string;
  handle: string;
  display_name: string;
  kind: string;
  organization_id: string | null;
}

interface SubmissionAcceptedPayload {
  id: string;
  ref: string;
  handle: string;
  name: string;
  version: string;
  visibility: string;
  packaging_kind: string;
  runtime_kind: string;
  package_digest: string;
  archive_sha256: string;
  certification_status: string;
  checks: Array<{ id: string; status: string; detail: string }>;
}

interface SubmissionDetailPayload {
  id: string;
  certification_status: string;
}

interface PreparedArchivesResult {
  certifiedArchiveB64: string;
  invalidArchiveB64: string;
  rejectedArchiveB64: string;
}

interface AutoDispatchedJob {
  jobId: string;
  baseUrl: string;
}

interface CertifiedCompletionResult {
  jobId: string;
  environmentDigest: string;
  suiteDigest: string;
  publicSuiteDigest: string;
  environmentReleaseId: string;
  suiteReleaseId: string;
  publicSuiteReleaseId: string;
  contentionStatus: number;
  contentionCode: string;
  autoDispatchedJobs: AutoDispatchedJob[];
}

interface RejectedCompletionResult {
  jobId: string;
  outcome: string;
}

const B8_BACKEND_SCRIPT = String.raw`
import base64
import hashlib
import io
import json
import os
import tempfile
import tomllib
import zipfile
from pathlib import Path

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django

django.setup()

from django.conf import settings
from django.contrib.auth import get_user_model
from omega_hub.services import email_verification
from simulate.models import EnvHubVersion, HostedHarnessJob
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubCertification,
    EnvHubPackaging,
)
from simulate.services import harness_releases
from simulate.services.env_hub import packages as env_hub_packages
from simulate.services.env_hub.certification import (
    ENV_HUB_CERTIFICATION_SCHEMA,
    CertificationErrorCode,
    CertificationOutcome,
    CertifierExitCode,
    complete_env_hub_job,
    env_hub_job_result_of,
    start_certification_job,
)
from simulate.services.env_hub.preview import PreviewSplit
from simulate.services.harness_versioning import archives
from simulate.services.hosted_harness import HostedHarnessError
from simulate.temporal import client as temporal_client

FIXED_ZIP_TIME = (1980, 1, 1, 0, 0, 0)


def _toml_literal(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_literal(item) for item in value) + "]"
    raise TypeError(f"Unsupported TOML literal: {value!r}")


def _build_wheel_bytes(dist_name, version, license_header):
    dist_info = f"{dist_name}-{version}.dist-info"
    entries = {
        f"{dist_name}/__init__.py": b'"""E2E environment package."""\n',
        f"{dist_name}/world.py": b"class DispatchWorld:\n    pass\n",
        f"{dist_info}/METADATA": (
            f"Metadata-Version: 2.1\nName: {dist_name}\nVersion: {version}\n"
            f"License: {license_header}\n\n"
        ).encode("utf-8"),
        f"{dist_info}/WHEEL": (
            "Wheel-Version: 1.0\nGenerator: e2e-b8\nTag: py3-none-any\n"
            "Root-Is-Purelib: true\n\n"
        ).encode("utf-8"),
    }
    record_lines = []
    for member_path, data in sorted(entries.items()):
        encoded_digest = (
            base64.urlsafe_b64encode(hashlib.sha256(data).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        record_lines.append(f"{member_path},sha256={encoded_digest},{len(data)}")
    record_path = f"{dist_info}/RECORD"
    record_lines.append(f"{record_path},,")
    entries[record_path] = ("\n".join(record_lines) + "\n").encode("utf-8")

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for member_path, data in sorted(entries.items()):
            zf.writestr(zipfile.ZipInfo(member_path, date_time=FIXED_ZIP_TIME), data)
    return buffer.getvalue()


def _build_python_wheel_archive(
    *,
    handle,
    entry_name,
    version,
    title,
    summary,
    package_license,
    splits,
):
    lines = [
        'schema = "futureagi.env-package.v1"',
        'api = "1"',
        f"name = {_toml_literal('@' + handle + '/' + entry_name)}",
        f"version = {_toml_literal(version)}",
        f"kind = {_toml_literal(EnvHubPackaging.PYTHON_WHEEL.value)}",
        f"title = {_toml_literal(title)}",
        f"summary = {_toml_literal(summary)}",
        'domain = "logistics"',
        'modalities = ["text", "tool"]',
        'withheld = ["src/parcel_desk/held/**"]',
        f"answer_exposure = {_toml_literal(EnvHubAnswerExposure.WITHHELD.value)}",
        "",
        "[license]",
        f"package = {_toml_literal(package_license)}",
        'holder = "E2E Organization"',
        'source_url = "https://futureagi.com/e2e"',
        'notice = "Copyright E2E Organization. Licensed under Apache-2.0."',
        "",
        "[splits]",
        *[f"{split_key} = {_toml_literal(count)}" for split_key, count in splits.items()],
        "",
        "[entrypoints]",
        'world = "parcel_desk.world:DispatchWorld"',
        'tasks = "parcel_desk.held.tasks:Tasks"',
        'verifier = "parcel_desk.held.verify:Held"',
        'reference = "parcel_desk.held.verify:Solve"',
    ]
    wheel_bytes = _build_wheel_bytes("parcel_desk", version, "Apache-2.0")
    wheel_sha256 = hashlib.sha256(wheel_bytes).hexdigest()
    files = {
        "alk-env.toml": ("\n".join(lines) + "\n").encode("utf-8"),
        "requirements.lock": f"parcel_desk=={version} --hash=sha256:{wheel_sha256}\n".encode("utf-8"),
        f"wheels/parcel_desk-{version}-py3-none-any.whl": wheel_bytes,
        "src/parcel_desk/world.py": b"class DispatchWorld:\n    pass\n",
        "src/parcel_desk/held/tasks.py": b"class Tasks:\n    pass\n",
        "src/parcel_desk/held/verify.py": b"class Held:\n    pass\nclass Solve:\n    pass\n",
    }
    manifest_raw = tomllib.loads(files["alk-env.toml"].decode("utf-8"))
    normalized = env_hub_packages.normalize_manifest(manifest_raw)
    records = [
        {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        for path, data in sorted(files.items())
    ]
    unsigned_lock = {
        "schema_version": "futureagi.env-package-lock.v1",
        "manifest": normalized,
        "files": records,
    }
    lock_doc = {
        **unsigned_lock,
        "digest": harness_releases.release_manifest_digest(unsigned_lock),
    }
    files["alk-env.lock.json"] = (
        json.dumps(lock_doc, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    return base64.b64encode(archives.pack_archive(files)).decode("ascii")


def _write_sealed_manifest(directory, manifest_filename, files, manifest_fields):
    directory.mkdir(parents=True, exist_ok=True)
    file_records = []
    for relative_path, content in sorted(files.items()):
        target = directory / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        file_records.append(
            {
                "path": relative_path,
                "sha256": hashlib.sha256(content).hexdigest(),
                "size": len(content),
            }
        )
    document = {**dict(manifest_fields), "files": file_records}
    document["digest"] = harness_releases._release_digest(document)
    (directory / manifest_filename).write_text(
        json.dumps(document, sort_keys=True), encoding="utf-8"
    )
    return document


def _build_env_release_dir(target_dir, *, release_name, run_suffix):
    fields = {
        "schema_version": harness_releases.ENVIRONMENT_RELEASE_SCHEMA,
        "name": release_name,
        "source": harness_releases.ENV_PACKAGE_SOURCE,
        "world_runtime": "env_package_world",
    }
    files = {
        "tools.json": json.dumps(
            [
                {
                    "name": "assign_route",
                    "description": f"Assign a delivery route ({run_suffix}).",
                    "mutates_state": True,
                    "parameters": {"type": "object", "properties": {}},
                }
            ]
        ).encode("utf-8"),
        "policy.json": json.dumps({"rules": []}).encode("utf-8"),
    }
    return _write_sealed_manifest(target_dir, "release.json", files, fields)


def _build_suite_release_dir(
    target_dir,
    *,
    environment_digest,
    name,
    run_suffix,
    scenarios,
    derived_from=None,
):
    scenario_entries = []
    files = {}
    personas = []
    splits_map = {}
    for scenario_key, split_name in scenarios:
        folder = f"scenarios/{scenario_key}"
        scenario_entries.append(
            {
                "key": scenario_key,
                "origin": "base",
                "path": folder,
                "split": split_name,
            }
        )
        files[f"{folder}/scenario.json"] = json.dumps(
            {
                "id": scenario_key,
                "split": split_name,
                "instruction": f"Complete logistics task {scenario_key} ({run_suffix}).",
            }
        ).encode("utf-8")
        personas.append(
            {
                "scenario_key": scenario_key,
                "name": f"Dispatcher {scenario_key}",
                "situation": f"Assign route for {scenario_key}.",
            }
        )
        splits_map[scenario_key] = split_name

    fixture_digest = (
        "sha256:" + hashlib.sha256(f"b8-fixture-{run_suffix}".encode("utf-8")).hexdigest()
    )
    files["proofs.json"] = json.dumps(
        {
            "parity_proof": {
                "engine": harness_releases.ENV_PACKAGE_PROOF_ENGINE,
                "parity_matched": True,
                "known_failure_matched": True,
                "fixture_digest": fixture_digest,
            }
        },
        sort_keys=True,
    ).encode("utf-8")
    files["provision.json"] = json.dumps({"personas": personas}, sort_keys=True).encode("utf-8")
    files["splits.json"] = json.dumps({"splits": splits_map}, sort_keys=True).encode("utf-8")

    fields = {
        "schema_version": harness_releases.SUITE_RELEASE_SCHEMA,
        "name": name,
        "source": harness_releases.ENV_PACKAGE_SOURCE,
        "environment": {"digest": environment_digest},
        "scenarios": scenario_entries,
    }
    if derived_from is not None:
        fields["provenance"] = {"derived_from": derived_from}
    return _write_sealed_manifest(target_dir, "suite.json", files, fields)


def _template_metadata(job):
    meta = ((job.payload or {}).get("metadata") or {}).get("env_hub_job") or {}
    template_ref = str(
        meta.get("template") or getattr(settings, "ALK_E2B_TEMPLATE_REFERENCE", "") or ""
    ).strip()
    template_build_id = str(
        meta.get("template_build_id") or getattr(settings, "ALK_E2B_TEMPLATE_BUILD_ID", "") or ""
    ).strip()
    if not template_ref or not template_build_id:
        raise RuntimeError(
            f"Missing ALK_E2B_TEMPLATE_REFERENCE/BUILD_ID on backend: ref={template_ref!r}, build_id={template_build_id!r}"
        )
    return template_ref, template_build_id


def prepare_fixtures():
    user = get_user_model().objects.get(email=os.environ["B8_ACTOR_EMAIL"])
    email_verification.confirm(user, email_verification._token(user, user.email))

    handle = os.environ["B8_PUBLISHER_HANDLE"]
    version = os.environ["B8_VERSION"]
    return {
        "certifiedArchiveB64": _build_python_wheel_archive(
            handle=handle,
            entry_name=os.environ["B8_CERTIFIED_NAME"],
            version=version,
            title=os.environ["B8_CERTIFIED_TITLE"],
            summary="Private logistics dispatch environment awaiting certification.",
            package_license=os.environ["B8_LICENSE_SPDX"],
            splits={"train": 24, "test": 6},
        ),
        "invalidArchiveB64": _build_python_wheel_archive(
            handle=handle,
            entry_name=os.environ["B8_INVALID_NAME"],
            version=version,
            title="Forbidden Licence Env",
            summary="Package declaring a forbidden no-derivatives licence.",
            package_license=os.environ["B8_FORBIDDEN_LICENSE_SPDX"],
            splits={"train": 4, "test": 1},
        ),
        "rejectedArchiveB64": _build_python_wheel_archive(
            handle=handle,
            entry_name=os.environ["B8_REJECTED_NAME"],
            version=version,
            title=os.environ["B8_REJECTED_TITLE"],
            summary=os.environ["B8_REJECTED_SUMMARY"],
            package_license=os.environ["B8_LICENSE_SPDX"],
            splits={"train": 20, "test": 5},
        ),
    }


def complete_certified():
    version_id = os.environ["B8_VERSION_ID"]
    queued_version_id = os.environ["B8_QUEUED_VERSION_ID"]
    release_name = os.environ["B8_RELEASE_NAME"]
    run_suffix = os.environ["B8_RUN_SUFFIX"]
    version = (
        EnvHubVersion.no_workspace_objects.select_related(
            "entry",
            "entry__publisher",
            "entry__owner_org",
            "entry__owner_workspace",
        )
        .get(id=version_id)
    )
    queued_version = (
        EnvHubVersion.no_workspace_objects.select_related(
            "entry",
            "entry__publisher",
            "entry__owner_org",
            "entry__owner_workspace",
        )
        .get(id=queued_version_id)
    )
    job = start_certification_job(version, dispatch=False)
    template_ref, template_build_id = _template_metadata(job)

    contention_status = None
    contention_code = ""
    try:
        start_certification_job(queued_version, dispatch=False)
    except HostedHarnessError as exc:
        contention_status = exc.status_code
        contention_code = exc.code
    else:
        raise RuntimeError(
            "Expected 409 contention error when starting queued version during active certification"
        )

    queued_version.refresh_from_db()
    if (
        contention_status != 409
        or contention_code != CertificationErrorCode.CERTIFICATION_IN_PROGRESS.value
    ):
        raise RuntimeError(
            f"Unexpected contention error: status={contention_status!r}, code={contention_code!r}"
        )
    if (
        queued_version.certification_status != EnvHubCertification.PENDING.value
        or queued_version.certification_job_id is not None
    ):
        raise RuntimeError(
            "Queued version did not stay pending while first certification was active: "
            f"status={queued_version.certification_status!r}, job_id={queued_version.certification_job_id!r}"
        )

    auto_dispatched_jobs = []
    original_start_workflow = temporal_client.start_hosted_harness_gateway_workflow

    def _record_auto_dispatch(dispatched_job_id, base_url, *_args, **_kwargs):
        auto_dispatched_jobs.append(
            {"jobId": str(dispatched_job_id), "baseUrl": str(base_url)}
        )
        return f"e2e-recorded-{dispatched_job_id}"

    with tempfile.TemporaryDirectory(prefix="e2e-b8-cert-") as tmp_dir:
        output_dir = Path(tmp_dir)
        env_manifest = _build_env_release_dir(
            output_dir / "environment",
            release_name=release_name,
            run_suffix=run_suffix,
        )
        suite_manifest = _build_suite_release_dir(
            output_dir / "suite",
            environment_digest=env_manifest["digest"],
            name=f"{release_name}_base",
            run_suffix=run_suffix,
            scenarios=(("train-000", "train"), ("test-000", "test")),
        )
        public_suite_manifest = _build_suite_release_dir(
            output_dir / "public_suite",
            environment_digest=env_manifest["digest"],
            name=f"{release_name}_public",
            run_suffix=run_suffix,
            scenarios=(("train-000", "train"),),
            derived_from=suite_manifest["digest"],
        )
        preview_doc = {
            "tasks": [
                {
                    "id": "train-000",
                    "title": "Task train-000",
                    "split": PreviewSplit.TRAIN.value,
                    "instruction": f"Assign route for train-000 ({run_suffix}).",
                    "category": "logistics",
                    "modalities": ["text", "tool"],
                    "tools": ["assign_route"],
                }
            ]
        }
        (output_dir / "preview.json").write_text(
            json.dumps(preview_doc, sort_keys=True), encoding="utf-8"
        )
        certificate = {
            "schema_version": ENV_HUB_CERTIFICATION_SCHEMA,
            "package": {
                "name": f"@{version.entry.publisher.handle}/{version.entry.name}",
                "version": version.version,
                "kind": str(version.packaging_kind),
                "digest": version.package_digest,
            },
            "status": CertificationOutcome.CERTIFIED.value,
            "checks": [
                {
                    "id": cid,
                    "status": "passed",
                    "code": "",
                    "detail": f"{cid} passed in isolated sandbox.",
                }
                for cid in ("C1", "C2", "C3", "C4", "C5", "C6", "C7", "C8")
            ],
            "sample": {"checked": 24, "total": 30, "seed": version.package_digest},
            "releases": {
                "environment": env_manifest["digest"],
                "suite": suite_manifest["digest"],
                "public_suite": public_suite_manifest["digest"],
            },
            "hosting": "hosted",
            "answer_exposure": str(version.answer_exposure),
            "alk": {
                "version": "0.4.0",
                "template": template_ref,
                "build_id": template_build_id,
            },
        }
        (output_dir / "certificate.json").write_text(
            json.dumps(certificate, sort_keys=True), encoding="utf-8"
        )
        temporal_client.start_hosted_harness_gateway_workflow = _record_auto_dispatch
        try:
            settled = complete_env_hub_job(
                job, output_dir, exit_code=CertifierExitCode.CERTIFIED
            )
        finally:
            temporal_client.start_hosted_harness_gateway_workflow = (
                original_start_workflow
            )

    if settled.state != HostedHarnessJob.State.COMPLETED or settled.failure is not None:
        raise RuntimeError(
            f"complete_env_hub_job failed: state={settled.state!r}, failure={settled.failure!r}"
        )
    result = env_hub_job_result_of(settled) or {}
    return {
        "jobId": str(settled.id),
        "environmentDigest": result["environment_digest"],
        "suiteDigest": result["suite_digest"],
        "publicSuiteDigest": result["public_suite_digest"],
        "environmentReleaseId": result["environment_release_id"],
        "suiteReleaseId": result["suite_release_id"],
        "publicSuiteReleaseId": result["public_suite_release_id"],
        "contentionStatus": contention_status,
        "contentionCode": contention_code,
        "autoDispatchedJobs": auto_dispatched_jobs,
    }


def complete_rejected():
    version_id = os.environ["B8_VERSION_ID"]
    rejected_reason = os.environ["B8_REJECTED_REASON"]
    rejected_fix = os.environ["B8_REJECTED_FIX"]
    version = (
        EnvHubVersion.no_workspace_objects.select_related(
            "entry",
            "entry__publisher",
            "entry__owner_org",
            "entry__owner_workspace",
            "certification_job",
        )
        .get(id=version_id)
    )
    if (
        version.certification_status != EnvHubCertification.CERTIFYING.value
        or version.certification_job is None
    ):
        raise RuntimeError(
            "Expected queued version to be auto-started before complete_rejected: "
            f"status={version.certification_status!r}, job_id={version.certification_job_id!r}"
        )
    job = version.certification_job
    template_ref, template_build_id = _template_metadata(job)

    with tempfile.TemporaryDirectory(prefix="e2e-b8-rej-") as tmp_dir:
        output_dir = Path(tmp_dir)
        certificate = {
            "schema_version": ENV_HUB_CERTIFICATION_SCHEMA,
            "package": {
                "name": f"@{version.entry.publisher.handle}/{version.entry.name}",
                "version": version.version,
                "kind": str(version.packaging_kind),
                "digest": version.package_digest,
            },
            "status": CertificationOutcome.REJECTED.value,
            "checks": [
                {
                    "id": "C1",
                    "status": "passed",
                    "code": "",
                    "detail": "Tool schemas valid.",
                },
                {
                    "id": "C2",
                    "status": "failed",
                    "code": "reference_fails",
                    "detail": rejected_reason,
                    "reason": rejected_reason,
                    "fix": rejected_fix,
                    "checked": 10,
                    "total": 25,
                },
                *[
                    {"id": cid, "status": "not_checked", "code": "", "detail": ""}
                    for cid in ("C3", "C4", "C5", "C6", "C7", "C8")
                ],
            ],
            "sample": {"checked": None, "total": None},
            "hosting": "hosted",
            "answer_exposure": str(version.answer_exposure),
            "alk": {
                "version": "0.4.0",
                "template": template_ref,
                "build_id": template_build_id,
            },
        }
        (output_dir / "certificate.json").write_text(
            json.dumps(certificate, sort_keys=True), encoding="utf-8"
        )
        settled = complete_env_hub_job(
            job, output_dir, exit_code=CertifierExitCode.REJECTED
        )

    if settled.state != HostedHarnessJob.State.COMPLETED or settled.failure is not None:
        raise RuntimeError(
            f"complete_env_hub_job rejected failed: state={settled.state!r}, failure={settled.failure!r}"
        )
    result = env_hub_job_result_of(settled) or {}
    return {
        "jobId": str(settled.id),
        "outcome": result.get("outcome", ""),
    }


def main():
    operation = os.environ["SEED_OPERATION"]
    if operation == "prepare_fixtures":
        payload = prepare_fixtures()
    elif operation == "complete_certified":
        payload = complete_certified()
    elif operation == "complete_rejected":
        payload = complete_rejected()
    else:
        raise ValueError(f"Unknown SEED_OPERATION: {operation!r}")
    print(json.dumps(payload))


main()
`;

function sha256Digest(label: string): string {
  return `sha256:${createHash('sha256').update(label).digest('hex')}`;
}

function runB8BackendOperation<T>(operation: string, env: Record<string, string>): T {
  const suffix = seedSuffix();
  const dir = mkdtempSync(join(tmpdir(), 'e2e-env-hub-b8-'));
  const scriptPath = join(dir, `b8-${suffix}.py`);
  writeFileSync(scriptPath, B8_BACKEND_SCRIPT);
  try {
    return runSeedScript(resolveBackendContainer(), scriptPath, `b8-${suffix}.py`, {
      ...env,
      SEED_OPERATION: operation,
    }) as T;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

async function submitPackageArchive(
  actor: TestActor,
  archiveBase64: string,
  filename: string,
): Promise<{ status: number; body: Record<string, unknown> }> {
  const formData = new FormData();
  const archiveBytes = Buffer.from(archiveBase64, 'base64');
  formData.append(
    'file',
    new Blob([new Uint8Array(archiveBytes)], { type: 'application/gzip' }),
    filename,
  );
  formData.append('visibility', 'private');

  const response = await fetch(`${E2E.apiUrl}${SUBMISSION_API_PREFIX}`, {
    method: 'POST',
    headers: {
      Authorization: `Bearer ${actor.tokens.access}`,
      'X-Organization-Id': actor.organizationId,
      'X-Workspace-Id': actor.workspaceId,
      Connection: 'close',
    },
    body: formData,
  });
  const rawText = await response.text();
  let parsed: Record<string, unknown>;
  try {
    parsed = JSON.parse(rawText) as Record<string, unknown>;
  } catch {
    parsed = { raw: rawText };
  }
  return { status: response.status, body: parsed };
}

async function acquirePublisherSlotHold(
  probe: StateProbe,
  opts: {
    publisherId: string;
    organizationId: string;
    workspaceId: string;
    runSuffix: string;
  },
): Promise<{ entryId: string; versionId: string }> {
  // Hold the publisher's single-certification slot while POST /submissions/ runs so
  // worker-reading on mock-daytona does not race and reject the submission before B8-01.
  const entryId = randomUUID();
  const versionId = randomUUID();
  await probe.pg(
    `INSERT INTO simulate_env_hub_entry (
       id, created_at, updated_at, deleted, publisher_id, name, visibility,
       owner_org_id, owner_workspace_id, title, summary, status
     ) VALUES (
       $1, NOW(), NOW(), false, $2, $3, 'private',
       $4, $5, 'E2E Certification Slot Hold', 'Throwaway concurrency slot hold.', 'unlisted'
     )`,
    [entryId, opts.publisherId, `cert-hold-${opts.runSuffix}`, opts.organizationId, opts.workspaceId],
  );
  await probe.pg(
    `INSERT INTO simulate_env_hub_version (
       id, created_at, updated_at, deleted, entry_id, version, semver_key,
       package_digest, archive_sha256, packaging_kind, runtime_kind,
       license_spdx, license_notice, data_licenses, commercial_safe, byo_only,
       domain, modalities, task_count, split_counts,
       certification_status, certification_report, certified_at,
       answer_exposure, withheld_globs, preview,
       environment_release_id, suite_release_id, public_suite_release_id,
       environment_digest, suite_digest, object_key, published_at, yanked_reason
     ) VALUES (
       $1, NOW(), NOW(), false, $2, $3, $4,
       $5, $6, 'python_wheel', 'env_package_world',
       $7, $8, '[]'::jsonb, true, false,
       'logistics', '["text","tool"]'::jsonb, 1, '{"train":1,"test":0}'::jsonb,
       $9, NULL, NULL,
       'withheld', '["src/parcel_desk/held/**"]'::jsonb, '{}'::jsonb,
       NULL, NULL, NULL,
       '', '', '', NULL, ''
     )`,
    [
      versionId,
      entryId,
      VERSION_NUMBER,
      VERSION_SEMVER_KEY,
      sha256Digest(`b8-hold-pkg-${opts.runSuffix}`),
      sha256Digest(`b8-hold-arc-${opts.runSuffix}`),
      LICENSE_SPDX,
      LICENSE_NOTICE,
      CERTIFICATION_STATUS.CERTIFYING,
    ],
  );
  return { entryId, versionId };
}

async function releasePublisherSlotHold(
  probe: StateProbe,
  hold: { entryId: string; versionId: string } | null,
): Promise<void> {
  if (!hold) return;
  await probe.pg('DELETE FROM simulate_env_hub_version WHERE id = $1', [hold.versionId]);
  await probe.pg('DELETE FROM simulate_env_hub_entry WHERE id = $1', [hold.entryId]);
}

async function countOrgReleases(
  probe: StateProbe,
  organizationId: string,
): Promise<{ envCount: number; suiteCount: number }> {
  const [envRow] = await probe.pg<{ total: string }>(
    `SELECT count(*)::text AS total
       FROM simulate_harness_environment_release
      WHERE organization_id = $1 AND deleted = false`,
    [organizationId],
  );
  const [suiteRow] = await probe.pg<{ total: string }>(
    `SELECT count(*)::text AS total
       FROM simulate_harness_suite_release
      WHERE organization_id = $1 AND deleted = false`,
    [organizationId],
  );
  return {
    envCount: Number(envRow?.total ?? '0'),
    suiteCount: Number(suiteRow?.total ?? '0'),
  };
}

async function captureResponsiveThemes(
  page: Page,
  testInfo: TestInfo,
  stepPrefix: string,
  focusTarget?: Locator,
): Promise<void> {
  for (const colorScheme of CAPTURE_COLOR_SCHEMES) {
    await page.emulateMedia({ colorScheme });
    await expect(page.locator('html')).toHaveAttribute('data-theme', colorScheme, {
      timeout: THEME_SETTLE_TIMEOUT,
    });
    for (const viewport of CAPTURE_VIEWPORTS) {
      await page.setViewportSize(viewport.size);
      if (focusTarget) {
        await focusTarget.scrollIntoViewIfNeeded();
      }
      await page.screenshot({
        path: testInfo.outputPath(`${stepPrefix}-${viewport.label}-${colorScheme}.png`),
      });
    }
  }
  await page.emulateMedia({ colorScheme: 'light' });
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'light', {
    timeout: THEME_SETTLE_TIMEOUT,
  });
  await page.setViewportSize(DESKTOP_VIEWPORT);
}

async function assertNoMobileHorizontalOverflow(
  page: Page,
  statusPage: Locator,
): Promise<void> {
  await page.setViewportSize(MOBILE_VIEWPORT);
  await expect(statusPage).toBeVisible({ timeout: UI_READY });

  // journey: read-only layout assertion verifying the 390 px submission status page has no horizontal overflow
  const metrics = await statusPage.evaluate((element) => ({
    scrollWidth: element.scrollWidth,
    clientWidth: element.clientWidth,
  }));
  expect(metrics.scrollWidth).toBeLessThanOrEqual(metrics.clientWidth);

  await page.setViewportSize(DESKTOP_VIEWPORT);
}

test(
  'HUB-E2E-004: Submission status page polls S1-S10 and C1-C8 from waiting to Certified and displays rejected submission reason, fix, plain text, and zero releases',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'HUB-E2E-004',
      area: 'env-hub',
      userGoal:
        'A publisher admin submits private environment packages through POST /simulate/api/hub/submissions/, sees static-check rejection create zero rows, watches live polling transition a pending submission to Certified with org-owned releases and digests written by complete_env_hub_job, and inspects a rejected submission with failure reason, fix hint, plain-text rendering, unmeasured labels, and zero created release rows',
      steps: [
        'claim a dedicated organization publisher via POST /simulate/api/hub/publishers/ and build real python_wheel package archives',
        'POST a package with a forbidden CC-BY-ND-4.0 licence to /simulate/api/hub/submissions/ and verify 422 S4 rejection with zero Postgres rows created',
        'POST two valid private packages to /simulate/api/hub/submissions/ (expect 202) and sign in through the sign-in page',
        'open the first submission status URL and verify Waiting badge, S1-S6/S8-S10 passed, private S7 not_checked, and C1-C8 waiting with "not measured" sample size (never 0)',
        'start certification for the first submission, verify 409 env_hub_certification_in_progress contention on the second submission while active, run real complete_env_hub_job(exit_code=0) while the page is open, verify live polling transitions to Certified with both real digests and org-owned Postgres release rows, and verify the queued second submission auto-dispatches to certifying on commit',
        'run real complete_env_hub_job(exit_code=1) on the auto-started second submission job, open its status URL, and verify Rejected status, failure banner reason and fix, plain-text rendering, unmeasured labels, and zero created Postgres release rows',
      ],
      browserChecks: [
        'pending submission renders Waiting badge, Checking status indicator, S1-S6/S8-S10 passed, private S7 not_checked, and C1-C8 waiting with "not measured" (never 0)',
        'live polling transitions the pending submission to Certified with C1-C8 passed, "24 of 30 tasks checked", and real environment, suite, and public suite digests rendered',
        'rejected submission renders Rejected status, failure banner reason and fix, failed C2 reason and fix, "not measured" (never 0) for unmeasured fields, literal plain-text HTML-like strings with zero injected script/img elements, and no horizontal overflow at 390 px',
      ],
      backendChecks: [
        'POST /simulate/api/hub/submissions/ rejects forbidden CC-BY-ND-4.0 licence with 422 license_unverified (S4) and leaves zero EnvHubEntry, EnvHubVersion, or release rows',
        'real POST /simulate/api/hub/submissions/ (202) enforces one active certification per publisher (409 env_hub_certification_in_progress while active) and complete_env_hub_job(exit_code=0) persists certification_status=certified, certified_at, published_at, real environment_digest and suite_digest, org-owned env_package releases (organization_id = actor.organizationId, never NULL), and auto-dispatches the queued second submission to certifying with a new certification_job_id on commit',
        'real complete_env_hub_job(exit_code=1) on the auto-started job persists certification_status=rejected, NULL latest_version_id, NULL release FKs, empty digests, and zero newly created release rows (count delta = 0)',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(600_000);

    await page.setViewportSize(DESKTOP_VIEWPORT);
    await page.emulateMedia({ colorScheme: 'light' });

    const runSuffix = `w${testInfo.workerIndex}${Date.now().toString(36)}`
      .toLowerCase()
      .replace(/[^a-z0-9]/g, '')
      .slice(0, 12);
    const publisherHandle = `e2e-sub-${runSuffix}`;

    const certifiedEntryName = `sub-cert-${runSuffix}`;
    const certifiedTitle = `Private Dispatch Env ${runSuffix}`;
    const certifiedReleaseName = `sub_cert_${runSuffix}`;

    const invalidEntryName = `sub-bad-${runSuffix}`;

    const rejectedEntryName = `sub-rej-${runSuffix}`;
    const plainTextXssTitle = `<script>window.__b8TitleXss=1</script>Rejected Env ${runSuffix}`;
    const plainTextXssSummary = `Unverified task prompt <img src="x" onerror="window.__b8SummaryXss=1" /> ${runSuffix}`;
    const rejectedReason = `Reference solver failed on 2 tasks: <img src="x" onerror="window.__b8ReasonXss=1" /> (${runSuffix})`;
    const rejectedFix = `Fix the reference solver <script>window.__b8FixXss=1</script> so three consecutive runs pass.`;

    const prepared = runB8BackendOperation<PreparedArchivesResult>('prepare_fixtures', {
      B8_ACTOR_EMAIL: actor.email,
      B8_PUBLISHER_HANDLE: publisherHandle,
      B8_VERSION: VERSION_NUMBER,
      B8_CERTIFIED_NAME: certifiedEntryName,
      B8_CERTIFIED_TITLE: certifiedTitle,
      B8_INVALID_NAME: invalidEntryName,
      B8_REJECTED_NAME: rejectedEntryName,
      B8_REJECTED_TITLE: plainTextXssTitle,
      B8_REJECTED_SUMMARY: plainTextXssSummary,
      B8_LICENSE_SPDX: LICENSE_SPDX,
      B8_FORBIDDEN_LICENSE_SPDX: FORBIDDEN_LICENSE_SPDX,
    });

    const claimResponse = await actor.api.request<ClaimedPublisherPayload>(
      'post',
      PUBLISHER_CLAIM_API,
      {
        data: {
          handle: publisherHandle,
          display_name: 'E2E Private Registry Org',
        },
      },
    );
    expect(claimResponse.status, JSON.stringify(claimResponse.body)).toBe(201);
    const publisher = {
      id: claimResponse.body.id,
      handle: claimResponse.body.handle,
    };
    expect(publisher.handle).toBe(publisherHandle);

    await test.step(
      'reject invalid static-check package via real POST /simulate/api/hub/submissions/ and verify zero rows created',
      async () => {
        const beforeCounts = await countOrgReleases(probe, actor.organizationId);
        const invalidResponse = await submitPackageArchive(
          actor,
          prepared.invalidArchiveB64,
          `${invalidEntryName}.tar.gz`,
        );
        expect(invalidResponse.status, JSON.stringify(invalidResponse.body)).toBe(422);
        expect(invalidResponse.body).toMatchObject({
          code: 'license_unverified',
          check: 'S4',
        });

        const invalidEntries = await probe.pg<{ total: string }>(
          `SELECT count(*)::text AS total
             FROM simulate_env_hub_entry
            WHERE publisher_id = $1 AND name = $2`,
          [publisher.id, invalidEntryName],
        );
        expect(invalidEntries[0]?.total).toBe('0');

        const afterCounts = await countOrgReleases(probe, actor.organizationId);
        expect(afterCounts).toEqual(beforeCounts);
      },
      { timeout: UI_READY },
    );

    let slotHold: { entryId: string; versionId: string } | null = null;
    try {
      slotHold = await acquirePublisherSlotHold(probe, {
        publisherId: publisher.id,
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        runSuffix,
      });

      const certifiedSubmission = await test.step(
        'submit valid private package via real POST /simulate/api/hub/submissions/ (expect 202)',
        async () => {
          const response = await submitPackageArchive(
            actor,
            prepared.certifiedArchiveB64,
            `${certifiedEntryName}.tar.gz`,
          );
          expect(response.status, JSON.stringify(response.body)).toBe(202);
          const body = response.body as unknown as SubmissionAcceptedPayload;
          expect(body).toMatchObject({
            ref: `@${publisher.handle}/${certifiedEntryName}`,
            handle: publisher.handle,
            name: certifiedEntryName,
            version: VERSION_NUMBER,
            visibility: 'private',
            packaging_kind: 'python_wheel',
            runtime_kind: 'env_package_world',
            certification_status: CERTIFICATION_STATUS.PENDING,
          });
          expect(body.package_digest).toMatch(DIGEST_RE);
          expect(body.archive_sha256).toMatch(DIGEST_RE);
          expect(body.checks).toHaveLength(STATIC_CHECK_IDS.length);
          return body;
        },
        { timeout: UI_READY },
      );

      const rejectedSubmission = await test.step(
        'submit second valid private package via real POST /simulate/api/hub/submissions/ (expect 202)',
        async () => {
          const response = await submitPackageArchive(
            actor,
            prepared.rejectedArchiveB64,
            `${rejectedEntryName}.tar.gz`,
          );
          expect(response.status, JSON.stringify(response.body)).toBe(202);
          const body = response.body as unknown as SubmissionAcceptedPayload;
          expect(body).toMatchObject({
            ref: `@${publisher.handle}/${rejectedEntryName}`,
            handle: publisher.handle,
            name: rejectedEntryName,
            version: VERSION_NUMBER,
            visibility: 'private',
            certification_status: CERTIFICATION_STATUS.PENDING,
          });
          expect(body.package_digest).toMatch(DIGEST_RE);
          expect(body.archive_sha256).toMatch(DIGEST_RE);
          return body;
        },
        { timeout: UI_READY },
      );

      const certifiedVersionId = certifiedSubmission.id;
      const rejectedVersionId = rejectedSubmission.id;

      await testInfo.attach('seeded', {
        contentType: 'application/json',
        body: JSON.stringify({
          organizationId: actor.organizationId,
          workspaceId: actor.workspaceId,
          publisher,
          invalidEntryName,
          certified: {
            versionId: certifiedVersionId,
            ref: certifiedSubmission.ref,
            packageDigest: certifiedSubmission.package_digest,
            archiveSha256: certifiedSubmission.archive_sha256,
          },
          rejected: {
            versionId: rejectedVersionId,
            ref: rejectedSubmission.ref,
            packageDigest: rejectedSubmission.package_digest,
          },
        }),
      });

      await test.step(
        'sign in through the sign-in page',
        async () => {
          await signInThroughPage(page, actor, { timeout: UI_READY });
          await expect(page).toHaveURL(/\/dashboard\/get-started/, { timeout: UI_READY });
        },
        { timeout: 2 * UI_READY },
      );

      const statusPage = page.getByTestId(TEST_ID.STATUS_PAGE);
      const certStatusBadge = page.getByTestId(TEST_ID.CERTIFICATION_STATUS);
      const sampleSizeMetric = page.getByTestId(TEST_ID.SAMPLE_SIZE);
      const certChecksSection = page.getByTestId(TEST_ID.CERTIFICATION_CHECKS);

      await test.step(
        'open pending submission status page and verify S1-S10 passed (S7 not_checked) and C1-C8 Waiting',
        async () => {
          const initialResponsePromise = page.waitForResponse(
            (response) =>
              response.request().method() === 'GET' &&
              new URL(response.url()).pathname.endsWith(
                `${SUBMISSION_API_PREFIX}${certifiedVersionId}/`,
              ),
            { timeout: UI_READY },
          );

          // journey: opens the submission status URL printed by alk env push for the customer
          await page.goto(`${SUBMISSION_ROUTE_PREFIX}${certifiedVersionId}`, {
            waitUntil: 'domcontentloaded',
            timeout: UI_READY,
          });

          const initialResponse = await initialResponsePromise;
          expect(initialResponse.status()).toBe(200);

          await expect(statusPage).toBeVisible({ timeout: UI_READY });
          await expect(statusPage.getByText(certifiedTitle, { exact: true })).toBeVisible({
            timeout: UI_READY,
          });
          await expect(certStatusBadge).toHaveText('Waiting', { timeout: UI_READY });
          await expect(page.getByText('Checking status…')).toBeVisible({ timeout: UI_READY });
          await expect(sampleSizeMetric).toContainText(UNMEASURED_LABEL, { timeout: UI_READY });
          await expect(sampleSizeMetric).not.toContainText(/\b0\b/);

          for (const checkId of STATIC_CHECK_IDS) {
            const expectedStatus =
              checkId === 'S7' ? CHECK_STATUS.NOT_CHECKED : CHECK_STATUS.PASSED;
            const checkRow = statusPage.locator(`[data-check-id="${checkId}"]`);
            await expect(checkRow).toBeVisible({ timeout: UI_READY });
            await expect(checkRow).toHaveAttribute('data-check-status', expectedStatus);
            await expect(checkRow.getByTestId(`check-sample-${checkId}`)).toHaveText(
              UNMEASURED_LABEL,
            );
          }

          for (const checkId of CERTIFICATION_CHECK_IDS) {
            const checkRow = statusPage.locator(`[data-check-id="${checkId}"]`);
            await expect(checkRow).toBeVisible({ timeout: UI_READY });
            await expect(checkRow).toHaveAttribute('data-check-status', CHECK_STATUS.WAITING);
            await expect(checkRow.getByTestId(`check-sample-${checkId}`)).toHaveText(
              UNMEASURED_LABEL,
            );
          }

          await assertNoMobileHorizontalOverflow(page, statusPage);
          await captureResponsiveThemes(page, testInfo, 'B8-01-submission-waiting');
        },
        { timeout: 2 * UI_READY },
      );

      await releasePublisherSlotHold(probe, slotHold);
      slotHold = null;

      const certifiedResult = await test.step(
        'complete certification via real complete_env_hub_job(exit_code=0) and verify live polling transition',
        async () => {
          const completed = runB8BackendOperation<CertifiedCompletionResult>(
            'complete_certified',
            {
              B8_VERSION_ID: certifiedVersionId,
              B8_QUEUED_VERSION_ID: rejectedVersionId,
              B8_RELEASE_NAME: certifiedReleaseName,
              B8_RUN_SUFFIX: runSuffix,
            },
          );
          expect(completed.contentionStatus).toBe(409);
          expect(completed.contentionCode).toBe(
            CERTIFICATION_ERROR_CODE.CERTIFICATION_IN_PROGRESS,
          );
          expect(completed.autoDispatchedJobs).toHaveLength(1);
          expect(completed.autoDispatchedJobs[0]?.jobId).toBeTruthy();
          expect(completed.autoDispatchedJobs[0]?.jobId).not.toBe(completed.jobId);
          expect(completed.environmentDigest).toMatch(DIGEST_RE);
          expect(completed.suiteDigest).toMatch(DIGEST_RE);
          expect(completed.publicSuiteDigest).toMatch(DIGEST_RE);

          // Wait for the page's real 3 s React Query polling to observe Certified without reload.
          await expect(certStatusBadge).toHaveText('Certified', { timeout: UI_READY });
          await expect(page.getByText('Checking status…')).toBeHidden({ timeout: UI_READY });
          await expect(sampleSizeMetric).toContainText('24 of 30 tasks checked', {
            timeout: UI_READY,
          });

          for (const checkId of STATIC_CHECK_IDS) {
            const expectedStatus =
              checkId === 'S7' ? CHECK_STATUS.NOT_CHECKED : CHECK_STATUS.PASSED;
            await expect(statusPage.locator(`[data-check-id="${checkId}"]`)).toHaveAttribute(
              'data-check-status',
              expectedStatus,
              { timeout: UI_READY },
            );
          }
          for (const checkId of CERTIFICATION_CHECK_IDS) {
            await expect(statusPage.locator(`[data-check-id="${checkId}"]`)).toHaveAttribute(
              'data-check-status',
              CHECK_STATUS.PASSED,
              { timeout: UI_READY },
            );
          }
          await expect(statusPage.getByTestId('check-sample-C2')).toHaveText(
            '24 of 30 tasks checked',
            { timeout: UI_READY },
          );
          await expect(
            statusPage.getByText(completed.environmentDigest, { exact: true }),
          ).toBeVisible({ timeout: UI_READY });
          await expect(statusPage.getByText(completed.suiteDigest, { exact: true })).toBeVisible({
            timeout: UI_READY,
          });
          await expect(
            statusPage.getByText(completed.publicSuiteDigest, { exact: true }),
          ).toBeVisible({ timeout: UI_READY });

          await captureResponsiveThemes(page, testInfo, 'B8-02-submission-certified');
          await captureResponsiveThemes(
            page,
            testInfo,
            'B8-03-submission-certified-checks',
            certChecksSection,
          );
          return completed;
        },
        { timeout: 2 * UI_READY },
      );

      const autoDispatchedJobId = certifiedResult.autoDispatchedJobs[0]?.jobId ?? '';
      expect(autoDispatchedJobId).toBeTruthy();
      expect(autoDispatchedJobId).not.toBe(certifiedResult.jobId);

      await test.step(
        'verify queued second submission auto-dispatched to certifying via API poll and Postgres',
        async () => {
          await expect
            .poll(
              async () => {
                const response = await actor.api.request<SubmissionDetailPayload>(
                  'get',
                  `${SUBMISSION_API_PREFIX}${rejectedVersionId}/`,
                );
                return {
                  status: response.status,
                  certificationStatus: response.body.certification_status,
                };
              },
              POLL.ASYNC_JOB,
            )
            .toEqual({
              status: 200,
              certificationStatus: CERTIFICATION_STATUS.CERTIFYING,
            });

          const queuedRows = await probe.pg<{
            certification_status: string;
            certification_job_id: string | null;
          }>(
            `SELECT certification_status,
                    certification_job_id::text AS certification_job_id
               FROM simulate_env_hub_version
              WHERE id = $1 AND deleted = false`,
            [rejectedVersionId],
          );
          expect(queuedRows).toHaveLength(1);
          expect(queuedRows[0]).toEqual({
            certification_status: CERTIFICATION_STATUS.CERTIFYING,
            certification_job_id: autoDispatchedJobId,
          });
        },
        { timeout: UI_READY },
      );

      const releaseCountsBeforeRejected = await countOrgReleases(probe, actor.organizationId);

      await test.step(
        'complete failing certification via real complete_env_hub_job(exit_code=1) and verify rejected UI',
        async () => {
          const rejectedResult = runB8BackendOperation<RejectedCompletionResult>(
            'complete_rejected',
            {
              B8_VERSION_ID: rejectedVersionId,
              B8_REJECTED_REASON: rejectedReason,
              B8_REJECTED_FIX: rejectedFix,
            },
          );
          expect(rejectedResult.jobId).toBe(autoDispatchedJobId);
          expect(rejectedResult.outcome).toBe(CERTIFICATION_STATUS.REJECTED);

          const rejectedResponsePromise = page.waitForResponse(
            (response) =>
              response.request().method() === 'GET' &&
              new URL(response.url()).pathname.endsWith(
                `${SUBMISSION_API_PREFIX}${rejectedVersionId}/`,
              ),
            { timeout: UI_READY },
          );

          // journey: opens the rejected submission status URL printed by alk env push for the customer
          await page.goto(`${SUBMISSION_ROUTE_PREFIX}${rejectedVersionId}`, {
            waitUntil: 'domcontentloaded',
            timeout: UI_READY,
          });

          const rejectedResponse = await rejectedResponsePromise;
          expect(rejectedResponse.status()).toBe(200);

          await expect(statusPage).toBeVisible({ timeout: UI_READY });
          await expect(certStatusBadge).toHaveText('Rejected', { timeout: UI_READY });
          await expect(page.getByText('Checking status…')).toBeHidden({ timeout: UI_READY });

          const failureBanner = statusPage.getByTestId(TEST_ID.FAILURE_BANNER);
          await expect(failureBanner).toBeVisible({ timeout: UI_READY });
          await expect(failureBanner.getByTestId(TEST_ID.FAILURE_REASON)).toContainText(
            rejectedReason,
            { timeout: UI_READY },
          );
          await expect(failureBanner.getByTestId(TEST_ID.FAILURE_FIX)).toContainText(
            REFERENCE_FAILS_BANNER_FIX,
            { timeout: UI_READY },
          );

          // Plain-text rendering: literal HTML-like strings appear as text, never injected elements.
          await expect(statusPage.getByText(plainTextXssTitle, { exact: true })).toBeVisible({
            timeout: UI_READY,
          });
          await expect(statusPage.getByText(plainTextXssSummary, { exact: true })).toBeVisible({
            timeout: UI_READY,
          });
          await expect(statusPage.locator('script')).toHaveCount(0);
          await expect(statusPage.locator('img')).toHaveCount(0);

          // Unmeasured top-level sample and unmeasured checks read "not measured", never 0.
          await expect(sampleSizeMetric).toContainText(UNMEASURED_LABEL, { timeout: UI_READY });
          await expect(sampleSizeMetric).not.toContainText(/\b0\b/);

          for (const checkId of STATIC_CHECK_IDS) {
            const expectedStatus =
              checkId === 'S7' ? CHECK_STATUS.NOT_CHECKED : CHECK_STATUS.PASSED;
            await expect(statusPage.locator(`[data-check-id="${checkId}"]`)).toHaveAttribute(
              'data-check-status',
              expectedStatus,
            );
          }

          await expect(statusPage.locator('[data-check-id="C1"]')).toHaveAttribute(
            'data-check-status',
            CHECK_STATUS.PASSED,
          );

          const failedC2Row = statusPage.locator('[data-check-id="C2"]');
          await expect(failedC2Row).toHaveAttribute('data-check-status', CHECK_STATUS.FAILED);
          await expect(failedC2Row.getByTestId('check-reason-C2')).toHaveText(rejectedReason);
          await expect(failedC2Row.getByTestId('check-fix-C2')).toHaveText(rejectedFix);
          await expect(failedC2Row.getByTestId('check-sample-C2')).toHaveText(
            '10 of 25 tasks checked',
          );

          for (const unmeasuredId of ['C3', 'C4', 'C5', 'C6', 'C7', 'C8'] as const) {
            const checkRow = statusPage.locator(`[data-check-id="${unmeasuredId}"]`);
            await expect(checkRow).toHaveAttribute(
              'data-check-status',
              CHECK_STATUS.NOT_CHECKED,
            );
            await expect(checkRow.getByTestId(`check-sample-${unmeasuredId}`)).toHaveText(
              UNMEASURED_LABEL,
            );
          }

          await assertNoMobileHorizontalOverflow(page, statusPage);
          await captureResponsiveThemes(page, testInfo, 'B8-04-submission-rejected');
          await captureResponsiveThemes(
            page,
            testInfo,
            'B8-05-submission-rejected-checks',
            failedC2Row,
          );
        },
        { timeout: 2 * UI_READY },
      );

      // Storage lane: assert product-written certified row has both real digests & org-owned releases.
      const certifiedRows = await probe.pg<{
        version_id: string;
        owner_org_id: string | null;
        latest_version_id: string | null;
        certification_status: string;
        certified_at: string | null;
        published_at: string | null;
        environment_digest: string;
        suite_digest: string;
        object_key: string;
        environment_release_id: string | null;
        suite_release_id: string | null;
        public_suite_release_id: string | null;
        env_release_org_id: string | null;
        suite_release_org_id: string | null;
        public_suite_release_org_id: string | null;
        env_source: string | null;
        suite_source: string | null;
        public_suite_source: string | null;
      }>(
        `SELECT v.id::text AS version_id,
                e.owner_org_id::text AS owner_org_id,
                e.latest_version_id::text AS latest_version_id,
                v.certification_status,
                v.certified_at::text AS certified_at,
                v.published_at::text AS published_at,
                v.environment_digest,
                v.suite_digest,
                v.object_key,
                v.environment_release_id::text AS environment_release_id,
                v.suite_release_id::text AS suite_release_id,
                v.public_suite_release_id::text AS public_suite_release_id,
                er.organization_id::text AS env_release_org_id,
                sr.organization_id::text AS suite_release_org_id,
                psr.organization_id::text AS public_suite_release_org_id,
                er.manifest->>'source' AS env_source,
                sr.manifest->>'source' AS suite_source,
                psr.manifest->>'source' AS public_suite_source
           FROM simulate_env_hub_version v
           JOIN simulate_env_hub_entry e ON e.id = v.entry_id
           JOIN simulate_harness_environment_release er ON er.id = v.environment_release_id
           JOIN simulate_harness_suite_release sr ON sr.id = v.suite_release_id
           JOIN simulate_harness_suite_release psr ON psr.id = v.public_suite_release_id
          WHERE v.id = $1 AND v.deleted = false AND e.deleted = false`,
        [certifiedVersionId],
      );
      expect(certifiedRows).toHaveLength(1);
      expect(certifiedRows[0]).toMatchObject({
        version_id: certifiedVersionId,
        owner_org_id: actor.organizationId,
        latest_version_id: certifiedVersionId,
        certification_status: CERTIFICATION_STATUS.CERTIFIED,
        environment_digest: certifiedResult.environmentDigest,
        suite_digest: certifiedResult.suiteDigest,
        environment_release_id: certifiedResult.environmentReleaseId,
        suite_release_id: certifiedResult.suiteReleaseId,
        public_suite_release_id: certifiedResult.publicSuiteReleaseId,
        env_release_org_id: actor.organizationId,
        suite_release_org_id: actor.organizationId,
        public_suite_release_org_id: actor.organizationId,
        env_source: 'env_package',
        suite_source: 'env_package',
        public_suite_source: 'env_package',
      });
      expect(certifiedRows[0]?.certified_at).toBeTruthy();
      expect(certifiedRows[0]?.published_at).toBeTruthy();
      expect(certifiedRows[0]?.object_key).toContain(
        `harness-releases/${actor.organizationId}/env-hub-packages/`,
      );

      // Storage lane: assert rejected row has NULL release FKs, empty digests, and zero created releases.
      const rejectedRows = await probe.pg<{
        version_id: string;
        owner_org_id: string | null;
        latest_version_id: string | null;
        certification_status: string;
        certified_at: string | null;
        published_at: string | null;
        environment_digest: string;
        suite_digest: string;
        environment_release_id: string | null;
        suite_release_id: string | null;
        public_suite_release_id: string | null;
      }>(
        `SELECT v.id::text AS version_id,
                e.owner_org_id::text AS owner_org_id,
                e.latest_version_id::text AS latest_version_id,
                v.certification_status,
                v.certified_at::text AS certified_at,
                v.published_at::text AS published_at,
                v.environment_digest,
                v.suite_digest,
                v.environment_release_id::text AS environment_release_id,
                v.suite_release_id::text AS suite_release_id,
                v.public_suite_release_id::text AS public_suite_release_id
           FROM simulate_env_hub_version v
           JOIN simulate_env_hub_entry e ON e.id = v.entry_id
          WHERE v.id = $1 AND v.deleted = false AND e.deleted = false`,
        [rejectedVersionId],
      );
      expect(rejectedRows).toHaveLength(1);
      expect(rejectedRows[0]).toMatchObject({
        version_id: rejectedVersionId,
        owner_org_id: actor.organizationId,
        latest_version_id: null,
        certification_status: CERTIFICATION_STATUS.REJECTED,
        certified_at: null,
        published_at: null,
        environment_digest: '',
        suite_digest: '',
        environment_release_id: null,
        suite_release_id: null,
        public_suite_release_id: null,
      });

      const releaseCountsAfterRejected = await countOrgReleases(probe, actor.organizationId);
      expect(releaseCountsAfterRejected).toEqual(releaseCountsBeforeRejected);
    } finally {
      await releasePublisherSlotHold(probe, slotHold);
    }
  },
);
