"""
Turning Topics on and off for a project, and previewing a new grouping.

POST   /tracer/topics/setup/enable/            turn Topics on (E05)
POST   /tracer/topics/setup/disable/           turn it off (E06)
POST   /tracer/topics/lenses/preview-groups/   the groups a new grouping makes (E32)

Turning Topics on finds the first topics, then sorts the last 30 days in a
Temporal workflow (``tfc.temporal.topics.enable``); the project reads
``backfilling`` until it is done, then ``live``. Asking again while it runs,
or once it is live, changes nothing. A model the organization may not use
does not stop it: units are then read without one (CONTRACT C3). A project
whose AI credits are used up is refused with a 402.

Turning Topics off stops new sorting and keeps what was sorted.

Previewing a grouping reads a sample of 500 units with the model and keeps
what it found as a setup preview of kind ``lens`` (read it back through GET
setup/preview/<id>/). It works before Topics is on, and shares the setup
preview's hourly bound. A grouping split by an attribute (``attribute``)
groups the newest units Topics read by their stored value instead, with no
model, and is done at once.

Every view needs the topics entitlement, answers 404 while Topics is off for
the caller's organization, reads only projects in the caller's organization
and workspace, and needs write access to the workspace (Viewers get 403).
"""

import inspect
from collections.abc import Callable
from datetime import timedelta

import structlog
from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.project import Project
from tracer.models.topics import TopicConfig, TopicConfigStatus
from tracer.serializers.topics import TopicSetupPreviewStartedResponseSerializer
from tracer.serializers.topics_setup import (
    TopicLensGroupsPreviewRequestSerializer,
    TopicSetupDisableRequestSerializer,
    TopicSetupDisableResponseSerializer,
    TopicSetupEnableRequestSerializer,
    TopicSetupEnableResponseSerializer,
)
from tracer.services.topics import setup_preview
from tracer.services.topics.enable_state import settle_stalled_start
from tracer.services.topics.gate import topics_gated
from tracer.views._license import TopicsLicenseRequired
from tracer.views.topics._common import (
    ERROR_RESPONSES,
    credits_refused,
    model_gate,
    rate_limited,
    request_organization,
    scoped_project,
    within_hourly_bound,
)
from tracer.views.topics.config import _coverage, _has_field, _start_over
from tracer.views.topics.setup import PREVIEW_BOUND, PREVIEWS_PER_HOUR

logger = structlog.get_logger(__name__)

CREDITS_EXHAUSTED = "credits_exhausted"
# AI-assisted reading on models this install can never reach.
NO_MODEL = "no_model"
BASIC_INSTEAD = "Pick Basic reading to turn Topics on now."
NOT_TURNED_ON = "Topics couldn't be turned on. Try again shortly."


def _models_refused(config: TopicConfig) -> str | None:
    """Why AI-assisted reading can't start on this install, known without
    asking Future AGI's managed service (its managed models with no license
    key), with the way on; None for Basic reading, the deployment's own
    models, or without ee. A refusal the service gives later is kept on the
    config when the start fails (``paused_reason``)."""
    if config.basic_only or getattr(config, "reading_mode", "") != "model":
        return None
    try:
        from ee.agenthub.insights.llm import setup_refusal
    except ImportError:
        return None
    refused = setup_refusal()
    return f"{refused} {BASIC_INSTEAD}" if refused is not None else None


PREVIEW_NOT_STARTED = "The preview couldn't be started. Try again shortly."
# The days an attribute grouping's preview reads (a grouping sorts 30).
ATTRIBUTE_DAYS = 30


def enable_workflow_id(project_id) -> str:
    return f"topics-enable-{project_id}"


def settled(started):
    """A starter's result; one written as a coroutine is awaited here, so a
    workflow is never left unstarted behind a 200."""
    if not inspect.isawaitable(started):
        return started
    from asgiref.sync import async_to_sync

    async def wait():
        return await started

    return async_to_sync(wait)()


def _start_enable(project_id: str, organization_id: str, preview_id) -> str:
    from tfc.temporal.topics.starters import start_enable

    workflow_id: str = settled(start_enable(project_id, organization_id, preview_id))
    return workflow_id


def _stop_project(project_id: str) -> None:
    from tfc.temporal.topics.starters import stop_project

    # settled() also awaits a starter written as a coroutine.
    stop: Callable[[str], object] = stop_project
    settled(stop(project_id))


def _start_lens_groups_preview(input) -> str:
    from tfc.temporal.topics.enable import start_lens_groups_preview

    return start_lens_groups_preview(input)


def _cap_reached(organization, project) -> bool | None:
    try:
        from ee.agenthub.topics import billing
    except ImportError:
        return False
    try:
        return bool(billing.cap_reached(organization, project))
    except Exception as exc:
        logger.exception("topics_enable_cap_unread", project_id=str(project.id))
        _CREDIT_CHECK_UNAVAILABLE: tuple[type[BaseException], ...] = ()
        try:
            from ee.agenthub.insights.billing import (
                CreditCheckUnavailable as _CreditCheckUnavailable,
            )
        except ImportError:
            pass
        else:
            _CREDIT_CHECK_UNAVAILABLE = (_CreditCheckUnavailable,)
        if isinstance(exc, _CREDIT_CHECK_UNAVAILABLE):
            return None
        return True


def _advance_watermark(config: TopicConfig, now) -> None:
    """Units that end after ``now`` are the sweep's; the ones before are the
    enable workflow's, so no unit is read twice."""
    try:
        from tracer.services.topics.sweep import advance_watermark
    except ImportError:
        pass
    else:
        advance_watermark(config, now)
    config.last_swept_at = now


def _preview_month(preview_id, project) -> int:
    """Units a month the setup preview counted for this project, else 0."""
    if not preview_id:
        return 0
    entry = setup_preview.get(preview_id)
    if not entry or entry.get("project_id") != str(project.id):
        return 0
    return int(entry.get("sessions_per_month") or 0)


def _progress(config: TopicConfig) -> dict:
    progress = config.backfill_progress or {}
    total = progress.get("total")
    return {
        "done": int(progress.get("done") or 0),
        "total": int(total) if total is not None else None,
    }


class TopicSetupEnableView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        request_serializer=TopicSetupEnableRequestSerializer,
        responses={
            200: TopicSetupEnableResponseSerializer,
            503: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def post(self, request):
        """Turn Topics on for a project: find its first topics, then sort the
        last 30 days, this week first. Asking again while it runs or once it
        is live returns where it is and starts nothing."""
        data = request.validated_data
        organization = request_organization(request)
        scoped = scoped_project(request, data["project_id"])
        if scoped is None:
            return self._gm.not_found("Project not found")
        preview_id = str(data["preview_id"]) if data.get("preview_id") else None
        if preview_id:
            # A preview of another project, or one that expired, says nothing.
            entry = setup_preview.get(preview_id)
            if not entry or entry.get("project_id") != str(scoped.id):
                preview_id = None
        # A first sort whose workflow ended without marking it live or off
        # would answer "backfilling" below forever: it is recorded as the
        # failed start it is, and this request starts it again. Asked
        # outside the lock: it may wait on Temporal.
        stalled = TopicConfig._base_manager.filter(
            project_id=scoped.id, deleted=False
        ).first()
        if stalled is not None:
            settle_stalled_start(stalled)
        if preview_id and entry and not setup_preview.same_environment(entry, stalled):
            # Read in another environment: neither its month nor its sample
            # is this project's scope now.
            preview_id = None
        # These may ask ClickHouse, the cache or billing: outside the lock
        # too, which a delete and a trace's arrival wait for.
        unit = setup_preview.default_unit(scoped) if stalled is None else None
        is_live = stalled is not None and stalled.status == TopicConfigStatus.LIVE
        covered = _coverage(scoped) if is_live else {}
        month = min(
            _preview_month(preview_id, scoped), setup_preview.BACKFILL_MAX_UNITS
        )
        # Billing can read the project's ledger and Redis, so ask before the
        # project lock.  Deletes and trace arrivals use that lock too, and
        # should never wait behind a network-bound credit check.  A project
        # already backfilling or live returns its current state below, so it
        # needs no cap check for this idempotent request.
        capped: bool | None = False
        if (
            stalled is not None
            and stalled.status
            not in (TopicConfigStatus.BACKFILLING, TopicConfigStatus.LIVE)
            and not stalled.basic_only
        ):
            capped = _cap_reached(organization, scoped)
            if capped is None:
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Billing and credit checks are temporarily unavailable. Try again shortly.",
                    code="credit_check_unavailable",
                )
            if capped:
                return self._gm.custom_error_response(
                    status.HTTP_402_PAYMENT_REQUIRED,
                    "The available AI credits for this project are exhausted.",
                    code=CREDITS_EXHAUSTED,
                )
        now = timezone.now()
        with transaction.atomic():
            project = (
                Project._base_manager.select_for_update(no_key=True)
                .filter(id=scoped.id, deleted=False)
                .first()
            )
            if project is None:
                return self._gm.not_found("Project not found")
            config = (
                TopicConfig._base_manager.select_for_update()
                .filter(project=project)
                .first()
            )
            if config is None:
                config = TopicConfig(
                    project=project,
                    created_by=request.user,
                    basic_only=True,
                    reading_mode="basic",
                )
                if unit and _has_field("unit"):
                    config.unit = unit
                config.save()
            elif config.deleted:
                _start_over(config, request.user)
                if unit and _has_field("unit"):
                    config.unit = unit
                config.save()
            if config.status == TopicConfigStatus.LIVE:
                sorted_ = covered.get("sessions_sorted") or 0
                return self._gm.success_response(
                    {
                        "status": TopicConfigStatus.LIVE,
                        "progress": {"done": sorted_, "total": sorted_},
                        "workflow_id": "",
                    }
                )
            if config.status == TopicConfigStatus.BACKFILLING:
                return self._gm.success_response(
                    {
                        "status": TopicConfigStatus.BACKFILLING,
                        "progress": _progress(config),
                        "workflow_id": enable_workflow_id(project.id),
                    }
                )
            refused = _models_refused(config)
            if refused is not None:
                return self._gm.custom_error_response(
                    status.HTTP_409_CONFLICT, refused, code=NO_MODEL
                )
            total = round(month * float(config.coverage_rate or 0))
            config.enabled = True
            config.status = TopicConfigStatus.BACKFILLING
            config.backfill_progress = config.new_progress(
                done=0, total=total, started_at=now.isoformat()
            )
            fields = ["enabled", "status", "backfill_progress", "updated_at"]
            if _has_field("paused_reason"):
                config.paused_reason = ""
                fields.append("paused_reason")
            _advance_watermark(config, now)
            fields.append("last_swept_at")
            config.save(update_fields=fields)
        try:
            workflow_id = _start_enable(
                str(project.id), str(organization.id), preview_id
            )
        except Exception:
            logger.exception("topics_enable_not_started", project_id=str(project.id))
            TopicConfig._base_manager.filter(pk=config.pk).update(
                enabled=False,
                status=TopicConfigStatus.OFF,
                backfill_progress=config.new_progress(),
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE, NOT_TURNED_ON
            )
        return self._gm.success_response(
            {
                "status": TopicConfigStatus.BACKFILLING,
                "progress": {"done": 0, "total": total},
                "workflow_id": workflow_id or enable_workflow_id(project.id),
            }
        )


class TopicSetupDisableView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        request_serializer=TopicSetupDisableRequestSerializer,
        responses={200: TopicSetupDisableResponseSerializer, **ERROR_RESPONSES},
    )
    def post(self, request):
        """Turn Topics off for a project. Sorting stops; the topics and what
        was sorted are kept until retention removes them."""
        data = request.validated_data
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        with transaction.atomic():
            config = (
                TopicConfig._base_manager.select_for_update()
                .filter(project=project, deleted=False)
                .first()
            )
            if config is not None:
                config.enabled = False
                config.status = TopicConfigStatus.OFF
                fields = ["enabled", "status", "updated_at"]
                if _has_field("paused_reason"):
                    config.paused_reason = ""
                    fields.append("paused_reason")
                config.save(update_fields=fields)
        try:
            _stop_project(str(project.id))
        except Exception:
            logger.exception("topics_stop_failed", project_id=str(project.id))
        return self._gm.success_response({"status": TopicConfigStatus.OFF})


class TopicLensGroupsPreviewView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        request_serializer=TopicLensGroupsPreviewRequestSerializer,
        responses={
            200: TopicSetupPreviewStartedResponseSerializer,
            429: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def post(self, request):
        """Find the groups a new grouping would make on a sample of the
        project's units, before it is added. Returns a preview id; read it
        back with GET setup/preview/<id>/, whose topics use the lens id
        "preview"."""
        from tracer.services.filter_principal_context import (
            bind_request_my_annotations_principal,
        )
        from tracer.services.instant_eval_rows import PopulationUnavailable
        from tracer.services.topics.sweep import read_scope

        data = request.validated_data
        organization = request_organization(request)
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        if data.get("attribute"):
            # Split by an attribute's values: no model reads anything.
            return self._attribute_preview(organization, project, data)
        denied = model_gate(self._gm, organization)
        if denied:
            return denied
        config = TopicConfig.objects.filter(project=project).first()
        # A grouping read with a model that can never be reached here fails
        # at once, saying why; it spends none of the hour's previews.
        if setup_preview.models_refused(config):
            return self._no_model_preview(organization, project)
        if not within_hourly_bound(PREVIEW_BOUND, organization.id, PREVIEWS_PER_HOUR):
            return rate_limited(
                self._gm, "Too many previews this hour. Try again later."
            )
        refused = credits_refused(
            self._gm, organization, project, sample_size=data["sample_size"]
        )
        if refused:
            return refused
        try:
            from ee.agenthub.topics import discover
            from tfc.temporal.topics.enable import TopicLensGroupsPreviewInput
        except ImportError:
            return self._gm.custom_error_response(
                status.HTTP_403_FORBIDDEN,
                "Topics is not available in this edition.",
                code="feature_unavailable",
            )
        from tracer.services import instant_eval_rows as rows

        scope = bind_request_my_annotations_principal(request, read_scope(config))
        unit = setup_preview.unit_for(project)
        try:
            month = rows.count_population(
                str(project.id), unit, discover.scope_with_window(scope)
            ).count
        except PopulationUnavailable:
            month = None
        except Exception:
            logger.exception("topics_lens_groups_unread", project_id=str(project.id))
            month = None
        try:
            preview_id = setup_preview.start(
                organization_id=organization.id,
                project_id=project.id,
                unit=unit,
                scope_filters=scope,
                kind=setup_preview.LENS,
                sessions_per_month=month,
                question=data["question"],
            )
        except Exception:
            logger.exception("topics_lens_groups_not_recorded")
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE, PREVIEW_NOT_STARTED
            )
        try:
            _start_lens_groups_preview(
                TopicLensGroupsPreviewInput(
                    preview_id=preview_id,
                    organization_id=str(organization.id),
                    project_id=str(project.id),
                    name=data["name"],
                    question=data["question"],
                    mode=data["mode"],
                    labels=list(data["labels"]),
                    sample_size=data["sample_size"],
                    unit=unit,
                )
            )
        except Exception:
            logger.exception("topics_lens_groups_start_failed")
            setup_preview.fail(preview_id, setup_preview.FAILED_CODE)
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE, PREVIEW_NOT_STARTED
            )
        return self._gm.success_response({"preview_id": preview_id})

    def _attribute_preview(self, organization, project, data):
        """A grouping split by an attribute's values, on the newest units
        Topics read in the last 30 days: one group per value, Other for the
        rest. Read from the stored facts with no model, so it is done at
        once, on Basic and model reading alike. When no unit read holds a
        value, it fails at once ("no_values"): with no group but Other, the
        grouping could not be created (Create answers NO_VALUES)."""
        from tracer.services.topics import lens_attribute

        unit = setup_preview.unit_for(project)
        now = timezone.now()
        try:
            found = lens_attribute.groups(
                project,
                unit=unit,
                key=data["attribute"],
                window=(now - timedelta(days=ATTRIBUTE_DAYS), now),
                label=data["name"],
            )
            preview_id = setup_preview.start(
                organization_id=organization.id,
                project_id=project.id,
                unit=unit,
                kind=setup_preview.LENS,
                question=data["question"],
            )
            valued = any(
                topic["name"] != lens_attribute.OTHER for topic in found["topics"]
            )
            if valued:
                setup_preview.finish(preview_id, found, sessions_per_month=None)
            else:
                setup_preview.fail(preview_id, setup_preview.NO_VALUES_CODE)
        except Exception:
            logger.exception(
                "topics_lens_attribute_preview_failed", project_id=str(project.id)
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE, PREVIEW_NOT_STARTED
            )
        return self._gm.success_response({"preview_id": preview_id})

    def _no_model_preview(self, organization, project):
        """A grouping preview recorded as failed at once ("no_model"), read
        back as any other, so the drawer says why and offers no retry."""
        try:
            preview_id = setup_preview.start(
                organization_id=organization.id,
                project_id=project.id,
                unit=setup_preview.unit_for(project),
                kind=setup_preview.LENS,
            )
        except Exception:
            logger.exception("topics_lens_groups_not_recorded")
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE, PREVIEW_NOT_STARTED
            )
        setup_preview.fail(preview_id, setup_preview.NO_MODEL_CODE)
        return self._gm.success_response({"preview_id": preview_id})
