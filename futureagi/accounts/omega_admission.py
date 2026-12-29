"""Which hosted Omega products a workspace is admitted to, for the Omega credential endpoints.

The decision belongs to the ``omega_rollout`` app (its ``enforce`` and ``service`` modules).
A build without that app admits no workspace: the session exchange, the Observe-target lookup
and EE's trigger admission all answer 403 ``omega_not_admitted`` and mint or confirm nothing.
With the app, its own answers stand: 404 ``product_not_admitted`` for a workspace admitted to
no hosted product, 503 ``verification_unavailable`` when the rollout store cannot be read.
"""

from __future__ import annotations

import importlib

from rest_framework.exceptions import PermissionDenied

NOT_ADMITTED_CODE = "omega_not_admitted"
NOT_ADMITTED_MESSAGE = "Omega is not enabled for this workspace."
_ROLLOUT_APP = "omega_rollout"


class OmegaNotAdmitted(PermissionDenied):
    default_detail = NOT_ADMITTED_MESSAGE
    default_code = NOT_ADMITTED_CODE


def _rollout_module(name):
    """``omega_rollout.<name>``, or None when the rollout app is not part of this build.

    Only the absence of the rollout app itself counts as "not part of this build": an import
    error inside the app (a missing dependency, a broken module) propagates, so it fails
    loudly instead of being read as a quiet refusal.
    """
    module = f"{_ROLLOUT_APP}.{name}"
    try:
        return importlib.import_module(module)
    except ModuleNotFoundError as exc:
        if exc.name in (_ROLLOUT_APP, module):
            return None
        raise


def exchange_claims(organization_id, workspace_id, *, route):
    """``(products, rollout_epoch)`` for an assertion minted for this workspace.

    Raises ``OmegaNotAdmitted`` without the rollout app, else whatever its
    ``require_platform`` raises (404 not admitted, 503 store unavailable).
    """
    enforce = _rollout_module("enforce")
    if enforce is None:
        raise OmegaNotAdmitted()
    claims = enforce.require_platform(organization_id, workspace_id, route=route)
    return claims.products, claims.epoch


def require_platform(organization_id, workspace_id, *, route):
    """Refuse a workspace admitted to no hosted Omega product (see ``exchange_claims``)."""
    exchange_claims(organization_id, workspace_id, route=route)


class RolloutStoreUnavailable(Exception):
    """The rollout store could not be read; the caller answers 503."""


def admitted_products(organization_id, workspace_id):
    """The ``{product: state}`` map this workspace is admitted to, for EE's trigger admission.

    Raises ``OmegaNotAdmitted`` without the rollout app and ``RolloutStoreUnavailable`` when
    the store cannot be read.
    """
    service = _rollout_module("service")
    store = _rollout_module("store")
    if service is None or store is None:
        raise OmegaNotAdmitted()
    try:
        return dict(service.claim_set(organization_id, workspace_id).products)
    except store.RolloutUnavailable as exc:
        raise RolloutStoreUnavailable() from exc
