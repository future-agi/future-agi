"""Browser-scoped Cloud and fresh-signup fixtures, installed only in the E2E image."""

import json
from contextvars import ContextVar
from typing import ClassVar

from accounts.views.signup import user_signup
from django.db.models.query import QuerySet
from django.http import Http404
from django.views.decorators.csrf import csrf_exempt
from rest_framework.response import Response
from rest_framework.views import APIView
from tfc.views.deployment import DeploymentInfoView
from tfc.views.setup_checks import SetupChecksView

CLOUD_FIXTURE_USER_AGENTS = frozenset(
    {"FutureAGI-E2E-Google-Fixture", "FutureAGI-E2E-Cloud-Billing"}
)
CLOUD_BILLING_USER_AGENT = "FutureAGI-E2E-Cloud-Billing"
FRESH_SIGNUP_USER_AGENT = "FutureAGI-E2E-Fresh-Signup"
SDK_E2E_EMAIL_PREFIX = "sdk-e2e-"
SDK_E2E_EMAIL_SUFFIX = "@futureagi.com"

_fresh_signup_override: ContextVar[bool] = ContextVar(
    "e2e_fresh_signup_override", default=False
)
_orig_queryset_exists = QuerySet.exists


def _e2e_queryset_exists(self):
    # Bypass only user_signup's unfiltered User.objects.using("default").exists()
    # owner check during FutureAGI-E2E-Fresh-Signup requests; filtered checks
    # such as email uniqueness still hit Postgres normally.
    if (
        _fresh_signup_override.get()
        and self.model._meta.label == "accounts.User"
        and not self.query.where.children
    ):
        return False
    return _orig_queryset_exists(self)


QuerySet.exists = _e2e_queryset_exists


class GoogleFixtureDeploymentInfoView(DeploymentInfoView):
    def get(self, request, *args, **kwargs):
        response = super().get(request, *args, **kwargs)
        # Only owned Cloud-surface flows use these synthetic browser identities. Keep the
        # ordinary OSS deployment-info response for every other browser and API caller.
        ua = request.headers.get("User-Agent")
        if ua in CLOUD_FIXTURE_USER_AGENTS:
            response.data = {
                **response.data,
                "result": {**response.data["result"], "mode": "cloud"},
            }
        elif ua == FRESH_SIGNUP_USER_AGENT:
            response.data = {
                **response.data,
                "result": {**response.data["result"], "account_exists": False},
            }
        return response


class FreshSignupSetupChecksView(SetupChecksView):
    """Presents a pre-owner first-run state ONLY for FutureAGI-E2E-Fresh-Signup."""

    def get(self, request, *args, **kwargs):
        response = super().get(request, *args, **kwargs)
        if (
            request.headers.get("User-Agent") == FRESH_SIGNUP_USER_AGENT
            and isinstance(getattr(response, "data", None), dict)
            and isinstance(response.data.get("result"), dict)
        ):
            response.data = {
                **response.data,
                "result": {**response.data["result"], "account_exists": False},
            }
        return response


def _is_sdk_e2e_signup(request) -> bool:
    """Allow futureagi-sdk's sdkgen/local_api_key.py --signup on the shared E2E stack."""
    if request.method != "POST":
        return False
    try:
        payload = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    email = payload.get("email")
    return (
        isinstance(email, str)
        and email.startswith(SDK_E2E_EMAIL_PREFIX)
        and email.endswith(SDK_E2E_EMAIL_SUFFIX)
    )


@csrf_exempt
def fresh_signup(request, *args, **kwargs):
    """Allows AUTH-E2E-004's synthetic browser and futureagi-sdk's E2E signup
    helper to exercise real password first_signup on a shared E2E DB where
    prior specs already created users. Every other caller still hits the
    unmodified closed-signup gate (403 SIGNUP_CLOSED)."""
    if request.headers.get(
        "User-Agent"
    ) != FRESH_SIGNUP_USER_AGENT and not _is_sdk_e2e_signup(request):
        return user_signup(request, *args, **kwargs)
    token = _fresh_signup_override.set(True)
    try:
        return user_signup(request, *args, **kwargs)
    finally:
        _fresh_signup_override.reset(token)


class CloudBillingFixtureUsageView(APIView):
    """Serves empty/synthetic Usage Summary V2 shell payloads ONLY for the E2E Cloud-Billing
    browser identity so Settings -> Usage & Billing renders the real SimulationRunLimitCard
    without cloud-overlay endpoints. Ordinary callers still receive 404."""

    authentication_classes: ClassVar[tuple] = ()
    permission_classes: ClassVar[tuple] = ()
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
        if self.kind == "billing_overview":
            return Response(
                {
                    "result": {
                        "plan": "payg",
                        "period": "2026-12",
                        "total": 0.76,
                        "line_items": [],
                    }
                }
            )
        if self.kind == "budgets":
            return Response({"result": {"budgets": []}})
        if self.kind == "invoices":
            return Response({"result": {"invoices": []}})
        if self.kind == "payment_methods":
            return Response({"result": []})
        if self.kind == "plans_and_addons":
            return Response({"result": {"billing_interval": "monthly"}})
        return Response(
            {
                "result": {
                    "plan": "payg",
                    "billing_period_start": "2026-12-01",
                    "billing_period_end": "2026-12-31",
                    "total_with_platform": 0.76,
                    "total_estimated_cost": 0.76,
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
                                {
                                    "range": "0 - 100K",
                                    "usage": 100000,
                                    "rate": "$0",
                                    "cost": 0,
                                },
                                {
                                    "range": "100K+",
                                    "usage": 380000,
                                    "rate": "$0.000002",
                                    "cost": 0.76,
                                },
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
                                {
                                    "range": "0 - 100",
                                    "usage": 24,
                                    "rate": "$0",
                                    "cost": 0,
                                },
                            ],
                        },
                    ],
                }
            }
        )
