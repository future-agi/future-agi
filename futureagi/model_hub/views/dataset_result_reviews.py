"""Rubric review queues and narrow, revocable outside-review capabilities."""

import hashlib
import json
import math
import random
import secrets
from datetime import timedelta
from types import SimpleNamespace

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.views import APIView

from agentcc.permissions import RefusesSupportWritesMixin
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueLabel,
    QueueItem,
    ReviewAnswer,
    ReviewInvite,
    ReviewResultItem,
    annotation_queue_effective_roles,
)
from model_hub.models.dataset_versions import DatasetVersionItem
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.experiments import ExperimentRunItem
from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.serializers.dataset_result_reviews import (
    EmptyReviewSerializer,
    InviteApproveSerializer,
    InviteCreateSerializer,
    InviteQuerySerializer,
    PublicReviewItemResponseSerializer,
    PublicReviewPageResponseSerializer,
    PublicReviewSavedResponseSerializer,
    ResultReviewCapabilitiesResponseSerializer,
    ResultReviewCreatedResponseSerializer,
    ResultReviewSerializer,
    ReviewInviteDetailResponseSerializer,
    ReviewInviteRevokedResponseSerializer,
    ReviewInvitesCreatedResponseSerializer,
    ReviewInvitesPageResponseSerializer,
    ReviewSubmitSerializer,
)
from model_hub.services.dataset_public_link import _policy as sharing_policy
from model_hub.services.dataset_public_link import closes_at
from model_hub.services.experiment_run_writes import RunWriteError
from model_hub.services.results_catalog import live_runs
from model_hub.services.results_grid import native_example_view
from model_hub.utils.annotation_queue_helpers import assign_items_to_all_annotators
from model_hub.utils.json_parser import BoundedJSONParser
from model_hub.views.dataset_collab_assignments import AssignmentScopeView, success
from model_hub.views.develop_dataset import (
    _request_dataset_queryset,
    _request_organization,
)
from tfc.middleware.workspace_context import get_current_workspace
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request

MAX_ITEMS = 500
PAIR_OPTIONS = {"A", "Tie", "B"}
# No page shows a team what outside reviewers answered, and the web app has no
# route for their link: no link is made or offered until both exist.
OUTSIDE_REVIEW_LINKS = False


def is_pair_label(label):
    """The categorical preference label (settings.kind == "pairwise")."""
    settings = label.settings or {}
    options = settings.get("options")
    return (
        label.type == "categorical"
        and settings.get("kind") == "pairwise"
        and not settings.get("multi_choice")
        and isinstance(options, list)
        and {o.get("label") for o in options if isinstance(o, dict)} == PAIR_OPTIONS
    )


def queue_scope(request, queue_id, *, write=False):
    workspace = getattr(request, "workspace", None) or get_current_workspace()
    organization = _request_organization(request)
    if (
        not workspace
        or not organization
        or workspace.organization_id != organization.id
        or not request.user.can_access_workspace(workspace)
    ):
        raise NotFound("Queue not found")
    queue = AnnotationQueue.no_workspace_objects.filter(
        pk=queue_id,
        workspace=workspace,
        organization=organization,
        deleted=False,
        dataset__in=_request_dataset_queryset(request),
    ).first()
    if queue is None:
        raise NotFound("Queue not found")
    if write and not request.user.can_write_to_workspace(workspace):
        raise PermissionDenied("You need edit access to this workspace.")
    if write:
        from model_hub.services.dataset_share import effective_access

        if not effective_access(request, queue.dataset)[3]["edit"]:
            raise PermissionDenied("You need edit access to this dataset.")
    if "manager" not in annotation_queue_effective_roles(queue, request.user):
        raise PermissionDenied("Only queue managers can share reviews.")
    return queue


def review_items(queue):
    # Do not trust arbitrary metadata from the generic queue-item update API.
    live = live_runs(queue.dataset)
    return QueueItem.no_workspace_objects.filter(
        Q(review_result__pair_run__isnull=True) | Q(review_result__pair_run__in=live),
        queue=queue,
        deleted=False,
        organization_id=queue.organization_id,
        workspace_id=queue.workspace_id,
        review_result__run__in=live,
    ).order_by("order", "id")


def queue_labels(queue):
    return AnnotationsLabels.no_workspace_objects.filter(
        queue_memberships__queue=queue,
        queue_memberships__deleted=False,
        organization_id=queue.organization_id,
        workspace_id=queue.workspace_id,
        deleted=False,
    ).order_by("id")


def label_projection(label):
    # No auto-annotation prompts, project identifiers or unrelated label metadata.
    keys = {
        "kind",
        "options",
        "multi_choice",
        "min",
        "max",
        "step_size",
        "display_type",
        "no_of_stars",
        "min_length",
        "max_length",
        "placeholder",
    }
    return {
        "id": str(label.id),
        "name": label.name,
        "type": label.type,
        "allow_notes": label.allow_notes,
        "settings": {k: v for k, v in (label.settings or {}).items() if k in keys},
    }


class DatasetResultReviewsView(AssignmentScopeView):
    @validated_request(
        query_serializer=EmptyReviewSerializer,
        responses={
            200: ResultReviewCapabilitiesResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def get(self, request, dataset_id):
        return success(
            {
                "modes": ["rubric", "pairwise"],
                "max_items": MAX_ITEMS,
                "outside_reviews": OUTSIDE_REVIEW_LINKS,
                "corrections": False,
            }
        )

    def shown_examples(self, run, examples):
        """Each example's input and expected answer, named as the results page does.

        An experiment run here stores its values by column id, with the expected
        answer among them; other examples are stored as they are shown.
        """
        try:
            view = native_example_view(
                SimpleNamespace(runs=[run], dataset=self.dataset)
            )
        except RunWriteError as exc:
            raise ValidationError(
                "This run can't be reviewed: its experiment is no longer complete."
            ) from exc
        shown = {}
        for pk, example in examples.items():
            inputs, expected = (
                view(example) if view else (example.input, {"value": example.expected})
            )
            shown[pk] = {"input": inputs, "expected": expected["value"]}
        return shown

    @validated_request(
        query_serializer=EmptyReviewSerializer,
        request_serializer=ResultReviewSerializer,
        responses={
            201: ResultReviewCreatedResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @primary_required
    @transaction.atomic
    def post(self, request, dataset_id):
        if not self.can_edit:
            raise PermissionDenied("You need edit access to this dataset.")
        self.lock_dataset(request)
        data = request.validated_data
        pair = data["mode"] == "pairwise"
        run = live_runs(self.dataset).filter(pk=data["run_id"]).first()
        if run is None:
            raise NotFound("Run not found")
        run_b = None
        if pair:
            run_b = live_runs(self.dataset).filter(pk=data["run_b_id"]).first()
            if run_b is None:
                raise NotFound("Run not found")
        examples = {
            str(e.example_id): e
            for e in DatasetVersionItem.no_workspace_objects.filter(
                legacy_row__dataset=self.dataset,
                legacy_row__deleted=False,
                dataset_version=run.dataset_version,
                deleted=False,
                example_id__in=data["example_ids"],
            )
        }

        def first_trials(target):
            return {
                str(r.example_id): r
                for r in ExperimentRunItem.no_workspace_objects.filter(
                    run=target,
                    deleted=False,
                    example_id__in=data["example_ids"],
                    trial_number=1,
                    status="completed",
                )
            }

        results = first_trials(run)
        results_b = first_trials(run_b) if pair else {}
        ids = [str(pk) for pk in data["example_ids"]]
        if (
            set(ids) != set(examples)
            or set(ids) != set(results)
            or (pair and set(ids) != set(results_b))
        ):
            raise NotFound(
                "Selected examples need a live dataset row and a completed "
                "first-trial result on " + ("both runs." if pair else "this run.")
            )
        labels = list(
            AnnotationsLabels.no_workspace_objects.filter(
                id__in=data["label_ids"],
                organization=self.dataset.organization,
                workspace=self.workspace,
                deleted=False,
                project__isnull=True,
                type__in=["text", "numeric", "star", "categorical", "thumbs_up_down"],
            )
        )
        if len(labels) != len(data["label_ids"]):
            raise NotFound("Label not found")
        if pair and not is_pair_label(labels[0]):
            raise ValidationError("A pairwise review needs the preference label.")
        if not pair and any(
            (label.settings or {}).get("kind") == "pairwise" for label in labels
        ):
            raise ValidationError("The preference label belongs to a pairwise review.")
        shown = self.shown_examples(run, examples)
        if pair:
            content = {
                pk: {
                    **shown[pk],
                    "output_a": results[pk].output,
                    "output_b": results_b[pk].output,
                }
                for pk in ids
            }
        else:
            content = {pk: {**shown[pk], "output": results[pk].output} for pk in ids}
        if len(json.dumps(content).encode()) > 2_000_000:
            raise ValidationError(
                "Selected result content exceeds 2 MB. Select fewer items."
            )
        metadata = {
            "kind": "experiment_review",
            "mode": data["mode"],
            "dataset_id": str(self.dataset.id),
            "run_id": str(run.id),
        }
        if pair:
            # The keys the review pages already read to find a pair's queue.
            metadata["run_a"] = str(run.id)
            metadata["run_b"] = str(run_b.id)  # type: ignore[union-attr]
            metadata["blind"] = bool(data["blind"])
        if data.get("queue_id"):
            queue = queue_scope(request, data["queue_id"], write=True)
            if queue.dataset_id != self.dataset.id or queue.metadata != metadata:
                raise NotFound("Matching review queue not found")
            if set(queue_labels(queue).values_list("id", flat=True)) != set(
                data["label_ids"]
            ):
                raise ValidationError("The queue's labels differ from this review.")
            if queue.status != "active":
                raise ValidationError("Activate the queue before adding results.")
        else:
            if AnnotationQueue.no_workspace_objects.filter(
                organization=self.dataset.organization,
                dataset=self.dataset,
                name__iexact=data["name"],
                deleted=False,
            ).exists():
                raise ValidationError("A queue with this name already exists.")
            from model_hub.views.annotation_queues import (
                _check_annotation_queue_create_limit,
            )

            _check_annotation_queue_create_limit(
                self.dataset.organization, self.workspace
            )
            queue = AnnotationQueue.objects.create(
                name=data["name"],
                instructions=data["instructions"],
                dataset=self.dataset,
                organization=self.dataset.organization,
                workspace=self.workspace,
                created_by=request.user,
                metadata=metadata,
                status="active",
            )
            AnnotationQueueLabel.objects.bulk_create(
                [
                    AnnotationQueueLabel(
                        queue=queue, label=label, required=True, order=i
                    )
                    for i, label in enumerate(labels)
                ]
            )
        existing = {
            str(i.review_result.example_id): i
            for i in review_items(queue).select_related("review_result")
        }
        missing = [pk for pk in ids if pk not in existing]
        if len(existing) + len(missing) > MAX_ITEMS:
            raise ValidationError("A result review can contain at most 500 items.")
        added = []
        for index, pk in enumerate(missing, start=len(existing)):
            if pair:
                content[pk]["left"] = (
                    secrets.choice(["A", "B"]) if metadata["blind"] else "A"
                )
            item = QueueItem.objects.create(
                queue=queue,
                source_type="dataset_row",
                dataset_row=examples[pk].legacy_row,
                organization=queue.organization,
                workspace=queue.workspace,
                order=index,
                metadata={**metadata, "example_id": pk, "content": content[pk]},
            )
            ReviewResultItem.objects.create(
                item=item,
                run=run,
                pair_run=run_b,
                example_id=pk,
                content=content[pk],
            )
            added.append(item)
            existing[pk] = item
        assign_items_to_all_annotators(queue, added)
        return success(
            {
                "queue_id": str(queue.id),
                "name": queue.name,
                "added": len(added),
                "item_ids": [str(existing[pk].id) for pk in ids],
            },
            201,
        )


def progress(invite):
    ids = [
        str(pk)
        for pk in review_items(invite.queue)
        .filter(id__in=invite.item_ids)
        .values_list("id", flat=True)
    ]
    done = {
        str(pk)
        for pk in invite.answers.filter(item_id__in=ids).values_list(
            "item_id", flat=True
        )
    }
    return (
        ids,
        {"done": len(done), "total": len(ids)},
        next((pk for pk in ids if pk not in done), None),
    )


def invite_projection(invite, policy, token=None):
    _, counts, _ = progress(invite)
    closes = closes_at(invite, policy)
    state = (
        "revoked"
        if invite.revoked_at
        else "expired"
        if closes <= timezone.now()
        else "done"
        if counts["done"] == counts["total"]
        else "active"
    )
    return {
        "id": str(invite.id),
        "email": invite.email,
        "status": state,
        "progress": counts,
        "expires_at": closes,
        "last_seen_at": invite.last_seen_at,
        "url_path": f"/review/{token}" if token else None,
    }


def invite_policy(policy):
    longest = policy.max_days if policy else 30
    return {
        "org_name": "your workspace",
        "expiry_days": [day for day in (1, 7, 14) if day < longest] + [longest],
        "defaults": {"expires_in_days": min(7, longest), "seed": 0, "percent": 100},
        "requires_approval": False,
    }


class QueueReviewInvitesView(RefusesSupportWritesMixin, APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [BoundedJSONParser]

    @validated_request(
        query_serializer=InviteQuerySerializer,
        responses={
            200: ReviewInvitesPageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @primary_required
    def get(self, request, queue_id):
        queue = queue_scope(request, queue_id)
        query = request.validated_query_data
        invitations = queue.review_invites.order_by("-created_at", "id")
        total = invitations.count()
        offset, limit = query["offset"], query["limit"]
        policy = sharing_policy(queue.workspace_id)
        return success(
            {
                "invites": [
                    invite_projection(i, policy)
                    for i in invitations[offset : offset + limit]
                ],
                "total": total,
                "offset": offset,
                "limit": limit,
                "pending_approval": False,
                "policy": invite_policy(policy),
                "sampling": {
                    "filters": [
                        {
                            "key": "all",
                            "label": "All items",
                            "count": review_items(queue).count(),
                        }
                    ]
                },
                "can_invite": OUTSIDE_REVIEW_LINKS
                and bool(policy and policy.public_links)
                and request.user.can_write_to_workspace(queue.workspace),
                "can_approve": False,
            }
        )

    @validated_request(
        query_serializer=EmptyReviewSerializer,
        request_serializer=InviteCreateSerializer,
        responses={
            201: ReviewInvitesCreatedResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @primary_required
    @transaction.atomic
    def post(self, request, queue_id):
        queue = queue_scope(request, queue_id, write=True)
        if not OUTSIDE_REVIEW_LINKS:
            raise PermissionDenied("Links for outside reviewers are not available yet.")
        # The workspace's public links switch covers outside reviews too.
        policy = sharing_policy(queue.workspace_id)
        if policy is None or not policy.public_links:
            shown_name = queue.workspace.display_name or queue.workspace.name
            raise PermissionDenied(f"Public links are off for {shown_name}.")
        if request.validated_data["expires_in_days"] > policy.max_days:
            raise ValidationError(
                f"Public links last at most {policy.max_days} days here."
            )
        AnnotationQueue.no_workspace_objects.select_for_update().get(pk=queue.id)
        if queue.status != "active" or queue.metadata.get("mode") not in {
            "rubric",
            "pairwise",
        }:
            raise ValidationError("Only active result reviews can be shared.")
        ids = [
            str(pk)
            for pk in review_items(queue).values_list("id", flat=True)[: MAX_ITEMS + 1]
        ]
        if not ids or len(ids) > MAX_ITEMS:
            raise ValidationError("Select a review with 1 to 500 items.")
        if not queue_labels(queue).exists():
            raise ValidationError("This review has no labels.")
        data = request.validated_data
        sample = data["sample"]
        random.Random(sample["seed"]).shuffle(ids)
        size = len(ids)
        if sample["mode"] == "count":
            size = min(size, sample["value"])
        elif sample["mode"] == "percent":
            size = max(1, math.floor(size * sample["value"] / 100 + 0.5))
        ids = ids[:size]
        emails = data["emails"]
        if sample["split"] == "split" and len(ids) < len(emails):
            raise ValidationError("Each reviewer needs at least one item.")
        created = []
        for index, email in enumerate(emails):
            token = secrets.token_urlsafe(32)
            invitation = ReviewInvite.objects.create(
                queue=queue,
                email=email,
                token_hash=hashlib.sha256(token.encode()).hexdigest(),
                item_ids=ids[index :: len(emails)]
                if sample["split"] == "split"
                else ids,
                expires_at=timezone.now() + timedelta(days=data["expires_in_days"]),
            )
            created.append(invite_projection(invitation, policy, token))
        response = success({"invites": created, "pending_approval": False}, 201)
        response["Cache-Control"] = "no-store"
        return response


class QueueReviewInviteDetailView(RefusesSupportWritesMixin, APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [BoundedJSONParser]

    def invitation(self, request, queue_id, invite_id):
        queue = queue_scope(request, queue_id, write=True)
        invitation = (
            ReviewInvite.objects.select_for_update()
            .filter(queue=queue, pk=invite_id)
            .first()
        )
        if invitation is None:
            raise NotFound("Invite not found")
        return invitation

    @validated_request(
        query_serializer=EmptyReviewSerializer,
        request_serializer=InviteApproveSerializer,
        responses={
            200: ReviewInviteDetailResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @primary_required
    @transaction.atomic
    def patch(self, request, queue_id, invite_id):
        # Managers issue active links; this endpoint cannot revive a revoked link.
        invitation = self.invitation(request, queue_id, invite_id)
        policy = sharing_policy(invitation.queue.workspace_id)
        if invitation.revoked_at or closes_at(invitation, policy) <= timezone.now():
            raise ValidationError("Create a new link instead.")
        return success({"invite": invite_projection(invitation, policy)})

    @validated_request(
        query_serializer=EmptyReviewSerializer,
        request_serializer=EmptyReviewSerializer,
        responses={
            200: ReviewInviteRevokedResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @primary_required
    @transaction.atomic
    def delete(self, request, queue_id, invite_id):
        invitation = self.invitation(request, queue_id, invite_id)
        invitation.revoked_at = timezone.now()
        invitation.save(update_fields=["revoked_at"])
        return success({"revoked": True})


class PublicReviewView(APIView):
    # Possession of the URL is the only credential. Ignore browser JWT/session
    # auth (including expired credentials), and never bind a tenant from it.
    authentication_classes = []
    permission_classes = [AllowAny]
    parser_classes = [BoundedJSONParser]
    workspace_write_exempt = True

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        response["Referrer-Policy"] = "no-referrer"
        return response

    def invitation(self, token):
        if len(token) != 43:
            raise NotFound("Link not found")
        invite = (
            ReviewInvite.objects.select_for_update(of=("self",))
            .select_related("queue", "queue__dataset")
            .filter(
                token_hash=hashlib.sha256(token.encode()).hexdigest(),
                queue__deleted=False,
                queue__dataset__deleted=False,
                queue__workspace__deleted=False,
                queue__workspace__is_active=True,
            )
            .first()
        )
        if invite is None:
            raise NotFound("Link not found")
        # Read on every open, so switching public links off, or lowering how
        # long they may last, closes the links made before too. The role of the
        # person who made the link does not count here, only the workspace's rule.
        policy = sharing_policy(invite.queue.workspace_id)
        if invite.revoked_at or closes_at(invite, policy) <= timezone.now():
            error = NotFound("Link expired")
            error.status_code = 410
            raise error
        if policy is None or not policy.public_links:
            raise PermissionDenied(
                "Public links are turned off where this review was made. "
                "Ask the person who sent you the link."
            )
        return invite

    @validated_request(
        query_serializer=EmptyReviewSerializer,
        responses={
            200: PublicReviewPageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @primary_required
    @transaction.atomic
    def get(self, request, token):
        invite = self.invitation(token)
        ids, counts, next_id = progress(invite)
        invite.last_seen_at = timezone.now()
        invite.save(update_fields=["last_seen_at"])
        policy = sharing_policy(invite.queue.workspace_id)
        return success(
            {
                "org_name": "shared review",
                "dataset_name": invite.queue.name,
                "expires_at": closes_at(invite, policy),
                "progress": counts,
                "item_ids": ids,
                "next_item_id": next_id,
                "queue": {
                    "instructions": invite.queue.instructions,
                    "labels": [
                        label_projection(label) for label in queue_labels(invite.queue)
                    ],
                },
            }
        )


def public_content(result):
    """What an outside reviewer sees: never run identities or stored sides."""
    content = result.content
    if result.pair_run_id is None:
        return {
            **content,
            "mode": "rubric",
            "candidates": [
                {"slot": 1, "status": "completed", "output": content["output"]}
            ],
        }
    first = content.get("left", "A")
    outputs = {"A": content["output_a"], "B": content["output_b"]}
    return {
        "input": content["input"],
        "expected": content["expected"],
        "mode": "pairwise",
        "candidates": [
            {
                "slot": slot,
                "side": side,
                "status": "completed",
                "output": outputs[side],
            }
            for slot, side in enumerate((first, "B" if first == "A" else "A"), 1)
        ],
    }


class PublicReviewItemView(PublicReviewView):
    def item(self, invite, item_id):
        if str(item_id) not in invite.item_ids:
            raise NotFound("Item not found")
        item = (
            review_items(invite.queue)
            .select_related("review_result")
            .filter(pk=item_id)
            .first()
        )
        if item is None:
            raise NotFound("Item not found")
        return item

    @validated_request(
        query_serializer=EmptyReviewSerializer,
        responses={
            200: PublicReviewItemResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @primary_required
    @transaction.atomic
    def get(self, request, token, item_id):
        invite = self.invitation(token)
        item = self.item(invite, item_id)
        ids, _, _ = progress(invite)
        answer = invite.answers.filter(item=item).first()
        return success(
            {
                "item_id": str(item.id),
                "index": ids.index(str(item.id)) + 1,
                "total": len(ids),
                "content": public_content(item.review_result),
                "labels": [
                    label_projection(label) for label in queue_labels(invite.queue)
                ],
                "my_answer": {"values": answer.values} if answer else None,
            }
        )

    @validated_request(
        query_serializer=EmptyReviewSerializer,
        request_serializer=ReviewSubmitSerializer,
        responses={
            200: PublicReviewSavedResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @primary_required
    @transaction.atomic
    def post(self, request, token, item_id):
        from model_hub.views.annotation_queues import (
            _validate_annotation_value_for_label,
        )

        invite = self.invitation(token)
        item = self.item(invite, item_id)
        if invite.queue.status != "active":
            raise ValidationError("This review is not accepting answers.")
        labels = {str(label.id): label for label in queue_labels(invite.queue)}
        values = request.validated_data["values"]
        identities = [str(entry["label_id"]) for entry in values]
        if set(identities) != set(labels) or len(identities) != len(labels):
            raise ValidationError(
                "Answer every review label exactly once, and no other labels."
            )
        shapes = {
            "text": "text",
            "numeric": "value",
            "star": "rating",
            "categorical": "selected",
            "thumbs_up_down": "value",
        }
        for entry in values:
            label = labels[str(entry["label_id"])]
            value, key = entry["value"], shapes.get(label.type)
            if (
                not key
                or not isinstance(value, dict)
                or set(value) != {key}
                or value[key] in (None, "", [])
            ):
                raise ValidationError(
                    "Answer every review label using its value shape."
                )
            if isinstance(value[key], bool):
                raise ValidationError("Boolean values are not label answers.")
            if label.type == "categorical" and (
                not isinstance(value[key], list)
                or any(not isinstance(option, str) for option in value[key])
                or len(set(value[key])) != len(value[key])
            ):
                raise ValidationError(
                    "Selected options must be a list of distinct strings."
                )
            if label.type in {"numeric", "star"} and not isinstance(
                value[key], (int, float)
            ):
                raise ValidationError("Use a JSON number for this label.")
            if entry.get("notes") and not label.allow_notes:
                raise ValidationError("Notes are not enabled for this label.")
            try:
                _validate_annotation_value_for_label(label, value)
            except (ValueError, TypeError) as exc:
                raise ValidationError(str(exc)) from exc
            entry["label_id"] = str(entry["label_id"])
        ReviewAnswer.objects.update_or_create(
            invite=invite, item=item, defaults={"values": values}
        )
        _, counts, next_id = progress(invite)
        return success({"saved": True, "progress": counts, "next_item_id": next_id})
