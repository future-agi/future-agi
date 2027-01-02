"""Dataset Summary annotation read honours the split and version filters.

Real Postgres test DB, real DRF client and real Score/Row/split rows. Only the
EE entitlement gate and the NLTK tokenizer are substituted.
"""

from __future__ import annotations

import uuid
from collections import namedtuple
from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import AnnotationTypeChoices
from model_hub.models.dataset_splits import DatasetSplit, DatasetSplitMembership
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.models.score import Score
from tfc.middleware.workspace_context import set_workspace_context

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("_allow_agreement")]


@pytest.fixture
def _allow_agreement():
    FeatCheck = namedtuple("FeatCheck", ["allowed", "reason"])
    with patch(
        "ee.usage.services.entitlements.Entitlements.check_feature",
        return_value=FeatCheck(allowed=True, reason="test-allowed"),
    ):
        yield


@pytest.fixture
def ds_rows(db, organization, workspace):
    set_workspace_context(workspace=workspace, organization=organization)
    ds = Dataset.objects.create(
        name="Summary scope DS", organization=organization, workspace=workspace
    )
    rows = [Row.objects.create(dataset=ds, order=i) for i in range(6)]
    return ds, rows


@pytest.fixture
def numeric_label(db, organization, workspace):
    return AnnotationsLabels.objects.create(
        name="Quality",
        type=AnnotationTypeChoices.NUMERIC.value,
        settings={"min": 0, "max": 10, "step_size": 1, "display_type": "slider"},
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def text_label(db, organization, workspace):
    return AnnotationsLabels.objects.create(
        name="Notes",
        type=AnnotationTypeChoices.TEXT.value,
        settings={"min_length": 1, "max_length": 200, "placeholder": "Notes"},
        organization=organization,
        workspace=workspace,
        metadata={},
    )


def _url(dataset_id):
    return f"/model-hub/dataset/{dataset_id}/annotation-summary/"


def _result(resp):
    assert resp.status_code == status.HTTP_200_OK, resp.content
    return resp.json()["result"]


def _score(user, row, label, value):
    return Score.objects.create(
        source_type="dataset_row",
        dataset_row=row,
        label=label,
        annotator=user,
        value=value,
        score_source="human",
        organization=user.organization,
    )


def _split(dataset, name, rows=()):
    split = DatasetSplit.objects.create(dataset=dataset, name=name)
    DatasetSplitMembership.objects.bulk_create(
        [DatasetSplitMembership(split=split, row=row) for row in rows]
    )
    return split


def _seed_numeric(user, rows, label):
    # Rows 0-2 score 2, rows 3-5 score 8: whole dataset averages 5.
    for i, row in enumerate(rows):
        _score(user, row, label, {"value": 2 if i < 3 else 8})


def _label(result, label):
    return next(r for r in result["labels"] if r["label_id"] == str(label.id))


class TestSplitScope:
    def test_unfiltered_summary_covers_every_live_row(
        self, auth_client, ds_rows, numeric_label, user
    ):
        ds, rows = ds_rows
        _seed_numeric(user, rows, numeric_label)

        result = _result(auth_client.get(_url(ds.id)))

        # The Human review tab reads these three.
        assert set(result) == {"labels", "annotators", "header"}
        label = _label(result, numeric_label)
        assert label["count_records"] == 6
        assert label["avg_value"] == pytest.approx(5.0)
        assert result["header"]["dataset_coverage"] == 100.0
        assert result["annotators"][0]["annotations"] == 6

    def test_split_narrows_labels_annotators_and_coverage(
        self, auth_client, ds_rows, numeric_label, user
    ):
        ds, rows = ds_rows
        _seed_numeric(user, rows[:5], numeric_label)
        # Split holds rows 3, 4 (scored 8) and 5 (not scored).
        split = _split(ds, "test", rows[3:])

        result = _result(auth_client.get(_url(ds.id), {"split_ids": str(split.id)}))

        label = _label(result, numeric_label)
        assert label["count_records"] == 2
        assert label["avg_value"] == pytest.approx(8.0)
        assert result["annotators"][0]["annotations"] == 2
        # 2 of the split's 3 live rows carry every label in use.
        assert result["header"]["dataset_coverage"] == pytest.approx(66.67)

    def test_overlapping_splits_count_each_row_once(
        self, auth_client, ds_rows, numeric_label, user
    ):
        ds, rows = ds_rows
        _seed_numeric(user, rows, numeric_label)
        first = _split(ds, "first", rows[0:3])
        second = _split(ds, "second", rows[2:4])

        result = _result(
            auth_client.get(_url(ds.id), {"split_ids": f"{first.id},{second.id}"})
        )

        assert _label(result, numeric_label)["count_records"] == 4
        assert result["header"]["dataset_coverage"] == 100.0

    def test_split_excludes_deleted_rows(
        self, auth_client, ds_rows, numeric_label, user
    ):
        ds, rows = ds_rows
        _seed_numeric(user, rows, numeric_label)
        split = _split(ds, "test", rows[:3])
        Row.objects.filter(pk=rows[0].pk).update(deleted=True)

        result = _result(auth_client.get(_url(ds.id), {"split_ids": str(split.id)}))

        assert _label(result, numeric_label)["count_records"] == 2

    def test_empty_split_is_empty_not_whole_dataset(
        self, auth_client, ds_rows, numeric_label, user
    ):
        ds, rows = ds_rows
        _seed_numeric(user, rows, numeric_label)
        empty = _split(ds, "empty")

        result = _result(auth_client.get(_url(ds.id), {"split_ids": str(empty.id)}))

        assert result["labels"] == []
        assert result["annotators"] == []
        assert result["header"]["dataset_coverage"] is None

    def test_split_of_unannotated_rows_has_zero_coverage(
        self, auth_client, ds_rows, numeric_label, user
    ):
        ds, rows = ds_rows
        _seed_numeric(user, rows[:3], numeric_label)
        split = _split(ds, "fresh", rows[3:])

        result = _result(auth_client.get(_url(ds.id), {"split_ids": str(split.id)}))

        assert result["labels"] == []
        assert result["header"]["dataset_coverage"] == 0.0

    @pytest.mark.parametrize("where", ["other_dataset", "other_org", "missing"])
    def test_split_outside_the_dataset_is_not_found(
        self, auth_client, ds_rows, numeric_label, user, where
    ):
        ds, rows = ds_rows
        _seed_numeric(user, rows, numeric_label)
        own = _split(ds, "own", rows[:1])
        if where == "missing":
            bad_id = uuid.uuid4()
        else:
            if where == "other_dataset":
                other = Dataset.objects.create(
                    name="Other DS",
                    organization=ds.organization,
                    workspace=ds.workspace,
                )
            else:
                org = Organization.objects.create(name="Foreign summary org")
                ws = Workspace.no_workspace_objects.create(
                    name="Foreign summary ws", organization=org, created_by=user
                )
                other = Dataset.no_workspace_objects.create(
                    name="Foreign DS", organization=org, workspace=ws
                )
            bad_id = _split(other, "outside").id

        resp = auth_client.get(_url(ds.id), {"split_ids": f"{own.id},{bad_id}"})

        assert resp.status_code == status.HTTP_404_NOT_FOUND, resp.content

    def test_split_read_leaves_the_text_corpus_cache_alone(
        self, auth_client, ds_rows, text_label, user
    ):
        ds, rows = ds_rows
        texts = ["alpha beta", "gamma", "delta epsilon zeta"]
        for row, text in zip(rows[: len(texts)], texts, strict=True):
            _score(user, row, text_label, {"text": text})
        split = _split(ds, "test", rows[:1])

        def fake_corpus(sentences):
            words = sorted({w for s in sentences for w in s.split()})
            lengths = [len(s.split()) for s in sentences]
            return words, words[:20], min(lengths), max(lengths), 1.0

        with patch(
            "model_hub.views.develop_annotations.corpus_builder."
            "build_annotation_corpus",
            side_effect=fake_corpus,
        ):
            scoped = _result(auth_client.get(_url(ds.id), {"split_ids": str(split.id)}))
            text_label.refresh_from_db()
            assert str(ds.id) not in (text_label.metadata or {})
            assert _label(scoped, text_label)["vocab_size"] == 2

            whole = _result(auth_client.get(_url(ds.id)))
            text_label.refresh_from_db()
            assert text_label.metadata[str(ds.id)]["vocab"] == [
                "alpha",
                "beta",
                "delta",
                "epsilon",
                "gamma",
                "zeta",
            ]
            assert _label(whole, text_label)["vocab_size"] == 6

            # A later split read must not reuse the dataset-wide cache.
            scoped_again = _result(
                auth_client.get(_url(ds.id), {"split_ids": str(split.id)})
            )
            assert _label(scoped_again, text_label)["vocab_size"] == 2


class TestVersionScope:
    @pytest.mark.parametrize("selector", ["id", "number"])
    def test_saved_version_is_refused_as_historical(
        self, auth_client, ds_rows, numeric_label, user, selector
    ):
        ds, rows = ds_rows
        _seed_numeric(user, rows, numeric_label)
        version = DatasetVersion.no_workspace_objects.create(dataset=ds)

        resp = auth_client.get(
            _url(ds.id),
            {"version": str(version.id) if selector == "id" else "1"},
        )

        assert resp.status_code == status.HTTP_409_CONFLICT, resp.content
        assert "histor" in resp.content.decode().lower()

    @pytest.mark.parametrize("selector", ["id", "number"])
    def test_unknown_version_is_not_found(
        self, auth_client, ds_rows, numeric_label, user, selector
    ):
        ds, rows = ds_rows
        _seed_numeric(user, rows, numeric_label)
        DatasetVersion.no_workspace_objects.create(dataset=ds)

        resp = auth_client.get(
            _url(ds.id),
            {"version": str(uuid.uuid4()) if selector == "id" else "7"},
        )

        assert resp.status_code == status.HTTP_404_NOT_FOUND, resp.content

    def test_other_datasets_version_is_not_found(
        self, auth_client, ds_rows, numeric_label, user
    ):
        ds, rows = ds_rows
        other = Dataset.objects.create(
            name="Other DS", organization=ds.organization, workspace=ds.workspace
        )
        version = DatasetVersion.no_workspace_objects.create(dataset=other)

        resp = auth_client.get(_url(ds.id), {"version": str(version.id)})

        assert resp.status_code == status.HTTP_404_NOT_FOUND, resp.content

    def test_unknown_split_is_reported_before_version_refusal(
        self, auth_client, ds_rows
    ):
        ds, _ = ds_rows
        DatasetVersion.no_workspace_objects.create(dataset=ds)

        resp = auth_client.get(
            _url(ds.id), {"split_ids": str(uuid.uuid4()), "version": "1"}
        )

        assert resp.status_code == status.HTTP_404_NOT_FOUND, resp.content


class TestQueryValidation:
    @pytest.mark.parametrize(
        "query",
        [
            "split_ids=not-a-uuid",
            "split_ids=",
            # Fixed ids: xdist workers must collect identical test ids.
            "split_ids=00000000-0000-4000-8000-000000000001,",
            "split_ids=00000000-0000-4000-8000-000000000001"
            "&split_ids=00000000-0000-4000-8000-000000000002",
            "version=not-a-version",
            "version=",
            "version=-1",
            "version=0",
            "version=1.5",
        ],
    )
    def test_malformed_scope_is_rejected(self, auth_client, ds_rows, query):
        ds, _ = ds_rows

        resp = auth_client.get(f"{_url(ds.id)}?{query}")

        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content

    def test_too_many_splits_is_rejected(self, auth_client, ds_rows):
        ds, _ = ds_rows
        ids = ",".join(str(uuid.uuid4()) for _ in range(101))

        resp = auth_client.get(_url(ds.id), {"split_ids": ids})

        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content

    def test_unrelated_params_are_still_ignored(
        self, auth_client, ds_rows, numeric_label, user
    ):
        ds, rows = ds_rows
        _seed_numeric(user, rows, numeric_label)

        result = _result(auth_client.get(_url(ds.id), {"unrelated": "1"}))

        assert _label(result, numeric_label)["count_records"] == 6
