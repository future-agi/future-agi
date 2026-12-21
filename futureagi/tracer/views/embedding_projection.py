"""GET /tracer/embedding-projection/ — 2-D projection of a project's trace
input embeddings (Embedding projector). Coordinates only; raw vectors never
leave the server."""

import structlog
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.serializers.embedding_projection import (
    EmbeddingProjectionApiResponseSerializer,
    EmbeddingProjectionQuerySerializer,
)
from tracer.services import embedding_projection
from tracer.utils.workspace_scope import project_queryset_for_request

logger = structlog.get_logger(__name__)

ERROR_RESPONSES = dict.fromkeys((400, 401, 403, 404), ApiErrorResponseSerializer)


class EmbeddingProjectionView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        query_serializer=EmbeddingProjectionQuerySerializer,
        responses={200: EmbeddingProjectionApiResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request):
        params = request.validated_query_data
        project = (
            project_queryset_for_request(request)
            .filter(pk=params["project_id"])
            .only("id")
            .first()
        )
        if project is None:
            return self._gm.not_found("Project not found")
        try:
            result = embedding_projection.request_projection(
                str(project.id), params["start_date"], params["end_date"]
            )
        except Exception:
            logger.exception("embedding_projection_failed")
            return self._gm.bad_request("Failed to load the embedding projection")
        return self._gm.success_response(result)
