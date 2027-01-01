"""POST /tracer/why/rescore/: score a change explanation's eval rows again
with the version before its change and the version after it.

Asked without ``confirmed_rows`` it starts nothing and spends nothing: it
answers 409 ``confirm_required`` with the estimate (the rows on each side,
the answers, the credits and the minutes). Asked again with the estimate's
row count, and ``confirm`` when the estimate says it needs one, it starts one
Instant eval run over the sample and answers 201 with the re-score as the
explanation's detail reads it (``rescore``).

Only an explanation whose verdict is its own eval's change can be re-scored:
the change names the versions. It needs the Insights and Instant eval
entitlements and the explainer switch, as Why re-score starts an Instant eval
run, and a signed-in session. It writes and spends credits, so Viewers get the
workspace write check's 403.
"""

from __future__ import annotations

import structlog
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.authentication import is_browser_session
from agentcc.permissions import RefusesSupportWritesMixin
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.serializer_fields import StringOrObjectField
from tracer.models.why import COMPLETED, FAILED, RUNNING
from tracer.services.why import explain, rescore, rescore_results
from tracer.views._license import InsightsLicenseRequired
from tracer.views.why import (
    ERROR_RESPONSES,
    SESSION_ONLY,
    _project,
    _require_instant_eval,
    _scoped_explanations,
    _take,
    why_gated,
)

logger = structlog.get_logger(__name__)

# Starts, and estimates, one organization may ask for in an hour; each reads
# ClickHouse to sample the rows.
RESCORES_PER_HOUR = 10
QUOTES_PER_HOUR = 60
CONFIRM_REQUIRED = "confirm_required"
NOT_AN_EVAL_CHANGE = "Only a change in the eval itself can be re-scored."
TOO_MANY = "Too many re-scores this hour. Try again later."
BUSY = "Too many Instant eval runs are in progress. Try again when one ends."
NO_CREDITS = "Not enough credits for this re-score."


class WhyRescoreRequestSerializer(serializers.Serializer):
    explanation_id = serializers.UUIDField()
    # The estimate's total rows, once it was shown; without it nothing starts.
    confirmed_rows = serializers.IntegerField(min_value=1, required=False)
    # Required as well when the estimate says it needs a confirmation.
    confirm = serializers.BooleanField(required=False, default=False)


class WhyRescoreQuoteSerializer(serializers.Serializer):
    unit = serializers.CharField()
    rows = serializers.DictField(child=serializers.IntegerField())
    answers = serializers.IntegerField()
    credits_per_answer = serializers.FloatField(allow_null=True)
    credits = serializers.FloatField(allow_null=True)
    minutes = serializers.IntegerField()
    allowed = serializers.BooleanField()
    needs_confirm = serializers.BooleanField()


class WhyRescoreConfirmSerializer(serializers.Serializer):
    message = serializers.CharField()
    quote = WhyRescoreQuoteSerializer()
    # The versions it would score with, as the page names them.
    old = serializers.CharField()
    new = serializers.CharField()


def _sides(schema: dict) -> dict:
    """A schema with ``schema`` on each side of the onset."""
    return {
        "type": "object",
        "properties": dict.fromkeys(rescore.SIDES, schema),
    }


class WhyRescoreConfirmResultField(StringOrObjectField):
    """409's result: the estimate to confirm (``WhyRescoreConfirmSerializer``)
    with ``confirm_required``, or a refusal's message as text (``not_an_eval``,
    ``busy``, a version or pin the re-score can't use)."""

    class Meta:
        swagger_schema_fields = {
            "x-string-or-object": True,
            "description": "The estimate to confirm, or the refusal's message.",
            "type": "object",
            "properties": {
                "message": {"type": "string"},
                "quote": {
                    "type": "object",
                    "properties": {
                        "unit": {"type": "string"},
                        "rows": _sides({"type": "integer"}),
                        "answers": {"type": "integer"},
                        "credits_per_answer": {"type": "number", "x-nullable": True},
                        "credits": {"type": "number", "x-nullable": True},
                        "minutes": {"type": "integer"},
                        "allowed": {"type": "boolean"},
                        "needs_confirm": {"type": "boolean"},
                    },
                },
                rescore.OLD: {"type": "string"},
                rescore.NEW: {"type": "string"},
            },
        }


class WhyRescoreConfirmResponseSerializer(ApiErrorResponseSerializer):
    result = WhyRescoreConfirmResultField(required=False, allow_null=True)  # type: ignore[assignment]


class WhyRescoreVersionSerializer(serializers.Serializer):
    # "Tone v4", and the version's number (null when it has none). The API
    # field is named label, as Field's own attribute is.
    label = serializers.CharField()  # type: ignore[assignment]
    version = serializers.IntegerField(allow_null=True)


class WhyRescoreSideCountsSerializer(serializers.Serializer):
    """A count on each side of the change's onset."""

    before = serializers.IntegerField()
    after = serializers.IntegerField()


class WhyRescoreWindowSerializer(serializers.Serializer):
    start = serializers.CharField(allow_null=True)
    end = serializers.CharField(allow_null=True)


class WhyRescoreWindowsSerializer(serializers.Serializer):
    before = WhyRescoreWindowSerializer()
    after = WhyRescoreWindowSerializer()


class WhyRescoreScoreSerializer(serializers.Serializer):
    # Each version's mean over the rows both answered (null before any did),
    # and how many rows that is.
    old = serializers.FloatField(allow_null=True)
    new = serializers.FloatField(allow_null=True)
    n = serializers.IntegerField()


class WhyRescoreScoresSerializer(serializers.Serializer):
    before = WhyRescoreScoreSerializer()
    after = WhyRescoreScoreSerializer()


class WhyRescoreDaySerializer(WhyRescoreScoreSerializer):
    # The UTC day, ISO 8601.
    t = serializers.CharField()


class WhyRescoreSplitSerializer(serializers.Serializer):
    # The reported change in two parts that add up to it: the eval's own and
    # the rows'.
    eval = serializers.FloatField()
    rows = serializers.FloatField()
    reported = serializers.FloatField()

    class Meta:
        # Null until both versions scored the rows on both sides; a nested
        # serializer's reference can't say so itself.
        swagger_schema_fields = {"x-nullable": True}


class WhyRescoreFlipsSerializer(serializers.Serializer):
    """``rescore_results._flips``: rows the new version scored worse,
    better or the same as the old one, on the same rows."""

    worse = serializers.IntegerField()
    better = serializers.IntegerField()
    same = serializers.IntegerField()
    matched_on = serializers.CharField()


class WhyRescoreOddsSerializer(serializers.Serializer):
    """``rescore_results.sign_odds``: the sign test on the flips."""

    p = serializers.FloatField()
    bucket = serializers.CharField()
    range = serializers.FloatField()


class WhyRescoreExampleSerializer(serializers.Serializer):
    """``rescore_results._example``: one trace the old version passed and
    the new one failed."""

    trace_id = serializers.CharField()
    side = serializers.ChoiceField(choices=list(rescore.SIDES))


class WhyRescoreStateSerializer(serializers.Serializer):
    """``rescore_results.read``: the re-score's state and what it found so
    far."""

    id = serializers.CharField()
    status = serializers.ChoiceField(choices=[RUNNING, COMPLETED, FAILED])
    # Why it failed; empty otherwise.
    error = serializers.CharField(allow_blank=True)
    unit = serializers.CharField()
    old = WhyRescoreVersionSerializer()
    new = WhyRescoreVersionSerializer()
    rows = WhyRescoreSideCountsSerializer()
    answered = serializers.IntegerField()
    windows = WhyRescoreWindowsSerializer()
    scores = WhyRescoreScoresSerializer()
    days = WhyRescoreDaySerializer(many=True)
    # Null until both versions scored the rows on both sides.
    split = WhyRescoreSplitSerializer(allow_null=True)
    # Null until rows are scored by both versions.
    flips = WhyRescoreFlipsSerializer(allow_null=True)
    odds = WhyRescoreOddsSerializer(allow_null=True)
    # Null for a score, for rows that are not traces, or with no trace the
    # new version failed and the old one passed.
    example = WhyRescoreExampleSerializer(allow_null=True)


class WhyRescoreResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = WhyRescoreStateSerializer()


def _label(plan_found: rescore.Plan, version) -> str:
    config = plan_found.config
    name = config.name or config.eval_template.name or rescore_results.UNNAMED
    return f"{name} v{version.version_number}"


class WhyRescoreView(RefusesSupportWritesMixin, InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def _refused(self, status_code, message, code):
        return self._gm.custom_error_response(status_code, message, code=code)

    @why_gated
    @validated_request(
        request_serializer=WhyRescoreRequestSerializer,
        responses={
            201: WhyRescoreResponseSerializer,
            409: WhyRescoreConfirmResponseSerializer,
            402: ApiErrorResponseSerializer,
            429: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    @primary_required
    def post(self, request):
        """Estimate a re-score (409 ``confirm_required`` with the quote), or
        start it once the quote's rows are confirmed (201). Signed-in
        sessions only."""
        if not is_browser_session(request):
            return self._gm.forbidden_response(SESSION_ONLY)
        data = request.validated_data
        explanation = (
            _scoped_explanations(request)
            .filter(id=data["explanation_id"])
            .select_related("organization", "project")
            .first()
        )
        if explanation is None or _project(request, explanation.project_id) is None:
            return self._gm.not_found("Explanation not found")
        _require_instant_eval(explanation.project)
        result = explanation.result or {}
        if result.get("family") != explain.MEASUREMENT:
            return self._refused(
                status.HTTP_409_CONFLICT, NOT_AN_EVAL_CHANGE, rescore.NOT_AN_EVAL
            )
        confirmed = data.get("confirmed_rows")
        if confirmed is None:
            bucket, limit = "why-rescore-quote", QUOTES_PER_HOUR
        else:
            bucket, limit = "why-rescore", RESCORES_PER_HOUR
        if not _take(f"{bucket}:{explanation.organization_id}", limit):
            return self._refused(
                status.HTTP_429_TOO_MANY_REQUESTS, TOO_MANY, "rate_limited"
            )
        try:
            rescore.check_startable(explanation)
            old, new = rescore.versions_for(explanation)
            found = rescore.plan(explanation, old, new)
            if confirmed is None:
                return self._confirm(found, rescore.quote_for(found))
            started = rescore.start(
                explanation,
                old,
                new,
                confirmed_rows=confirmed,
                confirm=data.get("confirm") is True,
                user=request.user,
            )
        except rescore.ConfirmRequired as needed:
            return self._confirm(found, needed.quote)
        except rescore.Refused as refused:
            return self._refused(status.HTTP_409_CONFLICT, str(refused), refused.code)
        except rescore.CreditsRefused as refused:
            return self._gm.usage_limit_response(refused.check)
        except rescore.Busy:
            return self._refused(status.HTTP_409_CONFLICT, BUSY, "busy")
        logger.info(
            "why_rescore_started",
            explanation_id=str(explanation.id),
            rescore_id=str(started.id),
        )
        output = str((explanation.request.get("metric") or {}).get("output") or "")
        return self._gm.success_response(
            rescore_results.read(started, output.upper()),
            status=status.HTTP_201_CREATED,
        )

    def _confirm(self, found: rescore.Plan, quote: dict):
        body = WhyRescoreConfirmSerializer(
            {
                "message": "Confirm the estimate to start the re-score.",
                "quote": quote,
                rescore.OLD: _label(found, found.old),
                rescore.NEW: _label(found, found.new),
            }
        ).data
        return self._gm.custom_error_response(
            status.HTTP_409_CONFLICT, dict(body), code=CONFIRM_REQUIRED
        )
