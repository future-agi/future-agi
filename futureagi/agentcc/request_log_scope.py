"""Which gateway request logs a console request may read.

The Logs view (``agentcc/views/request_log.py``) and the gateway analytics
(``agentcc/views/analytics.py``) both read through
``OrganizationRequestLogScopeMixin``, so the calls a user sees in Logs and the
numbers on the Analytics page, a key's usage and the Budgets summary come from
the same rows. Guardrail feedback (``agentcc/views/guardrail_feedback.py``), given
from a log's details, asks ``reads_organization_request_logs`` too, so a log a
user can open is a log they can answer about. Webhook deliveries
(``agentcc/views/webhook_outbound.py``) describe the same requests, so
``limit_webhook_deliveries`` gives them to the same readers.
"""

from django.db.models import Q, QuerySet
from django.db.models.fields.json import KeyTextTransform

from agentcc.models import AgentccAPIKey
from agentcc.services.api_key_scope import scope_api_keys_for_request
from tfc.permissions.rbac import is_workspace_bound_org_key
from tfc.utils.base_viewset import (
    BaseModelViewSetMixinWithUserOrg,
    reads_every_workspace,
    reads_every_workspace_of,
    withholds_workspace_rows,
)


def reads_organization_request_logs(request) -> bool:
    """Whether ``request`` reads every request log of its organization.

    Gateway ingestion writes an organization's request logs (and the counters
    kept when log storage is off) with no workspace. The shared mixin's
    selected-workspace filter only shows such rows in the default workspace,
    so with any other workspace selected an Owner or Admin saw an empty Logs
    page and zeroed analytics.

    True only for an active Owner or Admin of the request's organization who
    selected a workspace of that same organization, through a session or an
    organization-wide key. Everything else keeps the shared mixin's scope:
    a workspace-scoped member, a workspace-bound API key or an MCP OAuth token
    (each acts only in its own workspace, whatever its owner's role), a request
    authentication marked as reading no workspace rows, a request with no
    organization or no workspace, an inactive membership and an anonymous
    caller.
    """
    if request is None or withholds_workspace_rows(request):
        return False
    organization = getattr(request, "organization", None)
    workspace = getattr(request, "workspace", None)
    if organization is None or workspace is None:
        return False
    organization_id = getattr(organization, "pk", None)
    if organization_id is None or workspace.organization_id != organization_id:
        return False
    if is_workspace_bound_org_key(getattr(request, "org_api_key", None)):
        return False
    # An MCP OAuth token is granted for one workspace. It carries no API key;
    # the MCP executor sets its tool groups, possibly none, on the request.
    if getattr(request, "mcp_oauth_scopes", None) is not None:
        return False
    user = getattr(request, "user", None)
    if user is None or getattr(user, "is_authenticated", False) is not True:
        return False
    can_access_organization = getattr(user, "can_access_organization", None)
    if not callable(can_access_organization) or not can_access_organization(
        organization
    ):
        return False
    return reads_every_workspace_of(request, organization)


def limit_webhook_deliveries(deliveries: QuerySet, request) -> QuerySet:
    """The webhook deliveries ``request`` reads, of one organization's.

    A delivery describes one gateway request, so it has the readers of that
    request's log: an Owner or Admin reads every delivery of the organization,
    and anyone else those of the selected workspace. A delivery row has no
    workspace; its payload names the key the request was made with
    (``api_key_id``). A key tagged with a workspace, or linked to a project of
    one, belongs to that workspace. A key with neither belongs to the default
    workspace, where the Logs view shows its requests. A deleted key still
    says whose its deliveries were, unless a live key took over its id.

    A delivery that names no key of the organization (a test, a finished
    batch, one stored before payloads named the key) is read only by those who
    read the whole organization.
    """
    if request is None or withholds_workspace_rows(request):
        return deliveries.none()
    workspace = getattr(request, "workspace", None)
    if workspace is None:
        return deliveries if reads_every_workspace(request) else deliveries.none()
    if reads_organization_request_logs(request):
        return deliveries

    live_key_ids = AgentccAPIKey.no_workspace_objects.filter(
        organization_id=workspace.organization_id
    ).values("gateway_key_id")
    # _base_manager keeps deleted keys and adds no workspace filter of its own.
    keys = scope_api_keys_for_request(
        AgentccAPIKey._base_manager.filter(
            Q(deleted=False) | ~Q(gateway_key_id__in=live_key_ids),
            organization_id=workspace.organization_id,
        ).exclude(gateway_key_id=""),
        request,
    )
    if not workspace.is_default:
        # That scope also lists the keys every workspace shares.
        keys = keys.filter(
            Q(workspace_id=workspace.id) | Q(project__workspace_id=workspace.id)
        )
    readable: QuerySet = deliveries.alias(
        delivery_key_id=KeyTextTransform("api_key_id", "payload")
    ).filter(delivery_key_id__in=keys.order_by().values("gateway_key_id"))
    return readable


class OrganizationRequestLogScopeMixin(BaseModelViewSetMixinWithUserOrg):
    """Organization-wide request logs for an Owner or Admin, the shared scope otherwise.

    See :func:`reads_organization_request_logs`. The widened read still keeps
    the organization and soft-delete filters; every other request gets
    ``BaseModelViewSetMixinWithUserOrg.get_queryset`` unchanged. It overrides
    ``get_queryset`` so a viewset's ``super().get_queryset()`` and any
    queryset swap (the analytics metric counters) read the same scope.
    """

    def get_queryset(self):
        request = getattr(self, "request", None)
        queryset = getattr(self, "queryset", None)
        if (
            request is not None
            and queryset is not None
            and reads_organization_request_logs(request)
        ):
            return queryset.all().filter(
                organization=request.organization, deleted=False
            )
        return super().get_queryset()
