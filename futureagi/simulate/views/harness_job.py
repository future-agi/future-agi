from __future__ import annotations

import json

from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.authentication import viewer_denied
from agentcc.permissions import RefusesSupportWritesMixin
from simulate.constants.hosted_harness import EGRESS_BLOCKED
from simulate.credential_validation import validate_google_service_account
from simulate.selectors.held_back import (
    coding_agent_failure_message,
    coding_agent_key,
    coding_agent_run,
    person_failure_message,
)
from simulate.serializers.harness_environment import (
    HarnessAgentCredentialsResponseSerializer,
    HarnessScenarioListQuerySerializer,
    HarnessScenarioListResponseSerializer,
)
from simulate.serializers.harness_job import (
    HARNESS_OPERATION_KEY,
    BuildSecretAnswerResponseSerializer,
    BuildSecretAnswerSerializer,
    HarnessBundleUploadResponseSerializer,
    HarnessBundleUploadSerializer,
    HarnessJobActionSerializer,
    HarnessJobAdjustmentSerializer,
    HarnessJobCreateSerializer,
    HarnessJobExtendSerializer,
    HarnessJobReadSerializer,
    HarnessPreflightResponseSerializer,
    HarnessPreflightSerializer,
    HarnessRunCreateResponseSerializer,
    HarnessRunCreateSerializer,
    HarnessScenarioAmendResponseSerializer,
    HarnessScenarioAmendSerializer,
    HarnessSecretFileUploadResponseSerializer,
    HarnessSecretFileUploadSerializer,
    HarnessSecretValuesSerializer,
    HarnessSourceUploadResponseSerializer,
    RunLimitRefusalSerializer,
)
from simulate.serializers.hosted_harness_conversation import (
    HarnessConversationHistoryPageSerializer,
    HarnessConversationHistoryQuerySerializer,
    HarnessConversationMessageCreateSerializer,
    HarnessConversationReadSerializer,
    HarnessJobReadQuerySerializer,
)
from simulate.serializers.sandbox_logs import (
    SandboxLogQuerySerializer,
    SandboxLogResponseSerializer,
)
from simulate.services.agent_answers import compact_build
from simulate.services.github_app_tenancy import platform_github_app_refused
from simulate.services.harness_credentials import (
    credential_file_ref,
    request_scope,
    staged_file_key,
    store_credential_file,
)
from simulate.services.harness_provider import (
    _scoped_job,
    get_harness_provider,
    request_organization,
)
from simulate.services.run_limit_unit import (
    CallersCreditUnitMixin,
    credit_unit_context,
)
from simulate.services.sandbox_logs import build_job_sandbox_logs
from simulate.throttles import HarnessBundleUploadThrottle
from simulate.views.sandbox_logs import (
    filters_from_request,
    refuse_coding_agent_logs,
    sandbox_log_response,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import (
    ApiErrorResponseSerializer,
    ApiErrorWithDetailsResponseSerializer,
    ApiTextErrorResponseSerializer,
)


def _build_answer(request, response: Response) -> Response:
    """A build as its caller reads it. An agent polls it, and gets it back from every
    repeat of a create, and the whole one outgrows the MCP size limit."""
    if not getattr(request, "mcp_response", False) or response.status_code >= 300:
        return response
    return Response(
        compact_build(response.data),
        status=response.status_code,
        headers=dict(response.items()),
    )


class HarnessJobViewSet(
    RefusesSupportWritesMixin, CallersCreditUnitMixin, viewsets.ViewSet
):
    """Provider-neutral control plane for hosted ALK harness jobs.

    Validates the v1.6 request contract and delegates execution to the public backend selected by
    ``settings.HARNESS_PROVIDER`` (``hosted`` or ``sandbox``). The hosted backend independently
    selects its managed sandbox runtime.
    """

    permission_classes = [IsAuthenticated]

    @viewer_denied("create an environment")
    @validated_request(
        request_serializer=HarnessJobCreateSerializer,
        manual_parameters=[HARNESS_OPERATION_KEY],
        responses={202: HarnessJobReadSerializer},
        reject_unknown_fields=True,
    )
    def create(self, request):
        return _build_answer(request, get_harness_provider().create(request))

    @swagger_auto_schema(responses={200: HarnessJobReadSerializer(many=True)})
    def list(self, request):
        return get_harness_provider().list(request)

    @viewer_denied("upload agent code")
    @action(
        detail=False,
        methods=["post"],
        url_path="sources",
        parser_classes=[MultiPartParser],
    )
    @swagger_auto_schema(
        manual_parameters=[
            openapi.Parameter(
                "archive",
                openapi.IN_FORM,
                type=openapi.TYPE_FILE,
                required=False,
                description="One source ZIP, instead of files and paths.",
            ),
            openapi.Parameter(
                "files",
                openapi.IN_FORM,
                type=openapi.TYPE_FILE,
                required=False,
                description="Repeat this field once for every source file.",
            ),
            openapi.Parameter(
                "paths",
                openapi.IN_FORM,
                type=openapi.TYPE_STRING,
                required=False,
                description="Repeat in file order with each repository-relative path.",
            ),
            openapi.Parameter(
                "name",
                openapi.IN_FORM,
                type=openapi.TYPE_STRING,
                required=False,
            ),
        ],
        responses={201: HarnessSourceUploadResponseSerializer},
    )
    def source_upload(self, request):
        return get_harness_provider().source_upload(request)

    @viewer_denied("upload an environment bundle")
    @action(
        detail=False,
        methods=["post"],
        url_path="bundles",
        parser_classes=[MultiPartParser],
        throttle_classes=[HarnessBundleUploadThrottle],
    )
    @validated_request(
        request_serializer=HarnessBundleUploadSerializer,
        responses={201: HarnessBundleUploadResponseSerializer},
        reject_unknown_fields=True,
    )
    def bundle_upload(self, request):
        from django.conf import settings

        from simulate.services.harness_bundle_upload import store_uploaded_bundle
        from simulate.services.hosted_harness import HostedHarnessError

        organization, workspace = request_scope(request)
        uploaded = request.validated_data["file"]
        limit = settings.HARNESS_BUNDLE_UPLOAD_MAX_BYTES
        try:
            if organization is None:
                raise HostedHarnessError(
                    "organization_not_found", "Organization not found", status_code=404
                )
            if uploaded.size > limit:
                raise HostedHarnessError(
                    "bundle_too_large",
                    "The bundle is too large to upload",
                    status_code=422,
                )
            result = store_uploaded_bundle(
                organization_id=organization.id,
                workspace_id=getattr(workspace, "id", None),
                archive=uploaded.read(limit + 1),
            )
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        return Response(HarnessBundleUploadResponseSerializer(result).data, status=201)

    @viewer_denied("add or change secrets")
    @action(
        detail=False,
        methods=["post"],
        url_path="secret-files",
        parser_classes=[MultiPartParser],
    )
    @validated_request(
        request_serializer=HarnessSecretFileUploadSerializer,
        responses={201: HarnessSecretFileUploadResponseSerializer},
        reject_unknown_fields=True,
    )
    def secret_file_upload(self, request):
        uploaded = request.validated_data["file"]
        environment_name = request.validated_data["environment_name"]
        if int(getattr(uploaded, "size", 0) or 0) > 5 * 1024 * 1024:
            return Response(
                {"detail": "credential file may not exceed 5 MiB"},
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )
        organization, workspace = request_scope(request)
        if organization is None:
            return Response(
                {"detail": "an organization is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        from simulate.credential_validation import check_credential_values
        from simulate.services.harness_credentials import encode_credential_file

        problems = check_credential_values({environment_name: ""})
        if problems:
            return Response(
                build_error_envelope("; ".join(problems), status_code=400),
                status=400,
            )
        if get_harness_provider().name == "hosted":
            secret_content = uploaded.read(5 * 1024 * 1024 + 1)
            if len(secret_content) > 5 * 1024 * 1024:
                return Response(
                    {"detail": "credential file may not exceed 5 MiB"}, status=413
                )
            if environment_name == "GOOGLE_APPLICATION_CREDENTIALS":
                try:
                    secret_document = json.loads(secret_content.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    return Response(
                        {
                            "detail": "Google credential file must contain valid UTF-8 JSON"
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                detail = validate_google_service_account(secret_document)
                if detail is not None:
                    return Response(
                        {"detail": detail}, status=status.HTTP_400_BAD_REQUEST
                    )

                secret_value = json.dumps(secret_document, separators=(",", ":"))
                environment_name = "GOOGLE_APPLICATION_CREDENTIALS_JSON"
            else:
                secret_value = encode_credential_file(environment_name, secret_content)
            from simulate.models import HostedHarnessSecret

            key = staged_file_key(workspace)
            HostedHarnessSecret.objects.create(
                organization=organization,
                name=key,
                version="1",
                encrypted_value=secret_value,
            )
            result = {
                "environment_name": environment_name,
                "secret_ref": {
                    "manager": "platform-vault",
                    "key": key,
                    "version": "1",
                    "purpose": "target_provider",
                },
                "size": len(secret_content),
            }
        else:
            record = store_credential_file(
                uploaded,
                environment_name,
                organization=organization,
                workspace=workspace,
            )
            result = {
                "environment_name": environment_name,
                "secret_ref": credential_file_ref(record),
                "size": record.size,
            }
        return Response(result, status=status.HTTP_201_CREATED)

    @viewer_denied("add or change secrets")
    @validated_request(
        request_serializer=HarnessSecretValuesSerializer,
        responses={202: HarnessAgentCredentialsResponseSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=False, methods=["post"], url_path="secret-values")
    @swagger_auto_schema(
        request_body=HarnessSecretValuesSerializer,
        responses={202: HarnessAgentCredentialsResponseSerializer},
    )
    def secret_values(self, request):
        """Make an environment's next agent version from new credential values.

        The values (and staged ``files``) are stored encrypted on the new version, which
        is checked next and returned with 202.
        """
        organization, workspace = request_scope(request)
        if organization is None:
            return Response(
                {"detail": "an organization is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return self._agent_credentials(request, organization, workspace)

    @staticmethod
    def _agent_credentials(request, organization, workspace):
        from simulate.models import HostedHarnessJob
        from simulate.services.harness_agent_versions import (
            change_credentials,
            staged_credential_files,
        )
        from simulate.services.harness_provider import scope_jobs
        from simulate.services.harness_versioning.read import agent_version_item
        from simulate.services.hosted_harness import HostedHarnessError

        # Locals holding values are named for the error tracker's scrubber.
        secret_values = request.validated_data["environment_values"]
        environment = scope_jobs(
            HostedHarnessJob.no_workspace_objects.filter(
                organization=organization,
                id=request.validated_data["environment_id"],
                environment__isnull=True,
                deleted=False,
            ),
            request,
        ).first()
        if environment is None:
            return Response(
                {"detail": "Environment not found"}, status=status.HTTP_404_NOT_FOUND
            )
        try:
            secret_files = staged_credential_files(
                organization,
                request.validated_data.get("files") or [],
                workspace=workspace,
            )
            version = change_credentials(
                environment,
                secret_values=secret_values,
                secret_files=secret_files,
                user=request.user,
            )
        except HostedHarnessError as exc:
            return Response(
                exc.as_dict(), status=exc.status_code, headers=exc.headers()
            )
        environment.refresh_from_db(fields=["agent_version"])
        return Response(
            {"agent_version": agent_version_item(environment, version)},
            status=status.HTTP_202_ACCEPTED,
        )

    @viewer_denied("check an environment setup")
    @validated_request(
        request_serializer=HarnessPreflightSerializer,
        responses={200: HarnessPreflightResponseSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=False, methods=["post"])
    def preflight(self, request):
        return get_harness_provider().preflight(request)

    @validated_request(
        query_serializer=HarnessJobReadQuerySerializer,
        responses={200: HarnessJobReadSerializer},
    )
    def retrieve(self, request, pk=None):
        """One harness job. A coding agent key reads its own run narrowly, outside
        this schema: only `status` (its failure as domain, stage, code and a fixed
        message), `receipts`, `consumption`, `platform`, and `job` with its ids and
        five metadata keys. It never gets `events`, `stage_outputs`, `scenarios` or
        `job.source`, which name every case of the suite."""
        # A verify run reads as its counts only, as the environment's verify read gives
        # them, and a coding agent key does not find it.
        response = get_harness_provider().retrieve(request, pk)
        if response.status_code != 200 or getattr(response, "counts_only", False):
            # Not found, or a verify run's counts-only result.
            return response
        if coding_agent_key(request) is not None:
            return Response(coding_agent_run(response.data))
        from simulate.services.harness_failure_attribution import (
            attribution_enabled,
            viewer_audience,
        )

        job_status = response.data.get("status") or {}
        audience = viewer_audience(request)
        if not (attribution_enabled() and audience != "staff"):
            failure = job_status.get("failure")
            if isinstance(failure, dict) and (
                failure.get("message") or failure.get("code") == EGRESS_BLOCKED
            ):
                metadata = (response.data.get("job") or {}).get("metadata") or {}
                message = (
                    coding_agent_failure_message(failure)
                    if metadata.get("coding_agent_key_id")
                    else person_failure_message(
                        failure,
                        connectors=(response.data.get("credentials") or {}).get(
                            "detected_connectors"
                        )
                        or (),
                        audience=audience,
                    )
                )
                job_status["failure"] = {**failure, "person_message": message}
        return _build_answer(request, response)

    @viewer_denied("cancel a build")
    @validated_request(
        request_serializer=HarnessJobActionSerializer,
        responses={200: HarnessJobReadSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        return _build_answer(request, get_harness_provider().cancel(request, pk))

    @viewer_denied("change a build")
    @validated_request(
        request_serializer=HarnessJobAdjustmentSerializer,
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"])
    def adjust(self, request, pk=None):
        return get_harness_provider().adjust(request, pk)

    @viewer_denied("answer a build question")
    @validated_request(
        request_serializer=BuildSecretAnswerSerializer,
        responses={
            200: BuildSecretAnswerResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            404: ApiErrorResponseSerializer,
            409: ApiErrorWithDetailsResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(
        detail=True,
        methods=["post"],
        url_path=r"build-questions/(?P<question_id>[^/.]+)/secret",
    )
    def build_question_secret(self, request, pk=None, question_id=None):
        """Submit a secret value for an open secret build question (PLAT-3 §6.6).

        The value is write-only, never stored in message rows or job payloads, and
        triggers a park-and-relaunch with a freshly minted secret_ref.
        """
        from simulate.services.harness_build_questions import answer_build_secret
        from simulate.services.hosted_harness import HostedHarnessError
        from simulate.services.hosted_harness_ingress import _public_base_url

        job = _scoped_job(request, pk)
        if job is None or job.deleted or job.verify_of_id is not None:
            return Response(
                build_error_envelope(
                    "Hosted harness job not found",
                    status_code=status.HTTP_404_NOT_FOUND,
                ),
                status=status.HTTP_404_NOT_FOUND,
            )
        try:
            base_url = _public_base_url(request)
            result = answer_build_secret(
                job,
                question_id=str(question_id or ""),
                value=request.validated_data["value"],
                user=request.user,
                base_url=base_url,
            )
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        return Response(result, status=status.HTTP_200_OK)

    @viewer_denied("extend a build")
    @validated_request(
        request_serializer=HarnessJobExtendSerializer,
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"])
    def extend(self, request, pk=None):
        return get_harness_provider().extend(request, pk)

    @validated_request(
        query_serializer=HarnessScenarioListQuerySerializer,
        responses={200: HarnessScenarioListResponseSerializer},
    )
    @action(detail=True, methods=["get"], url_path="scenarios")
    def scenarios(self, request, pk=None):
        return get_harness_provider().list_scenarios(request, pk)

    @action(detail=True, methods=["get"], url_path="scenarios/coverage")
    def scenario_coverage(self, request, pk=None):
        return get_harness_provider().scenario_coverage(request, pk)

    @viewer_denied("change scenarios")
    @validated_request(
        request_serializer=HarnessScenarioAmendSerializer,
        responses={200: HarnessScenarioAmendResponseSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="scenarios/amend")
    def amend_scenarios(self, request, pk=None):
        return get_harness_provider().amend_scenarios(request, pk)

    @viewer_denied("start a paid run")
    @validated_request(
        request_serializer=HarnessRunCreateSerializer,
        responses={
            202: HarnessRunCreateResponseSerializer,
            422: RunLimitRefusalSerializer,
        },
        reject_unknown_fields=True,
        serializer_context=credit_unit_context,
    )
    @action(detail=True, methods=["post"])
    def runs(self, request, pk=None):
        return get_harness_provider().run(request, pk)

    @viewer_denied("send messages to the builder")
    @validated_request(
        request_serializer=HarnessConversationMessageCreateSerializer,
        responses={
            202: HarnessConversationReadSerializer,
            409: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path=r"conversation/messages")
    def conversation_message(self, request, pk=None):
        return get_harness_provider().send_message(request, pk)

    @validated_request(
        query_serializer=HarnessConversationHistoryQuerySerializer,
        responses={200: HarnessConversationHistoryPageSerializer},
    )
    @action(detail=True, methods=["get"], url_path=r"conversation/history")
    def conversation_history(self, request, pk=None):
        """The builder chat's messages or events just before a sequence, oldest first, for reading back past the
        window a job read carries."""
        return get_harness_provider().conversation_history(request, pk)

    @validated_request(
        query_serializer=SandboxLogQuerySerializer,
        responses={
            200: SandboxLogResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            403: ApiErrorResponseSerializer,
            404: ApiErrorResponseSerializer,
        },
    )
    @action(detail=True, methods=["get"], url_path="logs")
    def logs(self, request, pk=None):
        """Normalized sandbox logs for one harness job (build or run)."""
        refused = refuse_coding_agent_logs(request)
        if refused is not None:
            return refused
        job = _scoped_job(request, pk)
        if job is None or job.deleted or job.verify_of_id is not None:
            return Response(
                build_error_envelope(
                    "Hosted harness job not found",
                    status_code=status.HTTP_404_NOT_FOUND,
                ),
                status=status.HTTP_404_NOT_FOUND,
            )
        from simulate.services.harness_failure_attribution import viewer_audience

        filters, download = filters_from_request(request)
        payload = build_job_sandbox_logs(
            job, filters=filters, audience=viewer_audience(request)
        )
        return sandbox_log_response(
            request,
            payload,
            download=download,
            filename_stem=f"harness-job-{job.id}",
        )

    @action(detail=False, methods=["get"])
    def health(self, request):
        """The provider's health, and whether a private GitHub source is offered.

        ``private_github_available`` is false exactly where job creation refuses a
        private GitHub source, so the source panel can say so before a submit.
        The internal sandbox ``snapshot`` identity is included only for
        certification-allowlisted organizations.
        """
        from simulate.services.certification import is_org_allowlisted
        from simulate.services.hosted_sandbox import sandbox_runtime_reference

        provider = get_harness_provider()
        body = {
            **provider.health(),
            "private_github_available": not platform_github_app_refused(),
        }
        org = request_organization(request)
        if provider.name == "hosted" and is_org_allowlisted(org):
            runtime_name, runtime_build_id = sandbox_runtime_reference()
            body["snapshot"] = {"name": runtime_name, "digest": runtime_build_id}
        return Response(body)
