"""Hosted-job certification runner covering GitHub, archive, provider, remote, and website sources."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from typing import Any

from django.utils import timezone
from rest_framework.exceptions import ValidationError as DRFValidationError

from simulate.services.certification_runners.base import CaseRunner, Submission

_DRY_RUN_ARCHIVE_ID = str(uuid.UUID(int=0))


def start_gateway_for_job(job: Any, *, allow_design_hold: bool = False) -> None:
    """Start a job's hosted gateway workflow once; a terminal job is never restarted."""
    from temporalio.exceptions import WorkflowAlreadyStartedError

    from simulate.models import HostedHarnessJob
    from simulate.services.harness_design_review import design_unapproved
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.services.hosted_harness_ingress import _public_base_url
    from simulate.temporal.client import start_hosted_harness_gateway_workflow

    if job.state in {
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    }:
        return
    if not allow_design_hold and (
        job.state == HostedHarnessJob.State.RECEIVED or design_unapproved(job)
    ):
        raise HostedHarnessError(
            "design_review_required",
            "the environment job is waiting for design review approval",
            status_code=409,
        )
    base_url = _public_base_url()
    retry_cfg = job.payload["retry"]
    try:
        start_hosted_harness_gateway_workflow(
            str(job.id),
            base_url,
            retry_cfg["max_infrastructure_attempts"],
            retry_cfg["initial_backoff_seconds"],
            retry_cfg["max_backoff_seconds"],
            allow_completed_replay=False,
        )
    except WorkflowAlreadyStartedError:
        pass


def materialize_agent(
    spec: Mapping[str, Any],
    organization: Any,
    *,
    fake_secret_refs: bool = False,
) -> dict[str, Any]:
    """Resolve and merge multi-set credentials and validate through ``HarnessAgentSerializer``."""
    from simulate.serializers.harness_job import HarnessAgentSerializer
    from simulate.services.certification import CertificationError
    from simulate.services.certification_credentials import credential_set_secret_refs
    from simulate.services.hosted_harness import HostedHarnessError

    agent = spec.get("agent") or {}
    cred_names = list(agent.get("credentials") or [])

    secret_refs: dict[str, dict[str, str]] = {}
    _DRY_RUN_ALIASES: dict[str, tuple[str, ...]] = {
        "cua_endpoint": ("CUA_ENDPOINT_TOKEN",),
        "retell": ("RETELL_API_KEY",),
        "retell_chat": ("RETELL_API_KEY",),
        "vapi": ("VAPI_API_KEY",),
        "livekit": ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"),
    }
    connector_name = str(agent.get("connector") or "auto")
    for set_name in cred_names:
        if fake_secret_refs:
            aliases = _DRY_RUN_ALIASES.get(
                connector_name,
                (f"CERT_FAKE_{set_name.upper().replace('-', '_')}",),
            )
            refs = {
                alias: {
                    "manager": "platform-vault",
                    "key": f"cert-dry-run-{set_name}-{alias.lower()}",
                    "version": "1",
                    "purpose": "target_provider",
                }
                for alias in aliases
            }
        else:
            try:
                refs = credential_set_secret_refs(organization, set_name)
            except HostedHarnessError as exc:
                raise CertificationError(
                    exc.code,
                    f"case {spec['case_key']}: {exc.message}",
                    status_code=422,
                ) from exc
        overlap = sorted(set(secret_refs) & set(refs))
        if overlap:
            raise CertificationError(
                "credential_alias_conflict",
                f"case {spec['case_key']}: duplicate credential alias(es): "
                f"{', '.join(overlap)}",
                status_code=422,
            )
        secret_refs.update(refs)

    mode = agent.get("mode")
    call_direction = agent.get("call_direction")
    config = dict(agent.get("config") or {})

    value = {
        "connector": agent.get("connector", "auto"),
        **({"mode": mode} if mode else {}),
        **({"call_direction": call_direction} if call_direction else {}),
        "config": config,
        "secret_refs": secret_refs,
    }
    serializer = HarnessAgentSerializer(data=value)
    if not serializer.is_valid():
        raise CertificationError(
            "case_payload_invalid",
            f"case {spec['case_key']}: invalid agent configuration: {serializer.errors}",
            status_code=422,
        )
    return dict(serializer.validated_data)


def _build_github_source(
    source: Mapping[str, Any], spec: Mapping[str, Any], campaign: Any, dry_run: bool
) -> dict[str, Any]:
    del spec, campaign, dry_run
    repo = str(source["repository"])
    for prefix in ("https://github.com/", "git@github.com:"):
        if repo.startswith(prefix):
            repo = repo[len(prefix) :]
    repo = repo.removesuffix(".git")
    src: dict[str, Any] = {
        "kind": "github",
        "repository": repo,
        "ref": source["commit_sha"],
        "commit_sha": source["commit_sha"],
        "visibility": source.get("visibility", "public"),
    }
    subfolder = source.get("subfolder") or source.get("path")
    if subfolder:
        src["subfolder"] = subfolder
    return src


def _build_archive_source(
    source: Mapping[str, Any], spec: Mapping[str, Any], campaign: Any, dry_run: bool
) -> dict[str, Any]:
    del spec
    if dry_run:
        return {"kind": "archive", "archive_artifact_id": _DRY_RUN_ARCHIVE_ID}
    from minio.error import S3Error

    from simulate.services.certification import CertificationError
    from simulate.services.certification_fixtures import upload_staged_fixture

    try:
        archive_id = upload_staged_fixture(
            campaign.organization,
            str(source["fixture"]),
            str(source["source_fingerprint"]),
        )
    except (ValueError, KeyError, FileNotFoundError) as exc:
        raise CertificationError(
            "archive_fixture_upload_failed",
            f"archive fixture {source.get('fixture')!r} failed upload: {exc}",
            status_code=422,
        ) from exc
    except S3Error as exc:
        if getattr(exc, "code", None) in {"NoSuchKey", "NoSuchObject", "NoSuchBucket"}:
            raise CertificationError(
                "archive_fixture_missing",
                f"archive fixture {source.get('fixture')!r} is missing in private storage",
                status_code=422,
            ) from exc
        raise
    return {"kind": "archive", "archive_artifact_id": archive_id}


def _build_provider_source(
    source: Mapping[str, Any], spec: Mapping[str, Any], campaign: Any, dry_run: bool
) -> dict[str, Any]:
    del source, spec, campaign, dry_run
    return {"kind": "provider"}


def _build_remote_source(
    source: Mapping[str, Any], spec: Mapping[str, Any], campaign: Any, dry_run: bool
) -> dict[str, Any]:
    del spec, campaign, dry_run
    return {"kind": "remote", "endpoint": source.get("endpoint")}


def _build_website_source(
    source: Mapping[str, Any], spec: Mapping[str, Any], campaign: Any, dry_run: bool
) -> dict[str, Any]:
    del spec, campaign, dry_run
    return {"kind": "website", "website": dict(source["website"])}


SourceBuilder = Callable[
    [Mapping[str, Any], Mapping[str, Any], Any, bool], dict[str, Any]
]

SOURCE_BUILDERS: dict[str, SourceBuilder] = {
    "github": _build_github_source,
    "archive": _build_archive_source,
    "provider": _build_provider_source,
    "remote": _build_remote_source,
    "website": _build_website_source,
}


def build_case_job_payload(
    case: Any,
    campaign: Any,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Materialize a ``HostedHarnessJob`` payload from the normalized v2 case spec."""
    from simulate.serializers.harness_job import HarnessJobCreateSerializer
    from simulate.services.certification import (
        CertificationError,
        case_certification_metadata,
    )

    spec = case.spec
    agent = spec.get("agent") or {}
    source = spec.get("source") or {}
    src_kind = source.get("kind") or "remote"
    builder = SOURCE_BUILDERS.get(src_kind)
    if builder is None:
        raise CertificationError(
            "invalid_source",
            f"case {case.case_key}: unsupported source kind {src_kind!r}",
            status_code=422,
        )
    src = builder(source, spec, campaign, dry_run)
    if agent.get("env"):
        src["environment_values"] = dict(agent["env"])

    defaults = campaign.normalized_suite.get("defaults") or {}
    seed = spec.get("seed")

    metadata: dict[str, Any] = dict(agent.get("hints") or {})
    metadata["certification"] = case_certification_metadata(case, campaign)

    payload = {
        "schema_version": "futureagi.harness-job.v1",
        "source": src,
        "agent": materialize_agent(
            spec, campaign.organization, fake_secret_refs=dry_run
        ),
        "scenario_count": spec.get("scenario_count", 1),
        **({"seed": seed} if seed is not None else {}),
        "runtime": {
            "isolation": "dedicated_vm",
            "cpu_units": 4,
            "memory_mb": 8192,
            "parallelism": 1,
            "concurrency_weight": 1,
            "max_duration_seconds": spec.get("max_duration_seconds")
            or defaults.get("max_duration_seconds", 7200),
            "network_policy": "live",
        },
        "security": {
            "untrusted_source": True,
            "read_only_source": True,
            "allow_privileged": False,
            "allow_host_runtime_control": False,
            "allowed_egress_domains": [],
        },
        "retry": {
            "max_infrastructure_attempts": 2,
            "initial_backoff_seconds": 5,
            "max_backoff_seconds": 60,
            "retryable_domains": ["infrastructure"],
        },
        "artifacts": {
            "level": (defaults.get("artifacts") or {}).get("level", "full"),
            "retention_days": 30,
            "allow_bundle_download": True,
            "max_artifact_bytes": 0,
        },
        "metadata": metadata,
    }
    serializer = HarnessJobCreateSerializer(data=payload)
    if not serializer.is_valid():
        raise CertificationError(
            "case_payload_invalid",
            f"case {case.case_key}: manifest materialized an invalid job "
            f"payload: {serializer.errors}",
            status_code=422,
        )
    return dict(serializer.validated_data)


def _extract_validation_error_code(exc: DRFValidationError) -> str:
    codes = exc.get_codes()
    if isinstance(codes, str):
        return codes
    if isinstance(codes, list) and codes:
        return str(codes[0])
    if isinstance(codes, dict):
        for val in codes.values():
            if isinstance(val, str):
                return val
            if isinstance(val, list) and val:
                return str(val[0])
    return "validation_error"


class HostedJobRunner(CaseRunner):
    """Default runner: submits ordinary ``HostedHarnessJob`` workloads or preflight checks."""

    kind = "hosted_job"

    def check_admission(self, spec: dict[str, Any], organization: Any) -> None:
        from simulate.services.certification import CertificationError
        from simulate.services.certification_fixtures import fixture_exists

        expect_refused = (spec.get("expect") or {}).get("outcome") == "refused"
        try:
            materialize_agent(spec, organization)
        except CertificationError as exc:
            if not (expect_refused and exc.code == "case_payload_invalid"):
                raise
        source = spec.get("source") or {}
        if source.get("kind") == "archive":
            fingerprint = str(source.get("source_fingerprint") or "")
            fixture = str(source.get("fixture") or "")
            if not fixture_exists(organization, fingerprint):
                raise CertificationError(
                    "archive_fixture_missing",
                    f"case {spec['case_key']}: archive fixture {fixture!r} is not staged "
                    f"for organization {organization.id}; run: "
                    f"python manage.py certification_archive_fixture "
                    f"--organization {organization.id} --from-dir <checkout> "
                    f"--fixture {fixture}",
                    status_code=422,
                )

    def submit(self, case: Any, campaign: Any) -> Submission:
        from simulate.models import CertificationCase
        from simulate.services.certification import CertificationError
        from simulate.services.harness_provider import (
            admit_hosted_job,
            preflight_payload,
        )
        from simulate.services.hosted_harness import HostedHarnessError
        from simulate.services.hosted_harness_ingress import _public_base_url

        spec = case.spec or {}
        verify = spec.get("verify", "build")
        expect = spec.get("expect") or {"outcome": "completed"}
        expect_refused = expect.get("outcome") == "refused"
        run_after_build = verify == "simulate" and expect.get("outcome") == "completed"

        if verify == "preflight":
            try:
                payload = build_case_job_payload(case, campaign)
            except (HostedHarnessError, DRFValidationError, CertificationError) as exc:
                if not expect_refused:
                    raise
                if isinstance(exc, (HostedHarnessError, CertificationError)):
                    code = exc.code
                    status_code = exc.status_code
                else:
                    code = _extract_validation_error_code(exc)
                    status_code = 400
                detail = dict(case.failure_detail or {})
                detail["refusal"] = {"code": code, "status": status_code}
                case.failure_detail = detail
                case.state = CertificationCase.State.RUNNING
                if case.started_at is None:
                    case.started_at = timezone.now()
                case.save(
                    update_fields=[
                        "failure_detail",
                        "state",
                        "started_at",
                        "updated_at",
                    ]
                )
                return Submission(job=None, settled=True, run_after_build=False)
            base_url = _public_base_url()
            body, status_code = preflight_payload(
                campaign.organization,
                campaign.workspace,
                payload,
                base_url=base_url,
            )
            ready = (
                bool(body.get("ready_to_submit")) if isinstance(body, dict) else False
            )
            err_code = (
                str(body.get("error") or body.get("code") or "")
                if isinstance(body, dict)
                else ""
            )
            detail = dict(case.failure_detail or {})
            detail["preflight"] = {
                "ok": status_code == 200 and ready,
                "ready_to_submit": ready,
                "status_code": status_code,
                **({"code": err_code} if err_code else {}),
            }
            if expect_refused and (status_code >= 400 or err_code):
                detail["refusal"] = {
                    "code": err_code or "preflight_failed",
                    "status": status_code,
                }
            case.failure_detail = detail
            case.state = CertificationCase.State.RUNNING
            if case.started_at is None:
                case.started_at = timezone.now()
            case.save(
                update_fields=["failure_detail", "state", "started_at", "updated_at"]
            )
            return Submission(job=None, settled=True, run_after_build=False)

        if case.hosted_harness_job_id is not None:
            update_fields = ["state", "updated_at"]
            case.state = CertificationCase.State.RUNNING
            if case.started_at is None:
                case.started_at = timezone.now()
                update_fields.append("started_at")
            case.save(update_fields=update_fields)
            start_gateway_for_job(case.hosted_harness_job)
            return Submission(
                job=case.hosted_harness_job,
                settled=False,
                run_after_build=run_after_build,
            )

        from simulate.models import HostedHarnessJob
        from simulate.services.hosted_harness import SchedulerUnavailable

        # Reuse a previously admitted job before uploading a fresh archive
        # fixture so a crash between admission and case.save() stays idempotent.
        existing = HostedHarnessJob.no_workspace_objects.filter(
            organization=campaign.organization,
            idempotency_key=case.idempotency_key,
        ).first()
        if existing is not None:
            case.hosted_harness_job = existing
            case.state = CertificationCase.State.RUNNING
            if case.started_at is None:
                case.started_at = timezone.now()
            case.save(
                update_fields=[
                    "hosted_harness_job",
                    "state",
                    "started_at",
                    "updated_at",
                ]
            )
            start_gateway_for_job(existing)
            return Submission(
                job=existing,
                settled=False,
                run_after_build=run_after_build,
            )

        try:
            payload = build_case_job_payload(case, campaign)
            base_url = _public_base_url()
            job, _created = admit_hosted_job(
                campaign.organization,
                campaign.workspace,
                None,
                payload,
                case.idempotency_key,
                base_url,
            )
        except SchedulerUnavailable:
            raise
        except (HostedHarnessError, DRFValidationError, CertificationError) as exc:
            if not expect_refused:
                raise
            if isinstance(exc, HostedHarnessError):
                code = exc.code
                status_code = exc.status_code
            elif isinstance(exc, CertificationError):
                code = exc.code
                status_code = exc.status_code
            else:
                code = _extract_validation_error_code(exc)
                status_code = 400
            detail = dict(case.failure_detail or {})
            detail["refusal"] = {"code": code, "status": status_code}
            case.failure_detail = detail
            case.state = CertificationCase.State.RUNNING
            if case.started_at is None:
                case.started_at = timezone.now()
            case.save(
                update_fields=["failure_detail", "state", "started_at", "updated_at"]
            )
            return Submission(job=None, settled=True, run_after_build=False)

        case.hosted_harness_job = job
        case.state = CertificationCase.State.RUNNING
        if case.started_at is None:
            case.started_at = timezone.now()
        case.save(
            update_fields=[
                "hosted_harness_job",
                "state",
                "started_at",
                "updated_at",
            ]
        )
        start_gateway_for_job(job)
        return Submission(job=job, settled=False, run_after_build=run_after_build)
