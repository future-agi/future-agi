"""
Quick Analysis — lightweight single-shot LLM endpoint for Imagine views.

Used by dynamicAnalysis widgets to re-generate trace analysis
when a saved view is opened on a new trace. No agent loop,
no tool calls — just prompt + context → text response.
"""

import asyncio
import math
from contextlib import aclosing

import structlog
from drf_yasg.utils import swagger_auto_schema
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from ee.falcon_ai.llm_client import EmptyStreamError, FalconLLMClient
from ee.falcon_ai.serializers_contracts import (
    FalconErrorResponseSerializer,
    QuickAnalysisResponseSerializer,
)
from ee.licensing.activation_client import ManagedServiceError
from ee.usage.exceptions import UsageLimitExceeded
from ee.usage.schemas.event_types import BillingEventType
from ee.usage.services.metering import check_usage
from tfc.ee_gating import EEFeature, check_ee_feature
from tfc.utils.api_serializers import StrictInputSerializer
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)
_gm = GeneralMethods()

# Fixed public messages. Upstream detail, such as the gateway address, stays
# in the server log.
ANALYSIS_FAILED_MESSAGE = "Analysis could not be completed. Please retry."
ANALYSIS_RATE_LIMITED_MESSAGE = "Too many analysis requests. Please retry shortly."


class QuickAnalysisSerializer(StrictInputSerializer):
    prompt = serializers.CharField(max_length=8000)


async def _run_analysis(prompt):
    """Run a single-shot LLM completion and collect the streamed response.

    The LLM client yields OpenAI-format chunks:
    {"choices": [{"delta": {"content": "..."}, "finish_reason": None}]}
    """
    client = FalconLLMClient()
    messages = [{"role": "user", "content": prompt}]

    content = ""
    # Bound the operation inside its event loop, including trailing metadata.
    # A Future.result timeout alone still waits for the executor on exit.
    async with asyncio.timeout(45):
        async with aclosing(client.stream_completion(messages, tools=None)) as stream:
            async for chunk in stream:
                choices = chunk.get("choices", [])
                if not choices:
                    continue
                delta = choices[0].get("delta", {})
                text = delta.get("content", "")
                if text:
                    content += text
                # finish_reason ends the choice, not the transport. Drain usage
                # and gateway metadata through [DONE] before closing the loop.

    # A drained stream with no text (only [DONE], usage metadata or whitespace)
    # is a provider failure, not an empty analysis.
    if not content.strip():
        raise EmptyStreamError("LLM upstream returned no analysis text")
    return content


class QuickAnalysisView(APIView):
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        request_body=QuickAnalysisSerializer,
        responses={
            200: QuickAnalysisResponseSerializer,
            429: FalconErrorResponseSerializer,
            502: FalconErrorResponseSerializer,
            504: FalconErrorResponseSerializer,
        },
    )
    def post(self, request):
        serializer = QuickAnalysisSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        prompt = serializer.validated_data["prompt"]

        organization = getattr(request, "organization", None)
        if not organization:
            return _gm.forbidden_response("No organization context")
        org_id = str(organization.id)

        # The organization's plan and credit are checked before any model
        # call, as the chat socket and the Imagine analysis activity do. Both
        # checks sit outside the provider error handling below, so a denial
        # keeps its 402 instead of turning into a 502.
        check_ee_feature(EEFeature.FALCON_AI, org_id=org_id)
        usage_check = check_usage(org_id, BillingEventType.FALCON_AI_CHAT)
        if not usage_check.allowed:
            return UsageLimitExceeded(usage_check).response(_gm)

        try:
            import concurrent.futures

            with concurrent.futures.ThreadPoolExecutor() as pool:
                content = pool.submit(asyncio.run, _run_analysis(prompt)).result()

            return Response({"status": True, "result": content})

        except concurrent.futures.TimeoutError:
            logger.error("quick_analysis_timeout")
            return _gm.custom_error_response(
                status.HTTP_504_GATEWAY_TIMEOUT,
                "Analysis timed out. Please retry.",
            )
        except Exception as e:
            error_msg = str(e)
            upstream = getattr(e, "response", None)
            logger.error(
                "quick_analysis_error",
                error=error_msg[:500],
                error_type=type(e).__name__,
                error_code=getattr(e, "code", None),
                upstream_status=getattr(upstream, "status_code", None),
            )
            managed_limit = None
            if isinstance(e, ManagedServiceError) and e.code == "RATE_LIMITED":
                managed_limit = e
            is_rate_limit = (
                managed_limit is not None
                or "Too many" in error_msg
                or "ServiceUnavailable" in error_msg
            )
            if not is_rate_limit:
                return _gm.custom_error_response(
                    status.HTTP_502_BAD_GATEWAY,
                    ANALYSIS_FAILED_MESSAGE,
                )
            response = _gm.custom_error_response(
                status.HTTP_429_TOO_MANY_REQUESTS,
                ANALYSIS_RATE_LIMITED_MESSAGE,
            )
            if managed_limit is not None and managed_limit.retry_after is not None:
                # Retry-After takes whole delta-seconds; never round a wait down.
                response["Retry-After"] = str(math.ceil(managed_limit.retry_after))
            return response
