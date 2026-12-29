"""The ``/model-hub/knowledge-base/`` route: create, update and delete.

``CreateKnowledgeBaseView`` does the work. This view adds what its callers need
to see: a knowledge base without files is ready at once, a refused duplicate
file is named, and a delete that matched nothing is not reported as done.
"""

from collections import Counter
from functools import wraps
from typing import Any

from django.core.exceptions import ValidationError
from rest_framework import status

from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Files, KnowledgeBaseFile
from model_hub.views.develop_dataset import (
    CreateKnowledgeBaseView,
    _request_organization,
)
from tfc.utils.error_codes import get_error_message


class KnowledgeBaseView(CreateKnowledgeBaseView):
    # wraps() keeps the request and response schemas of the parent's methods.

    @wraps(CreateKnowledgeBaseView.post)
    def post(self, request, *args, **kwargs):
        response = super().post(request, *args, **kwargs)
        if response.status_code != status.HTTP_200_OK:
            return self._name_duplicate_files(request, response)
        result = response.data["result"]
        if not result["file_ids"] and not request.data.get("dataset_id"):
            # Indexing sets the final status. With nothing to index it never
            # runs, and the knowledge base would stay "Processing".
            KnowledgeBaseFile.objects.filter(
                id=result["kb_id"], status=StatusType.PROCESSING.value
            ).update(status=StatusType.COMPLETED.value)
        return response

    @wraps(CreateKnowledgeBaseView.patch)
    def patch(self, request, *args, **kwargs):
        response = super().patch(request, *args, **kwargs)
        return self._name_duplicate_files(request, response)

    @wraps(CreateKnowledgeBaseView.delete)
    def delete(self, request, *args, **kwargs):
        if self._matches_no_knowledge_base(request):
            return self._gm.not_found(get_error_message("KNOWLEDGE_BASE_NOT_FOUND"))
        return super().delete(request, *args, **kwargs)

    def _matches_no_knowledge_base(self, request) -> bool:
        """Whether the request names knowledge bases and none is the caller's.

        A malformed request is left to the parent, which refuses it.
        """
        data = request.data
        kb_ids = data.get("kb_ids") if hasattr(data, "get") else None
        organization = _request_organization(request)
        if not isinstance(kb_ids, list) or not kb_ids or organization is None:
            return False
        try:
            return not KnowledgeBaseFile.objects.filter(
                id__in=kb_ids, organization=organization, deleted=False
            ).exists()
        except (TypeError, ValueError, ValidationError):
            return False

    def _name_duplicate_files(self, request, response) -> Any:
        """Report refused duplicates like files that could not be processed.

        The upload form marks the files listed under ``files`` and keeps the
        others selected when ``not_uploaded`` is set.
        """
        if response.status_code != status.HTTP_400_BAD_REQUEST:
            return response
        message = response.data.get("result")
        names = [file.name for file in request.FILES.getlist("file")]
        if message == get_error_message("DUPLICATE_FILES"):
            refused = [name for name, count in Counter(names).items() if count > 1]
        elif message == get_error_message("FILE_ALREADY_EXISTS"):
            stored = set(
                Files.objects.filter(
                    knowledge_base_files__id=request.data.get("kb_id"),
                    knowledge_base_files__organization=_request_organization(request),
                    name__in=names,
                ).values_list("name", flat=True)
            )
            refused = [name for name in names if name in stored]
        else:
            return response
        return self._gm.bad_request(
            {
                "message": message,
                "not_uploaded": True,
                "files": [{"name": name, "error": message} for name in refused],
            }
        )
