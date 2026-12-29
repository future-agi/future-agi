"""Wave 0 contract tests for the FineEnvs port (Platform side).

Covers:
- Playable consolidated methods (`train_tasks`, `test_tasks`, `split_counts`, `serve_roster`)
  for both standard Mapping rosters and lazy CorpusRoster-protocol implementations.
- `RlEvaluation.harnesses` `db_default=[]` behavior for legacy inserts without the column.
- `HarnessCorpusSource` license CheckConstraint (`commercial_use OR acknowledged_at IS NOT NULL`)
  and soft-delete-safe partial unique constraint (`uq_corpus_source_active_suite`).
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from datetime import UTC, datetime

import pytest
from django.db import IntegrityError, connection, transaction

from simulate.models import (
    HarnessCorpusSource,
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
    RlEvaluation,
)
from simulate.models.harness_versioning import TaskSplit
from simulate.services.rl_sessions import Playable


class _FakeCorpusRoster(Mapping[str, str]):
    def __init__(self, train_list: list[str], blind_list: list[str]) -> None:
        self._train = train_list
        self._blind = blind_list

    def __getitem__(self, key: str) -> str:
        if key in self._train:
            return TaskSplit.TRAIN
        if key in self._blind:
            return TaskSplit.TEST
        raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        raise TypeError("a corpus roster is not enumerable")

    def __len__(self) -> int:
        return len(self._train) + len(self._blind)

    def train(self) -> list[str]:
        return list(self._train)

    def blind(self) -> list[str]:
        return list(self._blind)

    def counts(self) -> dict[str, int]:
        return {TaskSplit.TRAIN: len(self._train), TaskSplit.TEST: len(self._blind)}


def test_playable_standard_and_corpus_rosters() -> None:
    standard = Playable(
        lock=None,
        roster={
            "b": TaskSplit.TRAIN,
            "a": TaskSplit.TRAIN,
            "t1": TaskSplit.TEST,
            "u1": TaskSplit.TRAIN,
        },
        environment_release=None,
        suite_release=None,
        unserved={"u1": "excluded"},
    )
    assert standard.train_tasks() == ["a", "b"]
    assert standard.test_tasks() == ["t1"]
    assert standard.split_counts() == {TaskSplit.TRAIN: 2, TaskSplit.TEST: 1}
    assert standard.serve_roster() == {
        "b": TaskSplit.TRAIN,
        "a": TaskSplit.TRAIN,
        "t1": TaskSplit.TEST,
        "u1": TaskSplit.TRAIN,
    }

    corpus = Playable(
        lock=None,
        roster=_FakeCorpusRoster(["c.train.0", "c.train.1"], ["c.test.0"]),
        environment_release=None,
        suite_release=None,
    )
    assert corpus.train_tasks() == ["c.train.0", "c.train.1"]
    assert corpus.test_tasks() == ["c.test.0"]
    assert corpus.split_counts() == {TaskSplit.TRAIN: 2, TaskSplit.TEST: 1}
    assert corpus.serve_roster() == {}


@pytest.mark.django_db
def test_harness_corpus_source_license_and_soft_delete_constraints(
    organization,
) -> None:
    env_rel = HarnessEnvironmentRelease.objects.create(
        name="fleurs_asr",
        digest="a" * 64,
        organization=organization,
        manifest={},
    )
    suite_rel = HarnessSuiteRelease.objects.create(
        name="fleurs_asr",
        digest="b" * 64,
        environment=env_rel,
        organization=organization,
        manifest={},
    )

    # Non-commercial without acknowledgement -> CheckConstraint blocks insert
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            HarnessCorpusSource.objects.create(
                organization=organization,
                suite=suite_rel,
                provider=HarnessCorpusSource.Provider.S3,
                bucket="cust-bucket",
                license_spdx="CC-BY-NC-4.0",
                commercial_use=False,
                license_sha256="c" * 64,
                acknowledged_at=None,
            )

    # Non-commercial WITH acknowledgement succeeds
    first = HarnessCorpusSource.objects.create(
        organization=organization,
        suite=suite_rel,
        provider=HarnessCorpusSource.Provider.S3,
        bucket="cust-bucket",
        license_spdx="CC-BY-NC-4.0",
        commercial_use=False,
        license_sha256="c" * 64,
        acknowledged_at=datetime.now(UTC),
    )

    # Active duplicate for same suite refused
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            HarnessCorpusSource.objects.create(
                organization=organization,
                suite=suite_rel,
                provider=HarnessCorpusSource.Provider.S3,
                bucket="cust-bucket-2",
                license_spdx="CC-BY-4.0",
                commercial_use=True,
                license_sha256="d" * 64,
            )

    # Soft-deleting first row allows re-binding the suite cleanly
    first.delete()
    second = HarnessCorpusSource.objects.create(
        organization=organization,
        suite=suite_rel,
        provider=HarnessCorpusSource.Provider.S3,
        bucket="cust-bucket-2",
        license_spdx="CC-BY-4.0",
        commercial_use=True,
        license_sha256="d" * 64,
    )
    assert second.pk != first.pk


@pytest.mark.django_db
def test_rlevaluation_harnesses_db_default() -> None:
    field = RlEvaluation._meta.get_field("harnesses")
    assert field.db_default == []
    assert field.default is list
    with connection.cursor() as cursor:
        table_names = connection.introspection.table_names(cursor)
    assert RlEvaluation._meta.db_table in table_names
