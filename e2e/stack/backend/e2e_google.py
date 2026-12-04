"""Browser-scoped Cloud visibility fixtures, installed only in the E2E image."""

from django.http import Http404
from rest_framework.response import Response
from rest_framework.views import APIView

from tfc.views.deployment import DeploymentInfoView

CLOUD_FIXTURE_USER_AGENTS = frozenset(
    {"FutureAGI-E2E-Google-Fixture", "FutureAGI-E2E-Cloud-Billing"}
)
CLOUD_BILLING_USER_AGENT = "FutureAGI-E2E-Cloud-Billing"


class GoogleFixtureDeploymentInfoView(DeploymentInfoView):
    def get(self, request, *args, **kwargs):
        response = super().get(request, *args, **kwargs)
        # Only owned Cloud-surface flows use these synthetic browser identities. Keep the
        # ordinary OSS deployment-info response for every other browser and API caller.
        if request.headers.get("User-Agent") in CLOUD_FIXTURE_USER_AGENTS:
            response.data["result"]["mode"] = "cloud"
        return response


class CloudBillingFixtureUsageView(APIView):
    """Serves empty/synthetic Usage Summary V2 shell payloads ONLY for the E2E Cloud-Billing
    browser identity so Settings -> Usage & Billing renders the real SimulationRunLimitCard
    without cloud-overlay endpoints. Ordinary callers still receive 404."""

    authentication_classes = []
    permission_classes = []
    kind = "overview"

    def get(self, request, *args, **kwargs):
        if request.headers.get("User-Agent") != CLOUD_BILLING_USER_AGENT:
            raise Http404
        if self.kind == "notifications":
            return Response({"result": {"banners": []}})
        if self.kind == "time_series":
            return Response({"result": {"series": []}})
        if self.kind == "workspace_breakdown":
            return Response({"result": {"workspaces": []}})
        return Response(
            {
                "result": {
                    "plan": "payg",
                    "billing_period_start": "2026-12-01",
                    "billing_period_end": "2026-12-31",
                    "total_with_platform": 12.4,
                    "total_estimated_cost": 12.4,
                    "platform_fee": 0,
                    "dimensions": [
                        {
                            "key": "text_sim_tokens",
                            "display_name": "Text Simulation",
                            "current_usage": 480000,
                            "current_usage_raw": 480000,
                            "projected_usage": 720000,
                            "free_allowance": 100000,
                            "estimated_cost": 0.76,
                            "display_unit": "tokens",
                            "tier_breakdown": [
                                {"range": "0 - 100K", "usage": 100000, "rate": "$0", "cost": 0},
                                {"range": "100K+", "usage": 380000, "rate": "$0.000002", "cost": 0.76},
                            ],
                        },
                        {
                            "key": "voice_sim_minutes",
                            "display_name": "Voice Simulation",
                            "current_usage": 24,
                            "current_usage_raw": 24,
                            "projected_usage": 40,
                            "free_allowance": 100,
                            "estimated_cost": 0,
                            "display_unit": "minutes",
                            "tier_breakdown": [
                                {"range": "0 - 100", "usage": 24, "rate": "$0", "cost": 0},
                            ],
                        },
                    ],
                }
            }
        )
