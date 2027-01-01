"""Remote eval authoring, one-row tests and background run scoring.

Every route resolves the caller's organization and workspace first; a scorer,
dataset row, run or job of another organization or workspace answers 404.
"""

import copy
import secrets
from datetime import timedelta
from urllib.parse import urlsplit

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from agentcc.permissions import RefusesSupportWritesMixin
from integrations.services.credentials import CredentialManager
from model_hub.models.choices import OwnerChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.models.remote_eval import RemoteEvalConfig, RemoteEvalJob
from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.serializers.remote_eval import (
    RemoteDetailQuerySerializer,
    RemoteDetailResponseSerializer,
    RemoteJobResponseSerializer,
    RemoteSaveSerializer,
    RemoteScoreRunResponseSerializer,
    RemoteScoreRunSerializer,
    RemoteTestResponseSerializer,
    RemoteTestSerializer,
)
from model_hub.services.remote_eval import (
    call_scorer,
    mapped_inputs,
    prepare_definition,
    public_auth,
    validate_task_budget,
)
from model_hub.services.remote_eval_runs import (
    options,
    run_inputs,
    scoped_runs,
    selected_run,
)
from model_hub.utils.eval_validators import validate_eval_name
from model_hub.utils.remote_address import (
    reads_full_addresses,
    shortened_definition,
)
from model_hub.utils.workspace_scope import request_organization, request_workspace
from tfc.utils.api_contracts import validated_request


def remote_scope(request):
    """The caller's organization and workspace; 404 unless both are bound."""
    org = request_organization(request)
    workspace = request_workspace(request)
    if org is None or workspace is None or workspace.organization_id != org.id:
        raise NotFound("Workspace not found.")
    return org, workspace


def validated(serializer_class, data):
    serializer = serializer_class(data=data)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


def templates(request):
    org, workspace = remote_scope(request)
    return EvalTemplate.no_workspace_objects.filter(
        organization=org,
        workspace=workspace,
        deleted=False,
        owner=OwnerChoices.USER.value,
        eval_type="remote",
    )


def scoped_template(request, template_id, *, lock=False):
    # Fetch the definition and encrypted credential in one database snapshot;
    # an editor changing the URL must not pair its new secret with the old URL.
    queryset = templates(request).select_related("remote_credentials")
    if lock:
        queryset = queryset.select_for_update(of=("self",))
    template = queryset.filter(id=template_id).first()
    if template is None:
        raise NotFound("Remote scorer not found.")
    return template


def credentials_of(template):
    try:
        return CredentialManager.decrypt(
            bytes(template.remote_credentials.encrypted_credentials)
        )
    except (RemoteEvalConfig.DoesNotExist, ValueError):
        raise ValidationError(
            "Scorer credentials are unavailable; re-enter them in the editor."
        ) from None


def detail_of(template, request):
    remote = copy.deepcopy(template.config["remote"])
    remote["auth"] = public_auth(remote.get("auth", {}))
    if not reads_full_addresses(request):
        remote = shortened_definition(remote)
    return {
        "id": str(template.id),
        "name": template.name,
        "description": template.description or "",
        "eval_type": "remote",
        "pass_threshold": template.pass_threshold,
        "remote": remote,
        "version": template.config.get("remote_version", "V1"),
        "host": urlsplit(remote["url"]).hostname,
        "signing": {"previous_valid_until": remote["auth"].get("previous_valid_until")},
    }


def save_definition(template, remote, credentials, request):
    template.config = {
        **(template.config or {}),
        "remote": remote,
        "eval_type_id": "RemoteEvaluator",
        "required_keys": ["output", *remote.get("mapping", {})],
    }
    output = remote.get("output", {}).get("type", "score")
    template.output_type_normalized = (
        "pass_fail" if output == "pass_fail" else "percentage"
    )
    template.choice_scores = {
        choice["label"]: choice["score"]
        for choice in remote.get("output", {}).get("choices", [])
    }
    template.proxy_agi = False
    try:
        template.save()
    except DjangoValidationError:
        raise ValidationError(
            "The evaluation name or definition is invalid or already exists."
        ) from None
    RemoteEvalConfig.objects.update_or_create(
        template=template,
        defaults={"encrypted_credentials": CredentialManager.encrypt(credentials)},
    )
    snapshot = copy.deepcopy(template.config)
    snapshot.pop("remote_version_id", None)
    snapshot.pop("remote_version", None)
    version = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        prompt_messages=[],
        config_snapshot=snapshot,
        user=request.user,
        organization=template.organization,
        workspace=template.workspace,
        make_default=True,
    )
    template.config["remote_version_id"] = str(version.id)
    template.config["remote_version"] = f"V{version.version_number}"
    template.save(update_fields=["config"])


class RemoteCreateView(RefusesSupportWritesMixin, APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=RemoteSaveSerializer,
        responses={200: RemoteDetailResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
        operation_id="eval_template_remote_create",
        operation_description=(
            "Create a remote scorer: an HTTPS service that scores one row. "
            "A signed scorer's secret is returned once."
        ),
    )
    def post(self, request):
        org, workspace = remote_scope(request)
        data = request.validated_data
        if "remote" not in data or "name" not in data:
            raise ValidationError("Name and remote definition are required.")
        try:
            name = validate_eval_name(data["name"])
        except ValueError as exc:
            raise ValidationError(str(exc)) from None
        remote, credentials, secret = prepare_definition(data["remote"], new=True)
        with transaction.atomic():
            template = EvalTemplate(
                name=name,
                description=data.get("description", ""),
                organization=org,
                workspace=workspace,
                eval_type="remote",
                owner=OwnerChoices.USER.value,
                pass_threshold=data.get("pass_threshold", 0.5),
            )
            save_definition(template, remote, credentials, request)
        result = detail_of(template, request)
        if secret:
            result["signing_secret"] = secret
        return Response({"result": result})


class RemoteDetailView(RefusesSupportWritesMixin, APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=RemoteDetailQuerySerializer,
        responses={200: RemoteDetailResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        operation_id="eval_template_remote_read",
        operation_description=(
            "A remote scorer's definition without credentials; ?for= adds the "
            "runs it can score, a run's call count, or rows to test on."
        ),
    )
    def get(self, request, template_id):
        template = scoped_template(request, template_id)
        result = detail_of(template, request)
        query = request.validated_query_data
        mode = query.get("for")
        org, workspace = remote_scope(request)
        if mode == "score-run":
            result["score_run_options"] = options(org.id, workspace.id)
        elif mode == "score-run-calls":
            raw = {"run_id": query.get("run_id")}
            if query.get("row_ids"):
                raw["row_ids"] = query["row_ids"].split(",")
            data = validated(RemoteScoreRunSerializer, raw)
            _, count = selected_run(
                org.id,
                workspace.id,
                data["run_id"],
                data.get("row_ids"),
                count_only=True,
            )
            result["score_run_calls"] = {"calls": count, "cells": count}
        elif mode == "test":
            result["test_rows"] = []
            datasets = Dataset.no_workspace_objects.filter(
                organization=org, workspace=workspace, deleted=False
            ).order_by("name")[:50]
            for dataset in datasets:
                rows = Row.no_workspace_objects.filter(
                    dataset=dataset, deleted=False
                ).order_by("order")[:50]
                result["test_rows"].append(
                    {
                        "dataset_id": str(dataset.id),
                        "dataset_name": dataset.name,
                        "rows": [
                            {
                                "id": str(row.id),
                                "label": f"Row {row.order + 1}",
                                "preview": "",
                            }
                            for row in rows
                        ],
                    }
                )
        return Response({"result": result})

    @validated_request(
        request_serializer=RemoteSaveSerializer,
        responses={200: RemoteDetailResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
        operation_id="eval_template_remote_update",
        operation_description=(
            "Edit a remote scorer or rotate its signing secret. A changed "
            "destination or identity needs its credential typed again."
        ),
    )
    def patch(self, request, template_id):
        data = request.validated_data
        with transaction.atomic():
            template = scoped_template(request, template_id, lock=True)
            old = template.config["remote"]
            remote, credentials, secret = prepare_definition(
                data.get("remote", old), old, credentials_of(template), new=True
            )
            if data.get("rotate_secret"):
                if remote["auth"]["kind"] != "hmac":
                    raise ValidationError(
                        "Only signed scorers have a signing secret to rotate."
                    )
                secret = secrets.token_urlsafe(32)
                credentials["previous_secret"] = credentials["signing_secret"]
                credentials["previous_valid_until"] = (
                    timezone.now() + timedelta(hours=24)
                ).timestamp()
                credentials["signing_secret"] = secret
                remote["auth"]["previous_valid_until"] = (
                    timezone.now() + timedelta(hours=24)
                ).isoformat()
            for field in ("description", "pass_threshold"):
                if field in data:
                    setattr(template, field, data[field])
            save_definition(template, remote, credentials, request)
        result = detail_of(template, request)
        if secret:
            result["signing_secret"] = secret
        return Response({"result": result})


class RemoteTestView(RefusesSupportWritesMixin, APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=RemoteTestSerializer,
        responses={200: RemoteTestResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
        operation_id="eval_template_remote_test",
        operation_description=(
            "Call a saved or unsaved remote scorer once, on typed inputs or one "
            "dataset row, and show the redacted request, answer and verdict."
        ),
    )
    def post(self, request):
        org, workspace = remote_scope(request)
        data = request.validated_data
        template = (
            scoped_template(request, data["template_id"])
            if data.get("template_id")
            else None
        )
        if template is None and "remote" not in data:
            raise ValidationError("A saved scorer or remote definition is required.")
        old = template.config["remote"] if template else None
        remote, credentials, _ = prepare_definition(
            data.get("remote", old),
            old,
            credentials_of(template) if template else None,
        )
        inputs = data.get("inputs", {})
        if data.get("row_id") or data.get("dataset_id"):
            row = Row.no_workspace_objects.filter(
                id=data.get("row_id"),
                dataset_id=data.get("dataset_id"),
                deleted=False,
                dataset__organization=org,
                dataset__workspace=workspace,
                dataset__deleted=False,
            ).first()
            if row is None:
                raise NotFound("Dataset row not found.")
            cells = dict(
                Cell.no_workspace_objects.filter(
                    row=row, dataset_id=row.dataset_id, deleted=False
                ).values_list("column_id", "value")
            )
            columns = Column.no_workspace_objects.filter(
                dataset_id=row.dataset_id, deleted=False
            )
            # As a run sends a row (run_inputs): a saved version keeps the
            # dataset's own columns. A mapping may name any column, or its id.
            if remote.get("mapping"):
                by_id = {str(c.id): cells.get(c.id, "") for c in columns}
                named = {c.name: by_id[str(c.id)] for c in columns}
                inputs = mapped_inputs(remote, {**by_id, **named})
            else:
                own = columns.filter(source=SourceChoices.OTHERS.value)
                inputs = {c.name: cells.get(c.id, "") for c in own}
        result = call_scorer(
            remote,
            credentials,
            inputs,
            data.get("output", ""),
            data.get("pass_threshold", template.pass_threshold if template else 0.5),
        )
        return Response({"result": result})


class RemoteScoreRunView(RefusesSupportWritesMixin, APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=RemoteScoreRunSerializer,
        responses={
            202: RemoteScoreRunResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
        operation_id="eval_template_remote_score_run",
        operation_description=(
            "Queue a background job that scores a settled run's rows (all, or "
            "row_ids) with the remote scorer into a new child run. The source "
            "run is never modified."
        ),
    )
    def post(self, request, template_id):
        from model_hub.tasks.remote_eval import score_remote_run

        template = scoped_template(request, template_id)
        data = request.validated_data
        run, items = selected_run(
            template.organization_id,
            template.workspace_id,
            data["run_id"],
            data.get("row_ids"),
        )
        remote = copy.deepcopy(template.config["remote"])
        validate_task_budget(remote, len(items))
        # Validate all mappings before admitting a billable job.
        for item in items:
            run_inputs(remote, run, item)
        with transaction.atomic():
            job = RemoteEvalJob.objects.create(
                template=template,
                run=run,
                definition={
                    "remote": remote,
                    "pass_threshold": template.pass_threshold,
                    "version_id": template.config["remote_version_id"],
                },
                encrypted_credentials=CredentialManager.encrypt(
                    credentials_of(template)
                ),
                row_ids=list(dict.fromkeys(str(item.example_id) for item in items)),
                total=len(items),
            )

            def enqueue():
                try:
                    score_remote_run.delay(str(job.id))
                except Exception:  # noqa: BLE001 - queue boundary; the job is marked failed instead
                    RemoteEvalJob.objects.filter(id=job.id).update(
                        status="failed", error="Could not queue remote scoring."
                    )

            transaction.on_commit(enqueue)
        return Response(
            {"result": {"job_id": str(job.id), "status": "queued"}}, status=202
        )


class RemoteJobView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        responses={200: RemoteJobResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        operation_id="eval_template_remote_job_read",
        operation_description=(
            "Progress of a remote scoring job; when done, the child run and "
            "each row's verdict."
        ),
    )
    def get(self, request, job_id):
        org, workspace = remote_scope(request)
        job = RemoteEvalJob.objects.filter(
            id=job_id,
            template__in=templates(request),
            run__in=scoped_runs(org.id, workspace.id),
        ).first()
        if job is None:
            raise NotFound("Remote scoring job not found.")
        # A killed worker cannot leave a permanently spinning browser. We do not
        # replay calls after a loss because the remote service may have billed them.
        if job.status in (
            "queued",
            "calling",
            "scoring",
        ) and job.updated_at < timezone.now() - timedelta(hours=1):
            RemoteEvalJob.objects.filter(
                id=job.id, status=job.status, updated_at=job.updated_at
            ).update(
                status="failed",
                error="Remote scoring worker stopped; start a new job to retry.",
            )
            job.refresh_from_db()
        return Response(
            {
                "result": {
                    "job_id": str(job.id),
                    "status": job.status,
                    "sent": job.sent,
                    "total": job.total,
                    "failed": job.failed,
                    "result": job.result,
                    "error": job.error,
                }
            }
        )
