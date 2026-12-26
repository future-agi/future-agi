"""Tenant-scoped declared schema persistence independent of dataset versions."""

from django.db import transaction
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from model_hub.serializers.dataset_schema import (
    DatasetSchemaResponseSerializer,
    DatasetSchemaWriteSerializer,
)
from model_hub.services.dataset_splits import scoped_dataset
from model_hub.services.dataset_transforms import stored_transforms
from tfc.utils.api_contracts import validated_request


class DatasetSchemaView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(responses={200: DatasetSchemaResponseSerializer})
    def get(self, request, dataset_id):
        dataset = scoped_dataset(request, dataset_id)
        stored = (dataset.dataset_config or {}).get("schema") or {}
        result = {
            "declared": stored.get("declared") or {},
            "enforce": stored.get("enforce", "off"),
            "preset": stored.get("preset", ""),
        }
        if transforms := stored_transforms(dataset):
            result["transforms"] = transforms
        return Response({"status": True, "result": result})

    @validated_request(
        request_serializer=DatasetSchemaWriteSerializer,
        responses={200: DatasetSchemaResponseSerializer},
    )
    def put(self, request, dataset_id):
        with transaction.atomic():
            dataset = scoped_dataset(request, dataset_id, write=True, lock=True)
            saved = dict(request.validated_data)
            if not saved["declared"]:
                # An empty schema removes it with its transformations. Every
                # reader takes a config without the key as "never declared".
                config = dict(dataset.dataset_config or {})
                config.pop("schema", None)
                dataset.dataset_config = config
                dataset.save(update_fields=["dataset_config", "updated_at"])
                result = {"declared": {}, "enforce": "off", "preset": ""}
                return Response({"status": True, "result": result})
            if "transforms" not in saved:
                # A save that does not mention transformations keeps them.
                saved["transforms"] = stored_transforms(dataset)
            if not saved["transforms"]:
                # No transformations stays the stored shape it always had.
                del saved["transforms"]
            dataset.dataset_config = {
                **(dataset.dataset_config or {}),
                "schema": saved,
            }
            dataset.save(update_fields=["dataset_config", "updated_at"])
        return Response({"status": True, "result": saved})
