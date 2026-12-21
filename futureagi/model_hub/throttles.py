"""Limits on the three features that run on Future AGI's platform models.

The smart filter, the criteria helper and the AI eval writer each have their own
limit, counted after sign-in: one budget per organization, and one per user within
that organization. Only POST counts, the method that runs the feature. Rates are
DRF-style strings (``60/min``) read from Django settings on each request:

| Feature | Applied by | Organization | User |
|---|---|---|---|
| Smart filter | ``AIFilterView`` | 60/min | 30/min |
| Criteria helper | ``OptimizedDatasetKbView``, ``OptimizedDatasetView`` | 60/min | 30/min |
| AI eval writer | ``AIEvalWriterView`` | 60/min | 30/min |

Settings: ``<FEATURE>_ORG_THROTTLE_RATE`` and ``<FEATURE>_USER_THROTTLE_RATE``, where
``<FEATURE>`` is ``SMART_FILTER``, ``CRITERIA_HELPER`` or ``AI_EVAL_WRITER``.

A request past either budget gets the standard 429 envelope with ``Retry-After``,
code ``throttled`` and one sentence that says which budget ran out (the user's or
the organization's) and how many seconds to wait, the ``Retry-After`` value. The
sentences are in ``tfc.utils.error_codes`` under each throttle's ``messages``; the
criteria helper's speak of Optimize runs, where people start it. A refused request
counts against neither budget. The budgets are the atomic sliding windows of
``accounts.omega_rate_window`` in the default cache's Redis; when that store is down,
the request is refused 503 with ``Retry-After`` rather than let through unlimited.
"""

import math
import os
from collections.abc import Sequence
from typing import TYPE_CHECKING, NoReturn

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from rest_framework.exceptions import Throttled
from rest_framework.request import Request
from rest_framework.throttling import BaseThrottle

from accounts.omega_rate_window import (
    AtomicRateThrottle,
    Window,
    parse_rate,
    window_key,
)
from tfc.utils.error_codes import get_error_message
from tfc.utils.tenant_scope import caller_organization

ORGANIZATION_RATE = "60/min"
USER_RATE = "30/min"
ORGANIZATION = "organization"
USER = "user"


def _rate(setting, default):
    return parse_rate(getattr(settings, setting, None) or default)


def _wait_in_words(seconds):
    """The wait as a refusal's sentence reads it: ``1 second`` or ``<N> seconds``."""
    return "1 second" if seconds == 1 else f"{seconds} seconds"


class PlatformFeatureThrottled(Throttled):
    """A 429 whose message already says when to try again.

    DRF's ``Throttled`` would add its own wait sentence; this one keeps the message
    as given, and ``wait`` still becomes the ``Retry-After`` header.
    """

    def __init__(self, message: str, wait: int) -> None:
        super().__init__(detail=message)
        self.wait = wait


class PlatformFeatureThrottle(AtomicRateThrottle):
    """One feature's budgets: per organization, and per user within it."""

    scope = ""
    organization_rate = ("", ORGANIZATION_RATE)
    user_rate = ("", USER_RATE)
    # Budget -> error_codes key of the sentence a refusal shows.
    messages = {ORGANIZATION: "", USER: ""}
    # The budget of each window, in the order windows() returns them.
    budgets: Sequence[str] = ()

    def windows(self, request, view):
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return None
        organization_id = getattr(caller_organization(request), "pk", None)
        user_id = getattr(user, "pk", None)
        windows = []
        budgets: list[str] = []
        self.budgets = budgets
        if organization_id is not None:
            # One Redis Cluster slot for both of the organization's windows.
            tag = f"{{o:{organization_id}}}"
            limit, seconds = _rate(*self.organization_rate)
            windows.append(Window(window_key(self.scope, tag, "org"), limit, seconds))
            budgets.append(ORGANIZATION)
        else:
            tag = f"{{u:{user_id}}}"
        if user_id is not None:
            limit, seconds = _rate(*self.user_rate)
            key = window_key(self.scope, tag, "user", str(user_id))
            windows.append(Window(key, limit, seconds))
            budgets.append(USER)
        return windows or None

    def refusal(self, wait: float) -> PlatformFeatureThrottled | None:
        """The 429 for the budget that refused this request, or None if it admitted it.

        ``wait`` is the view's wait across all its throttles. When both budgets are
        full the organization's is named: it is the first window refused.
        """
        if self.refused_by is None:
            return None
        seconds = math.ceil(wait)
        key = self.messages[self.budgets[self.refused_by]]
        return PlatformFeatureThrottled(
            get_error_message(key).format(wait=_wait_in_words(seconds)), seconds
        )


if TYPE_CHECKING:
    from rest_framework.views import APIView

    _LimitedViewBase = APIView
else:
    _LimitedViewBase = object


class PlatformFeatureLimited(_LimitedViewBase):
    """View mixin: each POST draws on ``platform_throttle``, and a refusal says which
    budget ran out and when to try again."""

    platform_throttle: type[PlatformFeatureThrottle] | None = None
    _platform_throttle: PlatformFeatureThrottle | None = None

    def get_throttles(self) -> list[BaseThrottle]:
        throttles = super().get_throttles()
        self._platform_throttle = None
        if self.request.method == "POST":
            if self.platform_throttle is None:
                raise ImproperlyConfigured(
                    f"{type(self).__name__} must set platform_throttle."
                )
            self._platform_throttle = self.platform_throttle()
            throttles.append(self._platform_throttle)
        return throttles

    def throttled(self, request: Request, wait: float) -> NoReturn:
        throttle = getattr(self, "_platform_throttle", None)
        refusal = throttle.refusal(wait) if throttle is not None else None
        if refusal is not None:
            raise refusal
        super().throttled(request, wait)


class SmartFilterThrottle(PlatformFeatureThrottle):
    scope = "platform_smart_filter"
    organization_rate = ("SMART_FILTER_ORG_THROTTLE_RATE", ORGANIZATION_RATE)
    user_rate = ("SMART_FILTER_USER_THROTTLE_RATE", USER_RATE)
    messages = {
        ORGANIZATION: "SMART_FILTER_ORGANIZATION_THROTTLED",
        USER: "SMART_FILTER_USER_THROTTLED",
    }


class CriteriaHelperThrottle(PlatformFeatureThrottle):
    scope = "platform_criteria_helper"
    organization_rate = ("CRITERIA_HELPER_ORG_THROTTLE_RATE", ORGANIZATION_RATE)
    user_rate = ("CRITERIA_HELPER_USER_THROTTLE_RATE", USER_RATE)
    messages = {
        ORGANIZATION: "OPTIMIZE_RUN_ORGANIZATION_THROTTLED",
        USER: "OPTIMIZE_RUN_USER_THROTTLED",
    }


class AIEvalWriterThrottle(PlatformFeatureThrottle):
    scope = "platform_ai_eval_writer"
    organization_rate = ("AI_EVAL_WRITER_ORG_THROTTLE_RATE", ORGANIZATION_RATE)
    user_rate = ("AI_EVAL_WRITER_USER_THROTTLE_RATE", USER_RATE)
    messages = {
        ORGANIZATION: "AI_EVAL_WRITER_ORGANIZATION_THROTTLED",
        USER: "AI_EVAL_WRITER_USER_THROTTLED",
    }


QUICK_TEST_USER_RATE = "30/hour"
QUICK_TEST_DATASET_RATE = "60/hour"


def _quick_test_rate(setting, default):
    """A rate from Django settings, else the environment, else the default."""
    value = getattr(settings, setting, None) or os.environ.get(setting) or default
    return parse_rate(value)


class QuickTestThrottle(PlatformFeatureThrottle):
    """Try on one row: each call stages a hidden host, a snapshot and a run.

    Two budgets, counted after sign-in: one per user, and one per dataset across
    all users. ``QUICK_TEST_USER_THROTTLE_RATE`` and
    ``QUICK_TEST_DATASET_THROTTLE_RATE`` are rates such as ``30/hour``.
    """

    scope = "dataset_quick_test"
    DATASET = "dataset"

    def windows(self, request, view):
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return None
        user_id = getattr(user, "pk", None)
        dataset_id = getattr(view, "kwargs", {}).get("dataset_id")
        windows = []
        budgets: list[str] = []
        self.budgets = budgets
        if user_id is not None:
            limit, seconds = _quick_test_rate(
                "QUICK_TEST_USER_THROTTLE_RATE", QUICK_TEST_USER_RATE
            )
            windows.append(
                Window(window_key(self.scope, "user", str(user_id)), limit, seconds)
            )
            budgets.append(USER)
        if dataset_id is not None:
            limit, seconds = _quick_test_rate(
                "QUICK_TEST_DATASET_THROTTLE_RATE", QUICK_TEST_DATASET_RATE
            )
            windows.append(
                Window(
                    window_key(self.scope, "dataset", str(dataset_id)), limit, seconds
                )
            )
            budgets.append(self.DATASET)
        return windows or None

    def refusal(self, wait: float) -> PlatformFeatureThrottled | None:
        if self.refused_by is None:
            return None
        seconds = math.ceil(wait)
        who = (
            "You have" if self.budgets[self.refused_by] == USER else "This dataset has"
        )
        return PlatformFeatureThrottled(
            f"{who} tried too many rows. Try again in {_wait_in_words(seconds)}.",
            seconds,
        )


class CodeColumnThrottle(PlatformFeatureThrottle):
    """Custom code columns: creating, re-running or previewing one runs customer
    code in the executor, so each such POST draws on a budget per organization
    and per user. A POST that does not run code (another preview or re-run
    operation) is not counted. ``CODE_COLUMN_ORG_THROTTLE_RATE`` and
    ``CODE_COLUMN_USER_THROTTLE_RATE`` are rates such as ``30/min``."""

    scope = "platform_code_column"
    organization_rate = ("CODE_COLUMN_ORG_THROTTLE_RATE", "30/min")
    user_rate = ("CODE_COLUMN_USER_THROTTLE_RATE", "15/min")
    messages = {
        ORGANIZATION: "CODE_COLUMN_ORGANIZATION_THROTTLED",
        USER: "CODE_COLUMN_USER_THROTTLED",
    }

    @staticmethod
    def _runs_code(request, view):
        from model_hub.views.utils.disabled_code import (
            conditional_config_uses_code,
            custom_code_columns_enabled,
        )

        if not custom_code_columns_enabled():
            # Refusals while the switch is off run nothing and cost nothing.
            return False
        if getattr(view, "always_runs_code", False):
            return True
        data = getattr(request, "data", None)
        data_dict = data if isinstance(data, dict) else {}
        operation = getattr(view, "kwargs", {}).get("operation_type")
        if operation is None:
            operation = data_dict.get("operation_type")
        if operation == "execute_code":
            return True
        if operation == "conditional":
            cfg = data_dict.get("config")
            if isinstance(cfg, dict):
                cfg = cfg.get("config")
            if conditional_config_uses_code(cfg):
                return True
            column_id = getattr(view, "kwargs", {}).get("column_id")
            if column_id is not None and not cfg:
                from model_hub.models.develop_dataset import Column

                stored = (
                    Column.objects.filter(id=column_id, deleted=False)
                    .values_list("metadata", flat=True)
                    .first()
                )
                if isinstance(stored, dict) and conditional_config_uses_code(
                    stored.get("config")
                ):
                    return True
        if getattr(view, "conditional_code_check", False):
            return conditional_config_uses_code(data_dict.get("config"))
        return False

    def windows(self, request, view):
        if not self._runs_code(request, view):
            return None
        return super().windows(request, view)


QUICK_TEST_USER_RATE = "30/hour"
QUICK_TEST_DATASET_RATE = "60/hour"
