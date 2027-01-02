"""
Topics settings of a project.

GET    /tracer/topics/config/?project_id=…      a project's Topics settings
PUT    /tracer/topics/config/                   save them

Every view needs the topics entitlement (TopicsLicenseRequired), answers 404
while Topics is off for the caller's organization, and reads only projects in
the caller's organization and workspace. Viewers can read the settings;
saving them needs write access to the workspace and a JSON body. Saving never
turns Topics on or off: that is POST setup/enable/ and setup/disable/.

GET also says what Topics has done so far: the unit it reads and its words,
how many sessions are sorted, a new grouping's sorting progress, the topics
per lens, the nightly refit and the AI credits (CONTRACT §2.7.2 E01).
"""

from datetime import UTC, datetime, timedelta

import structlog
from django.core.exceptions import FieldDoesNotExist
from django.db import transaction
from django.db.models import Count, Max
from django.utils import timezone
from rest_framework import status
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.constants.levels import Level
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.project import Project
from tracer.models.topics import (
    Topic,
    TopicConfig,
    TopicConfigStatus,
    TopicReviewItem,
    TopicReviewState,
    TopicStatus,
    TopicTaxonomyVersion,
)
from tracer.serializers.topics import (
    BUILTIN_LENSES,
    LENS_MODES,
    TopicConfigQuerySerializer,
)
from tracer.serializers.topics_setup import (
    MAP_ONLY_LENS,
    TopicConfigUpdateV2Serializer,
    TopicConfigV2ResponseSerializer,
)
from tracer.services.topics import night, setup_preview
from tracer.services.topics.enable_state import STALLED_REASON, start_stalled
from tracer.services.topics.gate import topics_gated
from tracer.utils.workspace_scope import (
    get_request_organization,
    project_queryset_for_request,
)
from tracer.views._license import TopicsLicenseRequired

logger = structlog.get_logger(__name__)

ERROR_RESPONSES = {
    400: ApiErrorResponseSerializer,
    402: ApiErrorResponseSerializer,
    403: ApiErrorResponseSerializer,
    404: ApiErrorResponseSerializer,
}
ENABLE_UNAVAILABLE = "topics_enable_unavailable"
UNIT_LOCKED = "topics_unit_locked"
# A project that switches from Basic readings to AI gets a project-local cap
# unless the request explicitly chooses the organization's limit with null.
DEFAULT_AI_CREDIT_CAP = 5000.0
# A grouping switched back on whose sort could not start: it is off again.
SORT_NOT_RESUMED = (
    "Settings saved, but the grouping couldn't be switched back on. Try again shortly."
)
# Settings a PUT saves as they come. The last three are columns of the
# Topics buildout migration; a model without them yet leaves them out.
SETTINGS = (
    "coverage_rate",
    "readiness_s",
    "scope_filters",
    "redact_pii",
    "naming_language",
    "environment",
    "reading_model",
    "reading_mode",
    "credit_cap",
)
DID_LENS = {
    "id": MAP_ONLY_LENS,
    "name": "What the AI did",
    "builtin": True,
    "enabled": True,
    "map_only": True,
    "question": "",
    "mode": "auto",
    "labels": [],
    "sorting": None,
    "failed": False,
}
# The nightly refit runs at 02:10 UTC (CONTRACT §2.3).
REFIT_AT = (2, 10)


def _organization_admin(request) -> bool:
    organization = get_request_organization(request)
    if organization is None:
        return False
    level = request.user.get_membership_level(organization)
    return level is not None and level >= Level.ADMIN


def _project(request, project_id):
    """The project, when it is in the caller's organization and workspace. A
    request without a workspace reads across the organization only for its
    Admins and Owners."""
    workspace = getattr(request, "workspace", None)
    if workspace is None and not _organization_admin(request):
        return None
    return project_queryset_for_request(request).filter(id=project_id).first()


def _start_over(config: TopicConfig, user) -> None:
    """A deleted config of a live project starts again from the defaults: off,
    as a project that never saved its settings reads them."""
    kept = {"id", "project", "created_at", "updated_at"}
    for field in TopicConfig._meta.concrete_fields:
        if field.name not in kept:
            setattr(config, field.attname, field.get_default())
    config.basic_only = True
    config.reading_mode = "basic"
    config.created_by = user
    config.created_at = timezone.now()


def _has_field(name: str) -> bool:
    """Whether the model has a column of the Topics buildout migration."""
    try:
        TopicConfig._meta.get_field(name)
    except FieldDoesNotExist:
        return False
    return True


def _sorting(progress) -> dict | None:
    """A new lens's sorting while it runs: ``{done, total, pct}``."""
    if not isinstance(progress, dict) or progress.get("finished_at"):
        return None
    done = int(progress.get("done") or 0)
    total = progress.get("total")
    total = int(total) if total is not None else None
    pct = round(min(1.0, done / total), 4) if total else (0.0 if total == 0 else None)
    return {"done": done, "total": total, "pct": pct}


def _lens_item(lens, progress: dict | None = None) -> dict:
    """A stored lens as the API shows it. A built-in lens is stored as its
    id, or as ``{"id", "enabled": false}`` once turned off; a custom one as
    its own settings. ``progress`` is the lens's entry in
    ``backfill_progress["lenses"]`` while a new lens is sorted."""
    progress = progress if isinstance(progress, dict) else None
    failed = bool(progress and progress.get("failed"))
    lens_id = str(lens.get("id") or "") if isinstance(lens, dict) else str(lens)
    enabled = bool(lens.get("enabled", True)) if isinstance(lens, dict) else True
    # A grouping switched off is not sorting: its sort stopped with it.
    sorting = _sorting(progress) if enabled else None
    if not isinstance(lens, dict) or lens_id in BUILTIN_LENSES:
        return {
            "id": lens_id,
            "name": BUILTIN_LENSES.get(lens_id, lens_id),
            "builtin": lens_id in BUILTIN_LENSES,
            "enabled": enabled,
            "map_only": False,
            "question": "",
            "mode": "auto",
            "labels": [],
            "sorting": sorting,
            "failed": failed,
        }
    mode = lens.get("mode")
    return {
        "id": lens_id,
        "name": str(lens.get("name") or ""),
        "builtin": False,
        "enabled": enabled,
        "map_only": False,
        "question": str(lens.get("question") or ""),
        "mode": mode if mode in LENS_MODES else "auto",
        "labels": [str(label) for label in lens.get("labels") or []],
        "sorting": sorting,
        "failed": failed,
    }


def _stored_lens(lens: dict, existing: dict | None = None):
    """A lens as a PUT stores it: an enabled built-in by its id, a turned-off
    one as ``{"id", "enabled": false}``, a custom one with its settings (and
    what the stored one carried that a PUT does not send, such as "from")."""
    enabled = bool(lens.get("enabled", True))
    if lens["id"] in BUILTIN_LENSES:
        return lens["id"] if enabled else {"id": lens["id"], "enabled": False}
    kept = dict(existing) if isinstance(existing, dict) else {}
    return {**kept, **lens, "enabled": enabled}


def _resumed_sorts(config: TopicConfig, before: dict) -> dict[str, dict]:
    """The groupings this save switches back on whose first sort had not
    finished (switching one off stops its sort), with their progress as it
    was, by id. Their progress starts over on what is left, the units that
    still lack their reading, and the caller starts their sort again. The
    sort's 30 days now end at the switch-on, so the units read while the
    grouping was off (the live sort left them out) are sorted too.
    ``before`` is the stored lenses by id."""
    progress = dict(config.backfill_progress or {})
    entries = dict(progress.get("lenses") or {})
    now = timezone.now().isoformat()
    resumed: dict[str, dict] = {}
    for lens in config.lenses or []:
        if not isinstance(lens, dict) or lens.get("enabled") is False:
            continue
        lens_id = str(lens.get("id") or "")
        was = before.get(lens_id)
        entry = entries.get(lens_id)
        if not (isinstance(was, dict) and was.get("enabled") is False):
            continue
        if (
            not isinstance(entry, dict)
            or entry.get("finished_at")
            or entry.get("failed")
        ):
            continue
        entries[lens_id] = {
            **entry,
            "done": 0,
            "total": None,
            "started_at": now,
            "finished_at": None,
        }
        resumed[lens_id] = entry
    if resumed:
        progress["lenses"] = entries
        config.backfill_progress = progress
    return resumed


def _resume_sorts(project, resumed: dict[str, dict]) -> list[str]:
    """Starts the sorts again, ending any still running (it pages a window
    that no longer holds). A grouping whose sort could not start is switched
    off again with its progress as it was, as a new grouping that could not
    start is taken back. Returns the ids not resumed."""
    from tracer.views.topics.lenses import _start_lens_backfill

    failed = []
    for lens_id in resumed:
        try:
            _start_lens_backfill(
                str(project.id), str(project.organization_id), lens_id, restart=True
            )
        except Exception:
            logger.exception(
                "topics_lens_sort_not_resumed", project_id=str(project.id), lens=lens_id
            )
            failed.append(lens_id)
    if failed:
        _switch_back_off(project, {lens_id: resumed[lens_id] for lens_id in failed})
    return failed


def _switch_back_off(project, entries: dict[str, dict]) -> None:
    """Switches the groupings off again and puts back their progress."""
    with transaction.atomic():
        config = (
            TopicConfig._base_manager.select_for_update()
            .filter(project=project)
            .first()
        )
        if config is None:
            return
        lenses = []
        for stored in config.lenses or []:
            if isinstance(stored, dict) and stored.get("id") in entries:
                stored = {**stored, "enabled": False}
            lenses.append(stored)
        config.lenses = lenses
        progress = dict(config.backfill_progress or {})
        progress["lenses"] = {**(progress.get("lenses") or {}), **entries}
        config.backfill_progress = progress
        config.save(update_fields=["lenses", "backfill_progress", "updated_at"])


def _taxonomy_versions(project_id) -> dict[str, int]:
    rows = (
        TopicTaxonomyVersion.objects.filter(project_id=project_id)
        .order_by()
        .values("lens")
        .annotate(latest=Max("version"))
    )
    return {row["lens"]: row["latest"] for row in rows}


def _topics_per_lens(project_id) -> dict[str, int]:
    rows = (
        Topic.objects.filter(
            project_id=project_id,
            status__in=(TopicStatus.ACTIVE, TopicStatus.CANDIDATE),
            parent__isnull=True,
            deleted=False,
        )
        .order_by()
        .values("lens")
        .annotate(n=Count("id"))
    )
    return {row["lens"]: row["n"] for row in rows}


def next_refit_at(now: datetime | None = None) -> datetime:
    """The next nightly refit, 02:10 UTC."""
    now = (now or timezone.now()).astimezone(UTC)
    at = now.replace(hour=REFIT_AT[0], minute=REFIT_AT[1], second=0, microsecond=0)
    return at if at > now else at + timedelta(days=1)


def _coverage(project) -> dict:
    empty = {
        "sessions_total": None,
        "sessions_sorted": None,
        "last_sorted_at": None,
        "sorting": None,
    }
    try:
        from tracer.services.topics import store
    except ImportError:
        return empty
    try:
        found = store.coverage(project) or {}
    except Exception:
        logger.exception("topics_coverage_unread", project_id=str(project.id))
        return empty
    return {**empty, **{key: found.get(key) for key in empty}}


def _credits(config: TopicConfig, organization, project) -> dict:
    """The project's Topics credits (CONTRACT Q2); nothing is billed where
    the billing module is absent (OSS, self-hosted)."""
    fallback = {
        "per_1k_sessions": None,
        "month_to_date": 0,
        "week_estimate": None,
        "cap": getattr(config, "credit_cap", None),
        "used": 0,
        "paused": config.status == TopicConfigStatus.PAUSED_CREDITS,
        "billed": False,
    }
    if organization is None:
        return fallback
    try:
        from ee.agenthub.topics import billing
    except ImportError:
        return fallback
    try:
        summary = dict(billing.credits_summary(organization, project) or {})
        billed = bool(billing.applies(organization))
    except Exception:
        logger.exception("topics_credits_unread", project_id=str(project.id))
        return fallback
    return {
        **fallback,
        **{key: summary[key] for key in fallback if key in summary},
        "billed": billed,
    }


def _map_enabled(organization, user) -> bool:
    if organization is None:
        return False
    try:
        from tracer.services.topics.map_gate import map_enabled
    except ImportError:
        return False
    try:
        return bool(map_enabled(organization, user))
    except Exception:
        logger.exception("topics_map_gate_unread")
        return False


def _unit(config: TopicConfig, project, saved: bool) -> str:
    if str(getattr(project, "source", "") or "") == "simulator":
        return setup_preview.TRACES
    unit: str | None = getattr(config, "unit", None) if saved else None
    if unit in (setup_preview.SESSIONS, setup_preview.TRACES):
        return unit
    return setup_preview.default_unit(project)


def _backfill(config: TopicConfig) -> dict | None:
    if config.status != TopicConfigStatus.BACKFILLING:
        return None
    progress = config.backfill_progress or {}
    total = progress.get("total")
    return {
        "done": int(progress.get("done") or 0),
        "total": int(total) if total is not None else None,
        # The scope holds more than the first sort reads.
        "capped": int(total or 0) >= setup_preview.BACKFILL_MAX_UNITS,
        "started_at": progress.get("started_at"),
    }


def _config_item(
    config: TopicConfig, *, project=None, organization=None, user=None, saved=True
) -> dict:
    """The settings, with what Topics knows of the project's topics: the
    unit it reads, coverage, sorting progress, topics per lens, the refit
    and the credits. ``saved`` is False for the defaults of a project that
    never saved its settings."""
    project = project or config.project
    lenses = config.lenses or list(BUILTIN_LENSES)
    progress = (config.backfill_progress or {}).get("lenses") or {}
    opened = TopicReviewItem.objects.filter(
        project_id=config.project_id, state=TopicReviewState.OPEN
    )
    review_count = night.from_before(config.project_id, opened).count()
    unit = _unit(config, project, saved)
    items = [
        _lens_item(
            lens,
            progress.get(str(lens.get("id") if isinstance(lens, dict) else lens), None),
        )
        for lens in lenses
        if (lens.get("id") if isinstance(lens, dict) else lens) != MAP_ONLY_LENS
    ]
    if _map_enabled(organization, user):
        items.append(dict(DID_LENS))
    return {
        "project_id": str(config.project_id),
        "enabled": config.enabled,
        "status": config.status,
        "paused_reason": getattr(config, "paused_reason", "") or "",
        "unit": unit,
        "unit_label": setup_preview.unit_label(project, unit),
        "lenses": items,
        "coverage_rate": config.coverage_rate,
        "readiness_s": config.readiness_s,
        "redact_pii": config.redact_pii,
        "scope_filters": list(config.scope_filters or []),
        "environment": getattr(config, "environment", "") or "",
        "naming_language": config.naming_language,
        "reading_model": getattr(config, "reading_model", "") or "fast",
        "reading_mode": getattr(config, "reading_mode", "") or "model",
        "basic_only": bool(config.basic_only),
        "agent_description": config.agent_description,
        "coverage": _coverage(project),
        "backfill": _backfill(config),
        "taxonomy_versions": _taxonomy_versions(config.project_id),
        "review_count": review_count,
        "topics_per_lens": _topics_per_lens(config.project_id),
        "pipeline": {
            "last_refit_at": getattr(config, "last_refit_at", None),
            "next_refit_at": next_refit_at(),
            "embed_model": getattr(config, "embed_model", "") or "",
        },
        "credits": _credits(config, organization, project),
    }


def _changes_lifecycle(config: TopicConfig, data: dict) -> bool:
    """Whether a PUT asks to turn Topics on, or to move it to another state."""
    if "enabled" in data and (data["enabled"] or data["enabled"] != config.enabled):
        return True
    return "status" in data and data["status"] != config.status


class TopicConfigView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    # JSON only: a form body cannot tell a left-out true/false from false.
    parser_classes = [JSONParser]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        query_serializer=TopicConfigQuerySerializer,
        responses={200: TopicConfigV2ResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request):
        """A project's Topics settings and what Topics has done so far. A
        project that never saved them reads the defaults: off, the three
        built-in lenses, every session. Reading writes nothing."""
        project = _project(request, request.validated_query_data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        config = TopicConfig.objects.filter(project=project).first()
        item = _config_item(
            config
            or TopicConfig(project=project, basic_only=True, reading_mode="basic"),
            project=project,
            organization=get_request_organization(request),
            user=request.user,
            saved=config is not None,
        )
        if config is not None and start_stalled(config):
            # A first sort whose workflow ended without marking it live or
            # off reads as the failed start it is, so the setup page offers
            # Turn on again (which records it so and starts over).
            item.update(
                enabled=False,
                status=TopicConfigStatus.OFF,
                paused_reason=STALLED_REASON,
                backfill=None,
            )
        return self._gm.success_response(item)

    @topics_gated
    @validated_request(
        request_serializer=TopicConfigUpdateV2Serializer,
        responses={
            200: TopicConfigV2ResponseSerializer,
            409: ApiErrorResponseSerializer,
            415: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def put(self, request):
        """Save a project's Topics settings. Fields left out keep their value.
        Turning Topics on or off is not a setting: a request that asks for it
        is refused and changes nothing. The unit changes only while Topics is
        off; a voice project always reads calls."""
        data = request.validated_data
        scoped = _project(request, data["project_id"])
        if scoped is None:
            return self._gm.not_found("Project not found")
        if (
            data.get("unit") == setup_preview.SESSIONS
            and str(getattr(scoped, "source", "") or "") == "simulator"
        ):
            return self._gm.bad_request("A voice project's Topics reads its calls.")
        # The first save takes the project's unit (CONTRACT C2). It may be
        # counted in ClickHouse, so it is read before the project is locked.
        saved = TopicConfig._base_manager.filter(project_id=scoped.id, deleted=False)
        unit = None if saved.exists() else setup_preview.default_unit(scoped)
        with transaction.atomic():
            # The project first, then its settings, as deleting a project
            # takes them; a project deleted meanwhile gets no settings.
            project = (
                Project._base_manager.select_for_update(no_key=True)
                .filter(id=data["project_id"], deleted=False)
                .first()
            )
            if project is None:
                return self._gm.not_found("Project not found")
            config = (
                TopicConfig._base_manager.select_for_update()
                .filter(project=project)
                .first()
            )
            fresh = config is None or config.deleted
            if config is None:
                config = TopicConfig(
                    project=project,
                    created_by=request.user,
                    basic_only=True,
                    reading_mode="basic",
                )
            elif config.deleted:
                _start_over(config, request.user)
            if _changes_lifecycle(config, data):
                return self._gm.custom_error_response(
                    status.HTTP_409_CONFLICT,
                    "Topics can't be turned on or off from its settings.",
                    code=ENABLE_UNAVAILABLE,
                )
            fields = {"updated_at"}
            resumed: dict[str, dict] = {}
            # Basic mode is deliberately uncapped at the project level.  Give
            # the first switch to AI a bounded project cap when the caller did
            # not provide one.  Checking key presence preserves an explicit
            # ``credit_cap: null`` as the organization's-limit choice.
            switching_basic_to_ai = (
                "reading_mode" in data
                and data["reading_mode"] == "model"
                and (
                    getattr(config, "reading_mode", None) == "basic"
                    or bool(config.basic_only)
                )
            )
            if (
                switching_basic_to_ai
                and "credit_cap" not in data
                and getattr(config, "credit_cap", None) is None
            ):
                config.credit_cap = DEFAULT_AI_CREDIT_CAP
                fields.add("credit_cap")
            if "reading_mode" in data:
                config.basic_only = data["reading_mode"] == "basic"
                fields.add("basic_only")
            has_unit = _has_field("unit")
            if (
                "unit" in data
                and has_unit
                and data["unit"] != getattr(config, "unit", None)
                and config.status != TopicConfigStatus.OFF
            ):
                return self._gm.custom_error_response(
                    status.HTTP_409_CONFLICT,
                    "The unit can only change while Topics is off.",
                    code=UNIT_LOCKED,
                )
            if fresh and has_unit and unit:
                config.unit = unit
            if "unit" in data and has_unit:
                config.unit = data["unit"]
                fields.add("unit")
            if "lenses" in data:
                stored = {
                    str(lens.get("id")): lens
                    for lens in config.lenses or []
                    if isinstance(lens, dict)
                }
                config.lenses = [
                    _stored_lens(lens, stored.get(lens["id"]))
                    for lens in data["lenses"]
                ]
                fields.add("lenses")
                if config.enabled and config.status in (
                    TopicConfigStatus.LIVE,
                    TopicConfigStatus.BACKFILLING,
                ):
                    resumed = _resumed_sorts(config, stored)
                if resumed:
                    fields.add("backfill_progress")
            if "agent_description" in data:
                config.agent_description = data["agent_description"]
                fields.add("backfill_progress")
            for key in SETTINGS:
                if key in data and (key in SETTINGS[:5] or _has_field(key)):
                    setattr(config, key, data[key])
                    fields.add(key)
            if fresh:
                config.save()
            else:
                config.save(update_fields=sorted(fields))
        # A grouping switched back on sorts again what still lacks its
        # reading; one whose sort could not start is switched off again.
        if _resume_sorts(project, resumed):
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE, SORT_NOT_RESUMED
            )
        return self._gm.success_response(
            _config_item(
                config,
                project=project,
                organization=get_request_organization(request),
                user=request.user,
            )
        )
