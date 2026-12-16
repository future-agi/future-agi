"""Live Console admission for the owner Omega EE stored with a trigger. Internal and read-only.

``POST /accounts/omega/trigger-admission/``: before EE runs a trigger or webhook for its stored
owner, it asks whether that person may still use the Console in that workspace. The route takes
neither a browser token nor an API key: the host-events channel's shared secret signs a
domain-separated body (``X-Omega-Admission-Key-Id`` and ``X-Omega-Admission-Signature``, HMAC-SHA256
over ``omega-trigger-admission/v1\\n`` + body). It returns no credential and creates nothing.

Answers:

- 503 ``admission_unavailable``: the channel is not configured, or the database or rollout
  store cannot be read.
- 401 ``admission_refused``: a missing or wrong signature, key id or issuer, a malformed body,
  or a timestamp more than 30 seconds from this server's clock.
- 403 ``omega_not_admitted``: this build has no rollout app (``accounts.omega_admission``).
- 200 ``{"nonce", "products"}``, with ``reason`` (``owner_removed`` or ``owner_role_denied``)
  and no products when the owner may no longer act there.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from uuid import UUID

from django.db import DatabaseError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.host_events.config import READY, load_config
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.omega_admission import RolloutStoreUnavailable, admitted_products
from accounts.omega_session import delegation_role
from tfc.routers import force_primary
from tfc.utils.api_errors import build_error_envelope

DOMAIN = b"omega-trigger-admission/v1\n"
MAX_BODY_BYTES = 4096
MAX_CLOCK_SKEW_SECONDS = 30
FIELDS = frozenset(
    {
        "issuer",
        "subject",
        "organizationId",
        "workspaceId",
        "product",
        "nonce",
        "timestamp",
    }
)
_SIGNATURE = re.compile(r"[0-9a-f]{64}\Z")


def _refused():
    return Response(
        build_error_envelope(
            "Trigger admission refused.", status_code=401, code="admission_refused"
        ),
        status=401,
    )


def _unavailable():
    return Response(
        build_error_envelope(
            "Trigger admission is unavailable.",
            status_code=503,
            code="admission_unavailable",
        ),
        status=503,
    )


def _parse(body, issuer):
    """The request's fields, or None for anything malformed, stale or for another issuer."""
    try:
        value = json.loads(body)
        if (
            not isinstance(value, dict)
            or set(value) != FIELDS
            or value["issuer"] != issuer
            or value["product"] != "console"
            or type(value["timestamp"]) is not int
            or abs(time.time() - value["timestamp"]) > MAX_CLOCK_SKEW_SECONDS
        ):
            return None
        for name in ("subject", "organizationId", "workspaceId", "nonce"):
            UUID(value[name])
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return None
    return value


def owner_refusal(value):
    """Why the stored owner may no longer use the Console there, or None."""
    membership = OrganizationMembership.no_workspace_objects.filter(
        user_id=value["subject"],
        user__is_active=True,
        organization_id=value["organizationId"],
        is_active=True,
    ).first()
    workspace = Workspace.no_workspace_objects.filter(
        pk=value["workspaceId"],
        organization_id=value["organizationId"],
        is_active=True,
    ).first()
    if membership is None or workspace is None:
        return "owner_removed"
    workspace_member = WorkspaceMembership.no_workspace_objects.filter(
        user_id=value["subject"],
        workspace=workspace,
        is_active=True,
    ).first()
    try:
        role = delegation_role(
            membership.level_or_legacy,
            workspace_member.level_or_legacy if workspace_member else None,
        )
    except ValueError:
        return "owner_role_denied"
    # Only an owner or admin may keep a trigger running unattended.
    return None if role in ("owner", "admin") else "owner_role_denied"


class OmegaTriggerAdmissionView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = []
    # A machine-to-machine control route, not a customer SDK operation.
    swagger_schema = None

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response

    def post(self, request):
        channel = load_config()
        if channel.state != READY:
            return _unavailable()
        # Read at most one byte past the limit, even without a Content-Length. No parser has
        # buffered request.data, and unauthenticated input never reaches the database.
        stream = request.stream
        body = stream.read(MAX_BODY_BYTES + 1) if stream is not None else b""
        signature = request.headers.get("X-Omega-Admission-Signature", "")
        if (
            len(body) > MAX_BODY_BYTES
            or request.headers.get("X-Omega-Admission-Key-Id") != channel.key_id
            or not _SIGNATURE.fullmatch(signature)
            or not hmac.compare_digest(
                hmac.new(channel.secret, DOMAIN + body, hashlib.sha256).hexdigest(),
                signature,
            )
        ):
            return _refused()
        value = _parse(body, channel.issuer)
        if value is None:
            return _refused()
        try:
            # Membership, workspace and rollout are all read from the primary.
            with force_primary():
                reason = owner_refusal(value)
                products = (
                    {}
                    if reason
                    else admitted_products(
                        value["organizationId"], value["workspaceId"]
                    )
                )
        except (DatabaseError, RolloutStoreUnavailable):
            return _unavailable()
        return Response(
            {
                "nonce": value["nonce"],
                "products": products,
                **({"reason": reason} if reason else {}),
            }
        )
