import functools
import importlib

import structlog
from rest_framework.views import APIView

from tfc.host_updates.permissions import supported_installation
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import (
    ApiTextErrorResponseSerializer,
    DeploymentInfoResponseSerializer,
)
from tfc.utils.email import email_delivery_configured
from tfc.utils.general_methods import GeneralMethods
from tfc.views import deployment_mode
from tracer.utils.sdk_urls import sdk_urls

logger = structlog.get_logger(__name__)

# The billing package (ee.cloud) is installed apart from core and may be an
# older or newer revision. Each budget feature works only when the package
# provides the names core relies on for it: the total-spend catch-up the
# budget scheduler calls (without it a total-spend budget never pauses
# usage), and the recipient roles that let a budget e-mail that names no one
# reach the organization's Owners and Admins (without them it goes to no one).
#
# A total-spend budget also counts as enforced only when the package says it
# compares the threshold with this billing period's usage charges, the Usage
# charges figure on the Usage summary page, which is what Billing tells the user a
# total-spend budget counts. A package that measures total spend another
# way, or does not say, answers not enforced.
#
# Budget e-mail notices also count as delivered only when this install's
# e-mail backend delivers mail. The console and dummy backends (console is the
# self-hosted default without a mail service) accept a notice and send it
# nowhere, though the package counts it as reached and marks a notify budget
# Triggered.
_BUDGET_FEATURES = {
    "total_spend_budgets_enforced": (
        "ee.cloud.billing.budget_enforcement",
        ("evaluate_total_spend_budgets_catchup",),
        {"TOTAL_SPEND_BUDGET_MEASURE": "period_usage_charges"},
    ),
    "budget_notices_delivered": (
        "ee.cloud.billing.notifications",
        ("BUDGET_NOTICE_RECIPIENT_ROLES",),
        {},
    ),
}


def _billing_package_provides(
    module_name: str, names: tuple[str, ...], values: dict[str, str]
) -> bool:
    """Whether the module has every one of ``names`` and each of ``values``
    set to exactly the value given."""
    try:
        module = importlib.import_module(module_name)
        return all(hasattr(module, name) for name in names) and all(
            getattr(module, name, None) == value for name, value in values.items()
        )
    except ImportError:
        # No billing package (OSS and self-hosted), or one without this module.
        return False
    except Exception:
        logger.warning(
            "budget_feature_check_failed",
            module=module_name,
            names=[*names, *values],
            exc_info=True,
        )
        return False


@functools.cache
def budget_support() -> dict[str, bool]:
    """Whether the installed billing package pauses usage at a total-spend
    budget (measured as this billing period's usage charges) and sends budget
    e-mail notices that this install's e-mail backend delivers.

    Checked once per process. A check that fails for any reason answers
    False, so Billing says the budget is not enforced or not e-mailed rather
    than the request failing.
    """
    support = {
        feature: _billing_package_provides(module_name, names, values)
        for feature, (module_name, names, values) in _BUDGET_FEATURES.items()
    }
    # Only the notices answer reads the e-mail backend: total-spend
    # enforcement, which the budget scheduler also reads, does not depend on it.
    support["budget_notices_delivered"] = (
        support["budget_notices_delivered"] and email_delivery_configured()
    )
    return support


class DeploymentInfoView(APIView):
    """Public deployment-mode probe used by the frontend to gate UI.

    Returns ``{"mode": "oss"|"ee"|"cloud", "total_spend_budgets_enforced":
    bool, "budget_notices_delivered": bool, "host_update_status": bool,
    "sdk_urls": dict|None}``. No auth — public config: the first-run screen
    reads sdk_urls before anyone has signed in.
    """

    authentication_classes = []
    permission_classes = []

    @validated_request(
        responses={
            200: DeploymentInfoResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        }
    )
    def get(self, request, *args, **kwargs):
        mode = deployment_mode.get_deployment_mode()
        try:
            from accounts.views.signup import is_public_signup_open

            signup_enabled = is_public_signup_open()
        except Exception:
            # Non-DB unit tests or unmigrated boot: default open.
            signup_enabled = True
        gm = GeneralMethods(request)
        return gm.success_response(
            {
                "mode": mode,
                **budget_support(),
                "host_update_status": supported_installation() is not None,
                # A Cloud mode never carries URLs, whatever the settings say.
                "sdk_urls": None if mode == "cloud" else sdk_urls(),
                "signup_enabled": signup_enabled,
                "passkey_enabled": True,
            }
        )
