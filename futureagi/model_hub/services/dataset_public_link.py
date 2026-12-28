"""Public, read-only links to the rows of one dataset.

``SharedLink`` owns the token, the expiry and the revocation of a link;
``DatasetPublicLink`` holds what only a dataset link has. The workspace sharing
policy is read on every open, so switching public links off, or lowering how
long they may last, closes the links made before too.
"""

import hashlib
from datetime import timedelta
from uuid import UUID

import structlog
from django.core.cache import cache
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from accounts.models.audit_log import AuditAction
from accounts.omega_rate_window import Window, take, window_key
from model_hub.models.choices import CellStatus, SourceChoices
from model_hub.models.dataset_share import DatasetPublicLink, WorkspaceSharingPolicy
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.services.bounded_dataset_read import (
    BoundedDatasetReadDeadline,
    assert_bounded_page,
    assert_bounded_projection,
    bounded_dataset_read,
)
from model_hub.services.dataset_row_state import shown_rows
from model_hub.services.dataset_share import admin, audit, fail
from model_hub.services.dataset_table_snapshot import (
    DATASET_TABLE_EXACT_MAX_CELLS,
    DATASET_TABLE_EXACT_MAX_COLUMNS,
    assert_dataset_table_cells_within_limits,
)
from model_hub.utils.workspace_scope import (
    request_workspace,
    scoped_dataset_queryset,
    workspace_filter,
)
from tfc.routers import force_primary
from tfc.utils.client_ip import get_client_ip, trusted_proxies_configured
from tracer.models.shared_link import AccessType, ResourceType, SharedLink

logger = structlog.get_logger(__name__)

PAGE_SIZE = 50
# The widest page assert_bounded_projection lets read_page show.
MAX_COLUMNS = min(
    DATASET_TABLE_EXACT_MAX_COLUMNS, DATASET_TABLE_EXACT_MAX_CELLS // PAGE_SIZE
)
# One visitor's refreshes within this time count as one open.
OPEN_WINDOW_SECONDS = 30 * 60
# The most openings counted while only request headers tell visitors apart.
LINK_OPENS_PER_MINUTE = 60
# Nobody signs in to search, and a search reads every shown cell of every row.
SEARCH_WINDOW_SECONDS = 10
VISITOR_SEARCHES = 15
LINK_SEARCHES = 20
INCLUDE = {"rows": True, "experiments": False, "feedback": False}
# Never on the page: experiment results, the reasons behind an evaluation, and
# what people labelled. Everything else follows the grid's own column choice.
PRIVATE_SOURCES = [
    SourceChoices.EXPERIMENT.value,
    SourceChoices.EXPERIMENT_EVALUATION.value,
    SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
    SourceChoices.EVALUATION_REASON.value,
    SourceChoices.EVALUATION_TAGS.value,
    SourceChoices.ANNOTATION_LABEL.value,
]


def _policy(workspace_id):
    return (
        WorkspaceSharingPolicy.objects.using("default")
        .filter(workspace_id=workspace_id)
        .first()
    )


def closes_at(link, policy):
    """When a link stops opening: its own expiry or the policy's longest."""
    longest = link.created_at + timedelta(days=policy.max_days if policy else 30)
    return min(link.expires_at, longest) if link.expires_at else longest


def _off(link):
    return link.deleted or not link.is_active or link.revoked_at is not None


def may_manage(request):
    """Whether the caller makes and turns off dataset links: the ``can_edit`` of
    the sharing policy that the Share dialog reads."""
    workspace = request_workspace(request)
    return workspace is not None and admin(request, workspace)


def visible_links(queryset, request):
    """A dataset link opens the rows without the dataset's own access rules, so
    its address is listed only for who manages links and for who made it."""
    if may_manage(request):
        return queryset
    return queryset.exclude(
        Q(resource_type=ResourceType.DATASET) & ~Q(created_by=request.user)
    )


def has_chosen_columns(payload) -> bool:
    """Return True for a current dataset public-link record storing valid chosen column_ids."""
    if not isinstance(payload, dict) or "column_ids" not in payload:
        return False
    col_ids = payload.get("column_ids")
    if not isinstance(col_ids, list):
        return False
    for col_id in col_ids:
        if not isinstance(col_id, str) or not col_id.strip():
            return False
        try:
            UUID(col_id)
        except ValueError:
            return False
    return True


def _has_open_current_link(dataset, policy, now) -> bool:
    earlier = list(
        SharedLink.no_workspace_objects.using("default").filter(
            resource_type=ResourceType.DATASET,
            resource_id=str(dataset.pk),
            organization=dataset.organization,
        )
    )
    if not earlier:
        return False
    payloads = dict(
        DatasetPublicLink.objects.using("default")
        .filter(link_id__in=[link.pk for link in earlier])
        .values_list("link_id", "payload")
    )
    return any(
        has_chosen_columns(payloads.get(link.pk))
        and not _off(link)
        and closes_at(link, policy) > now
        for link in earlier
    )


@transaction.atomic
def create(request, data):
    """Make the one public link of a dataset. Refuses by ``SharingRefusal``."""
    workspace = request_workspace(request)
    # The dataset's lock lets only one of two concurrent creates find no link.
    dataset = (
        scoped_dataset_queryset(request)
        .filter(pk=data["resource_id"])
        .select_for_update(of=("self",), no_key=True)
        .first()
    )
    if workspace is None or dataset is None:
        fail(404, "Dataset not found")
    if not may_manage(request) or not request.user.can_write_to_workspace(workspace):
        fail(403, "Only workspace admins can create a public link.")
    policy = _policy(workspace.pk)
    if policy is None or not policy.public_links:
        fail(
            403,
            f"Public links are off for {workspace.display_name or workspace.name}.",
        )
    days = data["expires_in_days"]
    if days > policy.max_days:
        fail(400, f"Public links last at most {policy.max_days} days here.")
    now = timezone.now()
    if _has_open_current_link(dataset, policy, now):
        fail(409, "This dataset already has a public link. Turn it off first.")
    # What a person hides in their own view is known to their browser only, so
    # the link holds the columns they chose and never gains one by itself.
    chosen = list(dict.fromkeys(str(value) for value in data["column_ids"]))
    if len(chosen) > MAX_COLUMNS:
        # Such a link would be made, and then never open.
        fail(400, f"A public link shows at most {MAX_COLUMNS} columns. Choose fewer.")
    if set(chosen) - {str(column.pk) for column in _visible_columns(dataset)}:
        fail(400, "A chosen column can't be shared. Reload the dataset and try again.")
    link = SharedLink.no_workspace_objects.create(
        resource_type=ResourceType.DATASET,
        resource_id=str(dataset.pk),
        access_type=AccessType.PUBLIC,
        expires_at=now + timedelta(days=days),
        created_by=request.user,
        organization=dataset.organization,
        workspace=workspace,
    )
    DatasetPublicLink.objects.create(
        link_id=link.pk,
        dataset=dataset,
        payload={
            "expires_in_days": days,
            "column_ids": chosen,
            "views": 0,
            "last_opened_at": None,
        },
    )
    audit(
        request,
        workspace,
        AuditAction.DATASET_PUBLIC_LINK_CREATED,
        dataset.pk,
        {
            "link_id": str(link.pk),
            "expires_at": link.expires_at.isoformat(),  # type: ignore[union-attr]  # set above
            "column_ids": chosen,
        },
    )
    return link


@transaction.atomic
def revoke(request, link):
    """Turn a link off for good. Turning off twice keeps the first time."""
    link = SharedLink.no_workspace_objects.select_for_update(of=("self",)).get(
        pk=link.pk
    )
    if _off(link):
        return
    link.is_active = False
    link.revoked_at = timezone.now()
    link.save(update_fields=["is_active", "revoked_at"])
    audit(
        request,
        link.workspace,
        AuditAction.DATASET_PUBLIC_LINK_REVOKED,
        link.resource_id,
        {"link_id": str(link.pk)},
    )


def describe(links):
    """``{link id: fields}`` the Share dialog shows besides the link's own."""
    links = [link for link in links if link.resource_type == ResourceType.DATASET]
    if not links:
        return {}
    payloads = dict(
        DatasetPublicLink.objects.using("default")
        .filter(link_id__in=[link.pk for link in links])
        .values_list("link_id", "payload")
    )
    policies = {
        policy.workspace_id: policy
        for policy in WorkspaceSharingPolicy.objects.using("default").filter(
            workspace_id__in={link.workspace_id for link in links}
        )
    }
    chosen = {
        key
        for data in payloads.values()
        if has_chosen_columns(data)
        for key in data.get("column_ids", [])
    }
    names = {
        str(column_id): name
        for column_id, name in Column.no_workspace_objects.filter(
            pk__in=chosen, deleted=False
        ).values_list("pk", "name")
    }
    now = timezone.now()
    result = {}
    for link in links:
        policy = policies.get(link.workspace_id)
        closes = closes_at(link, policy)
        state = "revoked" if _off(link) else "expired" if closes <= now else "active"
        if not has_chosen_columns(payloads.get(link.pk)):
            result[str(link.pk)] = {
                "url_path": "",
                "expires_at": closes.isoformat(),
                **(
                    {"expires_at_requested": link.expires_at.isoformat()}
                    if link.expires_at and closes < link.expires_at
                    else {}
                ),
                "expires_in_days": None,
                "version": None,
                "include": INCLUDE,
                "column_names": [],
                "revoked_at": link.revoked_at.isoformat() if link.revoked_at else None,
                "views": 0,
                "last_opened_at": None,
                "state": state,
                "opens": False,
                "legacy": True,
                "reissuable": not _off(link),
            }
            continue
        payload = payloads[link.pk] or {}
        result[str(link.pk)] = {
            "url_path": link.share_url_path,
            "expires_at": closes.isoformat(),
            # Only when the policy closes the link sooner than it was asked for.
            **(
                {"expires_at_requested": link.expires_at.isoformat()}
                if link.expires_at and closes < link.expires_at
                else {}
            ),
            "expires_in_days": payload.get("expires_in_days"),
            "version": "latest",
            "include": INCLUDE,
            "column_names": [
                names[key] for key in payload.get("column_ids", []) if key in names
            ],
            "revoked_at": link.revoked_at.isoformat() if link.revoked_at else None,
            "views": payload.get("views", 0),
            "last_opened_at": payload.get("last_opened_at"),
            "state": state,
            "opens": state == "active" and bool(policy and policy.public_links),
        }
    return result


def shared_dataset(link):
    """``(dataset, expired)`` a link opens now; ``(None, False)`` when it is
    turned off, legacy, its dataset or workspace is gone, or the policy is off."""
    workspace = link.workspace
    if (
        _off(link)
        or link.access_type != AccessType.PUBLIC
        or workspace is None
        or workspace.deleted
        or not workspace.is_active
    ):
        return None, False
    record = (
        DatasetPublicLink.objects.using("default")
        .filter(link_id=link.pk)
        .values_list("dataset_id", "payload")
        .first()
    )
    if (
        record is None
        or str(record[0]) != str(link.resource_id)
        or not has_chosen_columns(record[1])
    ):
        return None, False
    policy = _policy(workspace.pk)
    if policy is None or not policy.public_links:
        return None, False
    # The link's own workspace decides, never the viewer's.
    dataset = (
        Dataset.no_workspace_objects.using("default")
        .filter(
            workspace_filter(workspace),
            pk=link.resource_id,
            organization_id=link.organization_id,
            deleted=False,
        )
        .first()
    )
    if dataset is None:
        return None, False
    return dataset, closes_at(link, policy) <= timezone.now()


def _visible_columns(dataset):
    """The columns a link may show, in the grid's order."""
    config = dataset.column_config if isinstance(dataset.column_config, dict) else {}
    order = {key: index for index, key in enumerate(dataset.column_order or [])}

    def shown(column):
        settings = config.get(str(column.pk))
        return not isinstance(settings, dict) or settings.get("is_visible", True)

    columns = Column.no_workspace_objects.filter(dataset=dataset, deleted=False)
    return sorted(
        filter(shown, columns.exclude(source__in=PRIVATE_SOURCES)),
        key=lambda c: (order.get(str(c.pk), len(order)), c.created_at, str(c.pk)),
    )


def read_page(link, dataset, *, page=1, search=""):
    """One page of the chosen columns and the shown rows, and nothing else.

    Raises the bounded read errors of ``services.bounded_dataset_read``.
    """
    assert_bounded_page(page_size=PAGE_SIZE, current_page_index=page - 1)
    deadline = BoundedDatasetReadDeadline.start()
    with force_primary(), bounded_dataset_read():
        stored = DatasetPublicLink.objects.filter(pk=link.pk).first()
        chosen = set(stored.payload.get("column_ids", [])) if stored else set()
        columns = [c for c in _visible_columns(dataset) if str(c.pk) in chosen]
        assert_bounded_projection(
            column_count=max(1, len(columns)), page_row_count=PAGE_SIZE
        )
        column_ids = [column.pk for column in columns]
        rows = shown_rows(
            Row.no_workspace_objects.filter(dataset=dataset, deleted=False)
        ).order_by("order", "id")
        # Shown columns only: a hit in a hidden one would give it away. A failed
        # cell holds the provider's raw error, which can name a key or an
        # address, so it stays blank and unfound (the grid hides it as well).
        cells = Cell.no_workspace_objects.filter(
            column_id__in=column_ids, deleted=False
        ).exclude(status=CellStatus.ERROR.value)
        if search:
            rows = rows.filter(
                Exists(cells.filter(row_id=OuterRef("pk"), value__icontains=search))
            )
        deadline.before_query()
        total = rows.count()
        deadline.before_query()
        start = (page - 1) * PAGE_SIZE
        items = list(rows.values_list("id", "order")[start : start + PAGE_SIZE])
        row_ids = [row_id for row_id, _ in items]
        # The deadline has the one method this check calls, set_statement_timeout.
        assert_dataset_table_cells_within_limits(
            row_ids=row_ids,
            column_ids=column_ids,
            deadline=deadline,  # type: ignore[arg-type]
        )
        values: dict[object, dict[str, object]] = {row_id: {} for row_id in row_ids}
        deadline.before_query()
        for row_id, column_id, value in cells.filter(row_id__in=row_ids).values_list(
            "row_id", "column_id", "value"
        ):
            values[row_id][str(column_id)] = value
        policy = _policy(link.workspace_id)
    return {
        "name": dataset.name,
        "expires_at": closes_at(link, policy).isoformat(),
        **_shared_by(link),
        "columns": [
            {"id": str(c.pk), "name": c.name, "data_type": c.data_type} for c in columns
        ],
        "rows": {
            "total": total,
            "page": page,
            "page_size": PAGE_SIZE,
            "items": [
                {"row_id": str(row_id), "n": order + 1, "values": values[row_id]}
                for row_id, order in items
            ],
        },
    }


def _shared_by(link):
    # A person without a name can carry their address as one: never show it.
    name = (link.created_by.name or "").strip()
    return {"shared_by": {"name": name}} if name and "@" not in name else {}


def search_wait(request, link):
    """Seconds until this visitor may search again; 0 when the search may run."""
    visitor = hashlib.sha256(get_client_ip(request)[0].encode()).hexdigest()
    # The braces keep both windows in one Redis Cluster slot.
    key = window_key("shared_dataset_search", f"{{{link.pk}}}")
    decision = take(
        [
            Window(f"{key}:{visitor}", VISITOR_SEARCHES, SEARCH_WINDOW_SECONDS),
            Window(f"{key}:all", LINK_SEARCHES, SEARCH_WINDOW_SECONDS),
        ]
    )
    return 0 if decision.allowed else decision.wait_seconds


def count_open(request, link):
    """Count one opening of the page; a failure never keeps it from opening."""
    visitor = f"{link.pk}:{get_client_ip(request)}"
    by_headers = not trusted_proxies_configured()
    if by_headers:
        # Behind an unlisted proxy every visitor has the proxy's address. This is
        # a count, not a limit, so the headers may tell the visitors apart.
        forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
        visitor += f":{forwarded}:{request.META.get('HTTP_USER_AGENT', '')}"
    key = f"dataset-link-open:{hashlib.sha256(visitor.encode()).hexdigest()}"
    try:
        if not cache.add(key, 1, OPEN_WINDOW_SECONDS):
            return
        if by_headers:
            # Anyone can make up headers: they must not cause endless writes.
            opens = window_key("shared_dataset_opens", f"{{{link.pk}}}")
            if not take([Window(opens, LINK_OPENS_PER_MINUTE, 60)]).allowed:
                return
        with transaction.atomic():
            row = DatasetPublicLink.objects.select_for_update().get(pk=link.pk)
            row.payload = {
                **row.payload,
                "views": row.payload.get("views", 0) + 1,
                "last_opened_at": timezone.now().isoformat(),
            }
            row.save(update_fields=["payload"])
    except Exception:  # noqa: BLE001 - a count is never worth an error page
        logger.warning("dataset_public_link_open_not_counted", link_id=str(link.pk))
