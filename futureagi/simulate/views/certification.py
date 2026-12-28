from __future__ import annotations

import uuid

import structlog
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.authentication import viewer_denied
from simulate.serializers.certification import (
    CertificationCampaignCreateSerializer,
    CertificationCampaignReadSerializer,
)
from simulate.services.certification import (
    CertificationError,
    create_campaign,
    is_org_allowlisted,
    request_campaign_cancel,
)
from simulate.services.harness_credentials import request_scope
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import EmptyRequestSerializer

logger = structlog.get_logger(__name__)

_DEFAULT_LIST_LIMIT = 50
_MAX_LIST_LIMIT = 200


class CertificationCampaignViewSet(viewsets.ViewSet):
    """Production certification campaign admission/read/cancel.

    A campaign orchestrates ordinary hosted harness jobs against deployed
    production agents. ``Idempotency-Key`` identifies a single admission
    request: retrying with the same key returns the existing campaign, an
    active or ``completed`` release is never duplicated, and a new key after a
    failed or canceled attempt admits ``attempt + 1``.
    """

    # Internal allowlisted-org certification ops endpoint; excluded from public OpenAPI.
    swagger_schema = None
    permission_classes = [IsAuthenticated]

    @viewer_denied("start a certification campaign")
    @validated_request(
        request_serializer=CertificationCampaignCreateSerializer,
        responses={
            200: CertificationCampaignReadSerializer,
            201: CertificationCampaignReadSerializer,
        },
        reject_unknown_fields=True,
    )
    def create(self, request):
        organization, workspace = request_scope(request)
        if organization is None:
            return Response(
                build_error_envelope(
                    "an organization is required",
                    status_code=status.HTTP_400_BAD_REQUEST,
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not is_org_allowlisted(organization):
            return Response(
                build_error_envelope(
                    "certification campaigns are not enabled for this organization",
                    status_code=status.HTTP_403_FORBIDDEN,
                ),
                status=status.HTTP_403_FORBIDDEN,
            )

        # Idempotency-Key identifies a single HTTP admission request: retrying
        # the same key returns the same campaign, while a new key after a
        # failed/canceled campaign admits attempt + 1 for the same release.
        idem_header = request.headers.get("Idempotency-Key", "").strip()
        if not idem_header or len(idem_header) > 255:
            return Response(
                build_error_envelope(
                    "a valid Idempotency-Key header is required",
                    status_code=status.HTTP_400_BAD_REQUEST,
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )

        data = request.validated_data
        try:
            campaign, created = create_campaign(
                organization,
                workspace,
                deployment_id=data["deployment_id"],
                deployment_identity=data.get("deployment_identity") or {},
                suite_key=data.get("suite_key") or "production_agents_v2",
                tier=data.get("tier") or "full",
                lanes=data.get("lanes") or None,
                case_keys=data.get("case_keys") or None,
                requested_by=str(getattr(request.user, "email", "") or ""),
                request_key=idem_header,
            )
        except CertificationError as exc:
            return Response(
                build_error_envelope(
                    exc.message,
                    status_code=exc.status_code,
                    code=exc.code,
                    extra=exc.extra,
                ),
                status=exc.status_code,
            )

        logger.info(
            "certification_campaign_admitted",
            campaign_id=str(campaign.id),
            created=created,
            tier=campaign.tier,
            idempotency_header=idem_header[:64],
        )
        return self._campaign_response(
            campaign, status.HTTP_201_CREATED if created else status.HTTP_200_OK
        )

    @validated_request(responses={200: CertificationCampaignReadSerializer(many=True)})
    def list(self, request):
        organization, _workspace = request_scope(request)
        if organization is None:
            return Response(
                build_error_envelope(
                    "an organization is required",
                    status_code=status.HTTP_400_BAD_REQUEST,
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )
        from simulate.models import CertificationCampaign

        raw_limit = request.query_params.get("limit")
        limit = _DEFAULT_LIST_LIMIT
        if raw_limit is not None and raw_limit != "":
            try:
                limit = int(raw_limit)
            except (TypeError, ValueError):
                return Response(
                    build_error_envelope(
                        "limit must be an integer between 1 and 200",
                        status_code=status.HTTP_400_BAD_REQUEST,
                    ),
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if limit < 1 or limit > _MAX_LIST_LIMIT:
                return Response(
                    build_error_envelope(
                        "limit must be an integer between 1 and 200",
                        status_code=status.HTTP_400_BAD_REQUEST,
                    ),
                    status=status.HTTP_400_BAD_REQUEST,
                )

        qs = CertificationCampaign.no_workspace_objects.filter(
            organization=organization
        )
        tier_filter = request.query_params.get("tier")
        if tier_filter:
            if tier_filter not in ("quick", "full"):
                return Response(
                    build_error_envelope(
                        "tier must be quick or full",
                        status_code=status.HTTP_400_BAD_REQUEST,
                    ),
                    status=status.HTTP_400_BAD_REQUEST,
                )
            qs = qs.filter(tier=tier_filter)

        state_filter = request.query_params.get("state")
        if state_filter:
            valid_states = {choice[0] for choice in CertificationCampaign.State.choices}
            if state_filter not in valid_states:
                return Response(
                    build_error_envelope(
                        "invalid campaign state filter",
                        status_code=status.HTTP_400_BAD_REQUEST,
                    ),
                    status=status.HTTP_400_BAD_REQUEST,
                )
            qs = qs.filter(state=state_filter)

        campaigns = qs.prefetch_related("cases").order_by("-created_at")[:limit]
        return Response(CertificationCampaignReadSerializer(campaigns, many=True).data)

    @validated_request(responses={200: CertificationCampaignReadSerializer})
    def retrieve(self, request, pk=None):
        campaign = self._get_scoped(request, pk)
        if isinstance(campaign, Response):
            return campaign
        return self._campaign_response(campaign, status.HTTP_200_OK)

    @viewer_denied("cancel a certification campaign")
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={200: CertificationCampaignReadSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="cancel")
    def cancel(self, request, pk=None):
        campaign = self._get_scoped(request, pk)
        if isinstance(campaign, Response):
            return campaign
        try:
            request_campaign_cancel(campaign)
        except CertificationError as exc:
            return Response(
                build_error_envelope(
                    exc.message,
                    status_code=exc.status_code,
                    code=exc.code,
                ),
                status=exc.status_code,
            )
        campaign.refresh_from_db()
        return self._campaign_response(campaign, status.HTTP_200_OK)

    # ------------------------------------------------------------------

    def _get_scoped(self, request, pk):
        from simulate.models import CertificationCampaign

        organization, _workspace = request_scope(request)
        if organization is None:
            return Response(
                build_error_envelope(
                    "an organization is required",
                    status_code=status.HTTP_400_BAD_REQUEST,
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            campaign_id = uuid.UUID(str(pk))
        except (TypeError, ValueError):
            return Response(
                build_error_envelope(
                    "campaign not found",
                    status_code=status.HTTP_404_NOT_FOUND,
                ),
                status=status.HTTP_404_NOT_FOUND,
            )
        campaign = (
            CertificationCampaign.no_workspace_objects.filter(
                organization=organization, id=campaign_id
            )
            .prefetch_related("cases")
            .first()
        )
        if campaign is None:
            return Response(
                build_error_envelope(
                    "campaign not found",
                    status_code=status.HTTP_404_NOT_FOUND,
                ),
                status=status.HTTP_404_NOT_FOUND,
            )
        return campaign

    def _campaign_response(self, campaign, http_status):
        return Response(
            CertificationCampaignReadSerializer(campaign).data,
            status=http_status,
        )
