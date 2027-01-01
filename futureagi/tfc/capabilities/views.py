from __future__ import annotations

import structlog
from django.conf import settings
from drf_yasg.utils import swagger_auto_schema
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from agentic_eval.core_evals.fi_utils.custom_code_pause import (
    PAUSED_MESSAGE,
    custom_code_paused,
)
from model_hub.services.experiment_source_capabilities import get_experiment_run_sources
from model_hub.services.huggingface_capability import (
    HUGGINGFACE_IMPORT_UNAVAILABLE,
    huggingface_import_available,
)
from tfc.capabilities import service
from tfc.capabilities.contracts import (
    FEATURE_KIND_SERVICE,
    CapabilitiesResponseSerializer,
)
from tfc.capabilities.registry import FEATURE_REGISTRY
from tfc.licensing.types import (
    DenialReason,
    DeploymentFlavor,
    DeploymentLocation,
    LicenseState,
    derive_display_mode,
)
from tfc.utils.base_viewset import has_no_workspace_access
from tfc.utils.default_on import on_unless_turned_off
from tracer.services.collector_ingest import collector_grants_enabled
from tracer.services.derived_metrics.feature_flag import metrics_enabled
from tracer.services.export_storage import private_export_storage_refusal

logger = structlog.get_logger(__name__)


def apply_grants(features: dict) -> dict:
    """Reports a feature another entitlement grants as the server enforces
    it (``tfc.ee_gating.check_ee_feature``): allowed whenever the granting
    entitlement is (Topics with Insights). A feature its own entitlement
    allows, or whose granter is denied, keeps its own answer."""
    from tfc.ee_gating import granted_features

    for feature_id, granter_id in granted_features():
        entry = features.get(feature_id)
        granter = features.get(granter_id)
        if not entry or not granter or entry["allowed"] or not granter["allowed"]:
            continue
        entry["allowed"] = True
        entry["reason_code"] = None
    return features


class CapabilitiesView(APIView):
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(responses={200: CapabilitiesResponseSerializer})
    def get(self, request):
        org = getattr(request, "organization", None)
        org_id = str(org.id) if org else None

        flavor = service.get_deployment_flavor()
        location = service.get_deployment_location()
        license_state = self._get_license_state()
        display_mode = derive_display_mode(flavor, location, license_state)

        workspace_id = getattr(request, "workspace_id", None)
        # The authenticated request carries the workspace object; read its id so a
        # workspace-level deny (rollout) applies to the capability answer too.
        workspace = getattr(request, "workspace", None)
        if workspace_id is None and workspace is not None:
            workspace_id = str(workspace.id)
        rollout_admissions = self._rollout_admissions(org_id, workspace_id)
        features = {}
        for feature_id, feature_def in FEATURE_REGISTRY.items():
            if feature_def.rollout_product is not None:
                admission = (
                    service.ROLLOUT_UNREADABLE
                    if rollout_admissions is None
                    else rollout_admissions.get(feature_def.rollout_product)
                )
                decision = service.check_rollout(
                    feature_def,
                    org_id=org_id,
                    workspace_id=workspace_id,
                    admission=admission,
                )
            else:
                decision = service.check(feature_id, org_id=org_id)
            features[feature_id] = {
                "display_name": feature_def.display_name,
                "allowed": decision.allowed,
                "reason_code": decision.reason_code,
                "requires_network": decision.requires_network,
                "oss_baseline": feature_def.oss_baseline,
            }
        apply_grants(features)

        # Custom code evaluations follow the deployment's switch, the same one
        # the evaluator reads; when off, the entry carries its sentence. It is a
        # service state, not a licensed feature, and its kind says so.
        code_evals_on = not custom_code_paused()
        features["custom_code_evals"] = {
            "kind": FEATURE_KIND_SERVICE,
            "display_name": "Custom code evaluations",
            "allowed": code_evals_on,
            "reason_code": None
            if code_evals_on
            else DenialReason.SERVICE_UNAVAILABLE.value,
            "requires_network": False,
            "oss_baseline": True,
            **({} if code_evals_on else {"reason": PAUSED_MESSAGE}),
        }

        # Hugging Face import needs the optional datasets package; the entry
        # says whether this install can import it, not what a license grants.
        huggingface_available = huggingface_import_available()
        features["huggingface_import"] = {
            "kind": FEATURE_KIND_SERVICE,
            "display_name": "Hugging Face import",
            "allowed": huggingface_available,
            "reason_code": None
            if huggingface_available
            else DenialReason.SERVICE_UNAVAILABLE.value,
            "requires_network": True,
            "oss_baseline": True,
            **(
                {}
                if huggingface_available
                else {"reason": HUGGINGFACE_IMPORT_UNAVAILABLE}
            ),
        }

        # Observe exports need file storage that keeps them private; this is the
        # check that refuses the export request, so the app never offers one.
        export_refusal = private_export_storage_refusal()
        features["observe_exports"] = {
            "kind": FEATURE_KIND_SERVICE,
            "display_name": "Observe exports",
            "allowed": export_refusal is None,
            "reason_code": None
            if export_refusal is None
            else DenialReason.SERVICE_UNAVAILABLE.value,
            "requires_network": False,
            "oss_baseline": True,
            **({} if export_refusal is None else {"reason": export_refusal}),
        }

        # Stars follow the switch their own route reads. Metadata saves with the
        # dataset's settings on every install.
        for feature_id, display_name, available in (
            (
                "dataset_stars",
                "Star datasets",
                on_unless_turned_off("DSX_DATASET_STARS_ENABLED"),
            ),
            ("dataset_metadata", "Dataset metadata", True),
        ):
            features[feature_id] = {
                "kind": FEATURE_KIND_SERVICE,
                "display_name": display_name,
                "allowed": available,
                "reason_code": None
                if available
                else DenialReason.SERVICE_UNAVAILABLE.value,
                "requires_network": False,
                "oss_baseline": True,
            }

        response_data: dict[str, object] = {
            "deployment_flavor": flavor.value,
            "display_mode": display_mode.value,
            "license_state": license_state.value,
            "features": features,
            "run_limits": {
                "max_executions_per_run": settings.HARNESS_MAX_EXECUTIONS_PER_RUN
            },
            "metrics_enabled": metrics_enabled(org=org),
            "coding_agent_attempts_enabled": (
                settings.AGENT_FIX_OUTSIDE_ATTEMPTS_ENABLED
            ),
            "voice_provider_import_enabled": collector_grants_enabled(),
            # A caller with no workspace seat gets the no-workspace answer, so
            # the report never names a workspace it cannot open.
            "experiment_run_sources": get_experiment_run_sources(
                None if has_no_workspace_access(request) else request
            ),
        }

        # A caller marked ``no_workspace_access`` (a member below organization
        # Admin with no workspace seat) gets the feature flags only, never the
        # license or instance details.
        is_admin_view = (
            location == DeploymentLocation.SELF_HOSTED
            and not has_no_workspace_access(request)
            and self._is_admin(request)
        )
        if is_admin_view:
            response_data["license"] = self._get_license_details()
            response_data["instance_id"] = self._get_instance_id()

        serializer = CapabilitiesResponseSerializer(data=response_data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.data)
        if not is_admin_view:
            # Non-admins never see license/instance metadata, even as
            # null placeholders — the DRF serializer would otherwise
            # render both fields as null because they are declared
            # optional.
            data.pop("license", None)
            data.pop("instance_id", None)
        # Per-user, per-workspace answer: never stored by a shared cache.
        return Response(data, headers={"Cache-Control": "private, no-store"})

    def _rollout_admissions(self, org_id, workspace_id):
        from omega_rollout import service as rollout
        from omega_rollout.store import RolloutUnavailable

        try:
            return rollout.admissions(org_id, workspace_id)
        except (RolloutUnavailable, RuntimeError):
            logger.warning("capabilities_view_rollout_unavailable")
            return None

    def _get_license_state(self) -> LicenseState:
        snapshot = service.get_license_snapshot()
        if snapshot is None:
            if service.get_deployment_flavor() == DeploymentFlavor.CLOUD:
                return LicenseState.NOT_APPLICABLE
            return LicenseState.MISSING
        return snapshot.live_state()

    def _get_license_details(self) -> dict | None:
        snapshot = service.get_license_snapshot()
        if snapshot is None:
            return None
        if snapshot.state in (LicenseState.MISSING, LicenseState.NOT_APPLICABLE):
            return None
        return {
            "issued_to": snapshot.issued_to,
            "band": snapshot.band,
            "license_type": snapshot.license_type.value
            if snapshot.license_type
            else None,
            "expires_at": snapshot.expires_at.isoformat()
            if snapshot.expires_at
            else None,
            "grace_ends_at": snapshot.grace_ends_at.isoformat()
            if snapshot.grace_ends_at
            else None,
            "features_count": len(snapshot.features),
            "state": snapshot.live_state().value,
        }

    def _get_instance_id(self) -> str | None:
        try:
            from tfc.deployment_telemetry.state import get_or_create_telemetry_state

            state = get_or_create_telemetry_state()
            return str(state.instance_id)
        except Exception:
            logger.debug("capabilities_view_instance_id_unavailable", exc_info=True)
            return None

    def _is_admin(self, request) -> bool:
        user = request.user
        if not user or not user.is_authenticated:
            return False
        org = getattr(request, "organization", None)
        if org is None:
            return user.is_staff
        try:
            from tfc.constants.roles import OrganizationRoles

            admin_roles = (
                OrganizationRoles.OWNER,
                OrganizationRoles.ADMIN,
            )
            membership = user.organization_memberships.filter(organization=org).first()
            if membership and membership.role in admin_roles:
                return True
        except Exception:
            logger.debug("capabilities_view_membership_check_failed", exc_info=True)
        return user.is_staff
