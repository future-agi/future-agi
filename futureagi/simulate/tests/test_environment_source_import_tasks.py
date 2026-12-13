from uuid import uuid4

import pytest

from simulate.tasks import environment_source_imports
from simulate.tests.test_harness_versioning_backfill import (
    storage as _storage_fixture,  # noqa: F401
)
from tfc.temporal.common.registry import TEMPORAL_ACTIVITY_MODULES

pytestmark = pytest.mark.django_db


def test_expiry_removes_only_staging_objects(monkeypatch):
    removed = []
    monkeypatch.setattr(
        environment_source_imports,
        "remove_private",
        removed.append,
    )
    key = f"environment-source-imports/{uuid4()}/{uuid4()}/{'a' * 64}.json"

    expire = environment_source_imports.expire_environment_source_import._original_func
    assert expire(key) == {"expired": True}
    assert expire(key) == {"expired": True}
    assert removed == [key, key]


@pytest.mark.parametrize(
    "key",
    [
        "environment-source-snapshots/org/env/" + "a" * 64 + ".json",
        "environment-source-imports/org/env/not-a-digest.json",
        "environment-source-imports/org/env/" + "A" * 64 + ".json",
        "unrelated/object.json",
    ],
)
def test_expiry_rejects_keys_outside_its_staging_boundary(monkeypatch, key):
    monkeypatch.setattr(
        environment_source_imports,
        "remove_private",
        lambda _: pytest.fail("deleted an unsafe key"),
    )

    with pytest.raises(ValueError, match="invalid environment source import key"):
        environment_source_imports.expire_environment_source_import(key)


def test_expiry_activity_is_loaded_by_temporal_workers():
    assert "simulate.tasks.environment_source_imports" in TEMPORAL_ACTIVITY_MODULES


def test_source_review_activities_run_on_the_sandbox_queue():
    from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY

    for task in (
        environment_source_imports.prepare_environment_source_review,
        environment_source_imports.accept_environment_source_review,
    ):
        assert _ACTIVITY_REGISTRY[task.name]["queue"] == "simulation_runner"


@pytest.mark.parametrize("retryable", [False, True])
def test_prepare_activity_skips_retry_for_non_retryable_harness_errors(
    user,
    workspace,
    request,
    monkeypatch,
    source_tasks_async,
    retryable,
):
    from types import SimpleNamespace

    from simulate.services import harness_source_reviews as reviews
    from simulate.services.harness_designs import store_design_document
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.tests.test_harness_source_reviews import _case

    request.getfixturevalue("_storage_fixture")
    monkeypatch.setattr(
        environment_source_imports.prepare_environment_source_review,
        "apply_async",
        lambda **_: None,
    )
    monkeypatch.setattr(reviews.sources, "_schedule_staging_expiry", lambda _key: None)
    monkeypatch.setattr(
        environment_source_imports.activity, "in_activity", lambda: True
    )
    monkeypatch.setattr(
        environment_source_imports.activity,
        "info",
        lambda: SimpleNamespace(
            attempt=1, retry_policy=SimpleNamespace(maximum_attempts=4)
        ),
    )
    _owner, req, scope = _case(user, workspace, "build_job")
    document = store_design_document(
        user.organization, workspace, user, name="policy.pdf", body=b"%PDF-1.4\n"
    )
    created = reviews.create_review(
        req,
        scope=scope,
        document_ids=[document.id],
        knowledge_base=[],
        idempotency_key=f"activity-retryable-{retryable}",
    )

    def fail_prepare(*_args, **_kwargs):
        raise HostedHarnessError(
            "source_processor_unavailable" if retryable else "source_read_timed_out",
            "Failed.",
            status_code=503 if retryable else 504,
            retryable=retryable,
        )

    monkeypatch.setattr(reviews.sources, "prepare_draft", fail_prepare)
    prepare = (
        environment_source_imports.prepare_environment_source_review._original_func
    )

    if retryable:
        with pytest.raises(HostedHarnessError) as caught:
            prepare(created["id"])
        assert caught.value.code == "source_processor_unavailable"
        row = reviews.HarnessSourceReview.objects.get(pk=created["id"])
        assert row.state == reviews.State.READING
    else:
        prepare(created["id"])
        row = reviews.HarnessSourceReview.objects.get(pk=created["id"])
        assert row.state == reviews.State.NEEDS_REPAIR
        assert [d["code"] for d in row.preview["diagnostics"]] == [
            "source_read_timed_out"
        ]
