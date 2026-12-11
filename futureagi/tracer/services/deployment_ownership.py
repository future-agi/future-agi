"""Fail-closed Omega EE deployment ownership check before Observe linking (OME-1924, OME-1956).

Before Future AGI creates an Observe project or default alert monitors for a
deployment id, it must verify with Omega EE that:
1. The deployment actually exists, AND
2. The deployment belongs to BOTH the caller's ``organization_id`` AND the
   caller's ``workspace_id``.

Never trust an optional caller-supplied ``X-FI-Expected-Organization-Id``
header alone, and never let the first workspace to name an id claim another
workspace's deployment.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import requests
import structlog

logger = structlog.get_logger(__name__)

DEPLOYMENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,127}$")
DEFAULT_VERIFY_TIMEOUT_SECONDS = 5.0


class DeploymentOwnershipError(Exception):
    """Raised when a deployment does not exist or does not belong to the workspace."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 404,
        code: str = "deployment_not_found",
    ):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


@dataclass(frozen=True)
class VerifiedDeployment:
    deployment_id: str
    organization_id: str
    workspace_id: str
    name: str


def _omega_ee_base_url(base_url: str | None = None) -> str:
    raw = (
        base_url
        or os.getenv("OMEGA_EE_INTERNAL_URL")
        or os.getenv("OMEGA_REMOTE_BASE_URL")
        or ""
    ).strip()
    return raw.rstrip("/")


def verify_deployment_workspace_ownership(
    *,
    deployment_id: str,
    organization_id: str,
    workspace_id: str,
    auth_token: str | None = None,
    base_url: str | None = None,
    timeout: float = DEFAULT_VERIFY_TIMEOUT_SECONDS,
) -> VerifiedDeployment:
    """Ask Omega EE whether ``deployment_id`` exists and belongs to ``(organization_id, workspace_id)``.

    Fails closed (raises ``DeploymentOwnershipError``) on invalid id, missing EE
    configuration, non-200 response, or any organization/workspace mismatch.
    """
    dep_id = str(deployment_id or "").strip()
    org_id = str(organization_id or "").strip()
    ws_id = str(workspace_id or "").strip()

    if not DEPLOYMENT_ID_PATTERN.fullmatch(dep_id):
        raise DeploymentOwnershipError(
            "Invalid deployment identifier.",
            status_code=400,
            code="invalid_deployment_id",
        )
    if not org_id or not ws_id:
        raise DeploymentOwnershipError(
            "Organization and workspace context are required.",
            status_code=403,
            code="workspace_context_required",
        )

    ee_url = _omega_ee_base_url(base_url)
    if not ee_url:
        raise DeploymentOwnershipError(
            "Deployment ownership verification service is not configured.",
            status_code=503,
            code="deployment_verification_unavailable",
        )

    headers: dict[str, str] = {
        "Accept": "application/json",
        "X-Omega-Organization-Id": org_id,
        "X-Omega-Workspace-Id": ws_id,
    }
    token = (auth_token or os.getenv("OMEGA_EE_INTERNAL_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    target_url = f"{ee_url}/workspace/deployments/{quote(dep_id, safe='')}"
    try:
        resp = requests.get(
            target_url,
            headers=headers,
            timeout=timeout,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        logger.warning(
            "omega_deployment_ownership_check_failed",
            deployment_id=dep_id,
            organization_id=org_id,
            workspace_id=ws_id,
            error=type(exc).__name__,
        )
        raise DeploymentOwnershipError(
            "Could not verify deployment ownership with Omega EE.",
            status_code=503,
            code="deployment_verification_unavailable",
        ) from exc

    if resp.status_code == 404:
        raise DeploymentOwnershipError(
            "Deployment not found in this workspace.",
            status_code=404,
            code="deployment_not_found",
        )
    if resp.status_code in (401, 403):
        raise DeploymentOwnershipError(
            "Caller is not authorized to access this deployment.",
            status_code=403,
            code="deployment_forbidden",
        )
    if resp.status_code != 200:
        raise DeploymentOwnershipError(
            f"Deployment ownership check failed (HTTP {resp.status_code}).",
            status_code=503,
            code="deployment_verification_unavailable",
        )

    try:
        payload: Any = resp.json()
    except ValueError as exc:
        raise DeploymentOwnershipError(
            "Deployment ownership service returned invalid JSON.",
            status_code=503,
            code="deployment_verification_unavailable",
        ) from exc

    dep = (
        payload.get("deployment")
        if isinstance(payload, dict) and isinstance(payload.get("deployment"), dict)
        else payload
    )
    if not isinstance(dep, dict):
        raise DeploymentOwnershipError(
            "Deployment record is malformed.",
            status_code=503,
            code="deployment_verification_unavailable",
        )

    owner_org = str(
        dep.get("organization_id")
        or dep.get("organizationId")
        or dep.get("org_id")
        or dep.get("orgId")
        or ""
    ).strip()
    owner_ws = str(dep.get("workspace_id") or dep.get("workspaceId") or "").strip()
    returned_id = str(
        dep.get("id") or dep.get("deployment_id") or dep.get("deploymentId") or ""
    ).strip()

    if returned_id and returned_id != dep_id:
        raise DeploymentOwnershipError(
            "Deployment identifier mismatch.",
            status_code=403,
            code="deployment_workspace_mismatch",
        )
    if owner_org != org_id or owner_ws != ws_id:
        logger.warning(
            "omega_deployment_ownership_mismatch",
            deployment_id=dep_id,
            caller_org_id=org_id,
            caller_workspace_id=ws_id,
        )
        raise DeploymentOwnershipError(
            "Deployment does not belong to this workspace.",
            status_code=403,
            code="deployment_workspace_mismatch",
        )

    return VerifiedDeployment(
        deployment_id=dep_id,
        organization_id=org_id,
        workspace_id=ws_id,
        name=str(dep.get("name") or dep_id),
    )
