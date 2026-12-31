"""Tenant-scoped row threads, mutations and dataset comment summaries."""

import re
from collections import defaultdict
from uuid import UUID

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models.organization_membership import OrganizationMembership
from model_hub.models.dataset_collab_comments import DatasetRowComment
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Row
from model_hub.serializers.dataset_collab_comments import (
    LIMITS,
    CommentCreateSerializer,
    CommentDeletedResponseSerializer,
    CommentErrorResponseSerializer,
    CommentPatchSerializer,
    CommentQuerySerializer,
    CommentResponseSerializer,
    CommentSerializer,
    CommentSummaryQuerySerializer,
    CommentSummaryResponseSerializer,
    CommentSummaryResultSerializer,
    RowCommentsResponseSerializer,
    RowCommentsResultSerializer,
)
from model_hub.services.dataset_row_state import shown_rows
from model_hub.services.dataset_runs import _live_runs, run_label
from model_hub.utils.json_parser import BoundedJSONParser
from model_hub.views.dataset_views import _datasets, _scope
from tfc.constants.levels import Level
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request

TOKEN = re.compile(r"@\[([^\]\n]{1,120})\]\(user:([^)\s]{1,80})\)")


class CommentError(APIException):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status_code = status


def invalid(errors):
    details = errors
    while isinstance(errors, (dict, list, tuple)):
        errors = next(iter(errors.values())) if isinstance(errors, dict) else errors[0]
    return Response(
        {"status": False, "result": str(errors), "details": details}, status=400
    )


def success(result, serializer=None, status=200):
    return Response(
        {"status": True, "result": (serializer(result).data if serializer else result)},
        status=status,
    )


def record(comment):
    return CommentSerializer(
        {
            **comment.payload,
            "id": comment.id,
            "row_id": (
                comment.example.example_id if comment.example_id else comment.row_id
            ),
            "dataset_id": (
                comment.example.dataset_version.dataset_id
                if comment.example_id
                else comment.row.dataset_id
            ),
            "run_id": comment.run_id,
            "parent_id": comment.parent_id,
            "created_at": comment.created_at,
        }
    ).data


def threads(comments, writable, labels):
    replies = defaultdict(list)
    for comment in comments:
        if comment.parent_id and not comment.payload["deleted"]:
            replies[comment.parent_id].append(record(comment))
    result = []
    for comment in comments:
        if comment.parent_id:
            continue
        root, children = record(comment), replies[comment.id]
        if root["deleted"] and not children:
            continue
        mentioned = dict.fromkeys(
            m["id"]
            for c in [root, *children]
            if not c["deleted"]
            for m in c["mentions"]
        )
        result.append(
            {
                "root": root,
                "replies": children,
                "can_resolve": writable,
                "mention_ids": list(mentioned),
                "run_label": labels.get(str(comment.run_id)),
            }
        )
    return result


def open_count(items):
    return sum(not t["root"]["deleted"] and not t["root"]["resolved"] for t in items)


class CommentJSONParser(BoundedJSONParser):
    max_body_bytes = 32768


class CommentView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [CommentJSONParser]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        _, self.workspace, level = _scope(request)
        self.writable = request.user.can_write_to_workspace(self.workspace)
        self.admin = level >= Level.WORKSPACE_ADMIN
        self.person = {"id": str(request.user.id), "name": request.user.name}
        if request.method in {"POST", "PATCH", "DELETE"} and not self.writable:
            raise CommentError("Workspace write access required", 403)

    def load_dataset(self, dataset_id):
        # Handler execution begins only after validated_request accepts its inputs.
        self.dataset = _datasets(self.request).filter(id=dataset_id).first()
        if self.dataset is None:
            raise CommentError("Dataset not found", 404)

    def handle_exception(self, exc):
        if isinstance(exc, (CommentError, PermissionDenied, NotFound)):
            return Response(
                {"status": False, "result": str(exc.detail)}, status=exc.status_code
            )
        return super().handle_exception(exc)

    def target(self, row_id, run_id=None, version=None):
        if run_id and run_id != "all":
            try:
                run_id = UUID(str(run_id))
            except ValueError as err:
                raise CommentError("That run doesn't exist.") from err
            run = _live_runs(self.dataset).filter(id=run_id).first()
            if run is None:
                raise CommentError("That run doesn't exist.")
            # Results expose example_id, not Row.id. Both doors share one target.
            example = (
                DatasetVersionItem.no_workspace_objects.filter(
                    Q(example_id=row_id) | Q(legacy_row_id=row_id),
                    dataset_version_id=run.dataset_version_id,
                    deleted=False,
                )
                .select_related("legacy_row")
                .first()
            )
            if example is None:
                raise CommentError("Row not found", 404)
            return example.legacy_row, example
        rows = Row.all_objects.filter(dataset=self.dataset, id=row_id)
        if self.request.method in {"POST", "PATCH", "DELETE"}:
            rows = rows.select_for_update()
        row = rows.first()
        if version:
            versions = DatasetVersion.no_workspace_objects.filter(
                dataset=self.dataset, deleted=False
            ).order_by("created_at", "id")
            snapshot = versions[version - 1 : version].first()
            # Complete snapshots: exactly the selected version's live members.
            if (
                row
                and snapshot
                and snapshot.items.filter(legacy_row=row, deleted=False).exists()
            ):
                return row, None
        elif row is not None and not row.deleted:
            return row, None
        raise CommentError("Row not found", 404)

    def comments(self):
        return DatasetRowComment.objects.filter(
            Q(row__dataset=self.dataset)
            | Q(example__dataset_version__dataset=self.dataset)
        ).select_related("row", "example__dataset_version")

    def members(self):
        return {
            str(m.user_id): {
                "id": str(m.user_id),
                "name": m.user.name,
                "can_view": m.user.can_read_from_workspace(self.workspace),
            }
            for m in OrganizationMembership.no_workspace_objects.filter(
                organization=self.dataset.organization,
                is_active=True,
                deleted=False,
                user__is_active=True,
            ).select_related("user")
        }

    def mentions(self, body):
        members = self.members()
        ids = dict.fromkeys(match[1] for match in TOKEN.findall(body))
        return [members[id_] for id_ in ids if id_ in members]

    def labels(self):
        return {
            str(id_): run_label(ordinal)
            for id_, ordinal in _live_runs(self.dataset).values_list("id", "ordinal")
        }


class DatasetRowCommentsView(CommentView):
    @validated_request(
        query_serializer=CommentQuerySerializer,
        responses={
            200: RowCommentsResponseSerializer,
            400: CommentErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        validation_error_response=invalid,
        operation_id="dataset_row_comments_list",
    )
    @primary_required
    def get(self, request, dataset_id, row_id):
        self.load_dataset(dataset_id)
        query = request.validated_query_data
        run_id = query.get("run_id")
        row, example = self.target(row_id, run_id, query.get("version"))
        scope = {"example": example} if example else {"row": row}
        comments = list(self.comments().filter(**scope))
        if run_id != "all":
            comments = [
                c for c in comments if (str(c.run_id) if c.run_id else None) == run_id
            ]
        labels = self.labels()
        writable = self.writable and (example is not None or not row.deleted)
        items = threads(comments, writable, labels)
        mentioned = {id_ for thread in items for id_ in thread["mention_ids"]}
        result = {
            "threads": items,
            "open": open_count(items),
            "limits": LIMITS,
            # People who can read this workspace, and anyone mentioned here.
            "access": {
                id_: m["can_view"]
                for id_, m in self.members().items()
                if m["can_view"] or id_ in mentioned
            },
            "me": {
                **self.person,
                "is_admin": self.admin,
                "perms": {"view": writable, "edit": writable},
            },
            "run_id": run_id,
            "run_label": labels.get(run_id),
        }
        if example is None and row.deleted:
            result["read_only"] = (
                f"Row {row.order} is not in the latest version. Restore it to comment."
            )
        return success(result, RowCommentsResultSerializer)

    @validated_request(
        request_serializer=CommentCreateSerializer,
        responses={201: CommentResponseSerializer, 400: CommentErrorResponseSerializer},
        reject_unknown_fields=True,
        validation_error_response=invalid,
        operation_id="dataset_row_comments_create",
    )
    @primary_required
    @transaction.atomic
    def post(self, request, dataset_id, row_id):
        self.load_dataset(dataset_id)
        data = request.validated_data
        parent = None
        if data.get("parent_id"):
            parent = (
                self.comments()
                .select_for_update(of=("self",))
                .filter(id=data["parent_id"], parent__isnull=True)
                .first()
            )
            if parent is None:
                raise CommentError("That thread doesn't exist on this row.")
        run_id = parent.run_id if parent else data.get("run_id")
        row, example = self.target(row_id, run_id)
        if parent and (
            parent.row_id != getattr(row, "id", None)
            or parent.example_id != getattr(example, "id", None)
            or data.get("run_id", run_id) != run_id
        ):
            raise CommentError("That thread doesn't exist on this row.")
        anchor = parent.payload["anchor"] if parent else data.get("anchor")
        if anchor is None:
            anchor = {"kind": "row"}
        if (
            not isinstance(anchor, dict)
            or anchor.get("kind") not in ("row", "field", "step")
            or (anchor["kind"] == "field" and not anchor.get("column_id"))
            or (anchor["kind"] == "step" and not anchor.get("span_id"))
        ):
            raise CommentError("Unknown anchor.")
        comment = DatasetRowComment.objects.create(
            row=row,
            example=example,
            parent=parent,
            run_id=run_id,
            payload={
                "anchor": anchor,
                "author": self.person,
                "body": data["body"],
                "mentions": self.mentions(data["body"]),
                "reactions": {},
                "resolved": False,
                "resolved_by": None,
                "resolved_at": None,
                "edited_at": None,
                "deleted": False,
            },
        )
        return success(record(comment), status=201)


class DatasetRowCommentView(CommentView):
    def comment(self, row_id, comment_id):
        comment = (
            self.comments()
            .select_for_update(of=("self",))
            .filter(id=comment_id)
            .first()
        )
        if comment is None or comment.payload["deleted"]:
            raise CommentError("Comment not found", 404)
        row, example = self.target(row_id, comment.run_id)
        if comment.row_id != getattr(row, "id", None) or comment.example_id != getattr(
            example, "id", None
        ):
            raise CommentError("Comment not found", 404)
        return comment

    @validated_request(
        request_serializer=CommentPatchSerializer,
        responses={200: CommentResponseSerializer, 400: CommentErrorResponseSerializer},
        reject_unknown_fields=True,
        validation_error_response=invalid,
        operation_id="dataset_row_comments_update",
    )
    @primary_required
    @transaction.atomic
    def patch(self, request, dataset_id, row_id, comment_id):
        self.load_dataset(dataset_id)
        comment = self.comment(row_id, comment_id)
        data, payload = request.validated_data, comment.payload
        at = timezone.now().isoformat()
        if "body" in data:
            if payload["author"]["id"] != self.person["id"]:
                raise CommentError("Only the author can edit a comment.", 403)
            payload.update(
                body=data["body"], mentions=self.mentions(data["body"]), edited_at=at
            )
        elif "resolved" in data:
            if comment.parent_id:
                raise CommentError("Resolve the thread from its first comment.")
            payload.update(
                resolved=data["resolved"],
                resolved_by=self.person if data["resolved"] else None,
                resolved_at=at if data["resolved"] else None,
            )
        else:
            reaction = data["react"]
            ids = payload["reactions"].get(reaction, [])
            if self.person["id"] in ids:
                ids.remove(self.person["id"])
            else:
                ids.append(self.person["id"])
            if ids:
                payload["reactions"][reaction] = ids
            else:
                payload["reactions"].pop(reaction, None)
        comment.save(update_fields=["payload"])
        return success(record(comment))

    @validated_request(
        responses={
            200: CommentDeletedResponseSerializer,
            400: CommentErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        operation_id="dataset_row_comments_delete",
    )
    @primary_required
    @transaction.atomic
    def delete(self, request, dataset_id, row_id, comment_id):
        self.load_dataset(dataset_id)
        comment = self.comment(row_id, comment_id)
        if comment.payload["author"]["id"] != self.person["id"] and not self.admin:
            raise CommentError(
                "Only the author or a workspace admin can delete a comment.", 403
            )
        comment.payload.update(deleted=True, body="", mentions=[], reactions={})
        comment.save(update_fields=["payload"])
        return success({"deleted": True})


class DatasetCommentsView(CommentView):
    @validated_request(
        query_serializer=CommentSummaryQuerySerializer,
        responses={
            200: CommentSummaryResponseSerializer,
            400: CommentErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        validation_error_response=invalid,
        operation_id="dataset_comments_summary",
    )
    @primary_required
    def get(self, request, dataset_id):
        self.load_dataset(dataset_id)
        query = request.validated_query_data
        grouped = defaultdict(list)
        # Each number here opens the grid on those rows; it hides archived rows.
        shown = shown_rows(Row.objects.filter(dataset=self.dataset, deleted=False))
        for comment in self.comments().filter(row__in=shown.order_by()):
            if "run_id" not in query or query["run_id"] == (
                str(comment.run_id) if comment.run_id else None
            ):
                grouped[comment.row_id].append(comment)
        result = {
            "rows": [],
            "row_ids": [],
            "total_open": 0,
            "open_rows": 0,
            "mentions_of_me": 0,
            "mention_row_ids": [],
        }
        status = query["status"]
        if status not in {"open", "resolved", "all"}:
            status = "open"
        for row_id, comments in sorted(
            grouped.items(), key=lambda pair: (pair[1][0].row.order, str(pair[0]))
        ):
            items = threads(comments, self.writable, {})
            opened = open_count(items)
            resolved = sum(
                t["root"]["resolved"] and not t["root"]["deleted"] for t in items
            )
            mentioning = sum(
                not c.payload["deleted"]
                and any(m["id"] == self.person["id"] for m in c.payload["mentions"])
                for c in comments
            )
            result["total_open"] += opened
            result["open_rows"] += bool(opened)  # type: ignore[operator]
            result["mentions_of_me"] += mentioning  # type: ignore[operator]
            if mentioning:
                result["mention_row_ids"].append(str(row_id))  # type: ignore[attr-defined]
            counts = {"open": opened, "resolved": resolved, "all": len(items)}
            if not counts[status] or (query.get("mentions") == "me" and not mentioning):
                continue
            result["rows"].append(  # type: ignore[attr-defined]
                {
                    "row_id": row_id,
                    "n": comments[0].row.order,
                    "open": opened,
                    "resolved": resolved,
                    "total": len(items),
                    "latest_at": max(c.created_at for c in comments),
                }
            )
            result["row_ids"].append(str(row_id))  # type: ignore[attr-defined]
        return success(result, CommentSummaryResultSerializer)
