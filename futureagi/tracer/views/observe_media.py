"""Short-lived signed URLs for media offloaded at ingest, and the internal
route the fi-collector stores span media through."""

import os
import secrets

import structlog
from rest_framework import serializers, status
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import APIException
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.observe_media import ObserveMedia
from tracer.models.project import Project
from tracer.serializers.filters import StrictInputSerializer
from tracer.utils.media_offload import (
    ALLOWED_MIME_TYPES,
    MAX_MEDIA_BYTES,
    MediaRefused,
    make_media_ref,
    media_url_ttl_seconds,
    presign_media_url,
    project_offload_enabled,
    project_redacts_pii,
    store_collector_media,
)
from tracer.utils.workspace_scope import (
    get_request_organization,
    project_queryset_for_request,
)

logger = structlog.get_logger(__name__)

MEDIA_NOT_FOUND = "Media not found."


class ObserveMediaUrlResponseSerializer(serializers.Serializer):
    url = serializers.CharField()
    mime_type = serializers.CharField()
    size_bytes = serializers.IntegerField()
    expires_in = serializers.IntegerField()


class ObserveMediaUrlView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        responses={
            200: ObserveMediaUrlResponseSerializer,
            **dict.fromkeys((401, 403, 404), ApiErrorResponseSerializer),
        },
        operation_id="observe_media_url",
    )
    def get(self, request, media_id):
        gm = GeneralMethods(request=request)
        organization = get_request_organization(request)
        if organization is None:
            return gm.not_found(MEDIA_NOT_FOUND)
        media = (
            ObserveMedia.no_workspace_objects.filter(
                pk=media_id,
                organization=organization,
                project__in=project_queryset_for_request(request),
                deleted=False,
            )
            .select_related("project")
            .first()
        )
        # A project that redacts PII (any mode) serves no media, even if some
        # was offloaded before the setting changed.
        if media is None or project_redacts_pii(media.project):
            return gm.not_found(MEDIA_NOT_FOUND)
        expires_in = media_url_ttl_seconds()
        try:
            url = presign_media_url(media.storage_key, expires_in)
        except Exception as exc:  # noqa: BLE001 - presign storage boundary; log error_class only and return 404
            logger.warning("media_sign_failed", error_class=type(exc).__name__)
            return gm.not_found(MEDIA_NOT_FOUND)
        return gm.success_response(
            {
                "url": url,
                "mime_type": media.mime_type,
                "size_bytes": media.size_bytes,
                "expires_in": expires_in,
            }
        )


class ObserveMediaCollectorRequestSerializer(StrictInputSerializer):
    project_id = serializers.UUIDField()
    mime_type = serializers.ChoiceField(choices=sorted(ALLOWED_MIME_TYPES))
    # base64 of at most MAX_MEDIA_BYTES; the size rules are re-checked on use.
    data = serializers.CharField(  # type: ignore[assignment]  # shadows Serializer.data
        max_length=(MAX_MEDIA_BYTES // 3 + 1) * 4, trim_whitespace=False
    )


class ObserveMediaCollectorResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    mime_type = serializers.CharField()
    size_bytes = serializers.IntegerField()
    token = serializers.CharField()


def _collector_error(message: str, status: int) -> Response:
    return Response(build_error_envelope(message, status_code=status), status=status)


class CollectorMediaUser:
    """DRF identity of the fi-collector's media offload, valid on one route."""

    is_authenticated = True
    is_collector_media = True


# fi-collector refuses the same values (pkg/mediaoffload FromEnv); the installers generate a
# real one. The compose files start from a published value, so it never opens the route
# outside a local install. It is compared here and never written to a log.
COLLECTOR_MEDIA_SECRET_ENV = "FI_COLLECTOR_MEDIA_SECRET"
MIN_COLLECTOR_MEDIA_SECRET_LENGTH = 32
_STARTING_COLLECTOR_MEDIA_SECRET = "local-dev-only-collector-media-secret-replace-me"


def _collector_secret_problem(configured: str) -> str | None:
    """Why a configured secret cannot be trusted, or None.

    The published default literal is refused unconditionally whenever
    ``ENV_TYPE != "test"`` (including ``local`` and unset ``ENV_TYPE``).
    Outside ``local`` and ``test``, unset or short (<32 char) secrets are
    also refused.
    """
    env_type = os.environ.get("ENV_TYPE", "production").strip().lower()
    if env_type == "test":
        return None
    if configured == _STARTING_COLLECTOR_MEDIA_SECRET:
        return "published_default"
    if env_type == "local":
        return None
    if not configured:
        return "unset"
    if len(configured) < MIN_COLLECTOR_MEDIA_SECRET_LENGTH:
        return "too_short"
    return None


class CollectorMediaNotConfigured(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "Media offload is not configured."
    default_code = "media_offload_not_configured"


class CollectorMediaAuthentication(BaseAuthentication):
    """Accept FI_COLLECTOR_MEDIA_SECRET, a credential of the media route only.

    It is not INTERNAL_API_SECRET: that bearer is fleet-wide and opens other
    internal routes, and this one is accepted nowhere else because only this
    view lists this class.

    Outside local and test installs a secret that is empty, under 32 characters or
    the published starting value closes the route with a 503 and one log line that
    names the setting, never its value.
    """

    def authenticate(self, request):
        parts = get_authorization_header(request).split()
        if len(parts) != 2 or parts[0].lower() != b"bearer":
            return None
        configured = os.environ.get(COLLECTOR_MEDIA_SECRET_ENV, "")
        problem = _collector_secret_problem(configured)
        if problem is not None:
            logger.error(
                "collector_media_secret_refused",
                env_var=COLLECTOR_MEDIA_SECRET_ENV,
                reason=problem,
            )
            raise CollectorMediaNotConfigured()
        if not configured:
            return None
        try:
            supplied = parts[1].decode("utf-8")
        except UnicodeDecodeError:
            return None
        if not secrets.compare_digest(supplied, configured):
            return None
        return CollectorMediaUser(), None


class IsCollectorMedia(BasePermission):
    """Only the identity CollectorMediaAuthentication returns, never a user."""

    def has_permission(self, request, view):
        return getattr(request.user, "is_collector_media", False) is True


class ObserveMediaCollectorView(APIView):
    """Internal: the fi-collector stores one span media of a project with offload on.

    The collector applies the offload rules before calling; this re-checks all
    of them (project settings, type, size, encoding) and stores the media as
    the Django ingest path does, so the same bytes get the same row and token.
    """

    authentication_classes = [CollectorMediaAuthentication]
    permission_classes = [IsAuthenticated, IsCollectorMedia]

    @validated_request(
        ObserveMediaCollectorRequestSerializer,
        responses={
            200: ObserveMediaCollectorResponseSerializer,
            **dict.fromkeys((400, 401, 403, 404, 409, 503), ApiErrorResponseSerializer),
        },
        reject_unknown_fields=True,
        operation_id="observe_media_collector_store",
    )
    def post(self, request):
        data = request.validated_data
        # The manager the project routes use: a simulation project is not found.
        project = Project.no_workspace_objects.filter(
            id=data["project_id"], deleted=False
        ).first()
        if project is None:
            return _collector_error("Project not found.", 404)
        if not project_offload_enabled(project):
            return _collector_error("Media offload is off for this project.", 409)
        try:
            media = store_collector_media(project, data["mime_type"], data["data"])
        except MediaRefused:
            return _collector_error("This media stays inline.", 400)
        except Exception as exc:  # noqa: BLE001 - collector storage boundary; log error_class only and return 503
            # The error class only: provider messages can carry keys or URLs.
            logger.warning(
                "collector_media_store_failed", error_class=type(exc).__name__
            )
            return _collector_error("Media storage is unavailable.", 503)
        return Response(
            {
                "id": str(media.id),
                "mime_type": media.mime_type,
                "size_bytes": media.size_bytes,
                "token": make_media_ref(media),
            }
        )
