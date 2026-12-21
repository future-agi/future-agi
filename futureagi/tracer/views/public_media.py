"""Public, read-only media fetch for API-key clients.

``GET /tracer/public/v1/projects/<project_id>/media/<media_id>/`` returns the
metadata of one media item offloaded from the project's spans and a short-lived
signed download link. The link comes from the helper and lifetime the in-app
route uses. A project outside the key's organization or workspace, a media item
of another project, a deleted one and a missing one all answer the same 404.
"""

from __future__ import annotations

from datetime import timedelta

import structlog
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.response import Response

from tfc.utils.api_contracts import validated_request
from tracer.models.observe_media import ObserveMedia
from tracer.utils.media_offload import (
    media_url_ttl_seconds,
    presign_media_url,
    project_redacts_pii,
)
from tracer.views.public_query import (
    _LIST_ERRORS,
    _project_before_validation,
    _PublicQueryView,
)

logger = structlog.get_logger(__name__)

MEDIA_NOT_FOUND = "Media"
MEDIA_UNAVAILABLE = "Media is temporarily unavailable."


class PublicMediaSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    content_type = serializers.CharField()
    size_bytes = serializers.IntegerField()
    created_at = serializers.DateTimeField()
    download_url = serializers.CharField()
    expires_at = serializers.DateTimeField()


class PublicMediaView(_PublicQueryView):
    resource = "media"

    @_project_before_validation
    @validated_request(
        responses={200: PublicMediaSerializer, **_LIST_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_media_get",
        operation_summary="Fetch one media item of a project",
        operation_description=(
            "Metadata of a media item offloaded from the project's spans and "
            "a short-lived signed `download_url`, valid until `expires_at`. "
            "A media item that is missing, deleted or belongs to another "
            "project answers 404."
        ),
    )
    def get(self, request, project_id, media_id):
        project = request.public_project
        media = ObserveMedia.no_workspace_objects.filter(
            pk=media_id,
            organization_id=project.organization_id,
            project_id=project.pk,
            deleted=False,
        ).first()
        # A project that redacts PII serves no media, as in the app.
        if media is None or project_redacts_pii(project):
            return self._not_found(MEDIA_NOT_FOUND)
        expires_in = media_url_ttl_seconds()
        # Taken before signing, to the second: the link is dated no later.
        issued = timezone.now().replace(microsecond=0)
        try:
            url = presign_media_url(media.storage_key, expires_in)
        except Exception as exc:  # noqa: BLE001 - mapped to a fixed 503
            # The error class only: provider messages can carry keys or URLs.
            logger.warning("public_media_sign_failed", error_class=type(exc).__name__)
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                MEDIA_UNAVAILABLE,
                code="service_unavailable",
            )
        return Response(
            {
                "id": str(media.id),
                "content_type": media.mime_type,
                "size_bytes": media.size_bytes,
                "created_at": media.created_at,
                "download_url": url,
                "expires_at": issued + timedelta(seconds=expires_in),
            }
        )
