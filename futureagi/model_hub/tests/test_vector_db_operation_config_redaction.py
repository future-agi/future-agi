from unittest.mock import patch

from django.urls import reverse
from rest_framework import status

from model_hub.models.api_key import SecretModel
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Column
from model_hub.tests.test_dataset_dynamic_columns import DynamicColumnsBaseTestCase


class TestVectorDBOperationConfigRedaction(DynamicColumnsBaseTestCase):
    def test_operation_config_omits_vector_db_api_key(self):
        dataset, columns, _ = self.create_test_dataset()
        col = Column.objects.create(
            name="Vec Result",
            data_type=DataTypeChoices.ARRAY.value,
            source=SourceChoices.VECTOR_DB.value,
            dataset=dataset,
            metadata={
                "sub_type": "pinecone",
                "index_name": "docs-idx",
                "api_key": "pcsk_raw_or_secret_ref",
                "top_k": 3,
                "column_id": str(columns[0].id),
            },
        )
        url = reverse("get-operation-config", kwargs={"column_id": str(col.id)})
        resp = self.client.get(url)
        assert resp.status_code == status.HTTP_200_OK
        meta = resp.json()["result"]["metadata"]
        assert "api_key" not in meta
        assert meta["sub_type"] == "pinecone"
        assert meta["index_name"] == "docs-idx"

    def test_add_vector_db_column_rejects_raw_api_key_string(self):
        dataset, columns, _ = self.create_test_dataset()
        url = reverse("add_vector_db_column", kwargs={"dataset_id": str(dataset.id)})
        payload = {
            "column_id": str(columns[0].id),
            "sub_type": "pinecone",
            "api_key": "pcsk_plaintext_not_a_secret_uuid",
            "index_name": "docs-idx",
            "new_column_name": "Should Fail",
            "embedding_config": {"type": "openai", "model": "text-embedding-3-small"},
        }
        with patch(
            "model_hub.views.dynamic_columns.serving_available", return_value=True
        ):
            resp = self.client.post(url, payload, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert not Column.objects.filter(dataset=dataset, name="Should Fail").exists()

    def test_add_vector_db_column_accepts_scoped_secret_and_hides_it_from_operation_config(
        self,
    ):
        dataset, columns, _ = self.create_test_dataset()
        secret = SecretModel.objects.create(
            organization=self.organization,
            workspace=self.workspace,
            name="pinecone-key",
            key="pcsk_real_secret_value",
        )
        url = reverse("add_vector_db_column", kwargs={"dataset_id": str(dataset.id)})
        payload = {
            "column_id": str(columns[0].id),
            "sub_type": "pinecone",
            "api_key": str(secret.id),
            "index_name": "docs-idx",
            "new_column_name": "Scoped Vec Col",
            "embedding_config": {"type": "openai", "model": "text-embedding-3-small"},
        }
        with (
            patch(
                "model_hub.views.dynamic_columns.serving_available", return_value=True
            ),
            patch("model_hub.views.dynamic_columns.add_vector_db_column_async.delay"),
        ):
            resp = self.client.post(url, payload, format="json")
        assert resp.status_code == status.HTTP_200_OK
        col = Column.objects.get(dataset=dataset, name="Scoped Vec Col")
        assert col.metadata["api_key"] == str(secret.id)

        cfg_url = reverse("get-operation-config", kwargs={"column_id": str(col.id)})
        cfg_resp = self.client.get(cfg_url)
        assert cfg_resp.status_code == status.HTTP_200_OK
        assert "api_key" not in cfg_resp.json()["result"]["metadata"]

    def test_operation_config_omits_nested_vector_db_config_api_key(self):
        dataset, columns, _ = self.create_test_dataset()
        col = Column.objects.create(
            name="Legacy Nested Vec Result",
            data_type=DataTypeChoices.ARRAY.value,
            source=SourceChoices.VECTOR_DB.value,
            dataset=dataset,
            metadata={
                "vector_db_config": {
                    "sub_type": "pinecone",
                    "index_name": "legacy-idx",
                    "api_key": "pcsk_legacy_secret",
                },
                "column_id": str(columns[0].id),
            },
        )
        url = reverse("get-operation-config", kwargs={"column_id": str(col.id)})
        resp = self.client.get(url)
        assert resp.status_code == status.HTTP_200_OK
        nested = resp.json()["result"]["metadata"]["vector_db_config"]
        assert "api_key" not in nested
        assert nested["index_name"] == "legacy-idx"

    def test_rerun_vector_db_rejects_raw_and_cross_tenant_api_key_before_saving(self):
        dataset, columns, _ = self.create_test_dataset()
        own_secret = SecretModel.objects.create(
            organization=self.organization,
            workspace=self.workspace,
            name="own-pinecone",
            key="pcsk_own",
        )
        other_secret = SecretModel.objects.create(
            organization=self.other_organization,
            workspace=self.other_workspace,
            name="other-pinecone",
            key="pcsk_other",
        )
        col = Column.objects.create(
            name="Rerun Vec Col",
            data_type=DataTypeChoices.ARRAY.value,
            source=SourceChoices.VECTOR_DB.value,
            dataset=dataset,
            metadata={
                "sub_type": "pinecone",
                "index_name": "docs-idx",
                "api_key": str(own_secret.id),
                "top_k": 3,
                "column_id": str(columns[0].id),
                "embedding_config": {
                    "type": "openai",
                    "model": "text-embedding-3-small",
                },
            },
        )
        rerun_url = reverse("rerun-operation", kwargs={"column_id": str(col.id)})
        for bad_key in ("pcsk_plaintext_not_uuid", str(other_secret.id)):
            with patch(
                "model_hub.views.dynamic_columns.serving_available", return_value=True
            ):
                resp = self.client.post(
                    rerun_url,
                    {"metadata": {"api_key": bad_key}},
                    format="json",
                )
            assert resp.status_code == status.HTTP_400_BAD_REQUEST
            col.refresh_from_db()
            assert col.metadata["api_key"] == str(own_secret.id)
