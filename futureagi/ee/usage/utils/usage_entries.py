import json
import math
import time
import traceback
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from math import ceil
from typing import Any

import structlog
import tiktoken
from django.contrib.auth import get_user_model  # Importing the custom user model
from django.db import (
    DatabaseError,
    OperationalError,
    connections,
    router,
    transaction,
)
from django.db.models import F, Q
from django.utils import timezone
from PIL import Image
from psycopg.errors import ConnectionTimeout

from accounts.models.organization import Organization
from agentic_eval.core.utils.functions import detect_input_type
from ee.usage.deployment import DeploymentMode
from ee.usage.models.usage import (
    APICallLog,
    APICallStatusChoices,
    APICallType,
    APICallTypeChoices,
    OrganizationSubscription,
    PlanChoices,
    Pricing,
    RateLimit,
    ResourceLimits,
    ResourceType,
    ResourceTypeChoices,
    SubscriptionTier,
    SubscriptionTierChoices,
)
from model_hub.utils import call_websocket, dataset_limit
from tfc.constants.api_calls import FIX_CHECK_RUN_EVAL_SOURCE
from tfc.settings.settings import (
    BUSINESS_MONTHLY_STRIPE_PRICE_ID,
    BUSINESS_MONTHLY_STRIPE_PRICE_IDS_ALL,
    BUSINESS_YEARLY_STRIPE_PRICE_ID,
    BUSINESS_YEARLY_STRIPE_PRICE_IDS_ALL,
)
from tfc.utils.error_codes import get_error_message
from tfc.utils.lazy_extras import av, is_missing_extra
from tfc.utils.ssrf_guard import safe_fetch
from tfc.utils.storage import (
    MAX_AUDIO_FILE_SIZE,
    download_audio_from_url,
    names_own_storage,
    read_own_storage_media,
    upload_audio_to_s3,
)
from tfc.utils.storage_client import storage_endpoint_address
from tracer.models.project import ProjectSourceChoices

logger = structlog.get_logger(__name__)
User = get_user_model()
# Per-operation timeout for fetching a caller's audio URL in process_audio.
_AUDIO_URL_TIMEOUT_SECONDS = 100

DATASET_LIMIT_REACHED_MESSAGE = "Dataset limit reached. \
      Please delete existing datasets or upgrade to a higher tier to \
      create more datasets."

ROW_LIMIT_REACHED_MESSAGE = "Row limit reached. \
      Please upgrade to a higher tier to \
      avail more rows."

TRACES_LIMIT_REACHED_MESSAGE = "Traces limit reached. \
      Please delete existing traces or upgrade to a higher tier to \
      avail more traces."

# One retry of a usage-logging database connect that timed out. Interactive
# views call this path too, so each retry can cost one more connect timeout;
# keep the budget to a single short retry.
_CONNECT_TIMEOUT_RETRIES = 1
_CONNECT_TIMEOUT_RETRY_DELAY_SECONDS = 0.25

EVALUATOR_CALLS = [
    APICallTypeChoices.TURING_LARGE_EVALUATOR.value,
    APICallTypeChoices.TURING_SMALL_EVALUATOR.value,
    APICallTypeChoices.TURING_FLASH_EVALUATOR.value,
    APICallTypeChoices.PROTECT_EVALUATOR.value,
    APICallTypeChoices.PROTECT_FLASH_EVALUATOR.value,
]

# Plans whose eval calls get the paid eval limits: the rate limits seeded for
# the custom subscription tier (rate_limit_entries below), not the free-tier
# caps of their legacy tier. Enterprise and Custom skip the limiter instead.
PAID_PLANS_WITH_PAID_EVAL_LIMITS = frozenset(
    {
        PlanChoices.PAYG.value,
        PlanChoices.BOOST.value,
        PlanChoices.SCALE.value,
    }
)
PAID_PLAN_EVAL_LIMIT_TIER = SubscriptionTierChoices.CUSTOM.value

# Evaluators that run on the org's own provider key. The provider enforces its
# own limits on that key, so these get no per-call rate limit on any plan; free
# plans are still capped by credits (ee.usage.services.metering.check_usage).
BYOK_EVALUATOR_CALLS = [
    APICallTypeChoices.JEV_EVALUATOR.value,
]

subscription_tier_entries = [
    {
        "name": SubscriptionTierChoices.FREE.value,
        "description": "Free Tier",
        "wallet_refill_amount": 5,
        "stripe_price_id": "",
        "stripe_price_ids_all": [],
    },
    {
        "name": SubscriptionTierChoices.BUSINESS.value,
        "description": "Basic Monthly Tier",
        "wallet_refill_amount": 0,
        "stripe_price_id": BUSINESS_MONTHLY_STRIPE_PRICE_ID,
        "stripe_price_ids_all": BUSINESS_MONTHLY_STRIPE_PRICE_IDS_ALL,
    },
    {
        "name": SubscriptionTierChoices.BUSINESS_YEARLY.value,
        "description": "Basic Yearly Tier",
        "wallet_refill_amount": 0,
        "stripe_price_id": BUSINESS_YEARLY_STRIPE_PRICE_ID,
        "stripe_price_ids_all": BUSINESS_YEARLY_STRIPE_PRICE_IDS_ALL,
    },
    {
        "name": SubscriptionTierChoices.CUSTOM.value,
        "description": "Custom Tier",
        "wallet_refill_amount": 0,
        "stripe_price_id": "",
        "stripe_price_ids_all": [],
    },
]

api_call_type_entries = [
    {
        "name": APICallTypeChoices.DATASET_EVALUATION.value,
        "description": "This is the API for running evals",
    },
    {
        "name": APICallTypeChoices.DATASET_PROTECT.value,
        "description": "This is the API for protect",
    },
    {
        "name": APICallTypeChoices.PROMPT_BENCH.value,
        "description": "This is the API for PROMPT BENCH",
    },
    {
        "name": APICallTypeChoices.AUTO_ANNOTATION.value,
        "description": "This is the API for auto annotation",
    },
    {
        "name": APICallTypeChoices.EXPERIMENT_EVALUATION.value,
        "description": "This is the API for running evals",
    },
    {
        "name": APICallTypeChoices.OPTIMISATION_EVALUATION.value,
        "description": "This is the API for running optimisation evals",
    },
    {
        "name": APICallTypeChoices.DATASET_RUN_PROMPT.value,
        "description": "This is the API for running prompts",
    },
    {
        "name": APICallTypeChoices.DATASET_OPTIMIZATION.value,
        "description": "This is the API for optimization",
    },
    # For synthetic data generation
    {
        "name": APICallTypeChoices.SYNTHETIC_DATA_GENERATION.value,
        "description": "This is the API for synthetic data generation",
    },
    {
        "name": APICallTypeChoices.USER_ADD.value,
        "description": "This is the API for adding users",
    },
    # Adding Traces
    {
        "name": APICallTypeChoices.OBSERVE_ADD.value,
        "description": "This is the API for adding observe",
    },
    # Adding Prototypes
    {
        "name": APICallTypeChoices.PROTOTYPE_ADD.value,
        "description": "This is the API for adding prototypes",
    },
    {
        "name": APICallTypeChoices.ERROR_LOCALIZER.value,
        "description": "This is the API for running error localizer",
    },
    {
        "name": APICallTypeChoices.WALLET_REFUND.value,
        "description": "This is the API for refunding costs on api calls",
    },
    {
        "name": APICallTypeChoices.WALLET_REFILL.value,
        "description": "This is the API for refilling monthly credits",
    },
    {
        "name": APICallTypeChoices.WALLET_ADD_FUNDS.value,
        "description": "This is the API for adding funds to the wallet",
    },
    {
        "name": APICallTypeChoices.WALLET_AUTO_RECHARGE.value,
        "description": "This is the API for auto-recharging the wallet every month",
    },
    {
        "name": APICallTypeChoices.DATASET_ADD.value,
        "description": "This is the API for adding datasets",
    },
    {
        "name": APICallTypeChoices.ROW_ADD.value,
        "description": "This is the API for adding rows",
    },
    {
        "name": APICallTypeChoices.KNOWLEDGE_BASE.value,
        "description": "This is the API adding knowledge base",
    },
    {
        "name": APICallTypeChoices.EVAL_EXPLANATION.value,
        "description": "This is the API for explanation of evals",
    },
    {
        "name": APICallTypeChoices.VOICE_CALL.value,
        "description": "This is the API for voice call charges based on duration",
    },
    {
        "name": APICallTypeChoices.TEXT_CALL.value,
        "description": "This is the API for text call charges based on number of turns",
    },
    {
        "name": APICallTypeChoices.CODE_EVALUATOR.value,
        "description": "This is the API for code/function evaluator",
    },
    {
        "name": APICallTypeChoices.TRACE_ERROR_ANALYSIS.value,
        "description": "This is the API for trace error analysis",
    },
    {
        "name": APICallTypeChoices.TURING_LARGE_EVALUATOR.value,
        "description": "This is the API for turing large evaluator",
    },
    {
        "name": APICallTypeChoices.JEV_EVALUATOR.value,
        "description": "This is the API for Jev evaluators on the org's own TypeSafe key",
    },
    {
        "name": APICallTypeChoices.TURING_SMALL_EVALUATOR.value,
        "description": "This is the API for turing small evaluator",
    },
    {
        "name": APICallTypeChoices.TURING_FLASH_EVALUATOR.value,
        "description": "This is the API for turing flash evaluator",
    },
    {
        "name": APICallTypeChoices.PROTECT_EVALUATOR.value,
        "description": "This is the API for protect evaluator",
    },
    {
        "name": APICallTypeChoices.PROTECT_FLASH_EVALUATOR.value,
        "description": "This is the API for protect flash evaluator",
    },
]


resource_type_choices = [
    {
        "name": ResourceTypeChoices.DATASET.value,
        "description": "Number of datasets in account",
    },
    {
        "name": ResourceTypeChoices.ROWS.value,
        "description": "Number of rows in account",
    },
    {
        "name": ResourceTypeChoices.USERS.value,
        "description": "Number of users in account",
    },
    {
        "name": ResourceTypeChoices.OBSERVE.value,
        "description": "Number of traces for observe",
    },
    {
        "name": ResourceTypeChoices.PROTOTYPES.value,
        "description": "Number of prototypes for prototype",
    },
    {
        "name": ResourceTypeChoices.KNOWLEDGE_BASE.value,
        "description": "Number of knowledge base in organization",
    },
    {
        "name": ResourceTypeChoices.TRACES.value,
        "description": "Number of traces across all projects",
    },
]


def _get_rate_limit_entries_for_eval_calls():
    rate_limits = []

    for call in EVALUATOR_CALLS:
        for tier in SubscriptionTierChoices:
            if tier.value == SubscriptionTierChoices.CUSTOM.value:
                rate_limits.append(
                    {
                        "api_call_type": call,
                        "description": "This is the API for running evals",
                        "subscription_tier": tier.value,
                        "minute_limit": 5000,
                        "hour_limit": 30000,
                        "day_limit": 100000,
                        "month_limit": 3000000,
                    }
                )
            else:
                rate_limits.append(
                    {
                        "api_call_type": call,
                        "description": "This is the API for running evals",
                        "subscription_tier": tier.value,
                        "minute_limit": 50,
                        "hour_limit": 300,
                        "day_limit": 1000,
                        "month_limit": 30000,
                    }
                )
    return rate_limits


rate_limit_entries = [
    # evaluation stand-alone
    {
        "api_call_type": APICallTypeChoices.DATASET_EVALUATION.value,
        "description": "This is the API for running evals",
        "subscription_tier": SubscriptionTierChoices.FREE.value,
        "minute_limit": 50,
        "hour_limit": 300,
        "day_limit": 1000,
        "month_limit": 30000,
    },
    {
        "api_call_type": APICallTypeChoices.DATASET_EVALUATION.value,
        "description": "This is the API for running evals",
        "subscription_tier": SubscriptionTierChoices.BUSINESS.value,
        "minute_limit": 50,
        "hour_limit": 300,
        "day_limit": 1000,
        "month_limit": 30000,
    },
    {
        "api_call_type": APICallTypeChoices.DATASET_EVALUATION.value,
        "description": "This is the API for running evals",
        "subscription_tier": SubscriptionTierChoices.BUSINESS_YEARLY.value,
        "minute_limit": 50,
        "hour_limit": 300,
        "day_limit": 1000,
        "month_limit": 3000,
    },
    {
        "api_call_type": APICallTypeChoices.DATASET_EVALUATION.value,
        "description": "This is the API for running evals",
        "subscription_tier": SubscriptionTierChoices.CUSTOM.value,
        "minute_limit": 5000,
        "hour_limit": 30000,
        "day_limit": 100000,
        "month_limit": 300000,
    },
    {
        "api_call_type": APICallTypeChoices.AUTO_ANNOTATION.value,
        "description": "This is the API for running evals",
        "subscription_tier": SubscriptionTierChoices.FREE.value,
        "minute_limit": 50,
        "hour_limit": 300,
        "day_limit": 1000,
        "month_limit": 30000,
    },
    {
        "api_call_type": APICallTypeChoices.AUTO_ANNOTATION.value,
        "description": "This is the API for running evals",
        "subscription_tier": SubscriptionTierChoices.BUSINESS.value,
        "minute_limit": 50,
        "hour_limit": 300,
        "day_limit": 1000,
        "month_limit": 30000,
    },
    {
        "api_call_type": APICallTypeChoices.AUTO_ANNOTATION.value,
        "description": "This is the API for running evals",
        "subscription_tier": SubscriptionTierChoices.BUSINESS_YEARLY.value,
        "minute_limit": 50,
        "hour_limit": 300,
        "day_limit": 1000,
        "month_limit": 3000,
    },
    {
        "api_call_type": APICallTypeChoices.AUTO_ANNOTATION.value,
        "description": "This is the API for running evals",
        "subscription_tier": SubscriptionTierChoices.CUSTOM.value,
        "minute_limit": 5000,
        "hour_limit": 30000,
        "day_limit": 100000,
        "month_limit": 300000,
    },
    # run prompt limit
    {
        "api_call_type": APICallTypeChoices.DATASET_PROTECT.value,
        "description": "This is the API for running prompts",
        "subscription_tier": SubscriptionTierChoices.FREE.value,
        "minute_limit": 50,
        "hour_limit": 300,
        "day_limit": 1000,
        "month_limit": 3000,
    },
    {
        "api_call_type": APICallTypeChoices.DATASET_PROTECT.value,
        "description": "This is the API for running prompts",
        "subscription_tier": SubscriptionTierChoices.BUSINESS.value,
        "minute_limit": 50,
        "hour_limit": 300,
        "day_limit": 1000,
        "month_limit": 3000,
    },
    {
        "api_call_type": APICallTypeChoices.DATASET_PROTECT.value,
        "description": "This is the API for running prompts",
        "subscription_tier": SubscriptionTierChoices.BUSINESS_YEARLY.value,
        "minute_limit": 50,
        "hour_limit": 300,
        "day_limit": 1000,
        "month_limit": 3000,
    },
    {
        "api_call_type": APICallTypeChoices.DATASET_PROTECT.value,
        "description": "This is the API for running prompts",
        "subscription_tier": SubscriptionTierChoices.CUSTOM.value,
        "minute_limit": 5000,
        "hour_limit": 30000,
        "day_limit": 100000,
        "month_limit": 300000,
    },
    {
        "api_call_type": APICallTypeChoices.PROMPT_BENCH.value,
        "description": "This is the API for running prompts",
        "subscription_tier": SubscriptionTierChoices.FREE.value,
        "minute_limit": 50,
        "hour_limit": 300,
        "day_limit": 1000,
        "month_limit": 3000,
    },
    {
        "api_call_type": APICallTypeChoices.PROMPT_BENCH.value,
        "description": "This is the API for running prompts",
        "subscription_tier": SubscriptionTierChoices.BUSINESS.value,
        "minute_limit": 50,
        "hour_limit": 300,
        "day_limit": 1000,
        "month_limit": 3000,
    },
    {
        "api_call_type": APICallTypeChoices.PROMPT_BENCH.value,
        "description": "This is the API for running prompts",
        "subscription_tier": SubscriptionTierChoices.BUSINESS_YEARLY.value,
        "minute_limit": 50,
        "hour_limit": 300,
        "day_limit": 1000,
        "month_limit": 3000,
    },
    {
        "api_call_type": APICallTypeChoices.PROMPT_BENCH.value,
        "description": "This is the API for running prompts",
        "subscription_tier": SubscriptionTierChoices.CUSTOM.value,
        "minute_limit": 5000,
        "hour_limit": 30000,
        "day_limit": 100000,
        "month_limit": 300000,
    },
    # run prompt limit : SYNTHETIC DATA GENERATION
    {
        "api_call_type": APICallTypeChoices.SYNTHETIC_DATA_GENERATION.value,
        "description": "This is the API for running prompts",
        "subscription_tier": SubscriptionTierChoices.FREE.value,
        "minute_limit": 50,
        "hour_limit": 300,
        "day_limit": 1000,
        "month_limit": 3000,
    },
    {
        "api_call_type": APICallTypeChoices.SYNTHETIC_DATA_GENERATION.value,
        "description": "This is the API for running prompts",
        "subscription_tier": SubscriptionTierChoices.BUSINESS.value,
        "minute_limit": 50,
        "hour_limit": 300,
        "day_limit": 1000,
        "month_limit": 3000,
    },
    {
        "api_call_type": APICallTypeChoices.SYNTHETIC_DATA_GENERATION.value,
        "description": "This is the API for running prompts",
        "subscription_tier": SubscriptionTierChoices.BUSINESS_YEARLY.value,
        "minute_limit": 50,
        "hour_limit": 300,
        "day_limit": 1000,
        "month_limit": 3000,
    },
    {
        "api_call_type": APICallTypeChoices.SYNTHETIC_DATA_GENERATION.value,
        "description": "This is the API for running prompts",
        "subscription_tier": SubscriptionTierChoices.CUSTOM.value,
        "minute_limit": 5000,
        "hour_limit": 30000,
        "day_limit": 100000,
        "month_limit": 300000,
    },
    # run prompt limit : ERROR LOCALIZER
    {
        "api_call_type": APICallTypeChoices.ERROR_LOCALIZER.value,
        "description": "This is the API for running prompts",
        "subscription_tier": SubscriptionTierChoices.FREE.value,
        "minute_limit": 50,
        "hour_limit": 300,
        "day_limit": 1000,
        "month_limit": 3000,
    },
    {
        "api_call_type": APICallTypeChoices.ERROR_LOCALIZER.value,
        "description": "This is the API for running prompts",
        "subscription_tier": SubscriptionTierChoices.BUSINESS.value,
        "minute_limit": 50,
        "hour_limit": 300,
        "day_limit": 1000,
        "month_limit": 3000,
    },
    {
        "api_call_type": APICallTypeChoices.ERROR_LOCALIZER.value,
        "description": "This is the API for running prompts",
        "subscription_tier": SubscriptionTierChoices.BUSINESS_YEARLY.value,
        "minute_limit": 50,
        "hour_limit": 300,
        "day_limit": 1000,
        "month_limit": 3000,
    },
    {
        "api_call_type": APICallTypeChoices.ERROR_LOCALIZER.value,
        "description": "This is the API for running prompts",
        "subscription_tier": SubscriptionTierChoices.CUSTOM.value,
        "minute_limit": 5000,
        "hour_limit": 30000,
        "day_limit": 100000,
        "month_limit": 300000,
    },
    # run prompt limit
    {
        "api_call_type": APICallTypeChoices.DATASET_RUN_PROMPT.value,
        "description": "This is the API for running prompts",
        "subscription_tier": SubscriptionTierChoices.FREE.value,
        "minute_limit": 50,
        "hour_limit": 300,
        "day_limit": 1000,
        "month_limit": 3000,
    },
    {
        "api_call_type": APICallTypeChoices.DATASET_RUN_PROMPT.value,
        "description": "This is the API for running prompts",
        "subscription_tier": SubscriptionTierChoices.BUSINESS.value,
        "minute_limit": 50,
        "hour_limit": 300,
        "day_limit": 1000,
        "month_limit": 3000,
    },
    {
        "api_call_type": APICallTypeChoices.DATASET_RUN_PROMPT.value,
        "description": "This is the API for running prompts",
        "subscription_tier": SubscriptionTierChoices.BUSINESS_YEARLY.value,
        "minute_limit": 50,
        "hour_limit": 300,
        "day_limit": 1000,
        "month_limit": 3000,
    },
    {
        "api_call_type": APICallTypeChoices.DATASET_RUN_PROMPT.value,
        "description": "This is the API for running prompts",
        "subscription_tier": SubscriptionTierChoices.CUSTOM.value,
        "minute_limit": 5000,
        "hour_limit": 30000,
        "day_limit": 100000,
        "month_limit": 300000,
    },
    # run optimisation limit
    {
        "api_call_type": APICallTypeChoices.DATASET_OPTIMIZATION.value,
        "description": "This is the API for running optimisation",
        "subscription_tier": SubscriptionTierChoices.FREE.value,
        "minute_limit": 50,
        "hour_limit": 300,
        "day_limit": 1000,
        "month_limit": 3000,
    },
    {
        "api_call_type": APICallTypeChoices.DATASET_OPTIMIZATION.value,
        "description": "This is the API for running optimisation",
        "subscription_tier": SubscriptionTierChoices.BUSINESS.value,
        "minute_limit": 50,
        "hour_limit": 300,
        "day_limit": 1000,
        "month_limit": 3000,
    },
    {
        "api_call_type": APICallTypeChoices.DATASET_OPTIMIZATION.value,
        "description": "This is the API for running optimisation",
        "subscription_tier": SubscriptionTierChoices.BUSINESS_YEARLY.value,
        "minute_limit": 50,
        "hour_limit": 300,
        "day_limit": 1000,
        "month_limit": 3000,
    },
    {
        "api_call_type": APICallTypeChoices.DATASET_OPTIMIZATION.value,
        "description": "This is the API for running optimisation",
        "subscription_tier": SubscriptionTierChoices.CUSTOM.value,
        "minute_limit": 5000,
        "hour_limit": 30000,
        "day_limit": 100000,
        "month_limit": 300000,
    },
]

rate_limit_entries.extend(_get_rate_limit_entries_for_eval_calls())

resource_limit_entries = [
    # LIMITS FOR DATASETS
    {
        "resource_type": ResourceTypeChoices.DATASET.value,
        "description": "Number of datasets in account",
        "subscription_tier": SubscriptionTierChoices.FREE.value,
        "limit": 5,
    },
    {
        "resource_type": ResourceTypeChoices.DATASET.value,
        "description": "Number of datasets in account",
        "subscription_tier": SubscriptionTierChoices.BUSINESS.value,
        "limit": 20,
    },
    {
        "resource_type": ResourceTypeChoices.DATASET.value,
        "description": "Number of datasets in account",
        "subscription_tier": SubscriptionTierChoices.BUSINESS_YEARLY.value,
        "limit": 20,
    },
    {
        "resource_type": ResourceTypeChoices.DATASET.value,
        "description": "Number of datasets in account",
        "subscription_tier": SubscriptionTierChoices.CUSTOM.value,
        "limit": 20,
    },
    # LIMITS FOR TRACES
    # Same limits for OBSERVE
    {
        "resource_type": ResourceTypeChoices.OBSERVE.value,
        "description": "Number of observe in account",
        "subscription_tier": SubscriptionTierChoices.FREE.value,
        "limit": 3,
    },
    {
        "resource_type": ResourceTypeChoices.OBSERVE.value,
        "description": "Number of observe in account",
        "subscription_tier": SubscriptionTierChoices.BUSINESS.value,
        "limit": 3,
    },
    {
        "resource_type": ResourceTypeChoices.OBSERVE.value,
        "description": "Number of observe in account",
        "subscription_tier": SubscriptionTierChoices.BUSINESS_YEARLY.value,
        "limit": 3,
    },
    {
        "resource_type": ResourceTypeChoices.OBSERVE.value,
        "description": "Number of observe in account",
        "subscription_tier": SubscriptionTierChoices.CUSTOM.value,
        "limit": 3,
    },
    # LIMITS FOR PROTOTYPES
    # Same limits for OBSERVE
    {
        "resource_type": ResourceTypeChoices.PROTOTYPES.value,
        "description": "Number of prototype in account",
        "subscription_tier": SubscriptionTierChoices.FREE.value,
        "limit": 3,
    },
    {
        "resource_type": ResourceTypeChoices.PROTOTYPES.value,
        "description": "Number of prototype in account",
        "subscription_tier": SubscriptionTierChoices.BUSINESS.value,
        "limit": 3,
    },
    {
        "resource_type": ResourceTypeChoices.PROTOTYPES.value,
        "description": "Number of prototype in account",
        "subscription_tier": SubscriptionTierChoices.BUSINESS_YEARLY.value,
        "limit": 3,
    },
    {
        "resource_type": ResourceTypeChoices.PROTOTYPES.value,
        "description": "Number of prototype in account",
        "subscription_tier": SubscriptionTierChoices.CUSTOM.value,
        "limit": 3,
    },
    # LIMITS FOR TRACE CREATION
    {
        "resource_type": ResourceTypeChoices.TRACES.value,
        "description": "Number of traces in account",
        "subscription_tier": SubscriptionTierChoices.FREE.value,
        "limit": 10000,
    },
    {
        "resource_type": ResourceTypeChoices.TRACES.value,
        "description": "Number of traces in account",
        "subscription_tier": SubscriptionTierChoices.BUSINESS.value,
        "limit": 100000,
    },
    {
        "resource_type": ResourceTypeChoices.TRACES.value,
        "description": "Number of traces in account",
        "subscription_tier": SubscriptionTierChoices.BUSINESS_YEARLY.value,
        "limit": 100000,
    },
    {
        "resource_type": ResourceTypeChoices.TRACES.value,
        "description": "Number of traces in account",
        "subscription_tier": SubscriptionTierChoices.CUSTOM.value,
        "limit": 1000000000,
    },
    # LIMITS FOR ROWS
    {
        "resource_type": ResourceTypeChoices.ROWS.value,
        "description": "Number of rows in account",
        "subscription_tier": SubscriptionTierChoices.FREE.value,
        "limit": 2000,
    },
    {
        "resource_type": ResourceTypeChoices.ROWS.value,
        "description": "Number of rows in account",
        "subscription_tier": SubscriptionTierChoices.BUSINESS.value,
        "limit": 100000,
    },
    {
        "resource_type": ResourceTypeChoices.ROWS.value,
        "description": "Number of rows in account",
        "subscription_tier": SubscriptionTierChoices.BUSINESS_YEARLY.value,
        "limit": 100000,
    },
    {
        "resource_type": ResourceTypeChoices.ROWS.value,
        "description": "Number of rows in account",
        "subscription_tier": SubscriptionTierChoices.CUSTOM.value,
        "limit": 1000000,
    },
    # LIMITS FOR USERS
    {
        "resource_type": ResourceTypeChoices.USERS.value,
        "description": "Number of users in account",
        "subscription_tier": SubscriptionTierChoices.FREE.value,
        "limit": 3,
    },
    {
        "resource_type": ResourceTypeChoices.USERS.value,
        "description": "Number of users in account",
        "subscription_tier": SubscriptionTierChoices.BUSINESS.value,
        "limit": 5,
    },
    {
        "resource_type": ResourceTypeChoices.USERS.value,
        "description": "Number of users in account",
        "subscription_tier": SubscriptionTierChoices.BUSINESS_YEARLY.value,
        "limit": 5,
    },
    {
        "resource_type": ResourceTypeChoices.USERS.value,
        "description": "Number of users in account",
        "subscription_tier": SubscriptionTierChoices.CUSTOM.value,
        "limit": 50,
    },
    # LIMITS FOR KB
    {
        "resource_type": ResourceTypeChoices.KNOWLEDGE_BASE.value,
        "description": "Number of knowledge base in account",
        "subscription_tier": SubscriptionTierChoices.FREE.value,
        "limit": 2,
    },
    {
        "resource_type": ResourceTypeChoices.KNOWLEDGE_BASE.value,
        "description": "Number of knowledge base in account",
        "subscription_tier": SubscriptionTierChoices.BUSINESS.value,
        "limit": 10,
    },
    {
        "resource_type": ResourceTypeChoices.KNOWLEDGE_BASE.value,
        "description": "Number of knowledge base in account",
        "subscription_tier": SubscriptionTierChoices.BUSINESS_YEARLY.value,
        "limit": 10,
    },
    {
        "resource_type": ResourceTypeChoices.KNOWLEDGE_BASE.value,
        "description": "Number of knowledge base in account",
        "subscription_tier": SubscriptionTierChoices.CUSTOM.value,
        "limit": 20,
    },
]


pricing_entries = [
    {
        "api_call_type": APICallTypeChoices.DATASET_EVALUATION.value,
        "price_per_call": 0.001 * 10,
    },
    {
        "api_call_type": APICallTypeChoices.DATASET_PROTECT.value,
        "price_per_call": 0.000001 * 2.5,
    },
    {
        "api_call_type": APICallTypeChoices.PROMPT_BENCH.value,
        "price_per_call": 0.000001 * 5,
    },
    {
        "api_call_type": APICallTypeChoices.AUTO_ANNOTATION.value,
        "price_per_call": 0.000001 * 10,
    },
    {
        "api_call_type": APICallTypeChoices.EXPERIMENT_EVALUATION.value,
        "price_per_call": 0.001 * 10,
    },
    {
        "api_call_type": APICallTypeChoices.OPTIMISATION_EVALUATION.value,
        "price_per_call": 0.001 * 10,
    },
    {
        "api_call_type": APICallTypeChoices.DATASET_OPTIMIZATION.value,
        "price_per_call": 0.000001 * 25.0,
    },
    {"api_call_type": APICallTypeChoices.USER_ADD.value, "price_per_call": 40},
    {
        "api_call_type": APICallTypeChoices.SYNTHETIC_DATA_GENERATION.value,
        "price_per_call": 0.000001 * 100.0,
    },
    # For error localizer
    {
        "api_call_type": APICallTypeChoices.ERROR_LOCALIZER.value,
        "price_per_call": 0.001 * 5,
    },
    # For observe add
    {
        "api_call_type": APICallTypeChoices.OBSERVE_ADD.value,
        "price_per_call": 0.001,
    },  # $10 per 10K traces for free, $10 per 100K traces for business
    # For prototype add
    {"api_call_type": APICallTypeChoices.PROTOTYPE_ADD.value, "price_per_call": 0.001},
    # For eval explanation
    {
        "api_call_type": APICallTypeChoices.EVAL_EXPLANATION.value,
        "price_per_call": 0.001 * 5,
    },
    # for voice call
    {
        "api_call_type": APICallTypeChoices.VOICE_CALL.value,
        "price_per_call": 0.15,
    },
    {
        "api_call_type": APICallTypeChoices.TEXT_CALL.value,
        "price_per_call": 0.005,
    },
    {
        "api_call_type": APICallTypeChoices.TRACE_ERROR_ANALYSIS.value,
        "price_per_call": 0.01,
    },
    {
        "api_call_type": APICallTypeChoices.TURING_LARGE_EVALUATOR.value,
        "price_per_call": 0.01,
    },
    {
        "api_call_type": APICallTypeChoices.TURING_SMALL_EVALUATOR.value,
        "price_per_call": 0.005,
    },
    {
        "api_call_type": APICallTypeChoices.TURING_FLASH_EVALUATOR.value,
        "price_per_call": 0.002,
    },
    {
        "api_call_type": APICallTypeChoices.PROTECT_EVALUATOR.value,
        "price_per_call": 0.01,
    },
    {
        "api_call_type": APICallTypeChoices.PROTECT_FLASH_EVALUATOR.value,
        "price_per_call": 0.005,
    },
]


# Dataclass for Websocket alert message
@dataclass
class WebSocketMessage:
    alert_title: str
    alert_description: str
    subscription_title: str
    subscription_description: str


@dataclass
class RateLimitMessage(WebSocketMessage):
    # One is sent per refused call, so the page keeps a closed one closed.
    type: str = "rate_limit_notification"


def insert_subscription_tier_entries(subscription_tier_entries):
    try:
        for tier in subscription_tier_entries:
            if not SubscriptionTier.objects.filter(name=tier["name"]).exists():
                SubscriptionTier.objects.create(
                    name=tier["name"],
                    description=tier["description"],
                    wallet_refill_amount=tier["wallet_refill_amount"],
                    stripe_price_id=tier["stripe_price_id"],
                    stripe_price_ids_all=tier["stripe_price_ids_all"],
                )
            else:
                existing_tier = SubscriptionTier.objects.get(name=tier["name"])
                existing_tier.description = tier["description"]
                existing_tier.wallet_refill_amount = tier["wallet_refill_amount"]
                existing_tier.stripe_price_id = tier["stripe_price_id"]
                existing_tier.stripe_price_ids_all = tier["stripe_price_ids_all"]
                existing_tier.save()
    except Exception as e:
        logger.exception(
            f"WARNING : Wasn't able to update the entries in \
               subscription tier table: {str(e)}"
        )


def insert_api_call_type_entries(api_call_type_entries):
    try:
        for call_type in api_call_type_entries:
            if not APICallType.objects.filter(name=call_type["name"]).exists():
                APICallType.objects.create(
                    name=call_type["name"], description=call_type["description"]
                )
            else:
                existing_call_type = APICallType.objects.get(name=call_type["name"])
                existing_call_type.description = call_type["description"]
                existing_call_type.save()
    except Exception as e:
        logger.exception(
            f"WARNING : Wasn't able to update the entries in \
               api call type table: {str(e)}"
        )


def insert_resource_type_entries(resource_type_entries):
    try:
        for resource in resource_type_entries:
            if not ResourceType.objects.filter(name=resource["name"]).exists():
                ResourceType.objects.create(
                    name=resource["name"], description=resource["description"]
                )
            else:
                existing_resource = ResourceType.objects.get(name=resource["name"])
                existing_resource.description = resource["description"]
                existing_resource.save()
    except Exception as e:
        logger.exception(
            f"WARNING : Wasn't able to update the entries in \
               resource type table: {str(e)}"
        )


def insert_rate_limit_entries(rate_limit_entries):
    try:
        for limit in rate_limit_entries:
            api_call_type = APICallType.objects.get(name=limit["api_call_type"])
            subscription_tier = SubscriptionTier.objects.get(
                name=limit["subscription_tier"]
            )
            if not RateLimit.objects.filter(
                api_call_type=api_call_type,
                subscription_tier=subscription_tier,
                organization=None,
            ).exists():
                RateLimit.objects.create(
                    api_call_type=api_call_type,
                    subscription_tier=subscription_tier,
                    minute_limit=limit["minute_limit"],
                    hour_limit=limit["hour_limit"],
                    day_limit=limit["day_limit"],
                    month_limit=limit["month_limit"],
                )
            else:
                existing_limit = RateLimit.objects.filter(
                    api_call_type=api_call_type,
                    subscription_tier=subscription_tier,
                    organization=None,
                ).first()
                existing_limit.minute_limit = limit["minute_limit"]
                existing_limit.hour_limit = limit["hour_limit"]
                existing_limit.day_limit = limit["day_limit"]
                existing_limit.month_limit = limit["month_limit"]
                existing_limit.save()
    except Exception as e:
        from django.db.utils import IntegrityError

        # Foreign key violations during teardown/cleanup are expected and can be ignored
        if isinstance(e, IntegrityError) and "foreign key constraint" in str(e).lower():
            logger.debug(
                f"Skipping rate limit update due to foreign key constraint (likely during cleanup): {str(e)}"
            )
        else:
            logger.exception(
                f"WARNING : Wasn't able to update the entries in \
                   rate limit table: {str(e)}"
            )


def insert_resource_limit_entries(resource_limit_entries):
    try:
        for limit in resource_limit_entries:
            resource_type = ResourceType.objects.get(name=limit["resource_type"])
            subscription_tier = SubscriptionTier.objects.get(
                name=limit["subscription_tier"]
            )
            if not ResourceLimits.objects.filter(
                resource_type=resource_type,
                subscription_tier=subscription_tier,
                organization=None,
            ).exists():
                ResourceLimits.objects.create(
                    resource_type=resource_type,
                    subscription_tier=subscription_tier,
                    limit=limit["limit"],
                )
            else:
                existing_limit = ResourceLimits.objects.filter(
                    resource_type=resource_type,
                    subscription_tier=subscription_tier,
                    organization=None,
                ).first()
                existing_limit.limit = limit["limit"]
                existing_limit.save()
    except Exception as e:
        from django.db.utils import IntegrityError

        # Foreign key violations during teardown/cleanup are expected and can be ignored
        if isinstance(e, IntegrityError) and "foreign key constraint" in str(e).lower():
            logger.debug(
                f"Skipping resource limit update due to foreign key constraint (likely during cleanup): {str(e)}"
            )
        else:
            logger.exception(
                f"WARNING : Wasn't able to update the entries in \
                   resource limit table: {str(e)}"
            )


def insert_pricing_entries(pricing_entries):
    try:
        for price in pricing_entries:
            api_call_type = APICallType.objects.get(name=price["api_call_type"])
            if not Pricing.objects.filter(
                api_call_type=api_call_type, organization=None
            ).exists():
                Pricing.objects.create(
                    api_call_type=api_call_type, price_per_call=price["price_per_call"]
                )
            else:
                existing_price = Pricing.objects.filter(
                    api_call_type=api_call_type, organization=None
                ).first()
                existing_price.price_per_call = price["price_per_call"]
                existing_price.save()
    except Exception as e:
        from django.db.utils import IntegrityError

        # Foreign key violations during teardown/cleanup are expected and can be ignored
        if isinstance(e, IntegrityError) and "foreign key constraint" in str(e).lower():
            logger.debug(
                f"Skipping pricing update due to foreign key constraint (likely during cleanup): {str(e)}"
            )
        else:
            logger.exception(
                f"WARNING : Wasn't able to update the entries in \
                   pricing table: {str(e)}"
            )


def create_organization_subscription_if_not_exists(organization):
    organization_subscription = OrganizationSubscription.objects.filter(
        organization=organization
    ).first()
    if organization_subscription is None:
        # This is a new organization
        subscription_tier, _ = SubscriptionTier.objects.get_or_create(
            name=SubscriptionTierChoices.FREE.value,
            defaults={
                "description": "Free Tier",
                "wallet_refill_amount": 5,
                "stripe_price_id": "",
                "stripe_price_ids_all": [],
            },
        )
        wallet_refill_amount = subscription_tier.wallet_refill_amount
        # Additional organizations created by an existing user skip one-time
        # signup promo credits (anti-farming), while still receiving a valid
        # default Free/Developer OrganizationSubscription so billing/upgrade
        # and payment-method flows work.
        initial_wallet_balance = (
            0
            if getattr(organization, "_skip_signup_credit", False)
            else wallet_refill_amount
        )
        (
            organization_subscription,
            created,
        ) = OrganizationSubscription.all_objects.update_or_create(
            organization=organization,
            defaults={
                "subscription_tier": subscription_tier,
                "wallet_refill_amount": wallet_refill_amount,
                "wallet_balance": initial_wallet_balance,
                "deleted": False,
            },
        )
    return organization_subscription


@dataclass(frozen=True)
class _BlockedWindow:
    """One rolling window that refuses the next call, and when it admits one."""

    window: str
    legacy_time: str
    limit: int
    reset_at: datetime | None


def check_if_api_call_is_rate_limited(organization, api_call_type, source=None):
    """Return whether a call is blocked and, when possible, when it can retry.

    The counters are rolling windows.  A reset is therefore the timestamp at
    which the oldest counted call that must age out leaves its window, not the
    start of the current wall-clock minute/hour.  When more than one window is
    exceeded, the latest such timestamp is the first time all windows admit a
    call.
    """
    if api_call_type in BYOK_EVALUATOR_CALLS or source == FIX_CHECK_RUN_EVAL_SOURCE:
        return False, {}

    try:
        create_organization_subscription_if_not_exists(organization)
        organization_subscription = OrganizationSubscription.objects.filter(
            organization=organization
        ).first()
        plan = organization_subscription.plan if organization_subscription else None

        # RateLimit.*_limit is PositiveIntegerField, so unlimited can't be
        # stored — bypass for plans billing.yaml grants -1.
        if organization_subscription.plan in (
            PlanChoices.ENTERPRISE.value,
            PlanChoices.CUSTOM.value,
        ):
            return False, {}

        subscription_tier = organization_subscription.subscription_tier
        eval_calls = [
            APICallTypeChoices.DATASET_EVALUATION.value,
            APICallTypeChoices.DATASET_PROTECT.value,
            APICallTypeChoices.AUTO_ANNOTATION.value,
            APICallTypeChoices.EXPERIMENT_EVALUATION.value,
            APICallTypeChoices.OPTIMISATION_EVALUATION.value,
            APICallTypeChoices.PROMPT_BENCH.value,
            APICallTypeChoices.SYNTHETIC_DATA_GENERATION.value,
            APICallTypeChoices.ERROR_LOCALIZER.value,
        ]

        # Eval limits follow the current plan, read from the subscription row
        # on every call (nothing cached), so an upgrade or a downgrade applies
        # to the next call. Paid plans use the paid eval limits; every other
        # plan keeps the limits of its legacy subscription tier.
        if plan in PAID_PLANS_WITH_PAID_EVAL_LIMITS and api_call_type in (
            *eval_calls,
            *EVALUATOR_CALLS,
        ):
            paid_tier = SubscriptionTier.objects.filter(
                name=PAID_PLAN_EVAL_LIMIT_TIER
            ).first()
            if paid_tier is None:
                # Fails open (the call is not limited), so it is logged at
                # error level to be alerted on. The usage code has no metrics
                # helper; the error log is the signal.
                logger.error(
                    "paid_eval_limit_tier_missing",
                    plan=plan,
                    organization_id=str(organization.id),
                )
                return False, {}
            subscription_tier = paid_tier

        # Evals share one budget, but retain the originally requested type in
        # the response metadata and rate-limit log.
        call_type = api_call_type
        limited_type = (
            APICallTypeChoices.DATASET_EVALUATION.value
            if api_call_type in eval_calls
            else api_call_type
        )
        api_call_type_instance = APICallType.objects.get(name=limited_type)
        is_custom_tier = subscription_tier.name == SubscriptionTierChoices.CUSTOM.value
        rate_limit_query = Q(
            api_call_type=api_call_type_instance,
            subscription_tier=subscription_tier,
            organization=None,
        )
        if is_custom_tier:
            rate_limit_query |= Q(
                api_call_type=api_call_type_instance,
                organization=organization,
            )
        rate_limit = (
            RateLimit.objects.filter(rate_limit_query)
            .order_by(F("organization").asc(nulls_last=True))
            .first()
        )
        if rate_limit is None:
            logger.warning(
                "no_rate_limit_found",
                api_call_type=limited_type,
                subscription_tier=subscription_tier.name,
                plan=plan,
                organization_id=str(organization.id),
            )
            return False, {}

        logger.info(
            "api_call_limits_found",
            minute_limit=rate_limit.minute_limit,
            hour_limit=rate_limit.hour_limit,
            day_limit=rate_limit.day_limit,
            month_limit=rate_limit.month_limit,
        )
        windows = (
            ("minute", "minutely", timedelta(minutes=1), rate_limit.minute_limit),
            ("hour", "hourly", timedelta(hours=1), rate_limit.hour_limit),
            ("day", "daily", timedelta(days=1), rate_limit.day_limit),
            ("month", "monthly", timedelta(days=30), rate_limit.month_limit),
        )
        now = timezone.now()
        # Deleting a log must not return budget that was already used.
        counted_calls = APICallLog.all_objects.exclude(source=FIX_CHECK_RUN_EVAL_SOURCE)
        type_filter: dict[str, Any]
        if api_call_type in eval_calls:
            type_filter = {"api_call_type__name__in": eval_calls}
        else:
            type_filter = {"api_call_type": api_call_type_instance}

        blocked: list[_BlockedWindow] = []
        for window, legacy_time, duration, limit in windows:
            if limit is None:
                continue
            calls = counted_calls.filter(
                **type_filter,
                organization=organization,
                created_at__gte=now - duration,
                status__in=[
                    APICallStatusChoices.SUCCESS.value,
                    APICallStatusChoices.PROCESSING.value,
                ],
            )
            count = calls.count()
            if count < limit:
                continue

            reset_at: datetime | None = None
            # The (count - limit)-th oldest call is the one that must leave
            # before one new call is admitted. A missing row means a race or
            # database inconsistency; keep the denial but do not guess.
            try:
                oldest_required = list(
                    calls.order_by("created_at").values_list("created_at", flat=True)[
                        count - limit : count - limit + 1
                    ]
                )
            except DatabaseError:
                logger.warning("api_rate_limit_reset_unavailable", window=window)
                oldest_required = []
            if oldest_required:
                reset_at = oldest_required[0] + duration
            blocked.append(
                _BlockedWindow(
                    window=window,
                    legacy_time=legacy_time,
                    limit=limit,
                    reset_at=reset_at,
                )
            )

        if not blocked:
            return False, {}

        # The latest window is the one that determines when all blocking
        # windows admit a call.  Keep the legacy keys for existing consumers.
        unknown_reset = datetime.max.replace(tzinfo=UTC)
        chosen = max(blocked, key=lambda item: item.reset_at or unknown_reset)
        config: dict[str, Any] = {
            "api_call_type": limited_type,
            "time": chosen.legacy_time,
            "title": " ".join(call_type.split("_")),
            "duration": chosen.window,
            "window": chosen.window,
            "limit": chosen.limit,
        }
        if chosen.reset_at is not None and all(
            item.reset_at is not None for item in blocked
        ):
            reset_time = chosen.reset_at.astimezone(UTC)
            config["reset_at"] = reset_time.isoformat()
        return True, config
    except Exception as e:
        logger.exception(f"Error checking if api call is rate limited: {str(e)}")
        return False, {}


def check_if_api_call_is_billing_api_call(api_call_type, config=None):
    if config is None:
        config = {}
    if api_call_type == APICallTypeChoices.DATASET_RUN_PROMPT.value:
        return False
    elif (
        api_call_type == APICallTypeChoices.DATASET_EVALUATION.value
        or api_call_type == APICallTypeChoices.EXPERIMENT_EVALUATION.value
        or api_call_type == APICallTypeChoices.DATASET_PROTECT.value
        or api_call_type == APICallTypeChoices.OPTIMISATION_EVALUATION.value
    ):
        if config.get("is_futureagi_eval"):
            return True
        return False
    elif api_call_type == APICallTypeChoices.SYNTHETIC_DATA_GENERATION.value:
        return True
    elif api_call_type == APICallTypeChoices.ERROR_LOCALIZER.value:
        return True
    elif api_call_type == APICallTypeChoices.DATASET_OPTIMIZATION.value:
        return True
    # elif api_call_type == APICallTypeChoices.DATASET_LOGGING.value:
    #     return True
    elif api_call_type == APICallTypeChoices.AUTO_ANNOTATION.value:
        return True
    elif api_call_type == APICallTypeChoices.USER_ADD.value:
        return True
    elif api_call_type == APICallTypeChoices.OBSERVE_ADD.value:
        return True
    elif api_call_type == APICallTypeChoices.PROTOTYPE_ADD.value:
        return True
    elif api_call_type == APICallTypeChoices.PROMPT_BENCH.value:
        return True
    elif api_call_type == APICallTypeChoices.TRACE_ERROR_ANALYSIS.value:
        return True
    elif api_call_type in EVALUATOR_CALLS:
        return True
    return False


def log_api_call(
    api_call_type,
    organization,
    config=None,
    source=None,
    source_id=None,
    workspace=None,
):
    try:
        if config is None:
            config = {}
        api_call_type_instance = APICallType.objects.get(name=api_call_type)
        input_tokens = config.get("input_tokens", 0)

        is_api_call_rate_limited, detail = check_if_api_call_is_rate_limited(
            organization, api_call_type, source
        )
        if is_api_call_rate_limited:
            config.update(detail)
            api_call_log_row = APICallLog.objects.create(
                api_call_type=api_call_type_instance,
                organization=organization,
                cost=0,
                status=APICallStatusChoices.RATE_LIMITED.value,
                deducted_cost=0,
                config=json.dumps(config, default=str),
                reference_id=config.get("reference_id", ""),
                input_token_count=int(input_tokens),
                source=source,
                source_id=source_id,
                workspace=workspace,
            )
            message = RateLimitMessage(
                alert_title=get_error_message("API_ALERT_TITLE").format(
                    config.get("time").capitalize(),
                    config.get("title").capitalize(),
                ),
                alert_description=get_error_message("API_ALERT_TEMPLATE").format(
                    config.get("time"),
                    config.get("title"),
                    config.get("duration"),
                ),
                subscription_title=get_error_message("API_SUBS_TITLE").format(
                    config.get("duration"),
                ),
                subscription_description=get_error_message("API_SUBS_TEMPLATE"),
            )
            logger.info(f"FORMATTED MSG IS:{asdict(message)}")
            call_websocket(organization_id=organization.id, message=asdict(message))

        else:
            api_call_log_row = APICallLog.objects.create(
                api_call_type=api_call_type_instance,
                organization=organization,
                cost=0,
                status=APICallStatusChoices.PROCESSING.value,
                deducted_cost=0,
                config=json.dumps(config, default=str),
                reference_id=config.get("reference_id", ""),
                input_token_count=int(input_tokens),
                source=source,
                source_id=source_id,
                workspace=workspace,
            )

        return api_call_log_row

    except Exception as e:
        logger.exception(f"Error logging api call: {str(e)}")
        return None


def _connect_usage_databases(api_call_type):
    """Open the usage-logging connections before any statement runs.

    log_and_deduct_cost_for_api_request reads the call type and then writes one
    APICallLog row unless a typed denial is raised; the read may be routed to a replica while the
    write always goes to the primary. Connecting both aliases here, retrying a
    connect timeout once, moves the connect step ahead of every statement, so a
    retry never repeats a statement and cannot record or charge anything twice.
    An already-open connection is left as is. A connect timeout inside a
    caller's transaction, a second timeout, or any other error propagates to
    the caller's handling unchanged.
    """
    aliases = dict.fromkeys(
        (router.db_for_read(APICallType), router.db_for_write(APICallLog))
    )
    for alias in aliases:
        connection = connections[alias]
        # Read before connecting: Django's connect() resets in_atomic_block.
        in_caller_transaction = connection.in_atomic_block
        for attempt in range(_CONNECT_TIMEOUT_RETRIES + 1):
            try:
                connection.ensure_connection()
                break
            except OperationalError as error:
                if not isinstance(error.__cause__, ConnectionTimeout):
                    raise
                if in_caller_transaction or attempt == _CONNECT_TIMEOUT_RETRIES:
                    logger.warning(
                        "usage_logging_db_connect_timeout",
                        api_call_type=api_call_type,
                        alias=alias,
                        attempts=attempt + 1,
                    )
                    raise
                connection.close()
                time.sleep(_CONNECT_TIMEOUT_RETRY_DELAY_SECONDS)


_DETECTED_MAPPING_MODALITIES: ContextVar[set[str] | None] = ContextVar(
    "_DETECTED_MAPPING_MODALITIES", default=None
)
_API_CALL_TYPE_TO_ROUTABLE_TURING_MODEL: dict[str, str] = {
    APICallTypeChoices.TURING_FLASH_EVALUATOR.value: "turing_flash",
    APICallTypeChoices.TURING_SMALL_EVALUATOR.value: "turing_small",
}


def _resolve_api_call_type_for_modalities(
    api_call_type: str,
    detected_modalities: set[str],
    config: dict[str, Any],
) -> str:
    """Promote flash/small Turing call types when audio/PDF inputs route to Large."""
    model_name = _API_CALL_TYPE_TO_ROUTABLE_TURING_MODEL.get(api_call_type)
    if not model_name or config.get("inputs_as_text"):
        return api_call_type
    from agentic_eval.core.utils.model_config import ModelConfigs
    from sdk.utils.helpers import _detect_routable_modalities

    media_map = _detect_routable_modalities(
        config.get("mappings"),
        runtime_config=config,
        inputs_as_text=bool(config.get("inputs_as_text")),
        required_keys=config.get("required_keys"),
    )
    for idx, modality in enumerate(sorted(detected_modalities)):
        media_map[f"detected_{idx}"] = modality
    resolved = ModelConfigs.resolve_turing_model_for_modalities(model_name, media_map)
    if resolved == ModelConfigs.TURING_LARGE.model_name:
        return APICallTypeChoices.TURING_LARGE_EVALUATOR.value
    return api_call_type


# Function to log api call request in APICallLog table
def log_and_deduct_cost_for_api_request(
    organization,
    api_call_type,
    config=None,
    source=None,
    source_id=None,
    workspace=None,
):
    from tfc.utils.evaluation_denials import EvaluationDenied

    if config is None:
        config = {}

    # Ensure source and source_id are strings for CharField compatibility
    if source is not None:
        source = str(source)
    if source_id is not None:
        source_id = str(source_id)

    try:
        detected_modalities: set[str] = set()
        modalities_token = _DETECTED_MAPPING_MODALITIES.set(detected_modalities)
        try:
            has_audio, audio_second = check_audio_in_mappings(config, organization)
        finally:
            _DETECTED_MAPPING_MODALITIES.reset(modalities_token)
        api_call_type = _resolve_api_call_type_for_modalities(
            api_call_type, detected_modalities, config
        )
        _connect_usage_databases(api_call_type)
        api_call_type_instance = APICallType.objects.get(name=api_call_type)

        if has_audio:
            input_tokens = ceil(audio_second) * 40
        else:
            input_tokens = config.get("input_tokens", 0)

        is_api_call_rate_limited, detail = check_if_api_call_is_rate_limited(
            organization, api_call_type, source
        )

        if is_api_call_rate_limited:
            config.update(detail)
            api_call_log_row = APICallLog.objects.create(
                api_call_type=api_call_type_instance,
                organization=organization,
                cost=0,
                status=APICallStatusChoices.RATE_LIMITED.value,
                deducted_cost=0,
                config=json.dumps(config, default=str),
                reference_id=config.get("reference_id", ""),
                input_token_count=int(input_tokens),
                source=source,
                source_id=source_id,
                workspace=workspace,
            )
            message = RateLimitMessage(
                alert_title=get_error_message("API_ALERT_TITLE").format(
                    config.get("time").capitalize(),
                    config.get("title").capitalize(),
                ),
                alert_description=get_error_message("API_ALERT_TEMPLATE").format(
                    config.get("time"),
                    config.get("title"),
                    config.get("duration"),
                ),
                subscription_title=get_error_message("API_SUBS_TITLE").format(
                    config.get("duration"),
                ),
                subscription_description=get_error_message("API_SUBS_TEMPLATE"),
            )
            logger.info(f"FORMATTED MSG IS:{asdict(message)}")
            call_websocket(organization_id=organization.id, message=asdict(message))
            return api_call_log_row

        is_billing_api_call = check_if_api_call_is_billing_api_call(
            api_call_type, config
        )

        if not is_billing_api_call:
            api_call_log_row = APICallLog.objects.create(
                api_call_type=api_call_type_instance,
                organization=organization,
                cost=0,
                status=APICallStatusChoices.PROCESSING.value,
                deducted_cost=0,
                config=json.dumps(config, default=str),
                reference_id=config.get("reference_id", ""),
                input_token_count=int(input_tokens),
                source=source,
                source_id=source_id,
                workspace=workspace,
            )
            return api_call_log_row

        return deduct_cost_for_request(
            organization,
            api_call_type,
            api_call_type_instance,
            input_tokens,
            config,
            source,
            source_id,
            workspace,
        )
    except EvaluationDenied:
        raise
    except Exception as e:
        traceback.print_exc()
        logger.exception(f"Error logging and deducting cost for api call: {str(e)}")
        return None


def send_resource_limit_alert(organization, config):
    """Push the plan-limit upgrade alert to the org's open sessions.

    ``config`` carries the ``resource_name`` and ``limit`` of the refusal. The
    frontend shows a resource-limit 429 only through this alert, so a route
    that answers 429 for a reached limit sends it. Never raises: the refusal
    stands whether or not the alert is delivered.
    """
    try:
        message = WebSocketMessage(
            alert_title=get_error_message("RESOURCE_ALERT_TITLE").format(
                config.get("resource_name", "").capitalize()
            ),
            alert_description=get_error_message("RESOURCE_ALERT_TEMPLATE").format(
                config.get("limit", 0), config.get("resource_name", "")
            ),
            subscription_title=get_error_message("RESOURCE_SUBS_TITLE").format(
                config.get("resource_name", "")
            ),
            subscription_description=get_error_message("RESOURCE_SUBS_TEMPLATE").format(
                config.get("resource_name", "")
            ),
        )
        call_websocket(str(organization.id), message=asdict(message))
    except Exception as e:
        logger.error(f"Failed to send websocket message: {str(e)}")


def send_dataset_limit_alert(organization, limit):
    """The upgrade alert for a reached dataset limit (see above)."""
    send_resource_limit_alert(
        organization,
        {"resource_name": ResourceTypeChoices.DATASET.value, "limit": limit},
    )


# Function to log resource addition in APICallLog table
def log_and_deduct_cost_for_resource_request(
    organization, api_call_type, config=None, sdk_source=False, workspace=None
):
    create_organization_subscription_if_not_exists(organization)
    if config is None:
        config = {}

    try:
        # Validate api_call_type is resource-related
        valid_resource_types = [
            APICallTypeChoices.USER_ADD.value,
            APICallTypeChoices.OBSERVE_ADD.value,
            APICallTypeChoices.PROTOTYPE_ADD.value,
            APICallTypeChoices.DATASET_ADD.value,
            APICallTypeChoices.ROW_ADD.value,
            APICallTypeChoices.KNOWLEDGE_BASE.value,
        ]
        if api_call_type not in valid_resource_types:
            logger.error(f"Invalid resource api_call_type: {api_call_type}")
            return None

        # Validate required config parameters
        if (
            api_call_type == APICallTypeChoices.ROW_ADD.value
            and "total_rows" not in config
        ):
            logger.error("Missing total_rows in config for ROW_ADD")
            return None

        api_call_type_instance = APICallType.objects.get(name=api_call_type)
        input_tokens = config.get("input_tokens", 0)

        with transaction.atomic():
            request_status = True
            detail = {}

            # Check if resource creation is allowed
            match api_call_type:
                case APICallTypeChoices.USER_ADD.value:
                    request_status, detail = check_if_user_creation_is_allowed(
                        organization, config
                    )
                case APICallTypeChoices.OBSERVE_ADD.value:
                    request_status, detail = check_if_observe_creation_is_allowed(
                        organization, config.get("existing", False)
                    )
                case APICallTypeChoices.PROTOTYPE_ADD.value:
                    request_status, detail = check_if_prototype_creation_is_allowed(
                        organization, config.get("existing", False)
                    )
                case APICallTypeChoices.DATASET_ADD.value:
                    check = check_if_dataset_creation_is_allowed(organization, config)
                    if check.outcome == dataset_limit.DatasetLimitOutcome.UNVERIFIED:
                        if dataset_limit.dataset_limit_binds(sdk_source):
                            # The limit was never verified: refuse without
                            # recording a resource-limit hit or sending the
                            # upgrade alert.
                            return None
                        # A creation the limit does not bind is not stopped
                        # by a limit that could not be verified either.
                        request_status, detail = True, {}
                    elif (
                        check.outcome == dataset_limit.DatasetLimitOutcome.LIMIT_REACHED
                    ):
                        request_status = False
                        detail = {
                            "resource_name": ResourceTypeChoices.DATASET.value,
                            "limit": check.limit,
                        }
                case APICallTypeChoices.ROW_ADD.value:
                    request_status, detail = check_if_row_limit_reached(
                        organization, config.get("total_rows")
                    )
                    if not request_status and detail.get("unverified"):
                        # Limit check failed transiently: refuse with 503 without
                        # logging a resource-limit hit or sending an upgrade alert.
                        return None
                case APICallTypeChoices.KNOWLEDGE_BASE.value:
                    request_status, detail = check_if_kb_creation_is_allowed(
                        organization
                    )
                case _:
                    logger.error(f"Unhandled api_call_type: {api_call_type}")
                    return None

            is_billing_api_call = check_if_api_call_is_billing_api_call(
                api_call_type, config
            )

            # Log and send to websocket if resource limited and not billable
            if not request_status and not is_billing_api_call:
                config.update(detail)
                api_call_log_row = APICallLog.objects.create(
                    api_call_type=api_call_type_instance,
                    organization=organization,
                    cost=0,
                    status=APICallStatusChoices.RESOURCE_LIMIT.value,
                    deducted_cost=0,
                    config=json.dumps(config, default=str),
                    reference_id=config.get("reference_id", ""),
                    input_token_count=int(input_tokens),
                    workspace=workspace,
                )

                if not sdk_source:
                    send_resource_limit_alert(organization, config)

                return api_call_log_row

            # If not resource limited but billable or if not resource limited and not billable, add entry directly
            if not is_billing_api_call or not detail:
                api_call_log_row = APICallLog.objects.create(
                    api_call_type=api_call_type_instance,
                    organization=organization,
                    cost=0,
                    status=APICallStatusChoices.PROCESSING.value,
                    deducted_cost=0,
                    config=json.dumps(config, default=str),
                    reference_id=config.get("reference_id", ""),
                    input_token_count=int(input_tokens),
                    workspace=workspace,
                )
                return api_call_log_row

            # If resource limited and is billable
            config.update(detail)
            return deduct_cost_for_request(
                organization,
                api_call_type,
                api_call_type_instance,
                input_tokens,
                config,
                workspace=workspace,
            )

    except APICallType.DoesNotExist:
        logger.exception(f"Invalid api_call_type: {api_call_type}")
        return None
    except Exception as e:
        traceback.print_exc()
        logger.exception(
            f"Error logging and deducting cost for resource request {api_call_type}: {str(e)}"
        )
        return None
    else:
        # Emit usage event for successful resource creation (storage metering).
        # Only covers dataset/row/KB — other resource types (USER_ADD, OBSERVE_ADD,
        # PROTOTYPE_ADD) are not storage-metered and are intentionally excluded.
        try:
            # dataset_creation / dataset_row_add are not yet in billing.yaml —
            # the consumer will skip them. Kept for tracking; will be billed later.
            # knowledge_base_upload → BillingEventType.KB_STORAGE (billed).
            from ee.usage.schemas.event_types import BillingEventType
            from ee.usage.schemas.events import UsageEvent
            from ee.usage.services.emitter import emit

            _resource_event_type_map = {
                APICallTypeChoices.DATASET_ADD.value: "dataset_creation",
                APICallTypeChoices.ROW_ADD.value: "dataset_row_add",
                APICallTypeChoices.KNOWLEDGE_BASE.value: BillingEventType.KB_STORAGE,
            }
            event_type = _resource_event_type_map.get(api_call_type)
            if event_type and organization:
                total_rows = config.get("total_rows", 0) if config else 0
                emit(
                    UsageEvent(
                        org_id=str(organization.id),
                        event_type=event_type,
                        amount=max(total_rows, 1),
                        properties={
                            "source": api_call_type,
                            "total_rows": total_rows,
                        },
                    )
                )
        except Exception:
            logger.debug("emit_resource_event_failed", api_call_type=api_call_type)


def get_eval_api_call_price(
    api_call_type_instance,
    organization=None,
    organization_subscription=None,
) -> Decimal | None:
    """Return the per-call price for an evaluation APICallType, or None."""
    pricing = None
    if organization is not None:
        sub = organization_subscription
        if sub is None:
            sub = (
                OrganizationSubscription.objects.select_related("subscription_tier")
                .filter(organization=organization)
                .first()
            )
        tier = getattr(sub, "subscription_tier", None)
        if getattr(tier, "name", None) == SubscriptionTierChoices.CUSTOM.value:
            pricing = Pricing.objects.filter(
                api_call_type=api_call_type_instance, organization=organization
            ).first()
    if pricing is None:
        pricing = Pricing.objects.filter(
            api_call_type=api_call_type_instance, organization=None
        ).first()
    return pricing.price_per_call if pricing is not None else None


# Function to deduct cost for api call or resource request
def deduct_cost_for_request(
    organization,
    api_call_type,
    api_call_type_instance,
    input_tokens,
    config,
    source=None,
    source_id=None,
    workspace=None,
):
    # Ensure source and source_id are strings for CharField compatibility
    if source is not None:
        source = str(source)
    if source_id is not None:
        source_id = str(source_id)

    try:
        organization_subscription = OrganizationSubscription.objects.filter(
            organization=organization
        ).first()

        if api_call_type == "voice_call":
            # Always compute the duration-based cost from the Pricing table
            # (org-specific or global rate).  This serves as the minimum
            # charge (ceiling) and as the sole cost when no component-based
            # cost is available (VAPI / legacy calls).
            duration_minutes = Decimal(config.get("duration_minutes", 0))
            voice_call_pricing = None
            if (
                organization_subscription.subscription_tier.name
                == SubscriptionTierChoices.CUSTOM.value
            ):
                voice_call_pricing = Pricing.objects.filter(
                    api_call_type=api_call_type_instance,
                    organization=organization,
                ).first()
            if voice_call_pricing is None:
                voice_call_pricing = Pricing.objects.filter(
                    api_call_type=api_call_type_instance, organization=None
                ).first()
            if voice_call_pricing is None:
                logger.info("No pricing found for voice call; defaulting cost to 0")
                cost_per_minute = Decimal("0.15")
            else:
                logger.info(
                    f"Voice call pricing found: {voice_call_pricing.price_per_call}"
                )
                cost_per_minute = voice_call_pricing.price_per_call or Decimal("0.15")
                if not isinstance(cost_per_minute, Decimal):
                    cost_per_minute = Decimal(str(cost_per_minute))
            duration_cost = duration_minutes * cost_per_minute

            if "total_cost" in config:
                # Component-based cost (STT + LLM + TTS + storage).
                # Use the *higher* of component cost vs duration-based cost
                # so we never charge less than the per-minute Pricing rate.
                component_cost = Decimal(str(config["total_cost"]))
                cost = max(component_cost, duration_cost)
                logger.info(
                    f"Voice call cost: component=${component_cost}, "
                    f"duration=${duration_cost} (ceiling), charged=${cost}"
                )
            else:
                cost = duration_cost
                logger.info(
                    f"Voice call cost: {duration_minutes} min × "
                    f"${cost_per_minute} = ${cost}"
                )
            api_call_log_row = APICallLog.objects.create(
                api_call_type=api_call_type_instance,
                organization=organization,
                cost=float(cost),
                status=APICallStatusChoices.SUCCESS.value,
                deducted_cost=float(cost),
                input_token_count=int(input_tokens),
                config=json.dumps(config, default=str),
                reference_id=config.get("reference_id", ""),
                source=source,
                source_id=config.get("reference_id", ""),
                workspace=workspace,
            )
            # --- Legacy wallet deduction (deprecated — postpaid model) ---
            # if api_call_log_row is not None and api_call_log_row.deducted_cost > 0:
            #     with transaction.atomic():
            #         OrganizationSubscription.objects.filter(
            #             organization=organization
            #         ).update(
            #             wallet_balance=F("wallet_balance")
            #             - api_call_log_row.deducted_cost
            #         )

            return api_call_log_row

        if api_call_type == "text_call":
            no_of_agent_turns = config.get("no_of_agent_turns", 0)

            chat_pricing = fetch_pricing_details_for_api_call_type(
                api_call_type_instance, organization
            )

            if chat_pricing is None:
                logger.info(
                    "No pricing found for Text call; defaulting cost to 0.005 per turn"
                )
                cost_per_turn = Decimal("0.005")
            else:
                logger.info(f"Chat call pricing found: {chat_pricing.price_per_call}")
                cost_per_turn = chat_pricing.price_per_call or Decimal("0.005")
                if not isinstance(cost_per_turn, Decimal):
                    cost_per_turn = Decimal(str(cost_per_turn))
            cost = no_of_agent_turns * cost_per_turn
            logger.info(
                f"Chat call cost calculation: {no_of_agent_turns} turns * ${cost_per_turn} = ${cost}"
            )
            api_call_log_row = APICallLog.objects.create(
                api_call_type=api_call_type_instance,
                organization=organization,
                cost=cost,
                status=APICallStatusChoices.SUCCESS.value,
                deducted_cost=cost,
                input_token_count=int(input_tokens),
                config=json.dumps(config, default=str),
                reference_id=config.get("reference_id", ""),
                source=source,
                source_id=config.get("reference_id", ""),
                workspace=workspace,
            )
            # --- Legacy wallet deduction (deprecated — postpaid model) ---
            # if api_call_log_row is not None and api_call_log_row.deducted_cost > 0:
            #     with transaction.atomic():
            #         OrganizationSubscription.objects.filter(
            #             organization=organization
            #         ).update(
            #             wallet_balance=F("wallet_balance")
            #             - api_call_log_row.deducted_cost
            #         )

            return api_call_log_row

        cost = None
        if api_call_type == "user_add":
            pricing = None
            if (
                organization_subscription.subscription_tier.name
                == SubscriptionTierChoices.CUSTOM.value
            ):
                pricing = Pricing.objects.filter(
                    api_call_type=api_call_type_instance, organization=organization
                ).first()
            if pricing is None:
                pricing = Pricing.objects.filter(
                    api_call_type=api_call_type_instance, organization=None
                ).first()
            extra_users = config["extra_users"]
            if pricing is None:
                logger.info("No pricing found; defaulting cost to 0")
                cost = 0
            else:
                cost = pricing.price_per_call * extra_users
        elif api_call_type == "observe_add" or api_call_type == "prototype_add":
            source = (
                "observe_add" if api_call_type == "observe_add" else "prototype_add"
            )
            source_id = config.get("reference_id", "")
            extra_traces = config.get("extra_traces", 0)
            sub_tier = organization_subscription.subscription_tier.name

            if sub_tier == SubscriptionTierChoices.FREE.value:
                unit_price = 0.001  # $10 per 10K extra traces
            elif sub_tier == SubscriptionTierChoices.BUSINESS.value:
                unit_price = 0.0001  # $10 per 100K extra traces
            else:
                unit_price = 0.0  # For custom, extra traces are free
            cost = unit_price * extra_traces
        elif api_call_type in [
            "dataset_evaluation",
            "optimisation_evaluation",
            "experiment_evaluation",
            "turing_large_evaluator",
            "turing_small_evaluator",
            "turing_flash_evaluator",
            "protect_evaluator",
            "protect_flash_evaluator",
        ]:
            price = get_eval_api_call_price(
                api_call_type_instance,
                organization=organization,
                organization_subscription=organization_subscription,
            )
            cost = price if price is not None else Decimal(0)

        elif (
            api_call_type == "error_localizer"
            or api_call_type == "trace_error_analysis"
        ):
            pricing = None
            if (
                organization_subscription.subscription_tier.name
                == SubscriptionTierChoices.CUSTOM.value
            ):
                pricing = Pricing.objects.filter(
                    api_call_type=api_call_type_instance, organization=organization
                ).first()
            if pricing is None:
                pricing = Pricing.objects.filter(
                    api_call_type=api_call_type_instance, organization=None
                ).first()
            cost = pricing.price_per_call

        else:
            pricing = None
            if (
                organization_subscription.subscription_tier.name
                == SubscriptionTierChoices.CUSTOM.value
            ):
                pricing = Pricing.objects.filter(
                    api_call_type=api_call_type_instance, organization=organization
                ).first()
            if pricing is None:
                pricing = Pricing.objects.filter(
                    api_call_type=api_call_type_instance, organization=None
                ).first()
            cost = pricing.price_per_call * input_tokens

        # Wallet-based billing is deprecated. All plans (including free) use
        # the postpaid usage pipeline: emit() → Redis → UsageSummary → Stripe.
        # Free tier limits are enforced by check_usage() in metering.py.
        # Always allow the action; usage tracking handles billing.
        status = APICallStatusChoices.PROCESSING.value
        # A model endpoint's own token count (input_tokens on a prompt run) is
        # shown only; it never feeds a charge. If this recorded cost is ever
        # billed, it is priced on the platform's own count, decided then.
        deducted_cost = 0

        # --- Legacy wallet check (deprecated) ---
        # is_active_aws_customer = False
        # try:
        #     is_active_aws_customer = AWSMarketplaceCustomer.objects.get(
        #         organization=organization,
        #         subscription_status=SubscriptionStatus.SUBSCRIBE_SUCCESS,
        #     )
        # except AWSMarketplaceCustomer.DoesNotExist:
        #     is_active_aws_customer = False
        #
        # if is_active_aws_customer:
        #     status = APICallStatusChoices.PROCESSING.value
        #     deducted_cost = cost
        # elif wallet_balance < cost:
        #     status = APICallStatusChoices.INSUFFICIENT_CREDITS.value
        #     deducted_cost = 0
        # elif wallet_balance >= cost:
        #     status = APICallStatusChoices.PROCESSING.value
        #     deducted_cost = cost
        # --- End legacy wallet check ---

        if api_call_type in [
            APICallTypeChoices.OBSERVE_ADD.value,
            APICallTypeChoices.USER_ADD.value,
            APICallTypeChoices.PROTOTYPE_ADD.value,
        ]:
            if "insufficient" in status or config.get("type", None):
                status = APICallStatusChoices.RESOURCE_LIMIT.value
                logger.info(f"CONFIG FOUND: {config}")
                message = WebSocketMessage(
                    alert_title=get_error_message("RESOURCE_ALERT_TITLE").format(
                        config.get("resource_name").capitalize()
                    ),
                    alert_description=get_error_message(
                        "RESOURCE_ALERT_TEMPLATE"
                    ).format(config.get("limit"), config.get("resource_name")),
                    subscription_title=get_error_message("RESOURCE_SUBS_TITLE").format(
                        config.get("resource_name")
                    ),
                    subscription_description=get_error_message(
                        "RESOURCE_SUBS_TEMPLATE"
                    ).format(config.get("resource_name")),
                )
                call_websocket(str(organization.id), message=asdict(message))

        api_call_log_row = APICallLog.objects.create(
            api_call_type=api_call_type_instance,
            organization=organization,
            cost=float(cost),
            status=status,
            deducted_cost=float(deducted_cost),
            input_token_count=int(input_tokens),
            config=json.dumps(config, default=str),
            reference_id=config.get("reference_id", ""),
            source=source,
            source_id=source_id,
            workspace=workspace,
        )

        # --- Legacy wallet deduction + AWS metering (deprecated) ---
        # if is_active_aws_customer:
        #     success = aws_marketplace_metering.meter_api_calls(
        #         str(is_active_aws_customer.id), api_call_log_row.deducted_cost
        #     )
        #     if success:
        #         return api_call_log_row
        #     else:
        #         return None
        #
        # if api_call_log_row is not None and api_call_log_row.deducted_cost > 0:
        #     with transaction.atomic():
        #         OrganizationSubscription.objects.filter(
        #             organization=organization
        #         ).update(
        #             wallet_balance=F("wallet_balance") - api_call_log_row.deducted_cost
        #         )
        # --- End legacy ---

        return api_call_log_row
    except Exception as e:
        logger.exception(f"Error deducting cost for request {api_call_type}: {str(e)}")
        return None


def refund_cost_for_api_call(api_call_log_row, config=None):
    if config is None:
        config = {}
    try:
        if not api_call_log_row or api_call_log_row.deducted_cost <= 0:
            return None

        api_call_type_instance = APICallType.objects.filter(
            name=APICallTypeChoices.WALLET_REFUND.value
        ).first()
        refund_api_call_log_row = APICallLog.objects.create(
            api_call_type=api_call_type_instance,
            organization=api_call_log_row.organization,
            cost=float(api_call_log_row.deducted_cost),
            status=APICallStatusChoices.SUCCESS.value,
            deducted_cost=0,
            refund_parent_id=api_call_log_row.id,
            reference_id=api_call_log_row.reference_id,
            config=json.dumps(config, default=str),
        )

        OrganizationSubscription.objects.filter(
            organization=api_call_log_row.organization
        ).first()
        # if organization_subscription:
        #     print(f"Wallet balance before refund: {organization_subscription.wallet_balance}")
        #     organization_subscription.wallet_balance += api_call_log_row.deducted_cost
        #     organization_subscription.save()
        #     print(f"Wallet balance after refund: {organization_subscription.wallet_balance}")
        # else:
        #     print(f"Organization subscription not found for organization: {api_call_log_row.organization}")

        # --- Legacy wallet refund (deprecated — postpaid model) ---
        # with transaction.atomic():
        #     OrganizationSubscription.objects.filter(
        #         organization=api_call_log_row.organization
        #     ).update(
        #         wallet_balance=F("wallet_balance") + api_call_log_row.deducted_cost
        #     )

        return refund_api_call_log_row
    except Exception as e:
        logger.exception(f"Error refunding cost for api call: {str(e)}")
        return None


def count_image_tokens(image_url):
    # we observed that in gpt4o, it either charges 479 tokens or 876 tokens
    # if the image is small, however small it is, if it is under 512x512,
    # will charge 479 tokens, and beyond 512x512 area, it will charge 876 tokens
    # and however big the image is, it wont go beyond 876 tokens

    # to keep it simple, we made a linear relationship so as to charge a 512x512 image with
    # with 512 tokens, and a 768x768 image with 768 tokens and so on
    # for this, we calculate the area of the image and then take the square root of the area
    # and charge it with those many tokens

    # also the requests.get is throwing a lot of errors, and in such cases
    # we are charging them with 876 tokens which is the maximum tokens for
    # gpt4o, we are charging a minium of 479 tokens for any image

    tokens = 876

    try:
        from tfc.utils.ssrf_guard import safe_fetch

        response = safe_fetch(
            image_url,
            method="GET",
            timeout=30,
            total_timeout=30,
            max_bytes=50 * 1024 * 1024,
        )
        response.raise_for_status()
        image = Image.open(BytesIO(response.content))
        image_width, image_height = image.size
        area = image_width * image_height
        tokens = math.sqrt(area)
        tokens = min(tokens, 876)
        tokens = max(tokens, 479)
    except Exception:
        logger.exception("Unable to download the image, charging with 876 tokens")
        tokens = 876
    return int(tokens)


def count_text_tokens(input_string):
    encoding = tiktoken.get_encoding("cl100k_base")
    tokens = encoding.encode(input_string)
    return len(tokens)


def count_tiktoken_tokens(input_string, input_image_urls=None):
    text_tokens = 0
    image_tokens = 0

    text_tokens = count_text_tokens(input_string)

    if input_image_urls:
        i = 1
        if isinstance(input_image_urls, str):
            input_image_urls = input_image_urls
            image_tokens += 1000

        elif isinstance(input_image_urls, list) and len(input_image_urls) > 0:
            for image_url in input_image_urls:
                image_url = image_url.strip() if image_url else ""
                if len(image_url) > 0:
                    # for now we are charging 1000 tokens for each image,
                    # irrespective of the image size
                    image_tokens += 1000
                    i += 1
                    # we can use this to charge based on the image size,
                    # we are charging 1000 tokens for each image for now as shown above
                    # image_tokens += count_image_tokens(image_url)
        else:
            raise ValueError(
                " ----- Invalid URL Type : Should be a string or a list of stings  -----"
            )

    num_tokens = text_tokens + image_tokens
    return int(num_tokens)


def create_usage_entries():
    from tfc.middleware.workspace_context import restored_workspace_context

    # Global usage seed rows (organization=None) must never inherit an ambient
    # request or test organization/workspace via pre_save/post_save signals.
    with restored_workspace_context(
        workspace=None, organization=None, user=None, no_workspace_access=False
    ):
        insert_subscription_tier_entries(subscription_tier_entries)
        insert_api_call_type_entries(api_call_type_entries)
        insert_resource_type_entries(resource_type_choices)
        insert_rate_limit_entries(rate_limit_entries)
        insert_resource_limit_entries(resource_limit_entries)
        insert_pricing_entries(pricing_entries)


def check_if_user_creation_is_allowed(organization, config):
    try:
        create_organization_subscription_if_not_exists(organization)
        organization_subscription = OrganizationSubscription.objects.filter(
            organization=organization
        ).first()
        resource_limit_instance = None
        if (
            organization_subscription.subscription_tier.name
            == SubscriptionTierChoices.CUSTOM.value
        ):
            resource_limit_instance = ResourceLimits.objects.filter(
                organization=organization,
                resource_type__name=ResourceTypeChoices.USERS.value,
            ).first()
        if resource_limit_instance is None:
            resource_limit_instance = ResourceLimits.objects.filter(
                subscription_tier=organization_subscription.subscription_tier,
                resource_type__name=ResourceTypeChoices.USERS.value,
                organization=None,
            ).first()
        if resource_limit_instance is None:
            detail = {}
            detail["resource_name"] = ResourceTypeChoices.USERS.value
            detail["limit"] = 0
            detail["subscription_name"] = (
                organization_subscription.subscription_tier.name
            )
            return False, detail

        user_count = config.get("user_count", 1)
        extra_users = config.get("extra_users", 0)

        if user_count + extra_users > resource_limit_instance.limit:
            detail = {}
            detail["resource_name"] = ResourceTypeChoices.USERS.value
            detail["limit"] = resource_limit_instance.limit
            detail["subscription_name"] = (
                organization_subscription.subscription_tier.name
            )
            return False, detail
        return True, {}
    except Exception as e:
        logger.exception(f"Error checking if user creation is allowed: {str(e)}")
        detail = {}
        detail["resource_name"] = ResourceTypeChoices.USERS.value
        detail["limit"] = 0
        detail["subscription_name"] = organization_subscription.subscription_tier.name
        return False, detail


def check_if_dataset_creation_is_allowed(organization, config=None):
    """Check the plan's dataset limit; see ``DatasetLimitOutcome``."""
    from model_hub.models.develop_dataset import Dataset

    try:
        from ee.usage.services.entitlements import Entitlements

        dataset_count = Dataset.objects.filter(
            organization=organization, source__in=["build", "observe"], deleted=False
        ).count()
        result = Entitlements.can_create(
            str(organization.id), "datasets", dataset_count
        )
        if not result.allowed:
            return dataset_limit.DatasetLimitCheck(
                dataset_limit.DatasetLimitOutcome.LIMIT_REACHED,
                limit=int(result.limit) if result.limit else 0,
            )
        return dataset_limit.DatasetLimitCheck(
            dataset_limit.DatasetLimitOutcome.ALLOWED
        )
    except Exception:
        logger.exception(
            "dataset_limit_check_failed", organization_id=str(organization.id)
        )
        # Self-hosted has no dataset count limit (Entitlements.can_create
        # allows off-cloud); on cloud the quota is billing, so fail closed.
        if not DeploymentMode.is_cloud():
            return dataset_limit.DatasetLimitCheck(
                dataset_limit.DatasetLimitOutcome.ALLOWED
            )
        return dataset_limit.DatasetLimitCheck(
            dataset_limit.DatasetLimitOutcome.UNVERIFIED
        )


def _row_limit_tier(organization_subscription):
    """The tier whose row limit an organization gets.

    Buying a plan does not change the older subscription tier, so a paying
    organization can still carry the free one. The free row limit is only for
    the free plan: contract plans get the custom tier's rows, every other plan
    the business tier's. A paid tier that is already set stays as it is.
    """
    tier = organization_subscription.subscription_tier
    plan = organization_subscription.plan
    if plan == PlanChoices.FREE.value:
        return tier
    if tier.name != SubscriptionTierChoices.FREE.value:
        return tier
    if plan in (PlanChoices.ENTERPRISE.value, PlanChoices.CUSTOM.value):
        paid_tier = SubscriptionTierChoices.CUSTOM.value
    else:
        paid_tier = SubscriptionTierChoices.BUSINESS.value
    return SubscriptionTier.objects.filter(name=paid_tier).first() or tier


def check_if_row_limit_reached(organization, row_count):
    # Self-hosted (OSS/EE) installs do not enforce SaaS Free-tier row caps
    # (matching Entitlements.can_create and check_if_dataset_creation_is_allowed).
    if not DeploymentMode.is_cloud():
        return True, {}

    try:
        create_organization_subscription_if_not_exists(organization)
        organization_subscription = OrganizationSubscription.objects.filter(
            organization=organization
        ).first()
        resource_type = ResourceType.objects.filter(
            name=ResourceTypeChoices.ROWS.value
        ).first()

        subscription_tier = _row_limit_tier(organization_subscription)

        resource_limit_instance = None
        if subscription_tier.name == SubscriptionTierChoices.CUSTOM.value:
            resource_limit_instance = ResourceLimits.objects.filter(
                organization=organization, resource_type=resource_type
            ).first()
        if resource_limit_instance is None:
            resource_limit_instance = ResourceLimits.objects.filter(
                subscription_tier=subscription_tier,
                resource_type=resource_type,
                organization=None,
            ).first()
        if resource_limit_instance is None:
            detail = {}
            detail["resource_name"] = ResourceTypeChoices.ROWS.value
            detail["limit"] = 0
            return False, detail

        logger.info(f"rows found: {row_count} > limit: {resource_limit_instance.limit}")
        if row_count >= resource_limit_instance.limit:
            detail = {}
            detail["resource_name"] = ResourceTypeChoices.ROWS.value
            detail["limit"] = resource_limit_instance.limit
            return False, detail
        return True, {}
    except Exception as e:
        logger.exception(
            f"Error checking total number of rows per dataset allowed: {str(e)}"
        )
        return False, {"unverified": True}


# This function is used for OBSERVE Projects
def check_if_observe_creation_is_allowed(organization, existing=False):
    """
    Check if a new trace can be created based on the organization's subscription.
    Pricing scheme:
      - Free subscription: 10k traces allowed – additional trace creation is not allowed.
      - Business subscription: 100k traces allowed free; after that, cost $10 per 100K traces,
        which translates to a cost of 0.0001 per extra trace.
      - Custom subscription: Unlimited traces allowed (set to a very high limit).

    Wallet deductions are performed using log_and_deduct_cost_for_api_request.

    Returns:
      (allowed: bool, cost: float)
    """
    from tracer.models.project import Project
    from tracer.models.trace import Trace

    try:
        # Ensure that an organization subscription exists.
        create_organization_subscription_if_not_exists(organization)
        organization_subscription = OrganizationSubscription.objects.filter(
            organization=organization
        ).first()
        organization_id = organization.id

        # Count the current traces across all projects of the organization.
        projects = Project.objects.filter(organization=organization).exclude(
            source=ProjectSourceChoices.DEMO.value
        )
        Trace.objects.filter(project__in=projects).count()

        project_count = (
            Project.objects.filter(
                organization_id=organization_id, trace_type="observe"
            )
            .exclude(source=ProjectSourceChoices.DEMO.value)
            .count()
        )

        resource_type = ResourceType.objects.filter(
            name=ResourceTypeChoices.OBSERVE.value
        ).first()

        if not existing:
            resource_limit_instance = None
            if (
                organization_subscription.subscription_tier.name
                == SubscriptionTierChoices.CUSTOM.value
            ):
                resource_limit_instance = ResourceLimits.objects.filter(
                    organization=organization, resource_type=resource_type
                ).first()

            if resource_limit_instance is None:
                resource_limit_instance = ResourceLimits.objects.filter(
                    subscription_tier=organization_subscription.subscription_tier,
                    resource_type=resource_type,
                    organization=None,
                ).first()

            if resource_limit_instance is None:
                detail = {}
                detail["type"] = "project_count"
                detail["resource_name"] = ResourceTypeChoices.OBSERVE.value
                detail["limit"] = 0
                logger.info("Resource tracker not found")
                return False, detail

            if project_count >= resource_limit_instance.limit:
                detail = {}
                detail["type"] = "project_count"
                detail["resource_name"] = ResourceTypeChoices.OBSERVE.value
                detail["limit"] = resource_limit_instance.limit
                return False, detail

        return check_if_trace_creation_is_allowed(organization)
    except Exception as e:
        logger.exception(f"Error checking observe creation allowance: {str(e)}")
        detail["type"] = "project_count"
        detail["resource_name"] = ResourceTypeChoices.OBSERVE.value
        detail["limit"] = 0
        return False, detail


# This function is used for PROTOTYPE Projects
def check_if_prototype_creation_is_allowed(organization, existing=False):
    """
    Check if a new trace can be created based on the organization's subscription.
    Pricing scheme:
      - Free subscription: 10k traces allowed – additional trace creation is not allowed.
      - Business subscription: 100k traces allowed free; after that, cost $10 per 100K traces,
        which translates to a cost of 0.0001 per extra trace.
      - Custom subscription: Unlimited traces allowed (set to a very high limit).

    Wallet deductions are performed using log_and_deduct_cost_for_api_request.

    Returns:
      (allowed: bool, cost: float)
    """
    from tracer.models.project import Project

    try:
        # Ensure that an organization subscription exists.
        create_organization_subscription_if_not_exists(organization)
        organization_subscription = OrganizationSubscription.objects.filter(
            organization=organization
        ).first()
        organization_id = organization.id

        project_count = (
            Project.objects.filter(
                organization_id=organization_id, trace_type="experiment"
            )
            .exclude(source=ProjectSourceChoices.DEMO.value)
            .count()
        )

        resource_type = ResourceType.objects.filter(
            name=ResourceTypeChoices.PROTOTYPES.value
        ).first()

        if not existing:
            resource_limit_instance = None
            if (
                organization_subscription.subscription_tier.name
                == SubscriptionTierChoices.CUSTOM.value
            ):
                resource_limit_instance = ResourceLimits.objects.filter(
                    organization=organization, resource_type=resource_type
                ).first()

            if resource_limit_instance is None:
                resource_limit_instance = ResourceLimits.objects.filter(
                    subscription_tier=organization_subscription.subscription_tier,
                    resource_type=resource_type,
                    organization=None,
                ).first()

            if resource_limit_instance is None:
                detail = {}
                detail["type"] = "project_count"
                detail["resource_name"] = ResourceTypeChoices.PROTOTYPES.value
                detail["limit"] = 0
                logger.info("Resource tracker not found")
                return False, detail

            if project_count >= resource_limit_instance.limit:
                detail = {}
                detail["type"] = "project_count"
                detail["resource_name"] = ResourceTypeChoices.PROTOTYPES.value
                detail["limit"] = resource_limit_instance.limit
                return False, detail

        return check_if_trace_creation_is_allowed(organization)
    except Exception as e:
        logger.exception(f"Error checking prototype creation allowance: {str(e)}")
        detail["type"] = "project_count"
        detail["resource_name"] = ResourceTypeChoices.PROTOTYPES.value
        detail["limit"] = 0
        return False, detail


def check_if_trace_creation_is_allowed(organization):
    from django.utils import timezone  # Import timezone to work with dates

    from tracer.models.trace import Trace

    try:
        organization_subscription = OrganizationSubscription.objects.filter(
            organization=organization
        ).first()

        # Count the current traces across all projects of the organization.
        current_trace_count = (
            Trace.objects.filter(project__organization=organization)
            .exclude(project__source=ProjectSourceChoices.DEMO.value)
            .count()
        )

        resource_type_entry = ResourceType.objects.filter(
            name=ResourceTypeChoices.TRACES.value
        ).first()
        resource_limit_instance = None
        if (
            organization_subscription.subscription_tier.name
            == SubscriptionTierChoices.CUSTOM.value
        ):
            resource_limit_instance = ResourceLimits.objects.filter(
                organization=organization, resource_type=resource_type_entry
            ).first()

        if resource_limit_instance is None:
            resource_limit_instance = ResourceLimits.objects.filter(
                subscription_tier=organization_subscription.subscription_tier,
                resource_type=resource_type_entry,
                organization=None,
            ).first()

        if resource_limit_instance is None:
            detail = {}
            detail["resource_name"] = ResourceTypeChoices.TRACES.value
            detail["limit"] = 0
            return False, detail

        subscription = organization_subscription.subscription_tier.name

        # Total trace limit checks across all projects of the organization.
        trace_limit = resource_limit_instance.limit

        # Calculate the difference in days between the organization's creation date and the current date.
        current_date = timezone.now()
        date_difference = (current_date - organization.created_at).days

        # The final allowed number of traces is equal to trace_limit * (date_difference / 30).
        final_trace_limit = trace_limit * ceil(date_difference / 30)

        # Allow creation without any charge if under the allowed limit.
        if current_trace_count < final_trace_limit:
            return True, {}
        else:
            # For free and business subscriptions, calculate the extra traces and perform wallet deduction.
            extra_traces = current_trace_count - final_trace_limit + 1
            if subscription in [
                SubscriptionTierChoices.FREE.value,
                SubscriptionTierChoices.BUSINESS.value,
            ]:
                detail = {"extra_traces": extra_traces}
                detail["limit"] = final_trace_limit
                detail["resource_name"] = ResourceTypeChoices.TRACES.value
                return False, detail
            else:
                # For custom subscriptions, allow trace creation without any wallet deduction.
                detail["limit"] = final_trace_limit
                detail["resource_name"] = ResourceTypeChoices.TRACES.value
                return True, detail
    except Exception as e:
        logger.exception(f"Error checking trace creation allowance: {str(e)}")
        detail["resource_name"] = ResourceTypeChoices.TRACES.value
        detail["limit"] = 0
        return False, detail


# Check KB limit
def check_if_kb_creation_is_allowed(organization):
    from model_hub.models.develop_dataset import KnowledgeBaseFile

    try:
        create_organization_subscription_if_not_exists(organization)
        logger.info(f"organization id : {organization}")
        organization_subscription = OrganizationSubscription.objects.filter(
            organization=organization
        ).first()
        resource_type = ResourceType.objects.filter(
            name=ResourceTypeChoices.KNOWLEDGE_BASE.value
        ).first()
        logger.info(f"resource type: {resource_type}")
        logger.info(f"resource type id : {resource_type.name}")
        resource_limit_instance = None
        if (
            organization_subscription.subscription_tier.name
            == SubscriptionTierChoices.CUSTOM.value
        ):
            resource_limit_instance = ResourceLimits.objects.filter(
                organization=organization, resource_type=resource_type
            ).first()
        if resource_limit_instance is None:
            resource_limit_instance = ResourceLimits.objects.filter(
                subscription_tier=organization_subscription.subscription_tier,
                resource_type=resource_type,
                organization=None,
            ).first()

        if resource_limit_instance is None:
            logger.info("Resource tracker not found")
            detail = {}
            detail["resource_name"] = "knowledge base"
            detail["limit"] = 0
            return False, detail

        logger.info(f"Kb limit: {resource_limit_instance.limit}")
        config = {}
        kb_count = KnowledgeBaseFile.objects.filter(
            organization=organization, deleted=False
        ).count()
        config["kb_count"] = kb_count
        if kb_count >= resource_limit_instance.limit:
            detail = {}
            detail["resource_name"] = "knowledge base"
            detail["limit"] = resource_limit_instance.limit
            return False, detail
        return True, {}
    except Exception as e:
        logger.exception(f"Error checking if kb creation is allowed: {str(e)}")
        detail = {}
        detail["resource_name"] = "knowledge base"
        detail["limit"] = 0
        return False, detail


def _fetch_audio_url(url: str) -> bytes:
    """The body at a caller's audio ``url``, fetched through the URL guard
    (``safe_fetch``): the connection goes to the address that was checked,
    every redirect hop is checked again, no hop connects to a private,
    link-local or metadata address or to a storage endpoint's address, and
    the body is bounded by ``MAX_AUDIO_FILE_SIZE``."""
    response = safe_fetch(
        url,
        method="GET",
        timeout=_AUDIO_URL_TIMEOUT_SECONDS,
        max_bytes=MAX_AUDIO_FILE_SIZE,
        refuse_address=storage_endpoint_address,
    )
    if response.status_code != 200:
        raise ValueError(f"Audio URL answered HTTP {response.status_code}")
    return bytes(response.content)


def process_audio(value, organization_id=None):
    if is_missing_extra(av):
        logger.warning(
            "audio_duration_skipped_missing_extra",
            extras_group="audio",
            module="av",
        )
        return 0.0
    if isinstance(value, str) and value.startswith(("http://", "https://")):
        # PyAV gets the bytes, never the URL: given a URL, FFmpeg would
        # resolve and follow it itself, outside the guard. A URL into our
        # own bucket is read by key for this organization, never over HTTP.
        if names_own_storage(value):
            audio_bytes = read_own_storage_media(value, organization_id)
        else:
            audio_bytes = _fetch_audio_url(value)
    elif isinstance(value, (bytes, bytearray)):
        audio_bytes = bytes(value)
    else:
        audio_url = upload_audio_to_s3(value)
        # audio_url is the return value of our own upload just above, so
        # it may be on the storage endpoint's address. A value the upload
        # returns unchanged is the caller's own URL and gets no opt-out.
        audio_bytes = download_audio_from_url(
            audio_url, allow_storage_address=audio_url != value
        )
    container_source = BytesIO(audio_bytes)

    # Get audio duration using PyAV
    with av.open(container_source) as container:
        # Try container duration first (most reliable)
        if container.duration:
            duration_seconds = container.duration / 1000000.0
        elif container.streams.audio:
            # Fallback to stream duration
            stream = container.streams.audio[0]
            duration_seconds = (
                float(stream.duration * stream.time_base) if stream.duration else 0
            )
        else:
            duration_seconds = 0

    # total_audio_length += duration_seconds
    return duration_seconds


def _record_detected_modality(collector: set[str] | None, kind: Any) -> None:
    if collector is not None and kind in ("audio", "pdf"):
        collector.add(kind)


def check_audio_in_mappings(config, organization=None):
    """
    Check config mappings for audio content and calculate total audio length.

    Args:
        config (dict): Configuration dictionary containing mappings
        organization: the request's organization; audio in our own bucket is
            read only for it

    Returns:
        tuple: (bool, float) - (has_audio, total_audio_length_in_seconds)
    """
    try:
        if not config or "mappings" not in config:
            return False, 0.0
        if config.get("inputs_as_text"):
            # The meter reads this caller's inputs as text.
            return False, 0.0

        mappings = config["mappings"]
        has_audio = False
        total_audio_length = 0.0
        collector = _DETECTED_MAPPING_MODALITIES.get()
        raw_required_keys = config.get("required_keys")
        required_key_set = (
            {str(k) for k in raw_required_keys if isinstance(k, str) and k}
            if isinstance(raw_required_keys, list | tuple | set) and raw_required_keys
            else None
        )

        for key, value in mappings.items():
            # Detect input type for the current value
            if key == "few_shots" or key == "criteria" or key == "eval_name":
                continue

            input_type = detect_input_type(value)

            if isinstance(input_type, dict):
                detected_kind = input_type.get("type")
                if isinstance(value, str | list) and (
                    required_key_set is None or str(key) in required_key_set
                ):
                    _record_detected_modality(collector, detected_kind)
                # Check if audio type is detected
                if detected_kind == "audio":
                    has_audio = True
                    # Download and process audio to get length
                    try:
                        total_audio_length += process_audio(value, organization)

                    except Exception as e:
                        logger.exception(
                            f"Error processing audio for key {key}: {str(e)}"
                        )
                        continue

                # If the value is a list or dictionary, recursively check its contents
                elif isinstance(value, list | dict):
                    if isinstance(value, list):
                        for item in value:
                            item_type = detect_input_type(item)
                            if (
                                isinstance(item_type, dict)
                                and item_type.get("type") == "audio"
                            ):
                                has_audio = True
                                try:
                                    total_audio_length += process_audio(
                                        item, organization
                                    )
                                except Exception as e:
                                    logger.exception(
                                        f"Error processing audio in list: {str(e)}"
                                    )
                                    continue
                    else:  # dict
                        for sub_value in value.values():
                            sub_type = detect_input_type(sub_value)
                            if (
                                isinstance(sub_type, dict)
                                and sub_type.get("type") == "audio"
                            ):
                                has_audio = True
                                try:
                                    total_audio_length += process_audio(
                                        sub_value, organization
                                    )
                                except Exception as e:
                                    logger.exception(
                                        f"Error processing audio in dict: {str(e)}"
                                    )
                                    continue

        return has_audio, total_audio_length

    except Exception as e:
        logger.exception(f"Error checking audio in mappings: {str(e)}")
        return False, 0.0


from ee.usage.models.usage import (  # noqa: E402
    APICallTypeChoices,
    ResourceTypeChoices,
    SubscriptionTierChoices,
)


def get_plan_details():
    """
    Get details of all subscription plans including their resources and rate limits
    Returns a dictionary with plan details
    """
    try:
        plans = {}

        # Get all subscription tiers
        subscription_tiers = SubscriptionTier.objects.filter(
            name__in=[
                SubscriptionTierChoices.FREE.value,
                SubscriptionTierChoices.BUSINESS.value,
                SubscriptionTierChoices.BUSINESS_YEARLY.value,
                SubscriptionTierChoices.CUSTOM.value,
            ]
        )

        features = {
            "free": [
                "Upto 5 datasets",
                "Upto 2000 rows per dataset",
                "Upto 1 seat per team",
                "Upto 2 annotation jobs",
                "Unlimited prompt runs",
                "Unlimited experiments",
                "Evals at $1.5 per million tokens",
                "Optimizations at $5 per million tokens",
            ],
            "basic": [
                "Upto 20 datasets",
                "Upto 100,000 rows per dataset",
                "Upto 3 seat per team",
                "$20/month per additional seat",
                "Unlimited annotation jobs",
                "20 monthly credits",
            ],
            "basic_yearly": [
                "Upto 20 datasets",
                "Upto 100,000 rows per dataset",
                "Upto 3 seat per team",
                "$20/month per additional seat",
                "Unlimited annotation jobs",
                "20 monthly credits",
            ],
            "custom": [
                "Unlimited datasets",
                "Unlimited rows per dataset",
                "Unlimited seats per team",
                "Data protection",
                "Single Sign On (SSO)",
                "On premise deployement",
            ],
        }
        for tier in subscription_tiers:
            plan_info = {
                "name": tier.name,
                "description": tier.description,
                "wallet_refill_amount": tier.wallet_refill_amount,
                # Resource Limits
                "resources": {
                    "datasets": ResourceLimits.objects.filter(
                        subscription_tier=tier,
                        resource_type__name=ResourceTypeChoices.DATASET.value,
                        organization=None,
                    )
                    .first()
                    .limit,
                    "rows": ResourceLimits.objects.filter(
                        subscription_tier=tier,
                        resource_type__name=ResourceTypeChoices.ROWS.value,
                        organization=None,
                    )
                    .first()
                    .limit,
                    "users": ResourceLimits.objects.filter(
                        subscription_tier=tier,
                        resource_type__name=ResourceTypeChoices.USERS.value,
                        organization=None,
                    )
                    .first()
                    .limit,
                    "observe": ResourceLimits.objects.filter(
                        subscription_tier=tier,
                        resource_type__name=ResourceTypeChoices.OBSERVE.value,
                        organization=None,
                    )
                    .first()
                    .limit,
                    "knowledge_base": ResourceLimits.objects.filter(
                        subscription_tier=tier,
                        resource_type__name=ResourceTypeChoices.KNOWLEDGE_BASE.value,
                        organization=None,
                    )
                    .first()
                    .limit,
                    "prototypes": ResourceLimits.objects.filter(
                        subscription_tier=tier,
                        resource_type__name=ResourceTypeChoices.PROTOTYPES.value,
                        organization=None,
                    )
                    .first()
                    .limit,
                },
                # Rate Limits for different API calls
                "rate_limits": {
                    "dataset_evaluation": {
                        "minute": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.DATASET_EVALUATION.value,
                            organization=None,
                        )
                        .first()
                        .minute_limit,
                        "hour": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.DATASET_EVALUATION.value,
                            organization=None,
                        )
                        .first()
                        .hour_limit,
                        "day": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.DATASET_EVALUATION.value,
                            organization=None,
                        )
                        .first()
                        .day_limit,
                        "month": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.DATASET_EVALUATION.value,
                            organization=None,
                        )
                        .first()
                        .month_limit,
                    },
                    "dataset_protect": {
                        "minute": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.DATASET_PROTECT.value,
                            organization=None,
                        )
                        .first()
                        .minute_limit,
                        "hour": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.DATASET_PROTECT.value,
                            organization=None,
                        )
                        .first()
                        .hour_limit,
                        "day": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.DATASET_PROTECT.value,
                            organization=None,
                        )
                        .first()
                        .day_limit,
                        "month": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.DATASET_PROTECT.value,
                            organization=None,
                        )
                        .first()
                        .month_limit,
                    },
                    "prompt_bench": {
                        "minute": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.PROMPT_BENCH.value,
                            organization=None,
                        )
                        .first()
                        .minute_limit,
                        "hour": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.PROMPT_BENCH.value,
                            organization=None,
                        )
                        .first()
                        .hour_limit,
                        "day": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.PROMPT_BENCH.value,
                            organization=None,
                        )
                        .first()
                        .day_limit,
                        "month": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.PROMPT_BENCH.value,
                            organization=None,
                        )
                        .first()
                        .month_limit,
                    },
                    "auto_annotation": {
                        "minute": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.AUTO_ANNOTATION.value,
                            organization=None,
                        )
                        .first()
                        .minute_limit,
                        "hour": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.AUTO_ANNOTATION.value,
                            organization=None,
                        )
                        .first()
                        .hour_limit,
                        "day": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.AUTO_ANNOTATION.value,
                            organization=None,
                        )
                        .first()
                        .day_limit,
                        "month": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.AUTO_ANNOTATION.value,
                            organization=None,
                        )
                        .first()
                        .month_limit,
                    },
                    "synthetic_data_generation": {
                        "minute": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.SYNTHETIC_DATA_GENERATION.value,
                            organization=None,
                        )
                        .first()
                        .minute_limit,
                        "hour": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.SYNTHETIC_DATA_GENERATION.value,
                            organization=None,
                        )
                        .first()
                        .hour_limit,
                        "day": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.SYNTHETIC_DATA_GENERATION.value,
                            organization=None,
                        )
                        .first()
                        .day_limit,
                        "month": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.SYNTHETIC_DATA_GENERATION.value,
                            organization=None,
                        )
                        .first()
                        .month_limit,
                    },
                    "error_localizer": {
                        "minute": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.ERROR_LOCALIZER.value,
                            organization=None,
                        )
                        .first()
                        .minute_limit,
                        "hour": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.ERROR_LOCALIZER.value,
                            organization=None,
                        )
                        .first()
                        .hour_limit,
                        "day": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.ERROR_LOCALIZER.value,
                            organization=None,
                        )
                        .first()
                        .day_limit,
                        "month": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.ERROR_LOCALIZER.value,
                            organization=None,
                        )
                        .first()
                        .month_limit,
                    },
                    "dataset_optimization": {
                        "minute": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.DATASET_OPTIMIZATION.value,
                            organization=None,
                        )
                        .first()
                        .minute_limit,
                        "hour": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.DATASET_OPTIMIZATION.value,
                            organization=None,
                        )
                        .first()
                        .hour_limit,
                        "day": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.DATASET_OPTIMIZATION.value,
                            organization=None,
                        )
                        .first()
                        .day_limit,
                        "month": RateLimit.objects.filter(
                            subscription_tier=tier,
                            api_call_type__name=APICallTypeChoices.DATASET_OPTIMIZATION.value,
                            organization=None,
                        )
                        .first()
                        .month_limit,
                    },
                },
            }
            plan_info.update({"features": features[tier.name]})
            plans[tier.name] = plan_info

        return {"status": "success", "data": plans}

    except Exception as e:
        traceback.print_exc()
        return {"status": "error", "message": str(e)}


def fetch_pricing_details_for_api_call_type(
    api_call_type: APICallType, organization: Organization | None = None
) -> Pricing | None:
    try:
        if not api_call_type:
            return None

        organization_subscription = OrganizationSubscription.objects.filter(
            organization=organization, deleted=False
        ).first()

        if (
            organization_subscription.subscription_tier.name
            == SubscriptionTierChoices.CUSTOM.value
        ):
            pricing_obj = Pricing.objects.filter(
                api_call_type=api_call_type, organization=organization
            ).first()
            if not pricing_obj:
                pricing_obj = Pricing.objects.filter(
                    api_call_type=api_call_type, organization=None
                ).first()
        else:
            pricing_obj = Pricing.objects.filter(
                api_call_type=api_call_type, organization=None
            ).first()

        return pricing_obj

    except Exception:
        logger.exception(
            f"Error fetching pricing details for api call type: {api_call_type}"
        )
        return None
