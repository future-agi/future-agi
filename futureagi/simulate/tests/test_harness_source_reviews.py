import base64
import hashlib
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.conf import settings
from django.db import close_old_connections, connection, transaction
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Files, KnowledgeBaseFile
from simulate.serializers.harness_source_review import (
    HarnessSourceReviewAcceptSerializer,
    HarnessSourceReviewCancelSerializer,
)
from simulate.services import harness_source_reviews as reviews
from simulate.services import harness_sources
from simulate.services.harness_designs import store_design_document
from simulate.services.hosted_harness import HostedHarnessError, create_hosted_job
from simulate.tests.test_harness_versioning_backfill import (
    storage as _storage_fixture,  # noqa: F401
)
from simulate.tests.test_hosted_harness_conversation import _payload

_DIGEST = "sha256:" + "a" * 64
_SECRET = "reference-private-sentinel"


def test_schema_digest_matches_the_utf8_canonical_vector():
    assert (
        reviews.schema_digest(
            {
                "fields": [
                    {"name": "café", "required": True, "data_type": "string"},
                    {"name": "count", "required": False, "data_type": "integer"},
                ]
            }
        )
        == "sha256:b4e59c33f8c10b05587f8e74167d8a34aefbd9bd9da7208507a39a7a0a9790ce"
    )


def test_environment_with_multiple_tables_requires_a_destination(monkeypatch):
    monkeypatch.setattr(reviews.drafts, "fresh_draft", lambda *_: None)
    owner = SimpleNamespace(
        environment_version=SimpleNamespace(
            documents={
                "contract": {
                    "data_schema": {
                        "customers": {"customer_id": "UUID"},
                        "orders": {"customer_id": "UUID", "total": "NUMERIC"},
                    }
                }
            }
        )
    )
    assert reviews._environment_schema(owner, None) == (None, ["customers", "orders"])
    schema, _tables = reviews._environment_schema(owner, "orders")
    assert schema["fields"] == [
        {"name": "customer_id", "data_type": "string", "required": False},
        {"name": "total", "data_type": "number", "required": False},
    ]


def test_template_table_choices_survive_prepare_and_retarget(monkeypatch):
    from simulate.services import harness_designs, harness_releases

    tables = {
        "orders": [("order_id", "TEXT", True), ("total", "NUMERIC", False)],
        "customers": [("customer_id", "TEXT", True)],
    }
    monkeypatch.setattr(harness_designs, "_visible", lambda *_: object())
    monkeypatch.setattr(harness_releases, "template_source_columns", lambda _: tables)
    job = SimpleNamespace(
        organization=object(),
        payload={
            "metadata": {"design": {"template": {"environment": [{"digest": _DIGEST}]}}}
        },
    )
    upload = SimpleNamespace(
        role="seed_records", media_type="text/csv", content=b"ORDER_ID,total\nA,42"
    )
    for target in (None, "customers", "orders"):
        basis, schema = harness_designs.design_source_basis(job, target, [upload])
        assert basis["destination_tables"] == ["customers", "orders"]
        assert basis["suggested_target_table"] == "orders"
        if target is None:
            assert schema is None
        else:
            assert basis["target_table"] == target
            assert schema["fields"][0]["name"] == tables[target][0][0]


def test_ambiguous_destination_preview_counts_records_without_exposing_values():
    shapes = {}
    inputs = [
        SimpleNamespace(
            source_id="csv",
            role="seed_records",
            media_type="text/csv",
            content=b'order_id,notes\n1,"hello\nprivate"\n2,private\n',
        ),
        SimpleNamespace(
            source_id="json",
            role="seed_records",
            media_type="application/json",
            content=b'[{"order_id":"1"},{"order_id":"2","notes":"private"}]',
        ),
    ]
    choices = reviews.table_choices(
        inputs, {"orders": {"order_id", "notes"}, "users": {"id"}}, record_shapes=shapes
    )
    assert choices["suggested_target_table"] == "orders"
    assert shapes == {
        "csv": {"row_count": 2, "field_count": 2},
        "json": {"row_count": 2, "field_count": 2},
    }


def test_environment_schema_reads_generated_json_schema(monkeypatch):
    monkeypatch.setattr(reviews.drafts, "fresh_draft", lambda *_: None)
    owner = SimpleNamespace(
        environment_version=SimpleNamespace(
            documents={
                "contract": {
                    "data_schema": {
                        "analyses": {
                            "type": "object",
                            "properties": {
                                "email": {"type": "string"},
                                "relevance": {"type": "integer"},
                            },
                            "description": "Qualified leads",
                        }
                    }
                }
            }
        )
    )

    schema, tables = reviews._environment_schema(owner, None)

    assert tables == ["analyses"]
    assert schema["fields"] == [
        {"name": "email", "data_type": "string", "required": False},
        {"name": "relevance", "data_type": "integer", "required": False},
    ]


def test_environment_schema_offers_the_columns_inside_a_fields_descriptor(monkeypatch):
    monkeypatch.setattr(reviews.drafts, "fresh_draft", lambda *_: None)
    owner = SimpleNamespace(
        environment_version=SimpleNamespace(
            documents={
                "contract": {
                    "data_schema": {
                        "agent_sessions": {
                            "fields": {"session_id": "TEXT", "turns": "INTEGER"},
                            "primary_key": ["session_id"],
                        }
                    }
                }
            }
        )
    )

    schema, tables = reviews._environment_schema(owner, None)

    assert tables == ["agent_sessions"]
    assert schema["fields"] == [
        {"name": "session_id", "data_type": "string", "required": False},
        {"name": "turns", "data_type": "integer", "required": False},
    ]


@pytest.fixture
def mock_processor(monkeypatch):
    calls = []

    def execute(payload):
        operation = payload["operation"]
        calls.append(operation)
        if operation == "prepare":
            draft = {
                "draft_digest": _DIGEST,
                "proposals": {},
                "diagnostics": [],
                "destination_schema": payload["destination_schema"],
                "sources": [
                    {
                        "pin": {
                            "source_id": item["source_id"],
                            "source_sha256": "sha256:"
                            + hashlib.sha256(
                                base64.b64decode(item["content_base64"])
                            ).hexdigest(),
                            "parser_revision": "test-parser-v1",
                            "role": item["role"],
                        },
                        "filename": item["filename"],
                        "rows": [{"values": [_SECRET]}],
                        "fields": [
                            {"source_field": "customer", "sample_values": [_SECRET]}
                        ],
                        "statements": [
                            {"statement_id": "p1", "text": _SECRET, "span": {"page": 1}}
                        ],
                    }
                    for item in payload["sources"]
                ],
            }
            return {"ok": True, "result": {"draft": draft}}
        return {
            "ok": True,
            "result": {
                "snapshot": {
                    "version": "environment-inputs.snapshot.v2",
                    "data": {
                        "snapshot_id": "snapshot-test-id",
                        "snapshot_digest": _DIGEST,
                        "sources": payload["draft"]["sources"],
                        "diagnostics": [],
                    },
                },
                "compiled": {
                    "agent_environments": [],
                    "evaluator_inputs": {"private": _SECRET},
                },
            },
        }

    monkeypatch.setattr(harness_sources, "execute_source_request", execute)
    monkeypatch.setattr(harness_sources, "_schedule_staging_expiry", lambda key: None)
    return calls


def _case(user, workspace, kind):
    schema = {
        "fields": [{"name": "customer", "data_type": "string", "required": False}]
    }
    basis = {"revision": 1, "schema_digest": reviews.schema_digest(schema)}
    meta = {"source_review_basis": {**basis, "destination_schema": schema}}
    if kind == "design":
        meta["design"] = {"name": "design"}
    owner, _created = create_hosted_job(
        user.organization,
        {**_payload(), "metadata": meta},
        workspace=workspace,
        idempotency_key=str(uuid4()),
    )
    request = SimpleNamespace(
        user=user, organization=user.organization, workspace=workspace, headers={}
    )
    return owner, request, {"kind": kind, "id": owner.id, **basis}


def _accept_args(review):
    return {
        "expected_revision": review["revision"],
        "expected_draft_digest": review["draft_digest"],
        "expected_schema_digest": review["scope"]["schema_digest"],
        "decisions": {},
        "idempotency_key": "one-accept-attempt",
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("action", "review_state", "job_state", "failure_code"),
    [
        ("cancel", "cancelled", "canceled", "source_review_cancelled"),
        ("expire", "expired", "failed", "source_review_expired"),
    ],
)
def test_terminal_review_ends_parked_owner(
    action,
    review_state,
    job_state,
    failure_code,
    user,
    workspace,
):
    owner, request, scope = _case(user, workspace, "build_job")
    row = reviews.HarnessSourceReview.objects.create(
        organization=user.organization,
        workspace=workspace,
        owner=owner,
        owner_kind=reviews.Owner.BUILD_JOB,
        state=reviews.State.READY,
        basis={"schema_digest": scope["schema_digest"]},
        expires_at=timezone.now() + timedelta(minutes=5),
        draft_digest=_DIGEST,
    )
    owner.payload["metadata"].update(
        {"source_review_id": str(row.id), "build_source_selection": {}}
    )
    owner.current_stage = "awaiting_source_review"
    owner.state = owner.State.QUEUED
    owner.save(update_fields=["payload", "current_stage", "state", "updated_at"])
    if action == "cancel":
        result = reviews.cancel_review(
            request,
            row.id,
            expected_revision=row.revision,
            expected_draft_digest=row.draft_digest,
        )
    else:
        row.expires_at = timezone.now() - timedelta(seconds=1)
        row.save(update_fields=["expires_at"])
        result = reviews.get_review(request, row.id)
    owner.refresh_from_db()
    assert result["state"] == review_state
    assert owner.state == job_state
    assert owner.terminal_at is not None
    assert owner.failure["code"] == failure_code


@pytest.mark.django_db
@pytest.mark.parametrize("failure", ["parser", "object_storage"])
def test_failed_prepare_retries_same_selection(
    user, workspace, request, mock_processor, monkeypatch, failure
):
    request.getfixturevalue("_storage_fixture")
    owner, req, scope = _case(user, workspace, "build_job")
    document = store_design_document(
        user.organization, workspace, user, name="guide.txt", body=b"safe"
    )
    args = {
        "scope": scope,
        "document_ids": [document.id],
        "knowledge_base": [],
        "idempotency_key": "retry",
    }
    name = "prepare_draft" if failure == "parser" else "_put_private"
    with monkeypatch.context() as patch:

        def unavailable(*args):
            raise OSError("private internal detail")

        patch.setattr(harness_sources, name, unavailable)
        if failure == "parser":
            # Preparation runs in the background: the request answers before it fails.
            reviews.create_review(req, **args)
        else:
            with pytest.raises(HostedHarnessError) as caught:
                reviews.create_review(req, **args)
            assert caught.value.status_code == 503 and caught.value.retryable
    row = reviews.HarnessSourceReview.objects.get(owner=owner)
    assert row.state == "needs_repair"
    assert "private internal detail" not in json.dumps(row.preview)
    retried = reviews.create_review(req, **args)
    assert retried["id"] == str(row.pk) and retried["state"] == "ready"
    assert retried["revision"] > row.revision


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["design", "build_job"])
def test_one_private_receipt_for_a_mixed_batch(
    kind, user, workspace, request, monkeypatch, mock_processor
):
    storage = request.getfixturevalue("_storage_fixture")
    put = storage.put_object
    writes = []

    def record_bucket(*args, **kwargs):
        bucket = args[0] if args else kwargs["bucket_name"]
        writes.append(bucket)
        return put(*args, **kwargs)

    monkeypatch.setattr(storage, "put_object", record_bucket)
    owner, request, scope = _case(user, workspace, kind)
    documents = [
        store_design_document(
            user.organization, workspace, user, name="guide.txt", body=_SECRET.encode()
        )
        for _ in range(2)
    ]
    kb = KnowledgeBaseFile.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        name="Policy",
        status=StatusType.COMPLETED.value,
    )
    file = Files.no_workspace_objects.create(
        name="guide.txt", status=StatusType.COMPLETED.value
    )
    kb.files.add(file)
    storage.objects[f"knowledge-base/{kb.id}/{file.id}.txt"] = _SECRET.encode()
    inputs = {
        "scope": scope,
        "document_ids": [item.id for item in documents],
        "knowledge_base": [{"kb_id": kb.id, "file_ids": [file.id]}],
        "idempotency_key": "mixed-input",
    }
    ready = reviews.create_review(request, **inputs)
    assert ready["state"] == "ready"
    assert reviews.create_review(request, **inputs) == ready
    assert len(ready["preview"]["sources"]) == 3
    assert _SECRET not in json.dumps(ready["preview"])
    expected = _accept_args(ready)
    with pytest.raises(HostedHarnessError, match="changed"):
        reviews.accept_review(
            request, ready["id"], **{**expected, "expected_revision": 1}
        )
    accepted = reviews.accept_review(request, ready["id"], **expected)
    assert accepted == reviews.accept_review(request, ready["id"], **expected)
    assert mock_processor == ["prepare", "accept"]
    assert accepted["state"] == "accepted"
    assert accepted["receipt"]["snapshot_digest"] == _DIGEST
    assert _SECRET not in json.dumps(accepted["receipt"])
    with pytest.raises(HostedHarnessError, match="already been accepted") as again:
        reviews.accept_review(
            request, ready["id"], **{**expected, "idempotency_key": "different"}
        )
    # source_review_stale also covers a changed review; the text names this one.
    assert (again.value.code, again.value.status_code) == ("source_review_stale", 409)
    snapshot, receipt = reviews.accepted_source_snapshot(
        ready["id"], owner=owner, owner_kind=kind
    )
    assert receipt["snapshot_id"] == json.loads(snapshot)["data"]["snapshot_id"]
    assert {binding["origin"]["kind"] for binding in receipt["bindings"]} == {
        "upload",
        "knowledge_base",
    }
    assert len({binding["source_id"] for binding in receipt["bindings"]}) == 3
    assert {binding["source_sha256"] for binding in receipt["bindings"]} == {
        "sha256:" + hashlib.sha256(_SECRET.encode()).hexdigest()
    }
    assert set(writes) == {settings.UPLOAD_BUCKET_NAME}
    other = Workspace.no_workspace_objects.create(
        organization=user.organization,
        name="Other",
        created_by=user,
    )
    request.workspace = other
    with pytest.raises((HostedHarnessError, PermissionDenied)):
        reviews.get_review(request, ready["id"])


@pytest.mark.django_db(transaction=True)
def test_concurrent_acceptance_returns_one_immutable_receipt(
    user, workspace, request, mock_processor
):
    request.getfixturevalue("_storage_fixture")
    owner, request, scope = _case(user, workspace, "design")
    document = store_design_document(
        user.organization, workspace, user, name="guide.txt", body=b"safe"
    )
    ready = reviews.create_review(
        request,
        scope=scope,
        document_ids=[document.id],
        knowledge_base=[],
        idempotency_key="prepare",
    )

    def accept(_):
        try:
            return reviews.accept_review(request, ready["id"], **_accept_args(ready))
        finally:
            close_old_connections()

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(accept, range(2))
    assert first == second
    assert mock_processor == ["prepare", "accept"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("cleanup_first", [False, True])
def test_accept_waiting_across_expiry_never_reads_staging(
    user, workspace, request, monkeypatch, mock_processor, cleanup_first
):
    from simulate.tasks import environment_source_imports as cleanup

    request.getfixturevalue("_storage_fixture")
    owner, request, scope = _case(user, workspace, "design")
    document = store_design_document(
        user.organization, workspace, user, name="guide.txt", body=b"safe"
    )
    ready = reviews.create_review(
        request,
        scope=scope,
        document_ids=[document.id],
        knowledge_base=[],
        idempotency_key="prepare",
    )
    row = reviews.HarnessSourceReview.objects.get(pk=ready["id"])
    now = row.expires_at - timedelta(seconds=1)
    monkeypatch.setattr(reviews, "timezone", SimpleNamespace(now=lambda: now))
    monkeypatch.setattr(cleanup, "timezone", SimpleNamespace(now=lambda: now))
    removed = []
    monkeypatch.setattr(cleanup, "remove_private", removed.append)
    waiting = Event()

    def mark_query(execute, sql, params, many, context):
        if "FOR UPDATE" in sql:
            waiting.set()
        return execute(sql, params, many, context)

    def accept():
        try:
            with connection.execute_wrapper(mark_query):
                return reviews.accept_review(
                    request, ready["id"], **_accept_args(ready)
                )
        finally:
            close_old_connections()

    with ThreadPoolExecutor(1) as pool:
        with transaction.atomic():
            reviews.HostedHarnessJob.no_workspace_objects.select_for_update(
                of=("self",)
            ).get(pk=row.owner_id)
            reviews.HarnessSourceReview.objects.select_for_update(of=("self",)).get(
                pk=row.id
            )
            future = pool.submit(accept)
            assert waiting.wait(10)
            now = row.expires_at
            if cleanup_first:
                cleanup.expire_environment_source_import._original_func(
                    reviews._staging_key(row)
                )
        with pytest.raises(HostedHarnessError, match="expired"):
            future.result(timeout=10)
    row.refresh_from_db()
    assert row.state == reviews.State.EXPIRED
    assert mock_processor == ["prepare"]
    assert removed == ([reviews._staging_key(row)] if cleanup_first else [])


def _watch_sandbox(monkeypatch):
    """Record each sandbox operation with how many transactions are open around it."""
    inner = harness_sources.execute_source_request
    seen = []

    def watched(payload):
        seen.append((payload["operation"], len(connection.atomic_blocks)))
        return inner(payload)

    monkeypatch.setattr(harness_sources, "execute_source_request", watched)
    return seen


@pytest.mark.django_db
def test_preparation_and_acceptance_run_after_the_request(
    user,
    workspace,
    request,
    monkeypatch,
    mock_processor,
    source_tasks_async,
    django_capture_on_commit_callbacks,
):
    from simulate.tasks import environment_source_imports as tasks

    request.getfixturevalue("_storage_fixture")
    sandbox = _watch_sandbox(monkeypatch)
    queued = []
    for task in (
        tasks.prepare_environment_source_review,
        tasks.accept_environment_source_review,
    ):
        monkeypatch.setattr(
            task, "apply_async", lambda args, task=task, **_: queued.append(task)
        )
    owner, req, scope = _case(user, workspace, "build_job")
    document = store_design_document(
        user.organization, workspace, user, name="guide.txt", body=b"safe"
    )
    with django_capture_on_commit_callbacks(execute=True):
        created = reviews.create_review(
            req,
            scope=scope,
            document_ids=[document.id],
            knowledge_base=[],
            idempotency_key="async",
        )
    assert created["state"] == "reading"
    assert queued == [tasks.prepare_environment_source_review] and sandbox == []

    outside = len(connection.atomic_blocks)
    reviews.process_preparation(created["id"])
    ready = reviews.get_review(req, created["id"])
    assert ready["state"] == "ready" and ready["draft_digest"] == _DIGEST
    # A second delivery of the same task changes nothing.
    reviews.process_preparation(created["id"])
    assert reviews.get_review(req, created["id"]) == ready

    with django_capture_on_commit_callbacks(execute=True):
        accepting = reviews.accept_review(req, ready["id"], **_accept_args(ready))
    assert accepting["state"] == "accepting" and accepting["receipt"] is None
    assert queued[-1] is tasks.accept_environment_source_review
    # Asked again while it runs: the same answer, nothing queued twice.
    assert reviews.accept_review(req, ready["id"], **_accept_args(ready)) == accepting
    assert len(queued) == 2

    reviews.process_acceptance(ready["id"])
    reviews.process_acceptance(ready["id"])
    accepted = reviews.get_review(req, ready["id"])
    assert accepted["state"] == "accepted"
    assert accepted["receipt"]["snapshot_digest"] == _DIGEST
    assert accepted["revision"] == ready["revision"] + 1
    # Neither sandbox call ran inside a transaction (none holds the review's lock).
    assert sandbox == [("prepare", outside), ("accept", outside)]


@pytest.mark.django_db
def test_preparation_dispatch_failure_leaves_a_retryable_review(
    user,
    workspace,
    request,
    monkeypatch,
    mock_processor,
    source_tasks_async,
    django_capture_on_commit_callbacks,
):
    from unittest.mock import Mock

    from simulate.tasks import environment_source_imports as tasks

    request.getfixturevalue("_storage_fixture")
    submit = Mock(side_effect=[ConnectionError("temporal down"), None])
    monkeypatch.setattr(tasks.prepare_environment_source_review, "apply_async", submit)
    owner, req, scope = _case(user, workspace, "build_job")
    document = store_design_document(
        user.organization, workspace, user, name="guide.txt", body=b"safe"
    )
    args = {
        "scope": scope,
        "document_ids": [document.id],
        "knowledge_base": [],
        "idempotency_key": "dispatch",
    }
    with django_capture_on_commit_callbacks(execute=True):
        reviews.create_review(req, **args)
    row = reviews.HarnessSourceReview.objects.get(owner=owner)
    assert (row.state, row.staged_digest) == ("needs_repair", "")
    assert [d["code"] for d in row.preview["diagnostics"]] == [
        "source_prepare_dispatch_failed"
    ]
    with django_capture_on_commit_callbacks(execute=True):
        retried = reviews.create_review(req, **args)
    assert retried["id"] == str(row.pk) and retried["state"] == "reading"
    assert submit.call_count == 2


@pytest.mark.django_db
@pytest.mark.parametrize("dispatch_fails", [False, True])
def test_failed_acceptance_returns_to_ready_with_its_error(
    user,
    workspace,
    request,
    monkeypatch,
    mock_processor,
    source_tasks_async,
    django_capture_on_commit_callbacks,
    dispatch_fails,
):
    from simulate.tasks import environment_source_imports as tasks

    request.getfixturevalue("_storage_fixture")
    monkeypatch.setattr(
        tasks.prepare_environment_source_review, "apply_async", lambda **_: None
    )

    def submit(**_):
        if dispatch_fails:
            raise ConnectionError("temporal down")

    monkeypatch.setattr(tasks.accept_environment_source_review, "apply_async", submit)
    owner, req, scope = _case(user, workspace, "build_job")
    document = store_design_document(
        user.organization, workspace, user, name="guide.txt", body=b"safe"
    )
    created = reviews.create_review(
        req,
        scope=scope,
        document_ids=[document.id],
        knowledge_base=[],
        idempotency_key="fails",
    )
    reviews.process_preparation(created["id"])
    ready = reviews.get_review(req, created["id"])
    if not dispatch_fails:
        inner = harness_sources.execute_source_request

        def refuse(payload):
            if payload["operation"] == "accept":
                raise HostedHarnessError(
                    "source_review_invalid", "No.", status_code=422
                )
            return inner(payload)

        monkeypatch.setattr(harness_sources, "execute_source_request", refuse)
    with django_capture_on_commit_callbacks(execute=True):
        reviews.accept_review(req, ready["id"], **_accept_args(ready))
    if not dispatch_fails:
        reviews.process_acceptance(ready["id"])
    failed = reviews.get_review(req, ready["id"])
    assert failed["state"] == "ready" and failed["revision"] == ready["revision"]
    assert failed["acceptance_error"] == (
        "source_accept_dispatch_failed" if dispatch_fails else "source_review_invalid"
    )
    # The same acceptance can be sent again.
    monkeypatch.setattr(
        tasks.accept_environment_source_review, "apply_async", lambda **_: None
    )
    with django_capture_on_commit_callbacks(execute=True):
        again = reviews.accept_review(req, ready["id"], **_accept_args(ready))
    assert again["state"] == "accepting" and again["acceptance_error"] is None


@pytest.mark.django_db
def test_an_acceptance_lost_with_its_worker_returns_and_can_be_cancelled(
    user,
    workspace,
    request,
    monkeypatch,
    mock_processor,
    source_tasks_async,
    django_capture_on_commit_callbacks,
):
    from datetime import timedelta

    from django.utils import timezone

    from simulate.tasks import environment_source_imports as tasks

    request.getfixturevalue("_storage_fixture")
    # Dispatched, never run: the worker died before the activity's failure path.
    for task in (
        tasks.prepare_environment_source_review,
        tasks.accept_environment_source_review,
    ):
        monkeypatch.setattr(task, "apply_async", lambda **_: None)
    owner, req, scope = _case(user, workspace, "build_job")
    document = store_design_document(
        user.organization, workspace, user, name="guide.txt", body=b"safe"
    )
    created = reviews.create_review(
        req,
        scope=scope,
        document_ids=[document.id],
        knowledge_base=[],
        idempotency_key="lost",
    )
    reviews.process_preparation(created["id"])
    ready = reviews.get_review(req, created["id"])
    with django_capture_on_commit_callbacks(execute=True):
        reviews.accept_review(req, ready["id"], **_accept_args(ready))
    assert reviews.get_review(req, ready["id"])["state"] == "accepting"

    row = reviews.HarnessSourceReview.objects.get(pk=ready["id"])
    budget = timedelta(seconds=tasks.SOURCE_REVIEW_BUDGET_SECONDS)
    row.acceptance["started_at"] = (timezone.now() - budget).isoformat()
    row.save(update_fields=["acceptance"])
    returned = reviews.get_review(req, ready["id"])
    assert returned["state"] == "ready"
    assert returned["acceptance_error"] == "source_acceptance_timed_out"
    # The same acceptance can be sent again.
    with django_capture_on_commit_callbacks(execute=True):
        again = reviews.accept_review(req, ready["id"], **_accept_args(ready))
    assert again["state"] == "accepting"

    cancelled = reviews.cancel_review(
        req,
        ready["id"],
        expected_revision=again["revision"],
        expected_draft_digest=again["draft_digest"],
    )
    assert cancelled["state"] == "cancelled"
    # A late finish of the cancelled acceptance writes nothing.
    reviews.process_acceptance(ready["id"])
    assert reviews.get_review(req, ready["id"])["state"] == "cancelled"


def test_the_acceptance_deadline_outlasts_every_attempt_of_both_activities():
    from datetime import timedelta

    from simulate.tasks import environment_source_imports as tasks
    from tfc.temporal.drop_in.workflow import TaskRunnerInput, _resolve_retry_policy

    for task in (
        tasks.prepare_environment_source_review,
        tasks.accept_environment_source_review,
    ):
        meta = task._metadata
        policy = _resolve_retry_policy(
            TaskRunnerInput(
                activity_name="source_review",
                args=[],
                kwargs={},
                max_retries=meta["max_retries"],
                retry_delay=meta["retry_delay"],
            )
        )
        backoff, interval = timedelta(), policy.initial_interval
        for _ in range(policy.maximum_attempts - 1):
            backoff += interval
            interval = min(
                interval * policy.backoff_coefficient, policy.maximum_interval
            )
        every_attempt = (
            policy.maximum_attempts
            * timedelta(seconds=meta["schedule_to_start_timeout"] + meta["time_limit"])
            + backoff
        )
        # The run outlasts every queued and running attempt, and the deadline outlasts the
        # run plus an attempt still writing when it closes.
        assert timedelta(seconds=meta["workflow_run_timeout"]) > every_attempt
        assert tasks.SOURCE_REVIEW_BUDGET_SECONDS >= (
            meta["workflow_run_timeout"] + meta["time_limit"]
        )


@pytest.mark.django_db
def test_a_timed_out_acceptance_cannot_complete_the_retry_of_the_same_decisions(
    user,
    workspace,
    request,
    monkeypatch,
    mock_processor,
    source_tasks_async,
    django_capture_on_commit_callbacks,
):
    from datetime import timedelta

    from django.utils import timezone

    from simulate.tasks import environment_source_imports as tasks

    request.getfixturevalue("_storage_fixture")
    for task in (
        tasks.prepare_environment_source_review,
        tasks.accept_environment_source_review,
    ):
        monkeypatch.setattr(task, "apply_async", lambda **_: None)
    owner, req, scope = _case(user, workspace, "build_job")
    document = store_design_document(
        user.organization, workspace, user, name="guide.txt", body=b"safe"
    )
    created = reviews.create_review(
        req,
        scope=scope,
        document_ids=[document.id],
        knowledge_base=[],
        idempotency_key="late",
    )
    reviews.process_preparation(created["id"])
    ready = reviews.get_review(req, created["id"])
    with django_capture_on_commit_callbacks(execute=True):
        reviews.accept_review(req, ready["id"], **_accept_args(ready))

    original = reviews.sources.accept_checkpoint_review
    retried = {}

    def outlived_by_its_deadline(*args, **kwargs):
        applied = original(*args, **kwargs)
        if not retried:
            # The deadline passes while this attempt runs, and the reviewer retries the same
            # decisions under the same idempotency key, so with the same digest.
            row = reviews.HarnessSourceReview.objects.get(pk=ready["id"])
            budget = timedelta(seconds=tasks.SOURCE_REVIEW_BUDGET_SECONDS)
            row.acceptance["started_at"] = (timezone.now() - budget).isoformat()
            row.save(update_fields=["acceptance"])
            assert reviews.get_review(req, ready["id"])["state"] == "ready"
            with django_capture_on_commit_callbacks(execute=True):
                retried.update(
                    reviews.accept_review(req, ready["id"], **_accept_args(ready))
                )
        return applied

    monkeypatch.setattr(
        reviews.sources, "accept_checkpoint_review", outlived_by_its_deadline
    )
    reviews.process_acceptance(ready["id"])

    # The timed-out attempt's finish is refused: the retry is still accepting.
    assert retried["state"] == "accepting"
    assert reviews.get_review(req, ready["id"])["state"] == "accepting"
    # The retry's own attempt completes it.
    reviews.process_acceptance(ready["id"])
    assert reviews.get_review(req, ready["id"])["state"] == "accepted"


def _accept_payload(**overrides):
    return {
        "expected_revision": 1,
        "expected_draft_digest": _DIGEST,
        "expected_schema_digest": _DIGEST,
        "decisions": {},
        "idempotency_key": "key",
        **overrides,
    }


def test_digest_fields_accept_the_plain_value():
    serializer = HarnessSourceReviewAcceptSerializer(data=_accept_payload())

    assert serializer.is_valid(), serializer.errors
    cancel = HarnessSourceReviewCancelSerializer(
        data={"expected_revision": 1, "expected_draft_digest": None}
    )
    assert cancel.is_valid(), cancel.errors


@pytest.mark.parametrize(
    "bad", [_DIGEST + "\n", "\n" + _DIGEST, _DIGEST[:-1], _DIGEST.upper()]
)
def test_digest_fields_reject_malformed_values(bad):
    serializer = HarnessSourceReviewAcceptSerializer(
        data=_accept_payload(expected_draft_digest=bad, expected_schema_digest=bad)
    )

    assert not serializer.is_valid()
    assert {"expected_draft_digest", "expected_schema_digest"} <= set(serializer.errors)


@pytest.mark.parametrize(
    ("code", "raw_message", "expected_fragment"),
    [
        (
            "source_parse_failed",
            "Password-protected PDF files are not supported",
            "Password-protected PDFs",
        ),
        (
            "source_parse_failed",
            "The PDF could not be read",
            "This PDF couldn't be read",
        ),
        (
            "source_no_extractable_text",
            "The PDF contains no extractable text; OCR is not supported in Week 1",
            "scanned or image-only",
        ),
        (
            "source_no_extractable_text",
            "The reference contains no text",
            "contains no text",
        ),
        (
            "source_too_large",
            "secret.pdf exceeds the 25 MiB source limit",
            "25 MB per-file limit",
        ),
        (
            "source_too_large",
            "PDF sources may contain at most 2000 pages",
            "2000-page limit",
        ),
        (
            "source_too_large",
            "Extracted PDF text exceeds the 10 MiB character limit",
            "10 MB limit",
        ),
        (
            "source_too_large",
            "PDF decompression exceeded the parser resource limit",
            "safe reading limit",
        ),
        (
            "source_too_large",
            "Record sources may contain at most 500 fields",
            "500 columns",
        ),
        (
            "source_too_large",
            "Record sources may contain at most 100,000 rows",
            "100,000 rows",
        ),
        (
            "source_too_large",
            "Split the policy into files of at most 10,000 statements.",
            "10,000-statement limit",
        ),
        (
            "source_too_large",
            "Select at most 100 files",
            "At most 100 files",
        ),
        (
            "source_too_large",
            "Combined sources exceed 200 MiB",
            "200 MB total limit",
        ),
        (
            "source_unsupported_type",
            "Policy sources require PDF; reference sources require PDF or UTF-8 text",
            "Policy sources must be PDF files",
        ),
        (
            "source_unsupported_type",
            "Record sources require CSV or JSON",
            "Record sources must be CSV or JSON files",
        ),
        (
            "source_processor_unavailable",
            "internal traceback with secret token",
            "source reader is temporarily unavailable",
        ),
        (
            "source_prepare_dispatch_failed",
            "",
            "couldn't be scheduled",
        ),
        (
            "source_content_unavailable",
            "The uploaded file is unavailable.",
            "couldn't be found in storage",
        ),
        (
            "source_content_unavailable",
            "An uploaded document could not be prepared.",
            "couldn't be extracted for reading",
        ),
        (
            "source_read_timed_out",
            "sandbox timed out after 120s",
            "took too long",
        ),
        (
            "source_text_unstorable",
            "NUL byte at offset 42",
            "couldn't be saved",
        ),
    ],
)
def test_safe_diagnostics_maps_specific_reasons_without_leaking_raw_text(
    code, raw_message, expected_fragment
):
    from simulate.services.harness_source_preview import safe_diagnostics

    first = safe_diagnostics(
        [
            {
                "code": code,
                "severity": "blocking",
                "message": raw_message,
                "span": {"source_id": "src_1", "page": 2},
            }
        ]
    )
    [diag] = first
    assert diag["code"] == code
    assert diag["span"] == {"source_id": "src_1", "page": 2}
    assert expected_fragment in diag["message"]
    assert "secret" not in diag["message"]
    assert "traceback" not in diag["message"]
    # Idempotence: a second sanitization pass (e.g. _alk_result -> _error_diagnostics)
    # must preserve the specific user-actionable reason rather than degrading to generic.
    assert safe_diagnostics(first) == first


def test_public_source_preview_backfills_messages_for_legacy_diagnostics_without_mutating():
    from simulate.services.harness_source_preview import public_source_preview

    stored = {
        "sources": [],
        "diagnostics": [
            {
                "code": "source_processor_unavailable",
                "severity": "blocking",
                "span": {},
            }
        ],
    }
    rendered = public_source_preview(stored)
    assert (
        "source reader is temporarily unavailable"
        in rendered["diagnostics"][0]["message"]
    )
    assert "message" not in stored["diagnostics"][0]


def test_source_review_stage_distinguishes_reading_failed_and_repairable():
    from simulate.services.harness_source_preview import (
        is_applying_source_review,
        is_failed_source_review,
        source_review_stage,
        source_review_status,
    )

    assert not is_applying_source_review("reading", {}, "")
    assert source_review_stage("reading", {}, "") == "reading_sources"
    assert source_review_status("reading", {}, "") == "reading_sources"

    # Reprepare in flight with an existing draft_digest -> applying_sources.
    applying_preview = {"sources": [{"pin": {"source_id": "src_1"}}]}
    assert is_applying_source_review("reading", applying_preview, _DIGEST)
    assert source_review_stage("reading", applying_preview, _DIGEST) == (
        "applying_sources"
    )
    assert source_review_status("reading", applying_preview, _DIGEST) == (
        "applying_sources"
    )

    # Reprepare in flight after source_schema_ambiguous (no draft_digest yet, preview has sources).
    assert is_applying_source_review("reading", applying_preview, "")
    assert source_review_stage("reading", applying_preview, "") == "applying_sources"
    assert source_review_status("reading", applying_preview, "") == "applying_sources"

    failed_preview = {
        "diagnostics": [
            {"code": "source_parse_failed", "severity": "blocking", "span": {}}
        ]
    }
    assert not is_applying_source_review("needs_repair", failed_preview, _DIGEST)
    assert source_review_stage("needs_repair", failed_preview, _DIGEST) == (
        "source_read_failed"
    )
    assert source_review_status("needs_repair", failed_preview, _DIGEST) == (
        "source_failed"
    )
    assert is_failed_source_review("needs_repair", failed_preview, _DIGEST)

    ambiguous_preview = {
        "diagnostics": [
            {
                "code": "source_schema_ambiguous",
                "severity": "blocking",
                "span": {},
            }
        ]
    }
    assert source_review_stage("needs_repair", ambiguous_preview, "") == (
        "source_needs_repair"
    )
    assert source_review_status("needs_repair", ambiguous_preview, "") == (
        "needs_review"
    )
    assert not is_failed_source_review(
        "needs_repair",
        {
            "diagnostics": [
                {"code": "source_privacy_unresolved", "severity": "blocking"}
            ]
        },
        _DIGEST,
    )
    assert not is_applying_source_review("ready", applying_preview, _DIGEST)
    assert source_review_stage("ready", {}, _DIGEST) is None
    assert source_review_status("ready", {}, _DIGEST) is None


@pytest.mark.django_db
def test_process_preparation_preserves_alk_error_diagnostics_with_specific_reason(
    user, workspace, request, monkeypatch, mock_processor
):
    request.getfixturevalue("_storage_fixture")
    owner, req, scope = _case(user, workspace, "build_job")
    document = store_design_document(
        user.organization, workspace, user, name="huge.pdf", body=b"%PDF-1.4\n%%EOF"
    )

    def reject_too_large(payload):
        return {
            "version": "environment-sources.response.v1",
            "ok": False,
            "operation": "prepare",
            "error": {
                "code": "source_too_large",
                "message": "The combined source size exceeds 200 MiB",
                "diagnostics": [
                    {
                        "code": "source_too_large",
                        "severity": "blocking",
                        "message": "PDF sources may contain at most 2000 pages",
                        "span": {"source_id": f"src_{document.id.hex}"},
                    }
                ],
            },
        }

    monkeypatch.setattr(harness_sources, "execute_source_request", reject_too_large)
    reviews.create_review(
        req,
        scope=scope,
        document_ids=[document.id],
        knowledge_base=[],
        idempotency_key="too-large",
    )
    row = reviews.HarnessSourceReview.objects.get(owner=owner)
    assert row.state == "needs_repair"
    [diag] = row.preview["diagnostics"]
    assert diag["code"] == "source_too_large"
    assert diag["span"] == {"source_id": f"src_{document.id.hex}"}
    assert "2000-page limit" in diag["message"]


def _staged_reading_review(user, workspace, request, monkeypatch, key):
    from simulate.tasks import environment_source_imports as tasks

    request.getfixturevalue("_storage_fixture")
    for task in (
        tasks.prepare_environment_source_review,
        tasks.accept_environment_source_review,
    ):
        monkeypatch.setattr(task, "apply_async", lambda **_: None)
    owner, req, scope = _case(user, workspace, "build_job")
    document = store_design_document(
        user.organization, workspace, user, name="policy.pdf", body=b"%PDF-1.4\n"
    )
    created = reviews.create_review(
        req,
        scope=scope,
        document_ids=[document.id],
        knowledge_base=[],
        idempotency_key=key,
    )
    return owner, req, created


@pytest.mark.django_db(transaction=True)
def test_unstorable_draft_text_fails_once_with_a_reason(
    user,
    workspace,
    request,
    monkeypatch,
    mock_processor,
    source_tasks_async,
    caplog,
):
    _owner, _req, created = _staged_reading_review(
        user, workspace, request, monkeypatch, "unstorable-prepare"
    )
    bad_text = "Customer policy\x00rule"
    source_id = "src_bad_nul"
    monkeypatch.setattr(
        reviews.sources,
        "prepare_draft",
        lambda *_args, **_kwargs: {
            "draft_digest": _DIGEST,
            "proposals": {},
            "diagnostics": [],
            "destination_schema": {
                "fields": [
                    {"name": "customer", "data_type": "string", "required": False}
                ]
            },
            "sources": [
                {
                    "pin": {
                        "source_id": source_id,
                        "source_sha256": _DIGEST,
                        "parser_revision": "test-parser-v1",
                        "role": "policy",
                    },
                    "filename": "policy.pdf",
                    "pages": [{"page": 1, "text": bad_text}],
                    "statements": [
                        {
                            "statement_id": "s1",
                            "text": bad_text,
                            "span": {"page": 1},
                        }
                    ],
                }
            ],
        },
    )
    caplog.set_level(logging.WARNING, logger=reviews.__name__)

    reviews.process_preparation(created["id"], retry_available=True)

    row = reviews.HarnessSourceReview.objects.get(pk=created["id"])
    assert row.state == reviews.State.NEEDS_REPAIR
    assert [d["code"] for d in row.preview["diagnostics"]] == ["source_text_unstorable"]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert str(row.id) in warnings[0].getMessage()
    assert "source_text_unstorable" in warnings[0].getMessage()
    assert "DataError" in warnings[0].getMessage()
    assert not warnings[0].exc_info
    assert "Customer policy" not in caplog.text
    assert "\\u0000" not in caplog.text


@pytest.mark.django_db
def test_alk_error_diagnostics_keep_their_source_span(
    user,
    workspace,
    request,
    monkeypatch,
    mock_processor,
    source_tasks_async,
):
    _owner, _req, created = _staged_reading_review(
        user, workspace, request, monkeypatch, "alk-error-span"
    )

    def fail_prepare(*_args, **_kwargs):
        raise HostedHarnessError(
            "source_too_large",
            "Too large",
            status_code=413,
            details={
                "diagnostics": [
                    {
                        "code": "source_too_large",
                        "severity": "blocking",
                        "message": "raw secret file excerpt",
                        "span": {"source_id": "src_x", "page": 2},
                    }
                ]
            },
        )

    monkeypatch.setattr(reviews.sources, "prepare_draft", fail_prepare)

    reviews.process_preparation(created["id"], retry_available=True)

    row = reviews.HarnessSourceReview.objects.get(pk=created["id"])
    assert row.state == reviews.State.NEEDS_REPAIR
    diagnostics = row.preview["diagnostics"]
    assert any(
        item["code"] == "source_too_large"
        and item["severity"] == "blocking"
        and item["span"] == {"source_id": "src_x", "page": 2}
        for item in diagnostics
    )
    assert all("raw secret" not in str(item.get("message", "")) for item in diagnostics)


@pytest.mark.django_db
def test_retryable_failure_is_logged_and_reraised(
    user,
    workspace,
    request,
    monkeypatch,
    mock_processor,
    source_tasks_async,
    caplog,
):
    _owner, _req, created = _staged_reading_review(
        user, workspace, request, monkeypatch, "retryable-failure"
    )

    def explode(*_args, **_kwargs):
        raise RuntimeError("transient outage")

    monkeypatch.setattr(reviews.sources, "prepare_draft", explode)
    caplog.set_level(logging.WARNING, logger=reviews.__name__)

    with pytest.raises(RuntimeError, match="transient outage"):
        reviews.process_preparation(created["id"], retry_available=True)

    row = reviews.HarnessSourceReview.objects.get(pk=created["id"])
    assert row.state == reviews.State.READING
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert str(row.id) in warnings[0].getMessage()
    assert "source_processor_unavailable" in warnings[0].getMessage()
    assert "RuntimeError" in warnings[0].getMessage()


@pytest.mark.django_db
def test_blocking_parser_diagnostics_are_logged_by_code(
    user,
    workspace,
    request,
    monkeypatch,
    mock_processor,
    source_tasks_async,
    caplog,
):
    _owner, _req, created = _staged_reading_review(
        user, workspace, request, monkeypatch, "blocking-parser-log"
    )
    monkeypatch.setattr(
        reviews.sources,
        "prepare_draft",
        lambda *_args, **_kwargs: {
            "draft_digest": _DIGEST,
            "proposals": {},
            "diagnostics": [
                {
                    "code": "source_no_extractable_text",
                    "severity": "blocking",
                    "message": "secret pdf snippet that must not be logged",
                    "span": {"source_id": "src_img_1"},
                }
            ],
            "destination_schema": {
                "fields": [
                    {"name": "customer", "data_type": "string", "required": False}
                ]
            },
            "sources": [],
        },
    )
    caplog.set_level(logging.INFO, logger=reviews.__name__)

    reviews.process_preparation(created["id"], retry_available=True)

    row = reviews.HarnessSourceReview.objects.get(pk=created["id"])
    assert row.state == reviews.State.NEEDS_REPAIR
    infos = [r for r in caplog.records if r.levelno == logging.INFO]
    assert len(infos) == 1
    assert str(row.id) in infos[0].getMessage()
    assert "source_no_extractable_text" in infos[0].getMessage()
    assert "src_img_1" in infos[0].getMessage()
    assert "secret pdf snippet" not in infos[0].getMessage()


@pytest.mark.django_db(transaction=True)
def test_unstorable_acceptance_receipt_fails_once_with_a_reason(
    user,
    workspace,
    request,
    monkeypatch,
    mock_processor,
    source_tasks_async,
    django_capture_on_commit_callbacks,
    caplog,
):
    _owner, req, created = _staged_reading_review(
        user, workspace, request, monkeypatch, "unstorable-accept"
    )
    reviews.process_preparation(created["id"])
    ready = reviews.get_review(req, created["id"])
    with django_capture_on_commit_callbacks(execute=True):
        reviews.accept_review(req, ready["id"], **_accept_args(ready))
    bad_note = "receipt\x00value"
    monkeypatch.setattr(
        reviews.sources,
        "accept_checkpoint_review",
        lambda *_args, **_kwargs: (
            {"snapshot_digest": _DIGEST, "note": bad_note},
            _DIGEST,
        ),
    )
    caplog.set_level(logging.WARNING, logger=reviews.__name__)

    reviews.process_acceptance(ready["id"], retry_available=True)

    row = reviews.HarnessSourceReview.objects.get(pk=ready["id"])
    assert row.state == reviews.State.READY
    assert row.acceptance == {"error": "source_text_unstorable"}
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert str(row.id) in warnings[0].getMessage()
    assert "source_text_unstorable" in warnings[0].getMessage()
    assert "DataError" in warnings[0].getMessage()
    assert not warnings[0].exc_info
    assert "receipt" not in caplog.text
    assert "\\u0000" not in caplog.text
