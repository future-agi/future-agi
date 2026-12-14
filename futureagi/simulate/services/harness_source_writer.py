"""Run the normal ALK scenario writer against a frozen copy of the suite."""

import json
import logging

from django.conf import settings
from httpx import HTTPError

from simulate.services import harness_capacity
from simulate.services import hosted_harness_gateway as gateway
from simulate.services.harness_versioning import archives
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_sandbox.guest_files import (
    SandboxFileTooLargeError,
    read_archive_bytes,
)
from simulate.services.reading_model_credentials import (
    revoke as revoke_model_token,
)
from simulate.services.reading_model_credentials import sandbox_model_material

logger = logging.getLogger(__name__)


MISSING_SNAPSHOT = "source_world_snapshot_missing"
# The additions join the suite, which may not inflate past this anyway.
ADDITIONS_MAX_BYTES = archives.MAX_ARCHIVE_INFLATED_BYTES


def missing_snapshot_error():
    return HostedHarnessError(
        MISSING_SNAPSHOT,
        "This environment was built before uploaded sources were supported, so it has no world snapshot. Build a new environment and add the source there.",
        status_code=409,
    )


def author_additions(owner, files, pin, cases):
    if "manifest.json" not in files:
        raise missing_snapshot_error()
    provider = gateway.HostedHarnessGateway().client
    ttl = gateway._authoring_ttl_seconds(provider.name)
    # The writer runs beside the environment's sources: it reaches models only through
    # the platform's endpoint on a token for this run, never with a platform gateway key.
    material, token = sandbox_model_material(
        gateway._platform_simulator_material(),
        organization_id=getattr(owner, "organization_id", None),
        run_seconds=ttl,
        label=f"reviewed-append job={owner.pk}",
    )
    try:
        return _author(owner, files, pin, cases, provider, material, ttl)
    finally:
        revoke_model_token(token)


def _author(owner, files, pin, cases, provider, material, ttl):
    env = {
        k: material[k]
        for k in (
            "AGENTCC_BASE_URL",
            "AGENTCC_API_KEY",
            "ALK_HARNESS",
            "ALK_HARNESS_MODEL",
            "ALK_CLAUDE_GATEWAY_URL",
            "ALK_CLAUDE_GATEWAY_API_KEY",
            "CLAUDE_CODE_USE_VERTEX",
        )
        if k in material
    }
    domains = gateway._authoring_egress_domains(env, "", provider_profile=False)
    # The model endpoint is on the platform; a configured domain list may not name it.
    platform_host = gateway._hostname_from_url(env["AGENTCC_BASE_URL"])
    if platform_host and platform_host not in domains:
        domains = [platform_host, *domains]
    gateway._validate_resolved_egress_domains(
        domains, max_domains=provider.max_egress_domains
    )
    cpu_units, memory_mb, disk_gb = harness_capacity.resolve_fixed_runtime_resources(
        owner.payload["runtime"]
    )
    spec = gateway.SandboxLaunchSpec(
        cpu_units=cpu_units,
        memory_mb=memory_mb,
        disk_gb=disk_gb,
        ttl_seconds=ttl,
        os_user=getattr(settings, "ALK_HOSTED_SANDBOX_OS_USER", "svc-control"),
        labels={
            "futureagi.job": str(owner.pk),
            "futureagi.authoring": "reviewed-append",
        },
        allowed_domains=tuple(sorted(domains)),
    )
    sandbox = provider.create(spec, timeout=provider.create_timeout_seconds)
    try:
        sandbox.fs.upload_file(archives.pack_archive(files), "/work/current-suite.tgz")
        sandbox.fs.upload_file(
            json.dumps(
                {
                    "pin": pin,
                    "evidence": {
                        "documents": [],
                        "records": [],
                        "cases": [
                            {k: v for k, v in case.items() if k != "proof_digest"}
                            for case in cases
                        ],
                    },
                }
            ).encode(),
            "/work/approved-cases.json",
        )
        overlay = gateway._alk_source_overlay()
        prepare = ""
        if overlay:
            sandbox.fs.upload_file(overlay, "/work/alk-src.tar.gz")
            prepare = "mkdir -p /work/alk-src && tar xzf /work/alk-src.tar.gz -C /work/alk-src && export PYTHONPATH=/work/alk-src && "
        result = sandbox.process.exec(
            prepare
            + "mkdir -p /work/current /work/additions && tar xzf /work/current-suite.tgz -C /work/current && "
            "python -m fi.alk.harness.reviewed_append /work/current /work/approved-cases.json /work/additions && "
            "tar czf /work/additions.tgz -C /work/additions .",
            env=env,
            timeout=ttl - 15,
        )
        if result.exit_code:
            raise HostedHarnessError(
                "source_writer_failed",
                "The ALK scenario writer could not prove the additions.",
                status_code=422,
            )
        # The guest writes this archive, so it is streamed and cut off at the limit.
        try:
            body = read_archive_bytes(
                sandbox, "/work/additions.tgz", limit=ADDITIONS_MAX_BYTES, timeout=300
            )
        except SandboxFileTooLargeError as error:
            raise HostedHarnessError(
                "source_writer_failed",
                "The ALK scenario writer's additions are larger than the size limit.",
                status_code=422,
            ) from error
        return archives.read_archive(body)
    finally:
        # A provider cleanup outage must preserve both a downloaded result and
        # any original writer exception. The sandbox also has a bounded TTL.
        try:
            sandbox.delete()
        except (RuntimeError, OSError, HTTPError) as error:
            logger.warning(
                "Reviewed writer sandbox cleanup failed for job %s (%s)",
                owner.pk,
                type(error).__name__,
            )
