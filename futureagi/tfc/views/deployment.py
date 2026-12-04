import os

import structlog
from rest_framework.views import APIView

from tfc.ee_loader import is_cloud_env
from tfc.host_updates.permissions import supported_installation
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import (
    ApiTextErrorResponseSerializer,
    DeploymentInfoResponseSerializer,
)
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)


class DeploymentInfoView(APIView):
    """Public deployment mode and host update status capability for the frontend."""

    authentication_classes = []
    permission_classes = []

    @validated_request(
        responses={
            200: DeploymentInfoResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        }
    )
    def get(self, request, *args, **kwargs):
        if is_cloud_env():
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
                "analytics": _browser_analytics(),
            }
        )


def _browser_analytics() -> dict:
    """Product analytics settings for a self-hosted browser; off on any fault,
    so the browser never sends on a guess."""
    try:
        from analytics.self_hosted import browser_analytics_settings

        return browser_analytics_settings()
    except Exception:  # noqa: BLE001 - deployment-info must always answer
        logger.debug("browser_analytics_settings_failed", exc_info=True)
        return {"enabled": False, "key": "", "host": ""}
