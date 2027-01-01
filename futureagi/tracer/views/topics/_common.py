"""What the Topics views share: the projects a request may act on, the model
gate and hourly bounds of the routes that spend, and a lens's taxonomy
versions."""

from django.core.cache import cache
from django.db.models import Max
from django.utils import timezone
from rest_framework import status

from tfc.constants.levels import Level
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tracer.models.project import Project
from tracer.models.topics import (
    TopicConfig,
    TopicConfigStatus,
    TopicStatus,
    TopicTaxonomySource,
    TopicTaxonomyVersion,
)
from tracer.serializers.topics import BUILTIN_LENSES
from tracer.utils.workspace_scope import project_queryset_for_request

ERROR_RESPONSES = {
    400: ApiErrorResponseSerializer,
    402: ApiErrorResponseSerializer,
    403: ApiErrorResponseSerializer,
    404: ApiErrorResponseSerializer,
}
TOPICS_OFF = "topics_off"
EDIT_CONFLICT = "edit_conflict"
# Topics a person can still edit, merge into or track.
OPEN_TOPICS = (TopicStatus.ACTIVE, TopicStatus.CANDIDATE)


def request_organization(request):
    """The organization authentication resolved for the request, or None."""
    return getattr(request, "organization", None)


def scoped_projects(request):
    """The projects of the request's organization within its workspace. A
    request that resolved no organization reads none, and one that resolved
    no workspace reads none unless the requester is an Admin or Owner of the
    organization."""
    organization = request_organization(request)
    if organization is None:
        return Project.no_workspace_objects.none()
    if getattr(request, "workspace", None) is None:
        level = request.user.get_membership_level(organization)
        if level is None or level < Level.ADMIN:
            return Project.no_workspace_objects.none()
    return project_queryset_for_request(request)


def scoped_project(request, project_id):
    return scoped_projects(request).filter(id=project_id).first()


class TopicFilterError(Exception):
    """A filtered read must never fall back to every session in the topic."""

    def response(self, gm):
        return gm.custom_error_response(
            status.HTTP_400_BAD_REQUEST, str(self), code="filters_unreadable"
        )


def filtered_unit_ids(request, project, unit, filters, window):
    if not filters:
        return None
    try:
        from tracer.services.topics.scope import (
            ScopeUnavailable,
            bound_filters,
            matching_unit_ids,
        )
    except ImportError as exc:
        raise TopicFilterError("The filter reader is unavailable.") from exc
    try:
        bound = bound_filters(request, filters)
        return matching_unit_ids(str(project.id), unit, bound, window)
    except ScopeUnavailable as exc:
        raise TopicFilterError(str(exc)) from exc


def ids_unread(project, config, filters, window) -> bool:
    """Whether the units ``filters`` keep in ``window`` have yet to be read
    from ClickHouse: a page then starts what it reads next beside that
    read (``read_beside``)."""
    if not filters:
        return False
    try:
        from tracer.services.topics.scope import is_kept
    except ImportError:
        return False
    unit = getattr(config, "unit", None) or "sessions"
    return not is_kept(str(project.id), unit, filters, window)


def read_beside(read, beside):
    """``read()``, run once and here, with ``beside()`` in a reader of its own
    while it runs, where one is free (``analytics.beside``): its answer, or
    its error as it was raised, at once. What ``beside`` reads ahead is a copy
    ``read`` finds, waits for while it is being read, or reads itself."""
    from tracer.services.topics import analytics

    with analytics.beside(beside):
        return read()


def lens_ids(config: TopicConfig | None) -> list[str]:
    """The ids of the lenses a project sorts by: its saved ones, else the
    built-in three."""
    lenses = (config.lenses if config else None) or list(BUILTIN_LENSES)
    return [str(lens.get("id") if isinstance(lens, dict) else lens) for lens in lenses]


def first_sorting(config: TopicConfig | None) -> bool:
    """Whether the project's first sort runs: its topics exist and hold what
    was sorted so far, this week before the older days, so nothing about them
    can be set against an earlier period yet."""
    return config is not None and config.status == TopicConfigStatus.BACKFILLING


def topics_off(
    gm,
    config: TopicConfig | None,
    *,
    read_only: bool = False,
    sorting: bool = False,
):
    """A 409 while Topics is not live for the project, else None. A read may
    go on while the project is paused (``read_only``); one that shows counts
    so far may during the first sort too (``sorting``)."""
    if config is not None and (
        config.status == TopicConfigStatus.LIVE
        or (read_only and config.status == TopicConfigStatus.PAUSED_CREDITS)
        or (sorting and first_sorting(config))
    ):
        return None
    return gm.custom_error_response(
        status.HTTP_409_CONFLICT,
        "Turn on Topics for this project first.",
        code=TOPICS_OFF,
    )


def model_gate(gm, organization):
    """A 402 when the organization may not use the models Topics reads
    sessions with (Insights' models), else None."""
    from tfc.ee_gates import insights_turing_denied, insights_turing_denied_message

    if insights_turing_denied(organization.id):
        return gm.custom_error_response(
            status.HTTP_402_PAYMENT_REQUIRED,
            insights_turing_denied_message(),
            code="CAPABILITY_DENIED",
        )
    return None


def within_hourly_bound(kind: str, organization_id, limit: int) -> bool:
    """Counts one more ``kind`` request for the organization this hour;
    False once the hour holds more than ``limit``."""
    key = f"topics-hourly-{kind}:{organization_id}"
    cache.add(key, 0, timeout=3600)
    try:
        return cache.incr(key) <= limit
    except ValueError:
        cache.set(key, 1, timeout=3600)
        return True


def rate_limited(gm, message: str):
    return gm.custom_error_response(
        status.HTTP_429_TOO_MANY_REQUESTS, message, code="rate_limited"
    )


def credits_refused(gm, organization, project, *, sample_size: int):
    """Billing's refusal of a step that reads ``sample_size`` sessions, as
    Insights refuses a preview; None when it may run or nothing is billed
    here. Every caller says its own size: a default would refuse small steps
    for the price of a large one."""
    from tracer.views import insights as insight_views

    project_cap = None
    project_used = 0.0
    if insight_views._billing() is not None:
        config = TopicConfig._base_manager.filter(
            project_id=project.id, deleted=False
        ).first()
        project_cap = getattr(config, "credit_cap", None)
        if project_cap is not None:
            from ee.agenthub.topics.billing import month_to_date

            project_used = month_to_date(project)
    return insight_views._credits_refused(
        gm,
        organization,
        "preview",
        sample_size=sample_size,
        unit="sessions",
        project=project,
        project_cap=project_cap,
        project_used=project_used,
    )


def sample_refused(gm, organization, project, n_units: int):
    """A refusal when the credits left, the project's own cap among them,
    don't cover ``n_units`` sessions read with its reading model
    (``credits_refused`` prices a few), else None. Nothing is refused where
    nothing is billed."""
    from tracer.views.insights import CREDIT_CHECK_UNAVAILABLE

    try:
        from ee.agenthub.topics import billing
    except ImportError:
        return None
    try:
        if not billing.cap_reached(organization, project, n_units=n_units):
            return None
    except billing.CreditCheckUnavailable:
        return gm.custom_error_response(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            CREDIT_CHECK_UNAVAILABLE,
            code="credit_check_unavailable",
        )
    return gm.custom_error_response(
        status.HTTP_402_PAYMENT_REQUIRED,
        "The AI credits left don't cover this sample. Raise the limit or use Basic.",
        code="credits_exhausted",
    )


def charge(organization, spend, source: str, source_id, *, workspace_id=None) -> None:
    """Charges a step's model spend as AI credits the way Insights charges
    its preview (nothing off Cloud). The step ran on this deployment's
    models."""
    from tracer.views import insights as insight_views

    insight_views._charge(
        organization,
        spend.cost_usd,
        source,
        source_id,
        spend=spend,
        workspace_id=workspace_id,
    )


def current_version(project, lens: str) -> int:
    """The lens's newest taxonomy version, 0 before the first. Deleted
    versions count: their numbers stay taken."""
    versions = TopicTaxonomyVersion.all_objects.filter(project=project, lens=lens)
    return versions.aggregate(latest=Max("version"))["latest"] or 0


def next_version(project, lens: str) -> int:
    """Records a person's change to the lens's topics as its next taxonomy
    version. A concurrent change that took the same number makes this raise
    IntegrityError."""
    version = current_version(project, lens) + 1
    TopicTaxonomyVersion.objects.create(
        project=project,
        lens=lens,
        version=version,
        source=TopicTaxonomySource.HUMAN,
        frozen_at=timezone.now(),
    )
    return version


def edit_conflict(gm):
    return gm.custom_error_response(
        status.HTTP_409_CONFLICT,
        "These topics just changed. Reload and try again.",
        code=EDIT_CONFLICT,
    )


def actor(user) -> dict | None:
    if user is None:
        return None
    return {"id": str(user.pk), "name": user.name or ""}
