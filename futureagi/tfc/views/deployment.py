import os

import structlog
from django.conf import settings
from rest_framework.views import APIView

from tfc.ee_loader import is_cloud_env, is_prod_cloud_env
from tfc.host_updates.permissions import supported_installation
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import (
    ApiTextErrorResponseSerializer,
    DeploymentInfoResponseSerializer,
)
from tfc.utils.general_methods import GeneralMethods
from tfc.views.setup_checks import _account_exists
from tracer.utils.sdk_urls import sdk_urls

logger = structlog.get_logger(__name__)


def _is_effective_cloud(deployment: str | None) -> bool:
    """Return True only when CLOUD_DEPLOYMENT names a cloud region AND
    CLOUD_DEPLOYMENT_SECRET validates against the EE deployment validator.

    Fails closed when the secret is missing/invalid or EE is absent so the
    frontend never mounts Cloud billing pages whose routes are not registered.
    """
    if not is_cloud_env(deployment):
        return False
    try:
        from ee.usage.deployment import _validate_cloud_secret
    except ImportError:
        return False
    secret = str(
        os.environ.get("CLOUD_DEPLOYMENT_SECRET")
        or getattr(settings, "CLOUD_DEPLOYMENT_SECRET", "")
        or ""
    )
    if _validate_cloud_secret(secret):
        return True
    logger.warning(
        "deployment_info_cloud_secret_invalid",
        cloud_deployment=deployment,
    )
    return False


class DeploymentInfoView(APIView):
    """Public deployment mode, host update status capability and, off production
    Future AGI Cloud, the URLs SDKs send API calls and spans to (``sdk_urls``):
    the first run screen shows them before anyone has signed in."""

    authentication_classes = []
    permission_classes = []

    @validated_request(
        responses={
            200: DeploymentInfoResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        }
    )
    def get(self, request, *args, **kwargs):
        deployment = (
            os.environ["CLOUD_DEPLOYMENT"] if "CLOUD_DEPLOYMENT" in os.environ else None
        )
        cloud = _is_effective_cloud(deployment)
        if cloud:
            mode = "cloud"
        elif os.environ.get("EE_LICENSE_KEY", ""):
            mode = "ee"
        else:
            mode = "oss"
        gm = GeneralMethods(request)
        return gm.success_response(
            {
                "mode": mode,
                "host_update_status": supported_installation() is not None,
                # Production Cloud regions never carry URLs, whatever the settings say.
                "sdk_urls": (
                    None
                    if (cloud and is_prod_cloud_env(deployment))
                    else sdk_urls(deployment if cloud else "")
                ),
                # On self-hosted installs, expose whether an active user already
                # exists (yes/no only) so login/setup hide first-run signup once
                # installation is complete.
                "account_exists": None if cloud else _account_exists(),
            }
        )
