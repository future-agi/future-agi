"""Regression tests for dataset copy/upload/export quota gates, cell update validation, and eval template messages-only key extraction."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from model_hub.models.annotation_queues import AnnotationQueue, QueueItem
from model_hub.models.choices import (
    CellStatus,
    DataTypeChoices,
    ModelTypes,
    OwnerChoices,
    SourceChoices,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices


@pytest.mark.django_db
class TestDatasetEvalQueueConsistency:
    def test_duplicate_dataset_row_limit_refusal_creates_no_dataset_or_columns(
        self, auth_client, organization, workspace, user
    ):
        source = Dataset.objects.create(
            name="copy-source-ds",
            organization=organization,
            workspace=workspace,
            user=user,
            model_type=ModelTypes.GENERATIVE_LLM.value,
        )
        Column.objects.create(
            name="prompt",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
            dataset=source,
        )
        Row.objects.create(dataset=source, order=1)

        dataset_add_entry = SimpleNamespace(
            status="started",
            save=lambda *a, **kw: None,
        )
        row_add_refused = SimpleNamespace(
            status=APICallStatusChoices.RESOURCE_LIMIT.value,
            save=lambda *a, **kw: None,
        )

        def fake_log(*args, **kwargs):
            if kwargs.get("api_call_type") == APICallTypeChoices.DATASET_ADD.value:
                return dataset_add_entry
            return row_add_refused

        datasets_before = Dataset.objects.filter(organization=organization).count()
        columns_before = Column.objects.filter(
            dataset__organization=organization
        ).count()

        with patch(
            "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
            side_effect=fake_log,
        ):
            response = auth_client.post(
                f"/model-hub/datasets/{source.id}/duplicate/",
                {"name": "QA copy refused", "selected_all_rows": True},
                format="json",
            )

        assert response.status_code == 403
        assert (
            Dataset.objects.filter(organization=organization).count() == datasets_before
        )
        assert (
            Column.objects.filter(dataset__organization=organization).count()
            == columns_before
        )
        assert dataset_add_entry.status != APICallStatusChoices.SUCCESS.value

    def test_file_upload_row_limit_refusal_marks_no_successful_dataset_add(
        self, auth_client, organization, workspace, user
    ):
        csv_content = b"prompt,answer\nhello,world\nfoo,bar\n"
        upload = SimpleUploadedFile("rows.csv", csv_content, content_type="text/csv")

        dataset_add_entry = SimpleNamespace(
            status="started",
            save=lambda *a, **kw: None,
        )
        row_add_refused = SimpleNamespace(
            status=APICallStatusChoices.RESOURCE_LIMIT.value,
            save=lambda *a, **kw: None,
        )

        def fake_log(*args, **kwargs):
            if kwargs.get("api_call_type") == APICallTypeChoices.DATASET_ADD.value:
                return dataset_add_entry
            return row_add_refused

        with patch(
            "model_hub.views.datasets.create.file_upload.log_and_deduct_cost_for_resource_request",
            side_effect=fake_log,
        ):
            response = auth_client.post(
                "/model-hub/develops/create-dataset-from-local-file/",
                {
                    "new_dataset_name": "upload-row-limit-refused",
                    "model_type": ModelTypes.GENERATIVE_LLM.value,
                    "file": upload,
                },
                format="multipart",
            )

        assert response.status_code == 403
        assert not Dataset.objects.filter(
            organization=organization, name="upload-row-limit-refused"
        ).exists()
        assert dataset_add_entry.status != APICallStatusChoices.SUCCESS.value

    def test_update_dataset_cell_rejects_omitted_new_value_and_allows_explicit_null(
        self, auth_client, organization, workspace, user
    ):
        dataset = Dataset.objects.create(
            name="cell-update-validation-ds",
            organization=organization,
            workspace=workspace,
            user=user,
            model_type=ModelTypes.GENERATIVE_LLM.value,
        )
        col = Column.objects.create(
            name="notes",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
            dataset=dataset,
        )
        row = Row.objects.create(dataset=dataset, order=1)
        cell = Cell.objects.create(
            dataset=dataset,
            row=row,
            column=col,
            value="keep this",
            status=CellStatus.PASS.value,
        )

        # Omitting new_value must fail with 400 and leave cell untouched.
        omitted = auth_client.post(
            f"/model-hub/develops/{dataset.id}/update_cell_value/",
            {"row_id": str(row.id), "column_id": str(col.id)},
            format="json",
        )
        assert omitted.status_code == 400
        cell.refresh_from_db()
        assert cell.value == "keep this"

        # Explicit null still clears the cell.
        cleared = auth_client.post(
            f"/model-hub/develops/{dataset.id}/update_cell_value/",
            {"row_id": str(row.id), "column_id": str(col.id), "new_value": None},
            format="json",
        )
        assert cleared.status_code == 200
        cell.refresh_from_db()
        assert cell.value is None

    def test_eval_template_messages_only_update_recomputes_required_keys(
        self, auth_client, organization
    ):
        template = EvalTemplate.objects.create(
            name="messages-only-key-eval",
            organization=organization,
            owner=OwnerChoices.USER.value,
            eval_type="llm",
            config={
                "eval_type_id": "CustomPromptEvaluator",
                "rule_prompt": "Grade {{answer}}",
                "required_keys": ["answer"],
                "template_format": "mustache",
            },
            criteria="Grade {{answer}}",
        )

        resp_add = auth_client.put(
            f"/model-hub/eval-templates/{template.id}/update/",
            {
                "messages": [
                    {
                        "role": "user",
                        "content": "Compare {{answer}} with {{reference}}",
                    }
                ]
            },
            format="json",
        )
        assert resp_add.status_code == 200, resp_add.data
        template.refresh_from_db()
        assert sorted(template.config["required_keys"]) == ["answer", "reference"]
        assert template.config["rule_prompt"] == "Grade {{answer}}"

        # Clearing messages removes keys that appeared only in old messages.
        resp_clear = auth_client.put(
            f"/model-hub/eval-templates/{template.id}/update/",
            {"messages": []},
            format="json",
        )
        assert resp_clear.status_code == 200, resp_clear.data
        template.refresh_from_db()
        assert template.config["required_keys"] == ["answer"]

    def test_annotation_queue_export_enforces_duplicate_name_dataset_limit_and_row_limit(
        self, auth_client, organization, workspace, user
    ):
        queue = AnnotationQueue.objects.create(
            name="export-gates-queue",
            organization=organization,
            workspace=workspace,
            created_by=user,
        )
        existing = Dataset.objects.create(
            name="dup-export-name",
            organization=organization,
            workspace=workspace,
            user=user,
            model_type=ModelTypes.GENERATIVE_LLM.value,
        )
        src_col = Column.objects.create(
            name="input",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
            dataset=existing,
        )
        src_row = Row.objects.create(dataset=existing, order=1)
        Cell.objects.create(
            dataset=existing,
            row=src_row,
            column=src_col,
            value="hello",
            status=CellStatus.PASS.value,
        )
        QueueItem.objects.create(
            queue=queue,
            organization=organization,
            workspace=workspace,
            source_type="dataset_row",
            dataset_row=src_row,
            status="completed",
            order=1,
        )

        # 1. Duplicate dataset name rejected with 400.
        dup_resp = auth_client.post(
            f"/model-hub/annotation-queues/{queue.id}/export-to-dataset/",
            {"dataset_name": "dup-export-name"},
            format="json",
        )
        assert dup_resp.status_code == 400
        assert (
            Dataset.objects.filter(
                organization=organization, name="dup-export-name"
            ).count()
            == 1
        )

        # 2. Dataset limit refusal leaves no new dataset.
        refused_ds = SimpleNamespace(
            status=APICallStatusChoices.RESOURCE_LIMIT.value,
            save=lambda *a, **kw: None,
        )
        with patch(
            "ee.usage.utils.usage_entries.log_and_deduct_cost_for_resource_request",
            return_value=refused_ds,
        ):
            ds_limit_resp = auth_client.post(
                f"/model-hub/annotation-queues/{queue.id}/export-to-dataset/",
                {"dataset_name": "blocked-by-dataset-limit"},
                format="json",
            )
        assert ds_limit_resp.status_code == 429
        assert not Dataset.objects.filter(
            organization=organization, name="blocked-by-dataset-limit"
        ).exists()

        # 3. Row limit refusal on existing dataset appends zero rows.
        rows_before = Row.objects.filter(dataset=existing, deleted=False).count()
        with patch(
            "ee.usage.utils.usage_entries.log_and_deduct_cost_for_resource_request",
            return_value=refused_ds,
        ):
            row_limit_resp = auth_client.post(
                f"/model-hub/annotation-queues/{queue.id}/export-to-dataset/",
                {"dataset_id": str(existing.id)},
                format="json",
            )
        assert row_limit_resp.status_code == 403
        assert (
            Row.objects.filter(dataset=existing, deleted=False).count() == rows_before
        )
