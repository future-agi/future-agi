"""
Topics setup: a preview on a sample of sessions before Topics is turned on.

POST   /tracer/topics/setup/preview/           start a preview
GET    /tracer/topics/setup/preview/<id>/      its status and what it found

A preview reads up to 500 sessions of the scope in a Temporal workflow and
keeps what it found for a day (``tracer.services.topics.setup_preview``). It
leaves the project's Topics settings as they are: Topics stays off.

The setup page starts a preview when it opens. A preview of the same
project, scope and unit that is running or done from the last six hours is
returned again instead, with no workflow, no spend and no place taken in the
hourly bound.

Every view needs the topics entitlement and answers 404 while Topics is off
for the caller's organization. Starting a preview needs a place in the
organization's hourly bound (shared with the grouping preview) and write
access to the workspace. A sample read with the model, as the saved settings
say, also needs the model gate and credit checks, and is charged like any
session Topics reads; a Basic preview (no config yet, or ``basic_only``) uses
local embeddings only and skips model and credit gates.
"""

from typing import cast

import structlog
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.topics import TopicConfig
from tracer.serializers.topics import (
    TopicSetupPreviewRequestSerializer,
    TopicSetupPreviewStartedResponseSerializer,
)
from tracer.serializers.topics_setup import TopicSetupPreviewV2ResponseSerializer
from tracer.services.topics import setup_preview
from tracer.services.topics.gate import topics_gated
from tracer.views._license import TopicsLicenseRequired
from tracer.views.topics._common import (
    ERROR_RESPONSES,
    credits_refused,
    model_gate,
    rate_limited,
    request_organization,
    sample_refused,
    scoped_project,
    within_hourly_bound,
)

logger = structlog.get_logger(__name__)

PREVIEWS_PER_HOUR = 10
# Shared by the setup preview and the grouping preview (CONTRACT §2.5).
PREVIEW_BOUND = "setup_preview"
# What every preview's credit check is priced as, in session reads. Read without
# a model, the sample is not charged; read with one, all of it is checked too
# (``sample_refused``).
BASIC_CREDIT_SAMPLE = 3
START_FAILED = "The preview couldn't be started. Try again shortly."


def _start(input) -> None:
    from tfc.temporal.topics.client import start_setup_preview

    start_setup_preview(input)


class TopicSetupPreviewView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        request_serializer=TopicSetupPreviewRequestSerializer,
        responses={
            200: TopicSetupPreviewStartedResponseSerializer,
            429: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def post(self, request):
        """Find topics on a sample of a project's sessions, with its lenses,
        before Topics is turned on. Returns the preview's id; read it back
        until it is done."""
        from tfc.temporal.topics.types import TopicSetupInput
        from tracer.services.filter_principal_context import (
            bind_request_my_annotations_principal,
        )
        from tracer.services.topics.sweep import read_scope

        data = request.validated_data
        organization = request_organization(request)
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        config = TopicConfig.objects.filter(project=project).first()
        # The saved environment joins the scope, so the key, the counts and
        # the sample all read only its units.
        scope = read_scope(config, data.get("scope_filters"))
        # The workflow reads without a request, so "my annotations" filters
        # are bound to the asking user now.
        scope = bind_request_my_annotations_principal(request, scope)
        unit = setup_preview.unit_for(project)
        # A sample read another way (another model, or redacted) is another
        # preview; without a model every setting reads the same.
        by_model = config is not None and not config.basic_only
        # by_model: there is a config.
        reading = [config.reading_model, config.redact_pii] if by_model else None  # type: ignore[union-attr]
        key = setup_preview.scope_key(scope, unit, reading)
        reused = setup_preview.recent(project.id, key)
        if reused:
            return self._gm.success_response({"preview_id": reused})
        if by_model:
            denied = model_gate(self._gm, organization)
            if denied:
                return denied
        # A reading that can never reach a model here fails at once, saying
        # why, rather than after a sample read and a retry; it spends none of
        # the hour's previews.
        no_model = setup_preview.models_refused(config)
        if not no_model and not within_hourly_bound(
            PREVIEW_BOUND, organization.id, PREVIEWS_PER_HOUR
        ):
            return rate_limited(
                self._gm, "Too many previews this hour. Try again later."
            )
        refused = None
        if by_model and not no_model:
            refused = credits_refused(
                self._gm, organization, project, sample_size=BASIC_CREDIT_SAMPLE
            )
            if not refused:
                # The whole sample is charged (``run_preview``), not a few sessions.
                refused = sample_refused(
                    self._gm, organization, project, data["sample_size"]
                )
        if refused:
            return refused
        try:
            preview_id = setup_preview.start(
                organization_id=organization.id,
                project_id=project.id,
                unit=unit,
                scope_filters=scope,
                kind=setup_preview.SETUP,
                recent_key=None if no_model else key,
                environment=config.environment if config else "",
            )
        except Exception:
            logger.exception("topics_setup_preview_not_recorded")
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE, START_FAILED
            )
        if no_model:
            setup_preview.fail(preview_id, setup_preview.NO_MODEL_CODE)
            return self._gm.success_response({"preview_id": preview_id})
        try:
            _start(
                TopicSetupInput(
                    preview_id=preview_id,
                    organization_id=str(organization.id),
                    project_id=str(project.id),
                    scope_filters=scope,
                    sample_size=data["sample_size"],
                )
            )
        except Exception:
            logger.exception("topics_setup_preview_start_failed")
            setup_preview.fail(preview_id, setup_preview.FAILED_CODE)
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE, START_FAILED
            )
        return self._gm.success_response({"preview_id": preview_id})


class TopicSetupPreviewDetailView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        responses={200: TopicSetupPreviewV2ResponseSerializer, **ERROR_RESPONSES}
    )
    def get(self, request, preview_id):
        """A preview's status and, once done, the topics found per lens with
        how many sessions a month the scope holds, the units per day over the
        last 30 days, the first thing Topics would flag and what sorting
        would cost. Previews are kept for a day."""
        entry = setup_preview.get(preview_id)
        organization = request_organization(request)
        if (
            entry is None
            or organization is None
            or entry.get("organization_id") != str(organization.id)
            or scoped_project(request, entry.get("project_id")) is None
        ):
            return self._gm.not_found("Preview not found")
        entry = setup_preview.ensure_daily(preview_id) or entry
        # The preview keeps str(project.id), checked by scoped_project above.
        project_id = cast(str, entry.get("project_id"))
        config = TopicConfig.objects.filter(project_id=project_id).first()
        return self._gm.success_response(
            setup_preview.shown_v2(
                entry,
                organization=organization,
                reading_model=(getattr(config, "reading_model", None) or "fast"),
                coverage_rate=config.coverage_rate if config else 1.0,
            )
        )
