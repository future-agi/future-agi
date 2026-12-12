"""Run the normal ALK scenario writer against a frozen copy of the suite."""

from __future__ import annotations

import json
import logging
from typing import Any

from django.conf import settings
from httpx import HTTPError

from simulate.services import harness_capacity
from simulate.services import hosted_harness_gateway as gateway
from simulate.services.harness_versioning import archives
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_sandbox import (
    SandboxFileNotFoundError,
    SandboxNotFoundError,
)

logger = logging.getLogger(__name__)


MISSING_SNAPSHOT = "source_world_snapshot_missing"
WRITER_SPEND_PATH = "/work/writer-cost.json"
_WRITER_SPEND_TIMEOUT_SECONDS = 15


def missing_snapshot_error():
    return HostedHarnessError(
        MISSING_SNAPSHOT,
        "This environment was built before uploaded sources were supported, so it has no world snapshot. Build a new environment and add the source there.",
        status_code=409,
    )


def _read_writer_spend(sandbox: Any) -> dict[str, Any] | None:
    try:
        body = sandbox.fs.download_file(
            WRITER_SPEND_PATH, _WRITER_SPEND_TIMEOUT_SECONDS
        )
    except (SandboxFileNotFoundError, SandboxNotFoundError):
        return None
    except Exception as error:  # noqa: BLE001 - never mask writer outcomes
        logger.warning(
            "Reviewed writer spend ledger could not be read (%s)",
            type(error).__name__,
        )
        return None
    try:
        raw = body.decode("utf-8") if isinstance(body, bytes | bytearray) else body
        ledger = json.loads(raw)
    except (ValueError, TypeError):
        logger.warning("Reviewed writer spend ledger is not valid JSON")
        return None
    if not isinstance(ledger, dict):
        logger.warning("Reviewed writer spend ledger is not a JSON object")
        return None
    return ledger


def author_additions(
    owner,
    files: dict[str, bytes],
    pin,
    cases,
    *,
    spend_out: dict[str, object] | None = None,
) -> dict[str, bytes]:
    if spend_out is not None:
        spend_out["executed"] = False
        spend_out["spend"] = None
        spend_out["model"] = ""
    if "manifest.json" not in files:
        raise missing_snapshot_error()
    provider = gateway.HostedHarnessGateway().client
    material = gateway._platform_simulator_material()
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
    env["ALK_SPEND_JOURNAL"] = WRITER_SPEND_PATH
    if spend_out is not None:
        spend_out["model"] = env.get("ALK_HARNESS_MODEL", "")
    domains = gateway._authoring_egress_domains(env, "", provider_profile=False)
    gateway._validate_resolved_egress_domains(
        domains, max_domains=provider.max_egress_domains
    )
    ttl = gateway._authoring_ttl_seconds(provider.name)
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
        try:
            result = sandbox.process.exec(
                prepare
                + "mkdir -p /work/current /work/additions && tar xzf /work/current-suite.tgz -C /work/current && "
                "python -m fi.alk.harness.reviewed_append /work/current /work/approved-cases.json /work/additions && "
                "tar czf /work/additions.tgz -C /work/additions .",
                env=env,
                timeout=ttl - 15,
            )
        finally:
            if spend_out is not None:
                spend_out["executed"] = True
                spend_out["spend"] = _read_writer_spend(sandbox)
        if result.exit_code:
            raise HostedHarnessError(
                "source_writer_failed",
                "The ALK scenario writer could not prove the additions.",
                status_code=422,
            )
        return archives.read_archive(
            sandbox.fs.download_file("/work/additions.tgz", 300)
        )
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
