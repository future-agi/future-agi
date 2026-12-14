import os

from rest_framework.views import APIView

from tfc.ee_loader import is_cloud_env, is_prod_cloud_env
from tfc.host_updates.permissions import supported_installation
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import (
    ApiTextErrorResponseSerializer,
    DeploymentInfoResponseSerializer,
)
from tfc.utils.general_methods import GeneralMethods
from tracer.utils.sdk_urls import sdk_urls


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
        cloud = is_cloud_env()
        if cloud:
            mode = "cloud"
        elif os.environ.get("EE_LICENSE_KEY", ""):
            mode = "ee"
        else:
            mode = "oss"
        deployment = (
            os.environ["CLOUD_DEPLOYMENT"] if "CLOUD_DEPLOYMENT" in os.environ else None
        )
        gm = GeneralMethods(request)
        return gm.success_response(
            {
                "mode": mode,
                "host_update_status": supported_installation() is not None,
                # Production Cloud regions never carry URLs, whatever the settings say.
                "sdk_urls": None if is_prod_cloud_env() else sdk_urls(deployment),
            }
        )
