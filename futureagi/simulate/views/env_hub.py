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
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.api_key_constants import LEGACY_ORG_KEY_TYPE
from accounts.authentication import viewer_denied
from accounts.services.api_key_user import MINTER_ACTS_KEY_TYPES
from omega_hub.models import Publisher
from omega_hub.permissions import scoped_org_id, uses_org_api_key
from omega_hub.throttles import HubAnonReadThrottle
from simulate.models.env_hub import (
    EnvHubCertification,
    EnvHubEntry,
    EnvHubVersion,
    EnvHubVisibility,
)
from simulate.selectors.env_hub import (
    DEFERRED_LIST_FIELDS,
    public_eval_cards_for_version,
    public_latest_versions,
    public_notice_entry,
    public_replays_for_version,
    public_version_for_ref,
    public_versions,
    public_versions_for_ref,
)
from simulate.serializers.env_hub import (
    CATALOG_SCHEMA_ID,
    EnvHubForbiddenErrorSerializer,
    EnvHubSubmissionResponseSerializer,
    EnvHubSubmissionUploadSerializer,
    serialize_catalog_entry,
    serialize_notice_entry,
    serialize_replay,
    serialize_submission,
    withheld_summary_for_version,
)
from simulate.services.env_hub.licenses import LICENSE_TABLE, LicenseClass
from simulate.services.env_hub.packages import (
    PackageCheckId,
    PackageErrorCode,
    PackageValidationError,
    submit_package,
)
from simulate.services.env_hub.preview import EnvPreview, validate_preview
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
        "category": entry_status,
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
            raise ValidationError(
                {"certified": "certified must be 'true' or 'false'."}
            )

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
            list(sorted_queryset[offset : offset + page_size])
            if offset < total
            else []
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
        }
        return _cached_json_response(request, payload)


class EnvHubPublicEnvironmentTasksView(EnvHubPublicAPIView):
    """GET /simulate/api/hub/public/environments/{handle}/{name}/tasks/"""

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
        replay_id_param = _optional_query_str(request.query_params, "id")
        if replay_id_param is not None:
            try:
                replay_uuid = uuid.UUID(replay_id_param)
            except ValueError as exc:
                raise NotFound(detail=_NOT_FOUND_DETAIL) from exc
            replay = (
                public_replays_for_version(version).filter(id=replay_uuid).first()
            )
            if replay is None:
                raise NotFound(detail=_NOT_FOUND_DETAIL)
            payload: dict[str, Any] = {
                "schema": CATALOG_SCHEMA_ID,
                "ref": ref,
                "version": version.version,
                "replay": serialize_replay(replay),
            }
            return _cached_json_response(request, payload)

        replays = list(public_replays_for_version(version))
        payload = {
            "schema": CATALOG_SCHEMA_ID,
            "ref": ref,
            "version": version.version,
            "replays": [serialize_replay(replay) for replay in replays],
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


class EnvHubSubmissionView(APIView):
    """POST /simulate/api/hub/submissions/ behind `ENV_HUB_PRIVATE_PUBLISH`."""

    versioning_class = None
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser]
    renderer_classes = [JSONRenderer]
    http_method_names = ["post", "options"]

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        if not getattr(settings, "ENV_HUB_PRIVATE_PUBLISH", False):
            raise NotFound(detail=_NOT_FOUND_DETAIL)
        super().initial(request, *args, **kwargs)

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
        },
    )
    def post(self, request: Request) -> Response:
        if uses_org_api_key(request) and not _is_person_bound_org_api_key(request):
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
        if visibility is EnvHubVisibility.PUBLIC:
            if not getattr(settings, "ENV_HUB_PUBLIC_PUBLISH", False):
                raise NotFound(detail=_NOT_FOUND_DETAIL)
            if uses_org_api_key(request):
                return _package_error_response(
                    PackageValidationError(
                        PackageErrorCode.PUBLISHER_FORBIDDEN,
                        "Organization API keys may only submit private packages.",
                        status_code=status.HTTP_403_FORBIDDEN,
                    )
                )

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

        organization, workspace = request_scope(request)
        archive_bytes = uploaded_file.read(max_bytes + 1)
        try:
            version, validated = submit_package(
                archive_bytes=archive_bytes,
                user=request.user,
                organization=organization,
                workspace=workspace,
                bound_org_id=scoped_org_id(request),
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


__all__ = [
    "DEFAULT_PAGE_SIZE",
    "MAX_PAGE_SIZE",
    "PUBLIC_CACHE_CONTROL",
    "EnvHubPublicAPIView",
    "EnvHubPublicEnvironmentDetailView",
    "EnvHubPublicEnvironmentListView",
    "EnvHubPublicEnvironmentReplaysView",
    "EnvHubPublicEnvironmentTasksView",
    "EnvHubSubmissionView",
    "PublicEnvironmentSort",
    "PublicLicenseFilter",
]
