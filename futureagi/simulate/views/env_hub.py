"""Public Environment Hub read API behind `ENV_HUB_PUBLIC_API`."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from django.conf import settings
from django.db.models import Case, F, IntegerField, Q, QuerySet, Value, When
from django.http import HttpResponseNotModified
from django.utils import timezone
from drf_yasg import openapi
from rest_framework import status
from rest_framework.exceptions import NotFound, Throttled, ValidationError
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.api_key_constants import LEGACY_ORG_KEY_TYPE
from accounts.authentication import (
    APIKeyAuthentication,
    viewer_denied,
    workspace_read_only,
)
from accounts.services.api_key_user import MINTER_ACTS_KEY_TYPES
from omega_hub.auth import HubTokenAuthentication
from omega_hub.errors import HubError
from omega_hub.models import HubToken, Publisher
from omega_hub.permissions import (
    can_act_for_publisher,
    is_hub_token,
    is_maintainer,
    scoped_org_id,
    uses_org_api_key,
)
from omega_hub.services import publishers as omega_publishers
from omega_hub.throttles import (
    HubAnonReadThrottle,
    HubReportWriteThrottle,
    HubSubmitThrottle,
)
from simulate.models.env_hub import (
    EnvHubCertification,
    EnvHubEntry,
    EnvHubVersion,
    EnvHubVisibility,
)
from simulate.selectors.env_hub import (
    DEFERRED_LIST_FIELDS,
    entry_for_maintainer_moderation,
    entry_for_moderation,
    is_certified_hub_version,
    is_official_hub_version,
    is_public_version,
    private_notice_entry,
    private_version_for_ref,
    public_entry_for_report,
    public_eval_cards_for_version,
    public_latest_versions,
    public_moderation_category,
    public_notice_entry,
    public_replays_for_version,
    public_version_for_ref,
    public_versions,
    public_versions_for_ref,
    submission_for_maintainer,
    submission_for_organization,
)
from simulate.serializers.env_hub import (
    CATALOG_SCHEMA_ID,
    EnvHubForbiddenErrorSerializer,
    EnvHubForkRequestSerializer,
    EnvHubForkResponseSerializer,
    EnvHubModerateRequestSerializer,
    EnvHubModerationAction,
    EnvHubModerationResponseSerializer,
    EnvHubPublicEnvironmentDetailResponseSerializer,
    EnvHubPublicEnvironmentListResponseSerializer,
    EnvHubPublicEnvironmentReplaysResponseSerializer,
    EnvHubPublicEnvironmentTasksResponseSerializer,
    EnvHubPublicNoticeGoneResponseSerializer,
    EnvHubPublisherClaimRequestSerializer,
    EnvHubPublisherClaimResponseSerializer,
    EnvHubPullRequestSerializer,
    EnvHubPullResponseSerializer,
    EnvHubReviewDecision,
    EnvHubReviewRequestSerializer,
    EnvHubReviewResponseSerializer,
    EnvHubSubmissionResponseSerializer,
    EnvHubSubmissionStatusResponseSerializer,
    EnvHubSubmissionUploadSerializer,
    serialize_catalog_entry,
    serialize_claimed_publisher,
    serialize_fork_result,
    serialize_moderation_result,
    serialize_notice_entry,
    serialize_pull_result,
    serialize_review_result,
    serialize_submission,
    serialize_submission_status,
    withheld_summary_for_version,
)
from simulate.serializers.env_hub_evidence import (
    EnvHubEvidenceRequestSerializer,
    EnvHubEvidenceResponseSerializer,
)
from simulate.services.env_hub.evidence import (
    EvidenceError,
    EvidenceErrorCode,
    dispatch_evidence_action,
    rank_eval_cards,
    serialize_public_replay,
)
from simulate.services.env_hub.licenses import LICENSE_TABLE, LicenseClass
from simulate.services.env_hub.packages import (
    PackageCheckId,
    PackageErrorCode,
    PackageValidationError,
    submit_package,
)
from simulate.services.env_hub.preview import EnvPreview, validate_preview
from simulate.services.env_hub.publishing import (
    EnvHubPublishError,
    fork_version,
    pull_version,
    quarantine_hub_entry,
    remove_hub_entry,
    report_hub_entry,
    restore_hub_entry,
    review_submission,
    unlist_hub_entry,
    yank_hub_version,
)
from simulate.services.harness_credentials import request_scope
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import ApiTextErrorResponseSerializer

PUBLIC_CACHE_CONTROL = "public, max-age=60, s-maxage=300"
DEFAULT_PAGE_SIZE = 60
MAX_PAGE_SIZE = 60
MAX_SEARCH_QUERY_CHARS = 200

_NOT_FOUND_DETAIL = "Not found."
_TRUTHY_QUERY_VALUES = frozenset({"true", "1"})
_FALSY_QUERY_VALUES = frozenset({"false", "0"})


class PublicLicenseFilter(StrEnum):
    COMMERCIAL_SAFE = "commercial_safe"
    SHARE_ALIKE = "share_alike"
    BYO_ONLY = "byo_only"


class PublicEnvironmentSort(StrEnum):
    NAME = "name"
    NEWEST = "newest"
    TASKS = "tasks"
    TITLE = "title"
    CERTIFIED = "certified"


_SHARE_ALIKE_SPDX: tuple[str, ...] = tuple(
    spdx
    for spdx, rule in LICENSE_TABLE.items()
    if rule.license_class == LicenseClass.SHARE_ALIKE
)
_SHARE_ALIKE_SPDX_SET = frozenset(_SHARE_ALIKE_SPDX)
_CANONICAL_SPDX_BY_LOWER: dict[str, str] = {
    spdx.lower(): spdx for spdx in LICENSE_TABLE
}


def _format_datetime(value: datetime) -> str:
    utc_value = (
        value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)
    )
    return utc_value.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _normalize_handle(raw_handle: str) -> str:
    return raw_handle[1:] if raw_handle.startswith("@") else raw_handle


def _optional_query_str(query_params: Mapping[str, Any], key: str) -> str | None:
    raw_value = query_params.get(key)
    if not isinstance(raw_value, str):
        return None
    cleaned = raw_value.strip()
    return cleaned if cleaned else None


def _compute_etag(payload: Mapping[str, Any]) -> str:
    # Exclude generated_at so conditional GETs stay stable across seconds when data is unchanged.
    stable_payload = {
        key: value for key, value in payload.items() if key != "generated_at"
    }
    canonical = json.dumps(
        stable_payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return f'"{hashlib.sha256(canonical).hexdigest()[:32]}"'


def _strip_weak_etag_prefix(tag: str) -> str:
    cleaned = tag.strip()
    if cleaned.startswith("W/"):
        return cleaned[2:].strip()
    return cleaned


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    if not if_none_match:
        return False
    target = _strip_weak_etag_prefix(etag)
    for raw_tag in if_none_match.split(","):
        candidate = raw_tag.strip()
        if candidate == "*" or _strip_weak_etag_prefix(candidate) == target:
            return True
    return False


def _cached_json_response(
    request: Request,
    payload: Mapping[str, Any],
    *,
    status_code: int = status.HTTP_200_OK,
) -> Response | HttpResponseNotModified:
    etag = _compute_etag(payload)
    if status_code == status.HTTP_200_OK and _etag_matches(
        request.headers.get("If-None-Match"), etag
    ):
        response = HttpResponseNotModified()
        response["Cache-Control"] = PUBLIC_CACHE_CONTROL
        response["ETag"] = etag
        return response
    return Response(
        dict(payload),
        status=status_code,
        headers={
            "Cache-Control": PUBLIC_CACHE_CONTROL,
            "ETag": etag,
        },
    )


def _notice_gone_response(
    request: Request,
    notice_entry: EnvHubEntry,
) -> Response | HttpResponseNotModified:
    notice = serialize_notice_entry(notice_entry)
    entry_status = str(notice_entry.status)
    payload = {
        "schema": CATALOG_SCHEMA_ID,
        "status": entry_status,
        "category": public_moderation_category(notice_entry),
        "ref": notice["ref"],
        "handle": notice["handle"],
        "name": notice["name"],
        "notice": notice,
    }
    return _cached_json_response(
        request,
        payload,
        status_code=status.HTTP_410_GONE,
    )


def _resolve_public_version_or_notice(
    handle: str,
    name: str,
    *,
    requested_version: str | None,
    include_preview: bool,
) -> tuple[EnvHubVersion | None, EnvHubEntry | None]:
    normalized_handle = _normalize_handle(handle)
    version = public_version_for_ref(
        normalized_handle,
        name,
        version=requested_version,
        include_preview=include_preview,
    )
    if version is not None:
        return version, None

    notice_entry = public_notice_entry(normalized_handle, name)
    if notice_entry is not None:
        return None, notice_entry

    raise NotFound(detail=_NOT_FOUND_DETAIL)


def _is_share_alike(license_spdx: str, data_licenses: object) -> bool:
    if license_spdx in _SHARE_ALIKE_SPDX_SET:
        return True
    if not isinstance(data_licenses, list):
        return False
    for item in data_licenses:
        if isinstance(item, str) and item in _SHARE_ALIKE_SPDX_SET:
            return True
        if isinstance(item, Mapping) and item.get("spdx") in _SHARE_ALIKE_SPDX_SET:
            return True
    return False


def _apply_search_filter(
    queryset: QuerySet[EnvHubVersion],
    search_text: str,
) -> QuerySet[EnvHubVersion]:
    if len(search_text) > MAX_SEARCH_QUERY_CHARS:
        raise ValidationError(
            {"q": f"q must be at most {MAX_SEARCH_QUERY_CHARS} characters."}
        )
    filtered = queryset
    for token in search_text.split():
        token_query = (
            Q(entry__name__icontains=token)
            | Q(entry__title__icontains=token)
            | Q(entry__summary__icontains=token)
            | Q(entry__publisher__handle__icontains=token)
            | Q(domain__icontains=token)
            | Q(runtime_kind__icontains=token)
        )
        if "/" in token:
            ref_token = _normalize_handle(token)
            handle_part, name_part = ref_token.split("/", 1)
            if handle_part and name_part:
                token_query |= Q(
                    entry__publisher__handle__icontains=handle_part,
                    entry__name__icontains=name_part,
                )
        filtered = filtered.filter(token_query)
    return filtered


def _apply_license_filter(
    queryset: QuerySet[EnvHubVersion],
    raw_license: str,
) -> QuerySet[EnvHubVersion]:
    lowered = raw_license.lower()
    if lowered == PublicLicenseFilter.COMMERCIAL_SAFE.value:
        return queryset.filter(commercial_safe=True)
    if lowered == PublicLicenseFilter.BYO_ONLY.value:
        return queryset.filter(byo_only=True)
    if lowered == PublicLicenseFilter.SHARE_ALIKE.value:
        share_alike_query = Q(license_spdx__in=_SHARE_ALIKE_SPDX)
        for spdx in _SHARE_ALIKE_SPDX:
            share_alike_query |= Q(data_licenses__contains=[{"spdx": spdx}]) | Q(
                data_licenses__contains=[spdx]
            )
        return queryset.filter(share_alike_query)

    canonical_spdx = _CANONICAL_SPDX_BY_LOWER.get(lowered, raw_license)
    return queryset.filter(
        Q(license_spdx__iexact=canonical_spdx)
        | Q(data_licenses__contains=[{"spdx": canonical_spdx}])
        | Q(data_licenses__contains=[canonical_spdx])
    )


def _apply_list_filters(
    queryset: QuerySet[EnvHubVersion],
    query_params: Mapping[str, Any],
) -> QuerySet[EnvHubVersion]:
    filtered = queryset

    search_text = _optional_query_str(query_params, "q")
    if search_text is not None:
        filtered = _apply_search_filter(filtered, search_text)

    domain_value = _optional_query_str(query_params, "domain")
    if domain_value is not None:
        filtered = filtered.filter(domain__iexact=domain_value)

    modality_value = _optional_query_str(query_params, "modality")
    if modality_value is not None:
        filtered = filtered.filter(modalities__contains=[modality_value.lower()])

    source_value = _optional_query_str(query_params, "source")
    if source_value is not None:
        try:
            publisher_tier = Publisher.Tier(source_value.lower())
        except ValueError as exc:
            allowed = ", ".join(Publisher.Tier.values)
            raise ValidationError(
                {"source": f"source must be one of: {allowed}."}
            ) from exc
        filtered = filtered.filter(entry__publisher__tier=publisher_tier.value)

    license_value = _optional_query_str(query_params, "license")
    if license_value is not None:
        filtered = _apply_license_filter(filtered, license_value)

    certified_value = _optional_query_str(query_params, "certified")
    if certified_value is not None:
        lowered = certified_value.lower()
        if lowered in _TRUTHY_QUERY_VALUES:
            filtered = filtered.filter(
                certification_status=EnvHubCertification.CERTIFIED.value
            )
        elif lowered in _FALSY_QUERY_VALUES:
            filtered = filtered.exclude(
                certification_status=EnvHubCertification.CERTIFIED.value
            )
        else:
            raise ValidationError({"certified": "certified must be 'true' or 'false'."})

    return filtered


def _apply_list_sort(
    queryset: QuerySet[EnvHubVersion],
    raw_sort: str | None,
) -> QuerySet[EnvHubVersion]:
    if raw_sort is None:
        sort_mode = PublicEnvironmentSort.NAME
    else:
        try:
            sort_mode = PublicEnvironmentSort(raw_sort.lower())
        except ValueError as exc:
            allowed = ", ".join(mode.value for mode in PublicEnvironmentSort)
            raise ValidationError({"sort": f"sort must be one of: {allowed}."}) from exc

    if sort_mode is PublicEnvironmentSort.NEWEST:
        return queryset.order_by(
            "-published_at",
            "entry__publisher__handle",
            "entry__name",
            "id",
        )
    if sort_mode is PublicEnvironmentSort.TASKS:
        return queryset.order_by(
            F("task_count").desc(nulls_last=True),
            "entry__publisher__handle",
            "entry__name",
            "id",
        )
    if sort_mode is PublicEnvironmentSort.TITLE:
        return queryset.order_by(
            "entry__title",
            "entry__publisher__handle",
            "entry__name",
            "id",
        )
    if sort_mode is PublicEnvironmentSort.CERTIFIED:
        return queryset.annotate(
            _certified_rank=Case(
                When(
                    certification_status=EnvHubCertification.CERTIFIED.value,
                    then=Value(0),
                ),
                default=Value(1),
                output_field=IntegerField(),
            )
        ).order_by(
            "_certified_rank",
            F("certified_at").desc(nulls_last=True),
            "entry__publisher__handle",
            "entry__name",
            "id",
        )
    return queryset.order_by(
        "entry__publisher__handle",
        "entry__name",
        "-semver_key",
        "id",
    )


def _parse_positive_int(
    query_params: Mapping[str, Any],
    *,
    key: str,
    default: int,
) -> int:
    raw_value = _optional_query_str(query_params, key)
    if raw_value is None:
        return default
    try:
        parsed = int(raw_value)
    except ValueError as exc:
        raise ValidationError({key: f"{key} must be a positive integer."}) from exc
    if parsed < 1:
        raise ValidationError({key: f"{key} must be a positive integer."})
    return parsed


def _parse_pagination(query_params: Mapping[str, Any]) -> tuple[int, int]:
    page = _parse_positive_int(query_params, key="page", default=1)
    requested_size = _parse_positive_int(
        query_params,
        key="page_size",
        default=DEFAULT_PAGE_SIZE,
    )
    return page, min(requested_size, MAX_PAGE_SIZE)


def _compute_facets_and_total(
    queryset: QuerySet[EnvHubVersion],
) -> tuple[int, dict[str, dict[str, int]]]:
    domain_counts: dict[str, int] = {}
    modality_counts: dict[str, int] = {}
    source_counts: dict[str, int] = {}
    license_counts: dict[str, int] = {}
    certified_true = 0
    certified_false = 0
    total = 0

    rows = queryset.values_list(
        "domain",
        "modalities",
        "entry__publisher__tier",
        "commercial_safe",
        "byo_only",
        "license_spdx",
        "data_licenses",
        "certification_status",
    )
    for (
        domain,
        modalities,
        publisher_tier,
        commercial_safe,
        byo_only,
        license_spdx,
        data_licenses,
        certification_status,
    ) in rows:
        total += 1
        if domain:
            domain_counts[domain] = domain_counts.get(domain, 0) + 1
        if isinstance(modalities, list):
            for modality in {str(item) for item in modalities if item}:
                modality_counts[modality] = modality_counts.get(modality, 0) + 1
        if publisher_tier:
            source_counts[publisher_tier] = source_counts.get(publisher_tier, 0) + 1
        if commercial_safe:
            bucket = PublicLicenseFilter.COMMERCIAL_SAFE.value
            license_counts[bucket] = license_counts.get(bucket, 0) + 1
        if _is_share_alike(license_spdx, data_licenses):
            bucket = PublicLicenseFilter.SHARE_ALIKE.value
            license_counts[bucket] = license_counts.get(bucket, 0) + 1
        if byo_only:
            bucket = PublicLicenseFilter.BYO_ONLY.value
            license_counts[bucket] = license_counts.get(bucket, 0) + 1
        if certification_status == EnvHubCertification.CERTIFIED.value:
            certified_true += 1
        else:
            certified_false += 1

    facets = {
        "domain": dict(sorted(domain_counts.items())),
        "modality": dict(sorted(modality_counts.items())),
        "source": dict(sorted(source_counts.items())),
        "license": dict(sorted(license_counts.items())),
        "certified": {
            "false": certified_false,
            "true": certified_true,
        },
    }
    return total, facets


def _serialize_version_summary(
    version: EnvHubVersion,
    *,
    latest_version_id: uuid.UUID | None,
) -> dict[str, Any]:
    return {
        "version": version.version,
        "published_at": (
            _format_datetime(version.published_at)
            if version.published_at is not None
            else None
        ),
        "yanked_at": (
            _format_datetime(version.yanked_at)
            if version.yanked_at is not None
            else None
        ),
        "yanked_reason": version.yanked_reason or "",
        "is_latest": version.id == latest_version_id,
        "certification": {
            "status": str(version.certification_status),
            "certified_at": (
                _format_datetime(version.certified_at)
                if version.certified_at is not None
                else None
            ),
        },
        "digests": {
            "package_digest": version.package_digest or "",
            "environment_digest": version.environment_digest or "",
            "suite_digest": version.suite_digest or "",
        },
    }


def _serialize_public_fork(fork_version: EnvHubVersion) -> dict[str, Any]:
    entry = fork_version.entry
    publisher = entry.publisher
    return {
        "ref": f"@{publisher.handle}/{entry.name}",
        "handle": publisher.handle,
        "name": entry.name,
        "version": fork_version.version,
        "title": entry.title,
        "package_digest": fork_version.package_digest or "",
    }


def _public_forks_for_version(version: EnvHubVersion) -> list[EnvHubVersion]:
    return list(
        public_versions()
        .defer(*DEFERRED_LIST_FIELDS)
        .filter(parent_version_id=version.id)
        .order_by("entry__publisher__handle", "entry__name", "-semver_key", "id")
    )


class EnvHubPublicAPIView(APIView):
    """Base class for anonymous, read-only public Environment Hub endpoints."""

    versioning_class = None
    authentication_classes: list[Any] = []
    permission_classes = [AllowAny]
    throttle_classes = [HubAnonReadThrottle]
    renderer_classes = [JSONRenderer]
    http_method_names = ["get", "head", "options"]

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        if not getattr(settings, "ENV_HUB_PUBLIC_API", False):
            raise NotFound(detail=_NOT_FOUND_DETAIL)
        super().initial(request, *args, **kwargs)


class EnvHubPublicEnvironmentListView(EnvHubPublicAPIView):
    """GET /simulate/api/hub/public/environments/"""

    @validated_request(
        security=[],
        manual_parameters=[
            openapi.Parameter(
                "q", openapi.IN_QUERY, type=openapi.TYPE_STRING, required=False
            ),
            openapi.Parameter(
                "domain", openapi.IN_QUERY, type=openapi.TYPE_STRING, required=False
            ),
            openapi.Parameter(
                "modality", openapi.IN_QUERY, type=openapi.TYPE_STRING, required=False
            ),
            openapi.Parameter(
                "source",
                openapi.IN_QUERY,
                type=openapi.TYPE_STRING,
                enum=list(Publisher.Tier.values),
                required=False,
            ),
            openapi.Parameter(
                "license", openapi.IN_QUERY, type=openapi.TYPE_STRING, required=False
            ),
            openapi.Parameter(
                "certified",
                openapi.IN_QUERY,
                type=openapi.TYPE_BOOLEAN,
                required=False,
            ),
            openapi.Parameter(
                "sort",
                openapi.IN_QUERY,
                type=openapi.TYPE_STRING,
                enum=[mode.value for mode in PublicEnvironmentSort],
                required=False,
            ),
            openapi.Parameter(
                "page", openapi.IN_QUERY, type=openapi.TYPE_INTEGER, required=False
            ),
            openapi.Parameter(
                "page_size",
                openapi.IN_QUERY,
                type=openapi.TYPE_INTEGER,
                required=False,
            ),
        ],
        responses={
            200: EnvHubPublicEnvironmentListResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
        },
    )
    def get(self, request: Request) -> Response | HttpResponseNotModified:
        filtered_queryset = _apply_list_filters(
            public_latest_versions(include_preview=False),
            request.query_params,
        )
        sorted_queryset = _apply_list_sort(
            filtered_queryset,
            _optional_query_str(request.query_params, "sort"),
        )
        page, page_size = _parse_pagination(request.query_params)
        total, facets = _compute_facets_and_total(filtered_queryset)

        offset = (page - 1) * page_size
        page_versions = (
            list(sorted_queryset[offset : offset + page_size]) if offset < total else []
        )
        entries = [
            serialize_catalog_entry(version, include_preview=False)
            for version in page_versions
        ]
        payload = {
            "schema": CATALOG_SCHEMA_ID,
            "generated_at": _format_datetime(timezone.now()),
            "entries": entries,
            "total": total,
            "page": page,
            "page_size": page_size,
            "facets": facets,
        }
        return _cached_json_response(request, payload)


class EnvHubPublicEnvironmentDetailView(EnvHubPublicAPIView):
    """GET /simulate/api/hub/public/environments/{handle}/{name}/"""

    @validated_request(
        security=[],
        manual_parameters=[
            openapi.Parameter(
                "version", openapi.IN_QUERY, type=openapi.TYPE_STRING, required=False
            ),
        ],
        responses={
            200: EnvHubPublicEnvironmentDetailResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            410: EnvHubPublicNoticeGoneResponseSerializer,
        },
    )
    def get(
        self,
        request: Request,
        handle: str,
        name: str,
    ) -> Response | HttpResponseNotModified:
        requested_version = _optional_query_str(request.query_params, "version")
        version, notice_entry = _resolve_public_version_or_notice(
            handle,
            name,
            requested_version=requested_version,
            include_preview=True,
        )
        if notice_entry is not None:
            return _notice_gone_response(request, notice_entry)
        assert version is not None

        normalized_handle = _normalize_handle(handle)
        eval_cards = list(public_eval_cards_for_version(version))
        replays = list(public_replays_for_version(version))
        entry_payload = serialize_catalog_entry(
            version,
            include_preview=True,
            eval_cards=eval_cards,
            replays=replays,
        )
        all_versions = list(
            public_versions_for_ref(normalized_handle, name, include_preview=False)
        )
        latest_version_id = version.entry.latest_version_id
        public_forks = _public_forks_for_version(version)

        payload = {
            "schema": CATALOG_SCHEMA_ID,
            "entry": entry_payload,
            "versions": [
                _serialize_version_summary(
                    item,
                    latest_version_id=latest_version_id,
                )
                for item in all_versions
            ],
            "fork_graph": {
                "parent": entry_payload["forked_from"],
                "forks": [_serialize_public_fork(fork) for fork in public_forks],
            },
            "eval_cards": entry_payload["eval_cards"],
            "eval_card_rankings": rank_eval_cards(eval_cards),
        }
        return _cached_json_response(request, payload)


class EnvHubPublicEnvironmentTasksView(EnvHubPublicAPIView):
    """GET /simulate/api/hub/public/environments/{handle}/{name}/tasks/"""

    @validated_request(
        security=[],
        manual_parameters=[
            openapi.Parameter(
                "version", openapi.IN_QUERY, type=openapi.TYPE_STRING, required=False
            ),
        ],
        responses={
            200: EnvHubPublicEnvironmentTasksResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            410: EnvHubPublicNoticeGoneResponseSerializer,
        },
    )
    def get(
        self,
        request: Request,
        handle: str,
        name: str,
    ) -> Response | HttpResponseNotModified:
        requested_version = _optional_query_str(request.query_params, "version")
        version, notice_entry = _resolve_public_version_or_notice(
            handle,
            name,
            requested_version=requested_version,
            include_preview=True,
        )
        if notice_entry is not None:
            return _notice_gone_response(request, notice_entry)
        assert version is not None

        preview = (
            validate_preview(version.preview)
            if version.preview
            else EnvPreview(tasks=[])
        )
        entry = version.entry
        payload = {
            "schema": CATALOG_SCHEMA_ID,
            "ref": f"@{entry.publisher.handle}/{entry.name}",
            "version": version.version,
            "tasks": preview["tasks"],
            "withheld": withheld_summary_for_version(version),
        }
        return _cached_json_response(request, payload)


class EnvHubPublicEnvironmentReplaysView(EnvHubPublicAPIView):
    """GET /simulate/api/hub/public/environments/{handle}/{name}/replays/"""

    @validated_request(
        security=[],
        manual_parameters=[
            openapi.Parameter(
                "version", openapi.IN_QUERY, type=openapi.TYPE_STRING, required=False
            ),
            openapi.Parameter(
                "id",
                openapi.IN_QUERY,
                type=openapi.TYPE_STRING,
                format=openapi.FORMAT_UUID,
                required=False,
            ),
        ],
        responses={
            200: EnvHubPublicEnvironmentReplaysResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            410: EnvHubPublicNoticeGoneResponseSerializer,
        },
    )
    def get(
        self,
        request: Request,
        handle: str,
        name: str,
    ) -> Response | HttpResponseNotModified:
        requested_version = _optional_query_str(request.query_params, "version")
        version, notice_entry = _resolve_public_version_or_notice(
            handle,
            name,
            requested_version=requested_version,
            include_preview=False,
        )
        if notice_entry is not None:
            return _notice_gone_response(request, notice_entry)
        assert version is not None

        entry = version.entry
        ref = f"@{entry.publisher.handle}/{entry.name}"
        now = timezone.now()
        replay_id_param = _optional_query_str(request.query_params, "id")
        if replay_id_param is not None:
            try:
                replay_uuid = uuid.UUID(replay_id_param)
            except ValueError as exc:
                raise NotFound(detail=_NOT_FOUND_DETAIL) from exc
            replay = public_replays_for_version(version).filter(id=replay_uuid).first()
            if replay is None:
                raise NotFound(detail=_NOT_FOUND_DETAIL)
            payload: dict[str, Any] = {
                "schema": CATALOG_SCHEMA_ID,
                "ref": ref,
                "version": version.version,
                "replay": serialize_public_replay(replay, now=now),
            }
            return _cached_json_response(request, payload)

        replays = list(public_replays_for_version(version))
        payload = {
            "schema": CATALOG_SCHEMA_ID,
            "ref": ref,
            "version": version.version,
            "replays": [serialize_public_replay(replay, now=now) for replay in replays],
        }
        return _cached_json_response(request, payload)


def _is_person_bound_org_api_key(request: Request) -> bool:
    org_api_key = getattr(request, "org_api_key", None)
    if org_api_key is None:
        return False
    key_type = getattr(org_api_key, "type", None)
    if key_type == LEGACY_ORG_KEY_TYPE:
        return False
    if key_type in MINTER_ACTS_KEY_TYPES:
        return getattr(org_api_key, "minted_by_id", None) is not None
    return getattr(org_api_key, "user_id", None) is not None


def _package_error_response(exc: PackageValidationError) -> Response:
    extra: dict[str, Any] = {}
    if exc.check_id is not None:
        extra["check"] = exc.check_id.value
    if exc.path is not None:
        extra["path"] = exc.path
    return Response(
        build_error_envelope(
            exc.message,
            status_code=exc.status_code,
            code=exc.code.value,
            extra=extra or None,
        ),
        status=exc.status_code,
    )


def _hub_error_response(exc: HubError) -> Response:
    return Response(
        build_error_envelope(
            exc.message or exc.code,
            status_code=exc.status,
            code=exc.code,
        ),
        status=exc.status,
        headers=exc.headers or None,
    )


class EnvHubSubmissionView(APIView):
    """POST /simulate/api/hub/submissions/ behind `ENV_HUB_PRIVATE_PUBLISH`."""

    versioning_class = None
    authentication_classes = [HubTokenAuthentication, APIKeyAuthentication]
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser]
    renderer_classes = [JSONRenderer]
    http_method_names = ["post", "options"]

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        if not getattr(settings, "ENV_HUB_PRIVATE_PUBLISH", False):
            raise NotFound(detail=_NOT_FOUND_DETAIL)
        super().initial(request, *args, **kwargs)

    def handle_exception(self, exc: Exception) -> Response:
        if isinstance(exc, HubError):
            return _hub_error_response(exc)
        return super().handle_exception(exc)

    @viewer_denied("submit an environment package")
    @validated_request(
        manual_parameters=[
            openapi.Parameter(
                "file",
                openapi.IN_FORM,
                type=openapi.TYPE_FILE,
                required=True,
                description="Environment Hub package tar.gz archive.",
            ),
            openapi.Parameter(
                "visibility",
                openapi.IN_FORM,
                type=openapi.TYPE_STRING,
                enum=list(EnvHubVisibility.values),
                required=False,
                default=EnvHubVisibility.PRIVATE.value,
                description="Submission visibility ('private' or 'public').",
            ),
            openapi.Parameter(
                "ref",
                openapi.IN_FORM,
                type=openapi.TYPE_STRING,
                required=False,
                description="Optional expected package reference (@handle/name@version).",
            ),
            openapi.Parameter(
                "package_digest",
                openapi.IN_FORM,
                type=openapi.TYPE_STRING,
                required=False,
                description="Optional expected sha256 package digest.",
            ),
            openapi.Parameter(
                "archive_sha256",
                openapi.IN_FORM,
                type=openapi.TYPE_STRING,
                required=False,
                description="Optional expected sha256 digest of the uploaded archive.",
            ),
        ],
        responses={
            202: EnvHubSubmissionResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            403: EnvHubForbiddenErrorSerializer,
            404: ApiTextErrorResponseSerializer,
            409: ApiTextErrorResponseSerializer,
            413: ApiTextErrorResponseSerializer,
            422: ApiTextErrorResponseSerializer,
            429: ApiTextErrorResponseSerializer,
        },
    )
    def post(self, request: Request) -> Response:
        raw_visibility = str(
            request.data.get("visibility") or EnvHubVisibility.PRIVATE.value
        ).strip()
        is_public_request = raw_visibility == EnvHubVisibility.PUBLIC.value

        if is_public_request:
            if not getattr(settings, "ENV_HUB_PUBLIC_PUBLISH", False):
                raise NotFound(detail=_NOT_FOUND_DETAIL)
            if uses_org_api_key(request):
                return _package_error_response(
                    PackageValidationError(
                        PackageErrorCode.PUBLISHER_FORBIDDEN,
                        "Organization API keys may only submit private packages; use a signed-in session or a Hub token for public submissions.",
                        status_code=status.HTTP_403_FORBIDDEN,
                    )
                )
            throttle = HubSubmitThrottle()
            if not throttle.allow_request(request, self):
                raise Throttled(wait=throttle.wait())
        elif uses_org_api_key(request) and not _is_person_bound_org_api_key(request):
            return _package_error_response(
                PackageValidationError(
                    PackageErrorCode.PUBLISHER_FORBIDDEN,
                    "Organization system API keys cannot submit environment packages; use a user-bound API key or signed-in session.",
                    status_code=status.HTTP_403_FORBIDDEN,
                )
            )

        serializer = EnvHubSubmissionUploadSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                build_error_envelope(
                    serializer.errors,
                    status_code=status.HTTP_400_BAD_REQUEST,
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )

        validated_data = serializer.validated_data
        visibility = EnvHubVisibility(validated_data["visibility"])
        uploaded_file = validated_data["file"]
        max_bytes = int(settings.HARNESS_BUNDLE_UPLOAD_MAX_BYTES)
        if int(getattr(uploaded_file, "size", 0) or 0) > max_bytes:
            return _package_error_response(
                PackageValidationError(
                    PackageErrorCode.PACKAGE_TOO_LARGE,
                    f"Package exceeds the {max_bytes}-byte compressed upload limit.",
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    check_id=PackageCheckId.S1,
                )
            )

        if isinstance(request.auth, HubToken):
            hub_token_publisher_id = request.auth.publisher_id
            organization = None
            workspace = None
            bound_org_id = None
        else:
            hub_token_publisher_id = None
            organization, workspace = request_scope(request)
            if visibility is EnvHubVisibility.PUBLIC:
                workspace = None
            bound_org_id = scoped_org_id(request)

        archive_bytes = uploaded_file.read(max_bytes + 1)
        try:
            version, validated = submit_package(
                archive_bytes=archive_bytes,
                user=request.user,
                organization=organization,
                workspace=workspace,
                bound_org_id=bound_org_id,
                hub_token_publisher_id=hub_token_publisher_id,
                visibility=visibility,
                expected_ref=validated_data.get("ref") or None,
                expected_package_digest=validated_data.get("package_digest") or None,
                expected_archive_sha256=validated_data.get("archive_sha256") or None,
            )
        except PackageValidationError as exc:
            return _package_error_response(exc)

        return Response(
            serialize_submission(
                version,
                checks=[check.to_dict() for check in validated.checks],
                stripped_files=validated.stripped_files,
                warnings=validated.warnings,
            ),
            status=status.HTTP_202_ACCEPTED,
        )


_MAX_IDEMPOTENCY_KEY_CHARS = 255
_MAX_MODERATE_PEEK_BYTES = 65536
_PUBLIC_MODERATION_ACTIONS = frozenset(
    {
        EnvHubModerationAction.QUARANTINE,
        EnvHubModerationAction.REMOVE,
        EnvHubModerationAction.RESTORE,
        EnvHubModerationAction.REPORT,
    }
)
_PUBLIC_MODERATION_ACTION_VALUES = frozenset(
    action.value for action in _PUBLIC_MODERATION_ACTIONS
)


def _env_hub_features() -> dict[str, bool]:
    private_enabled = bool(getattr(settings, "ENV_HUB_PRIVATE_PUBLISH", False))
    return {
        "private_registry": private_enabled,
        "community_hub": bool(
            private_enabled and getattr(settings, "ENV_HUB_PUBLIC_PUBLISH", False)
        ),
    }


def _is_session_maintainer(request: Request) -> bool:
    if is_hub_token(request) or uses_org_api_key(request):
        return False
    return is_maintainer(request.user, bound_org_id=scoped_org_id(request))


def _session_required_error(request: Request, *, action_label: str) -> Response | None:
    if is_hub_token(request):
        return Response(
            build_error_envelope(
                f"Hub tokens cannot {action_label}; use a signed-in session.",
                status_code=status.HTTP_403_FORBIDDEN,
                code="OMEGA_HUB_TOKEN_SCOPE",
            ),
            status=status.HTTP_403_FORBIDDEN,
        )
    if uses_org_api_key(request):
        return Response(
            build_error_envelope(
                f"A signed-in session is required to {action_label}.",
                status_code=status.HTTP_403_FORBIDDEN,
                code="OMEGA_HUB_SESSION_REQUIRED",
            ),
            status=status.HTTP_403_FORBIDDEN,
        )
    return None


def _publish_error_response(exc: EnvHubPublishError) -> Response:
    return Response(
        build_error_envelope(
            exc.message,
            status_code=exc.status_code,
            code=exc.code.value,
        ),
        status=exc.status_code,
    )


def _private_notice_gone_response(notice_entry: EnvHubEntry) -> Response:
    publisher = notice_entry.publisher
    entry_status = str(notice_entry.status)
    return Response(
        {
            "status": entry_status,
            "category": public_moderation_category(notice_entry),
            "ref": f"@{publisher.handle}/{notice_entry.name}",
            "handle": publisher.handle,
            "name": notice_entry.name,
        },
        status=status.HTTP_410_GONE,
    )


def _can_act_for_entry_publisher(request: Request, publisher: Publisher) -> bool:
    if isinstance(request.auth, HubToken):
        return bool(request.auth.publisher_id == publisher.pk)
    if uses_org_api_key(request) and not _is_person_bound_org_api_key(request):
        return False
    return can_act_for_publisher(
        request.user,
        publisher,
        bound_org_id=scoped_org_id(request),
    )


def _resolve_visible_version_or_notice(
    organization: Any,
    workspace: Any,
    handle: str,
    name: str,
    *,
    requested_version: str | None,
) -> tuple[EnvHubVersion | None, EnvHubEntry | None]:
    normalized_handle = _normalize_handle(handle)
    private_version = private_version_for_ref(
        organization,
        workspace,
        normalized_handle,
        name,
        version=requested_version,
        include_unlisted=True,
        include_preview=False,
    )
    if private_version is not None:
        return private_version, None

    private_notice = private_notice_entry(
        organization,
        workspace,
        normalized_handle,
        name,
    )
    if private_notice is not None:
        return None, private_notice

    public_version = public_version_for_ref(
        normalized_handle,
        name,
        version=requested_version,
        include_preview=False,
    )
    if public_version is not None:
        return public_version, None

    public_notice = public_notice_entry(normalized_handle, name)
    if public_notice is not None:
        return None, public_notice

    raise NotFound(detail=_NOT_FOUND_DETAIL)


class EnvHubPrivateAPIView(APIView):
    """Base class for signed-in Environment Hub endpoints behind `ENV_HUB_PRIVATE_PUBLISH`."""

    versioning_class = None
    permission_classes = [IsAuthenticated]
    renderer_classes = [JSONRenderer]

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        if not getattr(settings, "ENV_HUB_PRIVATE_PUBLISH", False):
            raise NotFound(detail=_NOT_FOUND_DETAIL)
        super().initial(request, *args, **kwargs)


class EnvHubSubmissionDetailView(EnvHubPrivateAPIView):
    """GET /simulate/api/hub/submissions/{id}/ — publisher-only live submission status."""

    authentication_classes = [HubTokenAuthentication, APIKeyAuthentication]
    http_method_names = ["get", "head", "options"]

    def handle_exception(self, exc: Exception) -> Response:
        if isinstance(exc, HubError):
            return _hub_error_response(exc)
        return super().handle_exception(exc)

    @validated_request(
        responses={
            200: EnvHubSubmissionStatusResponseSerializer,
            403: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
        },
    )
    def get(self, request: Request, submission_id: uuid.UUID) -> Response:
        if isinstance(request.auth, HubToken):
            organization = request.auth.publisher.owner_org
            workspace = None
        else:
            organization, workspace = request_scope(request)

        public_publish_enabled = bool(
            getattr(settings, "ENV_HUB_PUBLIC_PUBLISH", False)
        )
        caller_is_maintainer = public_publish_enabled and _is_session_maintainer(
            request
        )
        bound_org_id = scoped_org_id(request)

        version = submission_for_organization(submission_id, organization, workspace)
        via_maintainer = False
        if version is None:
            if caller_is_maintainer:
                version = submission_for_maintainer(
                    submission_id,
                    request.user,
                    bound_org_id=bound_org_id,
                )
                via_maintainer = version is not None
            if version is None:
                raise NotFound(detail=_NOT_FOUND_DETAIL)

        if not via_maintainer and not _can_act_for_entry_publisher(
            request, version.entry.publisher
        ):
            if (
                caller_is_maintainer
                and version.entry.visibility == EnvHubVisibility.PUBLIC.value
            ):
                version = submission_for_maintainer(
                    submission_id,
                    request.user,
                    bound_org_id=bound_org_id,
                )
                if version is None:
                    raise NotFound(detail=_NOT_FOUND_DETAIL)
                via_maintainer = True
            else:
                return Response(
                    build_error_envelope(
                        "Only an authorized publisher admin can view submission status.",
                        status_code=status.HTTP_403_FORBIDDEN,
                        code=PackageErrorCode.PUBLISHER_FORBIDDEN.value,
                    ),
                    status=status.HTTP_403_FORBIDDEN,
                )

        is_public_entry = version.entry.visibility == EnvHubVisibility.PUBLIC.value
        return Response(
            serialize_submission_status(
                version,
                features=_env_hub_features(),
                can_review=bool(caller_is_maintainer and is_public_entry),
                can_moderate=bool(caller_is_maintainer and is_public_entry),
            ),
            status=status.HTTP_200_OK,
        )


@workspace_read_only
class EnvHubSubmissionReviewView(EnvHubPrivateAPIView):
    """POST /simulate/api/hub/submissions/{id}/review/ — maintainer approve or reject."""

    authentication_classes = [HubTokenAuthentication, APIKeyAuthentication]
    http_method_names = ["post", "options"]

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        if not getattr(settings, "ENV_HUB_PUBLIC_PUBLISH", False):
            raise NotFound(detail=_NOT_FOUND_DETAIL)
        super().initial(request, *args, **kwargs)

    def handle_exception(self, exc: Exception) -> Response:
        if isinstance(exc, HubError):
            return _hub_error_response(exc)
        return super().handle_exception(exc)

    @validated_request(
        request_serializer=EnvHubReviewRequestSerializer,
        request_methods=["POST"],
        strict_request_validation=False,
        responses={
            200: EnvHubReviewResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            403: EnvHubForbiddenErrorSerializer,
            404: ApiTextErrorResponseSerializer,
            409: ApiTextErrorResponseSerializer,
        },
    )
    def post(self, request: Request, submission_id: uuid.UUID) -> Response:
        session_error = _session_required_error(
            request, action_label="review submissions"
        )
        if session_error is not None:
            return session_error

        bound_org_id = scoped_org_id(request)
        if not is_maintainer(request.user, bound_org_id=bound_org_id):
            return Response(
                build_error_envelope(
                    "Only an Environment Hub maintainer can review community submissions.",
                    status_code=status.HTTP_403_FORBIDDEN,
                    code="OMEGA_HUB_NOT_MAINTAINER",
                ),
                status=status.HTTP_403_FORBIDDEN,
            )

        serializer = EnvHubReviewRequestSerializer(data=request.data or {})
        if not serializer.is_valid():
            return Response(
                build_error_envelope(
                    serializer.errors,
                    status_code=status.HTTP_400_BAD_REQUEST,
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )

        version = submission_for_maintainer(
            submission_id,
            request.user,
            bound_org_id=bound_org_id,
        )
        if version is None:
            raise NotFound(detail=_NOT_FOUND_DETAIL)

        validated = serializer.validated_data
        decision = EnvHubReviewDecision(validated["decision"])
        note = validated.get("note", "")

        try:
            reviewed = review_submission(
                version,
                decision=decision,
                actor=request.user,
                note=note,
            )
        except EnvHubPublishError as exc:
            return _publish_error_response(exc)

        return Response(
            serialize_review_result(reviewed, decision=decision),
            status=status.HTTP_200_OK,
        )


@workspace_read_only
class EnvHubEnvironmentPullView(EnvHubPrivateAPIView):
    """POST /simulate/api/hub/environments/{handle}/{name}/pull/ — 10-minute train-only signed URLs."""

    http_method_names = ["post", "options"]

    @validated_request(
        request_serializer=EnvHubPullRequestSerializer,
        request_methods=["POST"],
        strict_request_validation=False,
        responses={
            200: EnvHubPullResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            409: ApiTextErrorResponseSerializer,
            410: ApiTextErrorResponseSerializer,
        },
    )
    def post(self, request: Request, handle: str, name: str) -> Response:
        serializer = EnvHubPullRequestSerializer(data=request.data or {})
        if not serializer.is_valid():
            return Response(
                build_error_envelope(
                    serializer.errors,
                    status_code=status.HTTP_400_BAD_REQUEST,
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )

        organization, workspace = request_scope(request)
        if organization is None:
            raise NotFound(detail=_NOT_FOUND_DETAIL)

        requested_version = (
            serializer.validated_data.get("version") or ""
        ).strip() or None
        version, notice_entry = _resolve_visible_version_or_notice(
            organization,
            workspace,
            handle,
            name,
            requested_version=requested_version,
        )
        if notice_entry is not None:
            return _private_notice_gone_response(notice_entry)
        assert version is not None

        try:
            result = pull_version(
                version,
                organization=organization,
                actor=request.user,
            )
        except EnvHubPublishError as exc:
            return _publish_error_response(exc)

        return Response(serialize_pull_result(result), status=status.HTTP_200_OK)


class EnvHubEnvironmentForkView(EnvHubPrivateAPIView):
    """POST /simulate/api/hub/environments/{handle}/{name}/fork/ — idempotent private fork."""

    http_method_names = ["post", "options"]

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        if not (
            getattr(settings, "ENV_HUB_PRIVATE_PUBLISH", False)
            or getattr(settings, "ENV_HUB_PUBLIC_API", False)
            or getattr(settings, "ENV_HUB_UPSTREAM_IMPORT", False)
        ):
            raise NotFound(detail=_NOT_FOUND_DETAIL)
        APIView.initial(self, request, *args, **kwargs)

    @viewer_denied("fork an environment")
    @validated_request(
        request_serializer=EnvHubForkRequestSerializer,
        request_methods=["POST"],
        strict_request_validation=False,
        manual_parameters=[
            openapi.Parameter(
                "Idempotency-Key",
                openapi.IN_HEADER,
                type=openapi.TYPE_STRING,
                required=True,
                description="Idempotency key for safe fork retries.",
            ),
        ],
        responses={
            200: EnvHubForkResponseSerializer,
            201: EnvHubForkResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            403: EnvHubForbiddenErrorSerializer,
            404: ApiTextErrorResponseSerializer,
            409: ApiTextErrorResponseSerializer,
            410: ApiTextErrorResponseSerializer,
        },
    )
    def post(self, request: Request, handle: str, name: str) -> Response:
        if uses_org_api_key(request) and not _is_person_bound_org_api_key(request):
            return Response(
                build_error_envelope(
                    "Organization system API keys cannot fork environments; use a user-bound API key or signed-in session.",
                    status_code=status.HTTP_403_FORBIDDEN,
                    code=PackageErrorCode.PUBLISHER_FORBIDDEN.value,
                ),
                status=status.HTTP_403_FORBIDDEN,
            )
        raw_key = request.headers.get("Idempotency-Key")
        idempotency_key = raw_key.strip() if isinstance(raw_key, str) else ""
        if not idempotency_key:
            return Response(
                build_error_envelope(
                    "Idempotency-Key header is required.",
                    status_code=status.HTTP_400_BAD_REQUEST,
                    code="idempotency_key_required",
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )
        if len(idempotency_key) > _MAX_IDEMPOTENCY_KEY_CHARS or any(
            ord(char) < 0x20 or ord(char) == 0x7F for char in idempotency_key
        ):
            return Response(
                build_error_envelope(
                    "Idempotency-Key header is invalid.",
                    status_code=status.HTTP_400_BAD_REQUEST,
                    code="idempotency_key_invalid",
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = EnvHubForkRequestSerializer(data=request.data or {})
        if not serializer.is_valid():
            return Response(
                build_error_envelope(
                    serializer.errors,
                    status_code=status.HTTP_400_BAD_REQUEST,
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )

        organization, workspace = request_scope(request)
        if organization is None:
            raise NotFound(detail=_NOT_FOUND_DETAIL)

        bound_org_id = scoped_org_id(request)
        if bound_org_id is not None and str(bound_org_id) != str(organization.id):
            return Response(
                build_error_envelope(
                    "Session is not scoped to this organization.",
                    status_code=status.HTTP_403_FORBIDDEN,
                    code=PackageErrorCode.PUBLISHER_FORBIDDEN.value,
                ),
                status=status.HTTP_403_FORBIDDEN,
            )

        validated = serializer.validated_data
        requested_version = (validated.get("version") or "").strip() or None
        private_publish_enabled = bool(
            getattr(settings, "ENV_HUB_PRIVATE_PUBLISH", False)
        )
        if private_publish_enabled:
            source_version, notice_entry = _resolve_visible_version_or_notice(
                organization,
                workspace,
                handle,
                name,
                requested_version=requested_version,
            )
            if notice_entry is not None:
                return _private_notice_gone_response(notice_entry)
        else:
            normalized_handle = _normalize_handle(handle)
            source_version = public_version_for_ref(
                normalized_handle,
                name,
                version=requested_version,
                include_preview=False,
            )
            if source_version is None:
                notice_entry = public_notice_entry(normalized_handle, name)
                if notice_entry is not None:
                    return _private_notice_gone_response(notice_entry)
                raise NotFound(detail=_NOT_FOUND_DETAIL)
            if (
                not is_public_version(source_version)
                or not is_certified_hub_version(source_version)
                or is_official_hub_version(source_version)
            ):
                raise NotFound(detail=_NOT_FOUND_DETAIL)
        assert source_version is not None

        try:
            forked_version, created = fork_version(
                source_version,
                organization=organization,
                workspace=workspace,
                idempotency_key=idempotency_key,
                actor=request.user,
                target_handle=(validated.get("handle") or "").strip() or None,
                target_name=(validated.get("name") or "").strip() or None,
                title=(validated.get("title") or "").strip() or None,
            )
        except EnvHubPublishError as exc:
            return _publish_error_response(exc)

        return Response(
            serialize_fork_result(forked_version, created=created),
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class EnvHubEnvironmentModerateView(EnvHubPrivateAPIView):
    """POST /simulate/api/hub/environments/{handle}/{name}/moderate/ — yank, unlist, quarantine, remove, restore, report."""

    authentication_classes = [HubTokenAuthentication, APIKeyAuthentication]
    http_method_names = ["post", "options"]

    def handle_exception(self, exc: Exception) -> Response:
        if isinstance(exc, HubError):
            return _hub_error_response(exc)
        return super().handle_exception(exc)

    @viewer_denied("moderate an environment")
    @validated_request(
        request_serializer=EnvHubModerateRequestSerializer,
        request_methods=["POST"],
        strict_request_validation=False,
        responses={
            200: EnvHubModerationResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            403: EnvHubForbiddenErrorSerializer,
            404: ApiTextErrorResponseSerializer,
            409: ApiTextErrorResponseSerializer,
            429: ApiTextErrorResponseSerializer,
        },
    )
    def post(self, request: Request, handle: str, name: str) -> Response:
        serializer = EnvHubModerateRequestSerializer(data=request.data or {})
        if not serializer.is_valid():
            return Response(
                build_error_envelope(
                    serializer.errors,
                    status_code=status.HTTP_400_BAD_REQUEST,
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )

        validated = serializer.validated_data
        action = EnvHubModerationAction(validated["action"])
        normalized_handle = _normalize_handle(handle)
        category = (validated.get("category") or "").strip()
        note = (validated.get("note") or "").strip()
        reason = (validated.get("reason") or "").strip()
        effective_note = note or reason

        if action in _PUBLIC_MODERATION_ACTIONS:
            if not getattr(settings, "ENV_HUB_PUBLIC_PUBLISH", False):
                raise NotFound(detail=_NOT_FOUND_DETAIL)

            session_error = _session_required_error(
                request,
                action_label=(
                    "report an environment"
                    if action is EnvHubModerationAction.REPORT
                    else "moderate a public environment"
                ),
            )
            if session_error is not None:
                return session_error

            if action is EnvHubModerationAction.REPORT:
                throttle = HubReportWriteThrottle()
                if not throttle.allow_request(request, self):
                    raise Throttled(wait=throttle.wait())

                entry = public_entry_for_report(normalized_handle, name)
                if entry is None:
                    raise NotFound(detail=_NOT_FOUND_DETAIL)

                try:
                    report_hub_entry(
                        entry,
                        category=category,
                        note=effective_note,
                        actor=request.user,
                    )
                except EnvHubPublishError as exc:
                    return _publish_error_response(exc)

                return Response(
                    serialize_moderation_result(
                        action=action,
                        entry=entry,
                        version=None,
                        latest_version=entry.latest_version,
                        category=category,
                    ),
                    status=status.HTTP_200_OK,
                )

            bound_org_id = scoped_org_id(request)
            if not is_maintainer(request.user, bound_org_id=bound_org_id):
                return Response(
                    build_error_envelope(
                        "Only an Environment Hub maintainer can perform this moderation action.",
                        status_code=status.HTTP_403_FORBIDDEN,
                        code="OMEGA_HUB_NOT_MAINTAINER",
                    ),
                    status=status.HTTP_403_FORBIDDEN,
                )

            entry = entry_for_maintainer_moderation(
                normalized_handle,
                name,
                request.user,
                bound_org_id=bound_org_id,
            )
            if entry is None:
                raise NotFound(detail=_NOT_FOUND_DETAIL)

            try:
                if action is EnvHubModerationAction.QUARANTINE:
                    updated_entry = quarantine_hub_entry(
                        entry,
                        category=category,
                        note=effective_note,
                        actor=request.user,
                    )
                    return Response(
                        serialize_moderation_result(
                            action=action,
                            entry=updated_entry,
                            version=None,
                            latest_version=updated_entry.latest_version,
                            category=category,
                        ),
                        status=status.HTTP_200_OK,
                    )

                if action is EnvHubModerationAction.REMOVE:
                    updated_entry, blocked_digests = remove_hub_entry(
                        entry,
                        category=category,
                        note=effective_note,
                        actor=request.user,
                    )
                    return Response(
                        serialize_moderation_result(
                            action=action,
                            entry=updated_entry,
                            version=None,
                            latest_version=updated_entry.latest_version,
                            category=category,
                            blocked_digests=blocked_digests,
                        ),
                        status=status.HTTP_200_OK,
                    )

                updated_entry = restore_hub_entry(
                    entry,
                    note=effective_note,
                    actor=request.user,
                )
                return Response(
                    serialize_moderation_result(
                        action=action,
                        entry=updated_entry,
                        version=None,
                        latest_version=updated_entry.latest_version,
                    ),
                    status=status.HTTP_200_OK,
                )
            except EnvHubPublishError as exc:
                return _publish_error_response(exc)

        if is_hub_token(request):
            return Response(
                build_error_envelope(
                    "Hub tokens cannot moderate environments; use a signed-in session.",
                    status_code=status.HTTP_403_FORBIDDEN,
                    code="OMEGA_HUB_TOKEN_SCOPE",
                ),
                status=status.HTTP_403_FORBIDDEN,
            )

        organization, workspace = request_scope(request)
        entry = entry_for_moderation(
            organization,
            workspace,
            normalized_handle,
            name,
        )
        if entry is None:
            raise NotFound(detail=_NOT_FOUND_DETAIL)

        if not _can_act_for_entry_publisher(request, entry.publisher):
            return Response(
                build_error_envelope(
                    "Only an authorized publisher admin can moderate this environment.",
                    status_code=status.HTTP_403_FORBIDDEN,
                    code=PackageErrorCode.PUBLISHER_FORBIDDEN.value,
                ),
                status=status.HTTP_403_FORBIDDEN,
            )

        try:
            if action is EnvHubModerationAction.YANK:
                version_str = (validated.get("version") or "").strip() or None
                yanked_version, new_latest = yank_hub_version(
                    entry,
                    version_str=version_str,
                    reason=reason,
                    actor=request.user,
                )
                return Response(
                    serialize_moderation_result(
                        action=action,
                        entry=yanked_version.entry,
                        version=yanked_version,
                        latest_version=new_latest,
                    ),
                    status=status.HTTP_200_OK,
                )

            unlisted_entry = unlist_hub_entry(
                entry,
                reason=reason,
                actor=request.user,
            )
            return Response(
                serialize_moderation_result(
                    action=action,
                    entry=unlisted_entry,
                    version=None,
                    latest_version=unlisted_entry.latest_version,
                ),
                status=status.HTTP_200_OK,
            )
        except EnvHubPublishError as exc:
            return _publish_error_response(exc)


def _is_moderate_workspace_write_exempt(request: Any) -> bool:
    """Skip workspace viewer write refusal for public report and maintainer moderation actions."""
    if getattr(request, "method", None) != "POST":
        return False
    raw_request = getattr(request, "_request", request)
    try:
        raw_length = int(raw_request.META.get("CONTENT_LENGTH") or 0)
    except (TypeError, ValueError):
        raw_length = 0
    if raw_length > _MAX_MODERATE_PEEK_BYTES:
        return False
    try:
        raw_body = raw_request.body
    except Exception:  # noqa: BLE001
        return False
    if not raw_body or len(raw_body) > _MAX_MODERATE_PEEK_BYTES:
        return False
    try:
        payload = json.loads(raw_body)
    except (UnicodeDecodeError, ValueError):
        return False
    if not isinstance(payload, Mapping):
        return False
    return payload.get("action") in _PUBLIC_MODERATION_ACTION_VALUES


EnvHubEnvironmentModerateView.post._workspace_write_exempt_when = (
    _is_moderate_workspace_write_exempt
)


class EnvHubPublisherClaimView(EnvHubPrivateAPIView):
    """POST /simulate/api/hub/publishers/ — thin wrapper over `omega_hub.services.publishers.create_publisher`."""

    http_method_names = ["post", "options"]

    @viewer_denied("claim a publisher namespace")
    @validated_request(
        request_serializer=EnvHubPublisherClaimRequestSerializer,
        request_methods=["POST"],
        strict_request_validation=False,
        responses={
            201: EnvHubPublisherClaimResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            403: EnvHubForbiddenErrorSerializer,
            404: ApiTextErrorResponseSerializer,
            409: ApiTextErrorResponseSerializer,
        },
    )
    def post(self, request: Request) -> Response:
        if is_hub_token(request):
            return Response(
                build_error_envelope(
                    "Hub tokens cannot claim a publisher namespace.",
                    status_code=status.HTTP_403_FORBIDDEN,
                    code="OMEGA_HUB_TOKEN_SCOPE",
                ),
                status=status.HTTP_403_FORBIDDEN,
            )
        if uses_org_api_key(request):
            return Response(
                build_error_envelope(
                    "A signed-in session is required to claim a publisher namespace.",
                    status_code=status.HTTP_403_FORBIDDEN,
                    code="OMEGA_HUB_SESSION_REQUIRED",
                ),
                status=status.HTTP_403_FORBIDDEN,
            )

        serializer = EnvHubPublisherClaimRequestSerializer(data=request.data or {})
        if not serializer.is_valid():
            return Response(
                build_error_envelope(
                    serializer.errors,
                    status_code=status.HTTP_400_BAD_REQUEST,
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )

        organization, _ = request_scope(request)
        if organization is None:
            raise NotFound(detail=_NOT_FOUND_DETAIL)

        validated = serializer.validated_data
        try:
            publisher = omega_publishers.create_publisher(
                request.user,
                handle=validated["handle"],
                kind=Publisher.Kind.ORGANIZATION,
                display_name=validated["display_name"],
                organization_id=organization.id,
                bound_org_id=scoped_org_id(request),
            )
        except HubError as exc:
            return Response(
                build_error_envelope(
                    exc.message or exc.code,
                    status_code=exc.status,
                    code=exc.code,
                ),
                status=exc.status,
            )

        return Response(
            serialize_claimed_publisher(publisher),
            status=status.HTTP_201_CREATED,
        )


class EnvHubEvidenceView(APIView):
    """POST /simulate/api/hub/evidence/ — publish, preview, and withdraw Hub evidence."""

    versioning_class = None
    authentication_classes = [HubTokenAuthentication, APIKeyAuthentication]
    permission_classes = [IsAuthenticated]
    renderer_classes = [JSONRenderer]
    http_method_names = ["post", "options"]

    def handle_exception(self, exc: Exception) -> Response:
        if isinstance(exc, HubError):
            return Response(
                {
                    "error": {
                        "code": exc.code,
                        "message": exc.message or exc.code,
                        "details": dict(exc.extra),
                    }
                },
                status=exc.status,
                headers=exc.headers,
            )
        return super().handle_exception(exc)

    # Not strict: the evidence service refuses bad input with its own error codes.
    @validated_request(
        request_serializer=EnvHubEvidenceRequestSerializer,
        responses={
            200: EnvHubEvidenceResponseSerializer,
            201: EnvHubEvidenceResponseSerializer,
        },
        strict_request_validation=False,
    )
    def post(self, request: Request) -> Response:
        if uses_org_api_key(request):
            return Response(
                {
                    "error": {
                        "code": EvidenceErrorCode.ORG_API_KEY_FORBIDDEN.value,
                        "message": "Organization API keys cannot publish or withdraw public Hub evidence.",
                        "details": {},
                    }
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        hub_token_publisher_id = (
            request.auth.publisher_id if isinstance(request.auth, HubToken) else None
        )
        try:
            response_body, status_code = dispatch_evidence_action(
                user=request.user,
                payload=request.data,
                bound_org_id=scoped_org_id(request),
                hub_token_publisher_id=hub_token_publisher_id,
            )
        except EvidenceError as exc:
            return Response(
                {
                    "error": {
                        "code": exc.code.value,
                        "message": exc.message,
                        "details": exc.details,
                    }
                },
                status=exc.status_code,
            )
        return Response(response_body, status=status_code)


__all__ = [
    "DEFAULT_PAGE_SIZE",
    "MAX_PAGE_SIZE",
    "PUBLIC_CACHE_CONTROL",
    "EnvHubEnvironmentForkView",
    "EnvHubEnvironmentModerateView",
    "EnvHubEnvironmentPullView",
    "EnvHubEvidenceView",
    "EnvHubPrivateAPIView",
    "EnvHubPublicAPIView",
    "EnvHubPublicEnvironmentDetailView",
    "EnvHubPublicEnvironmentListView",
    "EnvHubPublicEnvironmentReplaysView",
    "EnvHubPublicEnvironmentTasksView",
    "EnvHubPublisherClaimView",
    "EnvHubSubmissionDetailView",
    "EnvHubSubmissionReviewView",
    "EnvHubSubmissionView",
    "PublicEnvironmentSort",
    "PublicLicenseFilter",
]
