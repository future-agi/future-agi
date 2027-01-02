"""
A project's own lenses.

POST   /tracer/topics/lenses/            add a lens
POST   /tracer/topics/lenses/preview/    try a lens on a few sessions first

A new lens is sorted over the project's sessions, so adding one needs Topics
live for the project and answers 409 until Topics is turned on. Trying a lens
reads a few sessions with the model and stores nothing; it works before
Topics is on, and its model spend is charged as AI credits.

Every view needs the topics entitlement, answers 404 while Topics is off for
the caller's organization, and reads only projects in the caller's
organization and workspace. Both need write access to the workspace; trying
a lens also needs the model gate and a place in the organization's hourly
bound.
"""

import re
from datetime import timedelta
from typing import cast

import structlog
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.topics import TopicConfig
from tracer.serializers.topics import (
    BUILTIN_LENSES,
    MAX_LENSES,
    TopicLensCreatedResponseSerializer,
    TopicLensPreviewRequestSerializer,
    TopicLensPreviewResponseSerializer,
)
from tracer.serializers.topics_setup import (
    MAP_ONLY_LENS,
    TopicLensCreateV2RequestSerializer,
)
from tracer.services.topics import setup_preview
from tracer.services.topics.gate import topics_gated
from tracer.views._license import TopicsLicenseRequired
from tracer.views.topics._common import (
    ERROR_RESPONSES,
    charge,
    credits_refused,
    lens_ids,
    model_gate,
    rate_limited,
    request_organization,
    scoped_project,
    topics_off,
    within_hourly_bound,
)

logger = structlog.get_logger(__name__)

LENS_PREVIEWS_PER_HOUR = 30
LENS_PREVIEW_BOUND = "lens_preview"
LENS_ID_CHARS = 56
UNREAD = "The sessions couldn't be read right now. Try again shortly."
NOT_STARTED = "The grouping couldn't be started. Try again shortly."
# What the grouping's preview said too (setup_preview's NO_VALUES_CODE).
NO_VALUES = setup_preview.FAILURES[setup_preview.NO_VALUES_CODE]
# Examples read with the model, on a project that can't reach one.
EXAMPLES_NEED_MODEL = (
    "Examples need a model, and this deployment can't reach one. "
    "Preview the grouping to see its groups."
)
PREVIEW_GONE = "This preview has ended. Preview again to see examples."
# Which units a preview's examples page through, kept as long as a preview.
EXAMPLES_KEY = "topics:lens-examples:"
EXAMPLES_KEEP_S = 60 * 60
ESTIMATE_DAYS = 30


def _start_lens_backfill(
    project_id: str, organization_id: str, lens_id: str, restart: bool = False
) -> str:
    """Starts a grouping's sort; ``restart`` ends one still running."""
    from tfc.temporal.topics.starters import start_lens_backfill
    from tracer.views.topics.enable import settled

    started = settled(
        start_lens_backfill(project_id, organization_id, lens_id, restart=restart)
    )
    # settled() hands back the starter's own result, a str.
    return cast(str, started)


def _estimate(project, config: TopicConfig, organization) -> dict:
    """Units a month the new lens sorts (from the facts Topics read in the
    last 30 days, scaled by the coverage) and what that costs."""
    now = timezone.now()
    rate = max(float(config.coverage_rate or 0), 0.01)
    try:
        from tracer.services.topics import store

        read = store.facts(
            project,
            unit=getattr(config, "unit", None) or setup_preview.SESSIONS,
            window=(now - timedelta(days=ESTIMATE_DAYS), now),
        ).count()
    except ImportError:
        read = 0
    sessions_per_month = round(read / rate)
    credits = setup_preview.credits_for(
        min(sessions_per_month, setup_preview.BACKFILL_MAX_UNITS),
        organization,
        getattr(config, "reading_model", None) or "fast",
    )
    return {"sessions_per_month": sessions_per_month, "credits_per_month": credits}


def _forget_lens(project, lens_id: str) -> None:
    """Takes back a lens whose sorting could not be started."""
    with transaction.atomic():
        config = (
            TopicConfig.objects.select_for_update(of=("self",))
            .filter(project=project)
            .first()
        )
        if config is None:
            return
        config.lenses = [
            lens
            for lens in config.lenses or []
            if not (isinstance(lens, dict) and lens.get("id") == lens_id)
        ]
        progress = dict(config.backfill_progress or {})
        lenses = dict(progress.get("lenses") or {})
        lenses.pop(lens_id, None)
        progress["lenses"] = lenses
        config.backfill_progress = progress
        config.save(update_fields=["lenses", "backfill_progress", "updated_at"])


def _attribute_values(project, key: str) -> list[str]:
    """The groups of a new grouping split by ``key``: its most held values
    among the newest units Topics read in the last 30 days."""
    from tracer.services.topics import lens_attribute

    now = timezone.now()
    return lens_attribute.values(
        project,
        unit=setup_preview.unit_for(project),
        key=key,
        window=(now - timedelta(days=ESTIMATE_DAYS), now),
    )


def _new_lens_id(name: str, taken: set[str]) -> str:
    """An id for a new lens from its name: lowercase letters, digits and -,
    unlike any lens's id, the built-in ones and the map-only one."""
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:LENS_ID_CHARS]
    base = base.strip("-") or "lens"
    lens_id, n = base, 2
    while lens_id in taken or lens_id in BUILTIN_LENSES or lens_id == MAP_ONLY_LENS:
        lens_id = f"{base}-{n}"
        n += 1
    return lens_id


class TopicLensCreateView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        request_serializer=TopicLensCreateV2RequestSerializer,
        responses={
            200: TopicLensCreatedResponseSerializer,
            409: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def post(self, request):
        """Add a lens of the project's own: a question its sessions are
        sorted by. Its sorting starts at once: this week first, then the
        rest of the last 30 days. Returns the new lens's id and what sorting
        a month costs."""
        data = request.validated_data
        organization = request_organization(request)
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        attribute = data.get("attribute") or ""
        # A grouping split by an attribute sorts by stored values, with no
        # model; any other is read with one.
        denied = None if attribute else model_gate(self._gm, organization)
        if denied:
            return denied
        mode, labels = data["mode"], data["labels"]
        if attribute:
            try:
                mode, labels = "list", _attribute_values(project, attribute)
            except Exception:
                logger.exception(
                    "topics_lens_attribute_values_unread", project_id=str(project.id)
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE, NOT_STARTED
                )
            if not labels:
                return self._gm.bad_request(NO_VALUES)
        with transaction.atomic():
            configs = TopicConfig.objects.select_for_update(of=("self",))
            config = configs.filter(project=project).first()
            off = topics_off(self._gm, config)
            if off:
                return off
            # topics_off answers 409 when the project has no config.
            assert config is not None
            lenses = list(config.lenses or BUILTIN_LENSES)
            if len(lenses) >= MAX_LENSES:
                return self._gm.bad_request(
                    f"A project can have up to {MAX_LENSES} lenses."
                )
            lens_id = _new_lens_id(data["name"], set(lens_ids(config)))
            lens = {
                "id": lens_id,
                "name": data["name"],
                "question": data["question"],
                "mode": mode,
                "labels": labels,
                "enabled": True,
            }
            if attribute:
                lens["attribute"] = attribute
            if data.get("from"):
                lens["from"] = data["from"]
            config.lenses = [*lenses, lens]
            progress = dict(config.backfill_progress or {})
            progress["lenses"] = {
                **(progress.get("lenses") or {}),
                lens_id: {
                    "done": 0,
                    "total": None,
                    "started_at": timezone.now().isoformat(),
                    "finished_at": None,
                },
            }
            config.backfill_progress = progress
            config.save(update_fields=["lenses", "backfill_progress", "updated_at"])
        try:
            _start_lens_backfill(str(project.id), str(organization.id), lens_id)
        except Exception:
            logger.exception(
                "topics_lens_backfill_not_started",
                project_id=str(project.id),
                lens=lens_id,
            )
            _forget_lens(project, lens_id)
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE, NOT_STARTED
            )
        return self._gm.success_response(
            {
                "lens_id": lens_id,
                "status": "sorting",
                "estimate": _estimate(project, config, organization),
            }
        )


class TopicLensPreviewView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        request_serializer=TopicLensPreviewRequestSerializer,
        responses={
            200: TopicLensPreviewResponseSerializer,
            409: ApiErrorResponseSerializer,
            422: ApiErrorResponseSerializer,
            429: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def post(self, request):
        """Read a few of the project's sessions through a lens before it is
        added, for each session's opening words and the label it gets.
        Nothing is stored. With ``preview_id`` they are units that grouping
        preview put in its groups, read with no model (``page`` moves on to
        the next ones); without one they are read with the model, and a
        project that can't reach one is answered 409 ``no_model``."""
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
        if data.get("preview_id"):
            return self._from_preview(project, data)
        denied = model_gate(self._gm, organization)
        if denied:
            return denied
        config = TopicConfig.objects.filter(project=project).first()
        if setup_preview.models_refused(config):
            return self._needs_model(project)
        if not within_hourly_bound(
            LENS_PREVIEW_BOUND, organization.id, LENS_PREVIEWS_PER_HOUR
        ):
            return rate_limited(
                self._gm, "Too many lens previews this hour. Try again later."
            )
        refused = credits_refused(
            self._gm, organization, project, sample_size=data["sample_size"]
        )
        if refused:
            return refused
        try:
            from ee.agenthub.insights.llm import (
                InsightModelError,
                InsightModelSetupError,
                Spend,
            )
            from ee.agenthub.topics import lens_preview
        except ImportError:
            return self._unavailable()
        scope = read_scope(config)
        spend = Spend()
        try:
            rows = lens_preview.preview(
                str(project.id),
                question=data["question"],
                mode=data["mode"],
                labels=data["labels"],
                scope_filters=bind_request_my_annotations_principal(request, scope),
                agent_description=config.agent_description if config else "",
                redact_pii=bool(config and config.redact_pii),
                sample_size=data["sample_size"],
                spend=spend,
                unit=setup_preview.unit_for(project),
            )
        except InsightModelSetupError:
            # The models refuse this install: trying again can't help.
            return self._needs_model(project)
        except InsightModelError:
            logger.warning("topics_lens_preview_unread", project_id=str(project.id))
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE, UNREAD, code="topics_unavailable"
            )
        except PopulationUnavailable:
            return self._gm.custom_error_response(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "These sessions can't be counted right now. Try again.",
                code="population_unavailable",
            )
        except Exception:
            logger.exception("topics_lens_preview_failed", project_id=str(project.id))
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE, UNREAD, code="topics_unavailable"
            )
        charge(
            organization,
            spend,
            "topics_lens_preview",
            project.id,
            workspace_id=project.workspace_id,
        )
        return self._gm.success_response({"rows": rows})

    def _unavailable(self):
        return self._gm.custom_error_response(
            status.HTTP_403_FORBIDDEN,
            "Topics is not available in this edition.",
            code="feature_unavailable",
        )

    def _needs_model(self, project):
        logger.info("topics_lens_preview_no_model", project_id=str(project.id))
        return self._gm.custom_error_response(
            status.HTTP_409_CONFLICT, EXAMPLES_NEED_MODEL, code="no_model"
        )

    def _from_preview(self, project, data):
        """Examples from a finished grouping preview: units it put in its
        groups, each with its group, read with no model. Nothing is
        charged and no hourly bound is spent."""
        from tracer.services.topics import lens_attribute

        entry = setup_preview.get(data["preview_id"])
        if (
            entry is None
            or entry.get("project_id") != str(project.id)
            or entry.get("kind") != setup_preview.LENS
            or entry.get("status") != setup_preview.DONE
        ):
            return self._gm.custom_error_response(
                status.HTTP_409_CONFLICT, PREVIEW_GONE, code="preview_gone"
            )
        try:
            from ee.agenthub.topics import lens_preview
        except ImportError:
            return self._unavailable()
        config = TopicConfig.objects.filter(project=project).first()
        redact = bool(config and config.redact_pii)
        size, page = data["sample_size"], data.get("page") or 0

        def read(picked: list) -> list[dict]:
            return lens_attribute.distinct(
                lens_preview.examples(
                    str(project.id), picked, unit=entry.get("unit"), redact_pii=redact
                )
            )

        # The first read takes the pool of units the examples come from and
        # leaves out those opening with words already listed; the order of
        # what is left (unit ids and groups, no text) is kept for More
        # examples, which then reads only the units it shows.
        key = f"{EXAMPLES_KEY}{data['preview_id']}:{int(redact)}"
        pool = cache.get(key)
        try:
            if pool is None:
                rows = read(
                    lens_attribute.examples(
                        entry, size=lens_attribute.EXAMPLE_POOL, page=0
                    )
                )
                cache.set(
                    key,
                    [[row["session_id"], row["label"]] for row in rows],
                    timeout=EXAMPLES_KEEP_S,
                )
                rows = lens_attribute.page_of(rows, size=size, page=page)
            else:
                order = [(str(unit_id), str(label)) for unit_id, label in pool]
                rows = read(lens_attribute.page_of(order, size=size, page=page))
        except Exception:
            logger.exception("topics_lens_examples_unread", project_id=str(project.id))
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE, UNREAD, code="topics_unavailable"
            )
        return self._gm.success_response({"rows": rows})
