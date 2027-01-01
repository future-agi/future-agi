"""Import batches persist reviewed values and never cross a tenant boundary."""

import uuid
from datetime import timedelta
from unittest.mock import Mock

import pytest
from django.utils import timezone

from accounts.models.workspace import Workspace
from model_hub.models.choices import SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.serializers import dataset_imports as contracts
from model_hub.tests.dataset_import_actors import login_client as _login_client
from model_hub.tests.dataset_import_actors import tenant as _tenant
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db
URL = "/model-hub/datasets/imports/"


def source_url(dataset, suffix=""):
    return f"/model-hub/datasets/{dataset.id}/sources/{suffix}"


def payload(actor, **extra):
    return {
        "op": "preview",
        "source": {
            "kind": "generate",
            "basis": "description",
            "description": "Short questions",
            "n": 2,
            "model": "test-model",
            "keep": [],
            "instructions": "",
        },
        "target": {"dataset_id": str(actor["dataset"].id)},
        **extra,
    }


@pytest.fixture
def actors(monkeypatch):
    a, b = _tenant("import-owner"), _tenant("import-other")
    for actor in (a, b):
        clear_workspace_context()
        actor["dataset"] = Dataset.no_workspace_objects.create(
            name=f"Import target {uuid.uuid4()}",
            organization=actor["org"],
            workspace=actor["workspace"],
            user=actor["user"],
        )
        actor["column"] = Column.no_workspace_objects.create(
            dataset=actor["dataset"],
            name="question",
            data_type="text",
            source=SourceChoices.OTHERS.value,
        )
    from model_hub.services import dataset_imports

    provider = Mock(return_value=[{"question": "First?"}, {"question": "Second?"}])
    monkeypatch.setattr(dataset_imports, "generate_batch", provider)
    monkeypatch.setattr(dataset_imports.run_import_job, "delay", Mock())
    yield a, b, _login_client(a), _login_client(b), provider
    clear_workspace_context()


def preview(client, actor):
    response = client.post(URL, payload(actor), format="json")
    assert response.status_code == 200, response.content
    return response.json()["result"]


def commit(client, actor, result, **extra):
    return client.post(
        URL,
        payload(
            actor,
            op="commit",
            preview_id=result["preview_id"],
            idempotency_key=str(uuid.uuid4()),
            **extra,
        ),
        format="json",
    )


def test_revoked_workspace_access_prevents_queued_writes(actors, monkeypatch):
    from rest_framework.exceptions import PermissionDenied

    from model_hub.models.dataset_imports import DatasetImportJob
    from model_hub.services.dataset_imports import execute_import_job

    a, _, client, _, _ = actors
    result = preview(client, a)
    response = commit(client, a, result)
    job_id = response.json()["result"]["job_id"]
    monkeypatch.setattr(type(a["user"]), "can_write_to_workspace", lambda *args: False)
    with pytest.raises(PermissionDenied):
        execute_import_job(job_id)
    assert DatasetImportJob.objects.get(pk=job_id).state == "failed"
    assert Row.no_workspace_objects.filter(dataset=a["dataset"]).count() == 0


def test_estimate_does_not_generate_or_create_jobs(actors):
    from model_hub.models.dataset_imports import DatasetImportJob

    a, _, client, _, provider = actors
    response = client.post(URL, payload(a, estimate_only=True), format="json")
    assert response.status_code == 200
    assert response.json()["result"]["estimate"] is None
    assert response.json()["result"]["columns"] == [
        {"id": str(a["column"].id), "name": "question", "data_type": "text"}
    ]
    provider.assert_not_called()
    assert DatasetImportJob.objects.count() == 0


def test_generate_from_saved_rows_uses_the_first_fifty(actors):
    a, _, client, _, provider = actors
    clear_workspace_context()
    rows = Row.no_workspace_objects.bulk_create(
        [Row(dataset=a["dataset"], order=order) for order in range(51)]
    )
    Cell.no_workspace_objects.bulk_create(
        [
            Cell(
                dataset=a["dataset"],
                column=a["column"],
                row=row,
                value=f"Question {row.order}",
            )
            for row in rows
        ]
    )
    body = payload(a)
    body["source"]["basis"] = "all"
    body["source"].pop("description")

    response = client.post(URL, body, format="json")

    assert response.status_code == 200, response.content
    config = provider.call_args.args[2]
    assert [str(row_id) for row_id in config["reference_row_ids"]] == [
        str(row.id) for row in rows[:50]
    ]


def test_trace_project_is_scoped_before_reader(actors, monkeypatch):
    from model_hub.models.ai_model import AIModel
    from model_hub.services import dataset_imports
    from tracer.models.project import Project

    a, b, client, _, _ = actors
    clear_workspace_context()
    project = Project.no_workspace_objects.create(
        name="Private traces",
        organization=b["org"],
        workspace=b["workspace"],
        model_type=AIModel.ModelTypes.GENERATIVE_LLM.value,
        trace_type="observe",
    )
    reader = Mock(return_value=[{"input": "Observed?", "output": "Reply"}])
    monkeypatch.setattr(dataset_imports, "trace_rows", reader)
    body = payload(a, source={"kind": "traces", "project_id": str(project.id)})
    assert client.post(URL, body, format="json").status_code == 404
    reader.assert_not_called()
    project.organization = a["org"]
    project.workspace = a["workspace"]
    project.save()
    response = client.post(URL, body, format="json")
    assert response.status_code == 200
    assert response.json()["result"]["items"][0]["cells"] == {"question": "Observed?"}
    assert reader.call_count == 1


def test_unknown_target_and_top_level_fields_are_rejected(actors):
    a, _, client, _, provider = actors
    body = payload(a, unexpected=True)
    assert client.post(URL, body, format="json").status_code == 400
    body.pop("unexpected")
    body["target"]["password"] = "not-accepted"
    assert client.post(URL, body, format="json").status_code == 400
    provider.assert_not_called()


def test_preview_commit_and_worker_retry_preserve_exact_values(actors):
    from model_hub.models.dataset_imports import DatasetImportJob
    from model_hub.services.dataset_imports import execute_import_job

    a, _, client, _, provider = actors
    result = preview(client, a)
    assert [item["cells"] for item in result["items"]] == [
        {"question": "First?"},
        {"question": "Second?"},
    ]
    assert result["summary"] == {
        "add": 2,
        "skip_duplicates": 0,
        "needs_review": 2,
        "rejected": 0,
    }
    assert Row.no_workspace_objects.filter(dataset=a["dataset"]).count() == 0
    response = commit(client, a, result)
    assert response.status_code == 202, response.content
    job_id = response.json()["result"]["job_id"]
    execute_import_job(job_id)
    execute_import_job(job_id)
    assert provider.call_count == 1
    job = DatasetImportJob.objects.get(pk=job_id)
    assert (job.state, job.done, job.total) == ("done", 2, 2)
    assert list(
        Cell.no_workspace_objects.filter(dataset=a["dataset"])
        .order_by("row__order")
        .values_list("value", flat=True)
    ) == ["First?", "Second?"]
    read = client.get(f"{URL}jobs/{job_id}/")
    assert read.status_code == 200
    assert read.json()["result"]["done"] == 2
    assert read.json()["result"]["result"] == {
        "dataset_id": str(a["dataset"].id),
        "rows_created": 2,
        "added": 2,
    }


@pytest.mark.parametrize(
    "field,value",
    [("password", "secret"), ("url", "https://example.test"), ("kind", "s3")],
)
def test_source_allowlist_rejects_credentials_and_connectors(actors, field, value):
    a, _, client, _, provider = actors
    body = payload(a)
    body["source"][field] = value
    assert client.post(URL, body, format="json").status_code == 400
    provider.assert_not_called()


def test_foreign_target_preview_and_job_are_not_found(actors):
    a, b, client, other, _ = actors
    result = preview(client, a)
    assert other.post(URL, payload(a), format="json").status_code == 404
    assert commit(other, b, result).status_code == 404
    response = commit(client, a, result)
    job_id = response.json()["result"]["job_id"]
    assert other.get(f"{URL}jobs/{job_id}/").status_code == 404
    assert preview(other, b)["total"] == 2


def test_only_the_person_who_previewed_can_commit_it(actors):
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import WorkspaceMembership
    from model_hub.models.dataset_imports import DatasetImportJob
    from model_hub.tests.dataset_import_actors import PASSWORD
    from tfc.constants.levels import Level

    a, _, client, _, _ = actors
    clear_workspace_context()
    person = User.objects.create_user(
        email=f"import-member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password=PASSWORD,
        name="Import member",
        organization=a["org"],
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=person,
        organization=a["org"],
        defaults={"level": Level.MEMBER, "role": "Member", "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=person,
        workspace=a["workspace"],
        defaults={
            "level": Level.WORKSPACE_ADMIN,
            "role": "workspace_admin",
            "organization_membership": membership,
            "is_active": True,
        },
    )
    colleague = _login_client({**a, "user": person})
    result = preview(client, a)
    # The colleague can import into this dataset with a preview of their own...
    assert preview(colleague, a)["total"] == 2
    # ...but cannot commit someone else's preview, which the worker would write
    # under that person's identity and access.
    assert commit(colleague, a, result).status_code == 404
    assert DatasetImportJob.objects.get(pk=result["preview_id"]).state == "preview"
    assert commit(client, a, result).status_code == 202


def test_sibling_workspace_target_and_selected_rows_are_not_found(actors):
    a, b, client, _, _ = actors
    clear_workspace_context()
    workspace = Workspace.objects.create(
        name="Import sibling", organization=a["org"], created_by=a["user"]
    )
    dataset = Dataset.no_workspace_objects.create(
        name="Hidden import", organization=a["org"], workspace=workspace
    )
    assert (
        client.post(
            URL, payload(a, target={"dataset_id": str(dataset.id)}), format="json"
        ).status_code
        == 404
    )
    row = Row.no_workspace_objects.create(dataset=b["dataset"], order=0)
    body = payload(a)
    body["source"].update(basis="rows", row_ids=[str(row.id)])
    body["source"].pop("description")
    assert client.post(URL, body, format="json").status_code == 404


def test_idempotency_conflict_and_replay(actors):
    a, _, client, _, _ = actors
    result = preview(client, a)
    body = payload(
        a,
        op="commit",
        preview_id=result["preview_id"],
        idempotency_key=str(uuid.uuid4()),
    )
    first = client.post(URL, body, format="json")
    second = client.post(URL, body, format="json")
    assert first.status_code == second.status_code == 202
    assert first.json()["result"]["job_id"] == second.json()["result"]["job_id"]
    body["temp_ids"] = [result["items"][0]["temp_id"]]
    assert client.post(URL, body, format="json").status_code == 409


def test_batch_failure_rolls_back_rows_and_exact_counts(actors, monkeypatch):
    from model_hub.models.dataset_imports import DatasetImportJob
    from model_hub.services import dataset_imports

    a, _, client, _, _ = actors
    result = preview(client, a)
    response = commit(client, a, result)
    job_id = response.json()["result"]["job_id"]
    original = dataset_imports.write_rows

    def fail(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("failed after write")

    stored = Dataset.no_workspace_objects.filter(pk=a["dataset"].pk)
    long_ago = timezone.now() - timedelta(days=2)
    stored.update(updated_at=long_ago)
    monkeypatch.setattr(dataset_imports, "write_rows", fail)
    with pytest.raises(RuntimeError):
        dataset_imports.execute_import_job(job_id)
    job = DatasetImportJob.objects.get(pk=job_id)
    assert (job.state, job.done, job.total) == ("failed", 0, 2)
    assert not Row.no_workspace_objects.filter(dataset=a["dataset"]).exists()
    assert stored.get().updated_at == long_ago
    monkeypatch.setattr(dataset_imports, "write_rows", original)
    dataset_imports.execute_import_job(job_id)
    assert Row.no_workspace_objects.filter(dataset=a["dataset"]).count() == 2
    # The dataset list shows when the rows were added.
    assert stored.get().updated_at > long_ago + timedelta(days=1)


@pytest.fixture
def saved_source_config(actors):
    a, _, _, _, _ = actors
    clear_workspace_context()
    source = Dataset.no_workspace_objects.create(
        name="Import source", organization=a["org"], workspace=a["workspace"]
    )
    column = Column.no_workspace_objects.create(
        dataset=source,
        name="question",
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    row = Row.no_workspace_objects.create(dataset=source, order=0)
    Cell.no_workspace_objects.create(
        dataset=source, row=row, column=column, value="Copied?"
    )
    return {
        "op": "preview",
        "source": {"kind": "dataset", "dataset_id": str(source.id)},
        "target": {"dataset_id": str(a["dataset"].id)},
    }


@pytest.fixture
def saved_source_response(actors, saved_source_config):
    a, _, client, _, _ = actors
    response = client.post(
        source_url(a["dataset"]),
        {"name": "Saved questions", "import": saved_source_config},
        format="json",
    )
    assert response.status_code == 201, response.content
    return response


def test_saved_sources_crud_refresh_and_tenant_isolation(
    actors, saved_source_config, saved_source_response
):
    from model_hub.services.dataset_imports import execute_import_job

    a, b, client, other, _ = actors
    config = saved_source_config
    sid = saved_source_response.json()["result"]["id"]
    detail = source_url(a["dataset"], f"{sid}/")
    assert client.get(source_url(a["dataset"])).json()["result"]["total"] == 1
    for url in (source_url(a["dataset"]), detail):
        assert other.get(url).status_code in (404, 405)
    assert other.patch(detail, {"name": "Stolen"}, format="json").status_code == 404
    assert other.delete(detail).status_code == 404
    assert (
        other.post(
            detail + "refresh/", {"idempotency_key": str(uuid.uuid4())}, format="json"
        ).status_code
        == 404
    )
    assert (
        client.patch(detail, {"name": "Renamed"}, format="json").json()["result"][
            "name"
        ]
        == "Renamed"
    )
    key = str(uuid.uuid4())
    refresh = client.post(detail + "refresh/", {"idempotency_key": key}, format="json")
    assert refresh.status_code == 202, refresh.content
    job_id = refresh.json()["result"]["job_id"]
    execute_import_job(job_id)
    retry = client.post(detail + "refresh/", {"idempotency_key": key}, format="json")
    assert retry.json()["result"]["job_id"] == job_id
    assert list(
        Cell.no_workspace_objects.filter(dataset=a["dataset"]).values_list(
            "value", flat=True
        )
    ) == ["Copied?"]
    assert client.get(source_url(a["dataset"]), {"page_size": 101}).status_code == 400
    assert client.delete(detail).status_code == 200
    assert client.get(source_url(a["dataset"])).json()["result"]["total"] == 0
    config["source"]["dataset_id"] = str(b["dataset"].id)
    assert (
        client.post(
            source_url(a["dataset"]),
            {"name": "Foreign", "import": config},
            format="json",
        ).status_code
        == 404
    )


JOB_FIELDS = {"job_id", "state", "dataset_id", "done", "total", "result", "error"}
SOURCE_FIELDS = {"id", "name", "import", "window", "on_refresh", "paused"}


def assert_contract(response, status_code, serializer_class, result_fields):
    assert response.status_code == status_code, response.content
    view = response.renderer_context["view"]
    method = getattr(view, view.request.method.lower())
    assert method._swagger_auto_schema["responses"][status_code] is serializer_class
    body = response.json()
    assert body["status"] is True
    assert set(body["result"]) == result_fields
    serializer = serializer_class(data=body)
    assert serializer.is_valid(), serializer.errors
    # DRF ignores undeclared fields on input. Also check that no wire keys,
    # including those on nested list items, disappeared in serialization.
    assert serializer.data == body
    return body["result"]


def test_import_response_shapes(actors):
    a, _, client, _, _ = actors
    response = client.post(URL, payload(a, estimate_only=True), format="json")
    estimate = assert_contract(
        response,
        200,
        contracts.DatasetImportPreviewResponseSerializer,
        {"columns", "estimate", "supported_basis"},
    )
    assert estimate["estimate"] is None
    response = client.post(URL, payload(a), format="json")
    batch = assert_contract(
        response,
        200,
        contracts.DatasetImportPreviewResponseSerializer,
        {"columns", "preview_id", "items", "total", "summary"},
    )
    body = payload(
        a,
        op="commit",
        preview_id=batch["preview_id"],
        idempotency_key=str(uuid.uuid4()),
    )
    for _ in range(2):  # Initial commit and replay of the same request.
        job = assert_contract(
            client.post(URL, body, format="json"),
            202,
            contracts.DatasetImportJobResponseSerializer,
            JOB_FIELDS,
        )
        assert job["job_id"] == batch["preview_id"]
        assert job["result"] is None


def test_job_response_shape(actors):
    from model_hub.services.dataset_imports import execute_import_job

    a, _, client, _, _ = actors
    batch = preview(client, a)
    detail = f"{URL}jobs/{batch['preview_id']}/"
    initial = assert_contract(
        client.get(detail),
        200,
        contracts.DatasetImportJobResponseSerializer,
        JOB_FIELDS,
    )
    assert initial["result"] is initial["error"] is None
    assert commit(client, a, batch).status_code == 202
    execute_import_job(batch["preview_id"])
    finished = assert_contract(
        client.get(detail),
        200,
        contracts.DatasetImportJobResponseSerializer,
        JOB_FIELDS,
    )
    assert set(finished["result"]) == {"dataset_id", "rows_created", "added"}


def test_source_collection_response_shapes(actors, saved_source_response):
    a, _, client, _, _ = actors
    created = assert_contract(
        saved_source_response,
        201,
        contracts.DatasetImportSourceResponseSerializer,
        SOURCE_FIELDS,
    )
    page = assert_contract(
        client.get(source_url(a["dataset"])),
        200,
        contracts.DatasetImportSourceListResponseSerializer,
        {"sources", "total", "page", "page_size"},
    )
    assert page["sources"] == [created]


def test_source_detail_response_shapes(actors, saved_source_response):
    a, _, client, _, _ = actors
    detail = source_url(
        a["dataset"], f"{saved_source_response.json()['result']['id']}/"
    )
    updated = assert_contract(
        client.patch(detail, {"paused": True}, format="json"),
        200,
        contracts.DatasetImportSourceResponseSerializer,
        SOURCE_FIELDS,
    )
    assert updated["paused"] is True
    deleted = assert_contract(
        client.delete(detail),
        200,
        contracts.DatasetImportSourceDeleteResponseSerializer,
        {"deleted"},
    )
    assert deleted["deleted"] is True


def test_source_refresh_response_shape(actors, saved_source_response):
    from model_hub.services.dataset_imports import execute_import_job

    a, _, client, _, _ = actors
    source_id = saved_source_response.json()["result"]["id"]
    url = source_url(a["dataset"], f"{source_id}/refresh/")
    body = {"idempotency_key": str(uuid.uuid4())}
    job = assert_contract(
        client.post(url, body, format="json"),
        202,
        contracts.DatasetImportJobResponseSerializer,
        JOB_FIELDS,
    )
    execute_import_job(job["job_id"])
    replay = assert_contract(
        client.post(url, body, format="json"),
        202,
        contracts.DatasetImportJobResponseSerializer,
        JOB_FIELDS,
    )
    assert replay["job_id"] == job["job_id"]
    assert replay["state"] == "done"


def test_preview_limit_refuses_one_user_past_the_limit_only(actors, monkeypatch):
    from model_hub.models.dataset_imports import DatasetImportJob
    from model_hub.services import dataset_imports

    a, b, client, other, provider = actors
    # A small limit keeps the test fast; the window and refusal are the real ones.
    monkeypatch.setattr(dataset_imports, "PREVIEW_LIMIT", 3)
    for _ in range(3):
        preview(client, a)
    # Estimates store nothing and call no model, so they are never counted.
    estimate = client.post(URL, payload(a, estimate_only=True), format="json")
    assert estimate.status_code == 200, estimate.content

    refused = client.post(URL, payload(a), format="json")

    assert refused.status_code == 429, refused.content
    assert int(refused["Retry-After"]) >= 1
    body = refused.json()
    assert body["status"] is False
    assert "Try again in" in (body.get("message") or body.get("detail") or "")
    assert provider.call_count == 3
    assert DatasetImportJob.objects.filter(user=a["user"]).count() == 3
    # Another user's budget is separate.
    assert preview(other, b)["preview_id"]
    assert DatasetImportJob.objects.filter(user=b["user"]).count() == 1


def test_sweep_deletes_only_old_uncommitted_previews(actors):
    from datetime import timedelta

    from django.utils import timezone

    from model_hub.models.dataset_imports import DatasetImportJob
    from model_hub.services import dataset_imports

    a, _, _, _, _ = actors

    def job(state, age):
        created = DatasetImportJob.objects.create(
            dataset=a["dataset"],
            workspace=a["workspace"],
            user=a["user"],
            state=state,
            config={},
        )
        # created_at is auto_now_add, so age the row after it is written.
        DatasetImportJob.objects.filter(pk=created.pk).update(
            created_at=timezone.now() - age
        )
        return created.pk

    stale = job("preview", timedelta(hours=25))
    recent = job("preview", timedelta(hours=1))
    states = ("queued", "done", "failed")
    old_kept = [job(state, timedelta(days=3)) for state in states]

    assert dataset_imports.delete_stale_previews() == 1

    remaining = set(DatasetImportJob.objects.values_list("pk", flat=True))
    assert stale not in remaining
    assert {recent, *old_kept} <= remaining


def test_preview_sweep_runs_on_a_schedule():
    from model_hub.services import dataset_imports
    from tfc.temporal.schedules.model_hub import MODEL_HUB_SCHEDULES

    activity = dataset_imports.sweep_stale_import_previews
    schedules = [
        s for s in MODEL_HUB_SCHEDULES if s.activity_name == activity._activity_name
    ]
    assert len(schedules) == 1
    assert schedules[0].queue == "default"


def _sessions_body(project_id):
    # The body importBody() builds for a sessions count or check
    # (frontend/src/sections/common/AddData/mappingModel.js).
    return {
        "source": {
            "kind": "sessions",
            "project_id": project_id,
            "filters": [
                {"column": "Resolution", "operator": "equals", "value": "Fail"}
            ],
            "window": "7d",
        },
        "shape": "conversation",
        "mapping": [],
        "expected": "empty",
        "target": {},
        "op": "preview",
    }


def _traces_body(project_id):
    return {
        "source": {"kind": "traces", "project_id": project_id, "filters": []},
        "shape": "trace",
        "mapping": [],
        "expected": "empty",
        "target": {},
        "granularity": "per_trace",
        "include": {},
        "dedupe": "source_trace_id",
        "op": "preview",
    }


def _declared(actor, source, **extra):
    return {
        "op": "preview",
        "source": source,
        "target": {"dataset_id": str(actor["dataset"].id)},
        **extra,
    }


# Each case is refused at one layer: an unknown top-level key stops validation
# before nested fields are read, so nested refusals need their own body.
REFUSED_SHEET_BODIES = [
    # The sessions count the Add data sheet sent.
    (lambda a, p: {**_sessions_body(p), "count_only": True}, {"count_only": []}),
    # The traces count.
    (
        lambda a, p: {**_traces_body(p), "count_only": True},
        {"count_only": [], "include": []},
    ),
    # The pinned-sessions failure check.
    (lambda a, p: {**_sessions_body(p), "sample": 500}, {"sample": []}),
    # The same sessions body with nothing unknown at the top level.
    (
        lambda a, p: _sessions_body(p),
        # The window is declared now (TH-16381); sessions filters are not.
        {"source": ["filters"], "target": ["dataset_id"]},
    ),
    # A sessions source is declared now, but not past the Observe selection
    # cap of 200 ids.
    (
        lambda a, p: _declared(
            a, {"kind": "sessions", "project_id": p, "session_ids": ["s"] * 201}
        ),
        {"source": ["session_ids"]},
    ),
    # A mismatched dedupe mode (session dedupe on a traces source).
    (
        lambda a, p: _declared(
            a, {"kind": "traces", "project_id": p}, dedupe="source_session_id"
        ),
        {"dedupe": []},
    ),
]


@pytest.mark.parametrize("build,refused", REFUSED_SHEET_BODIES)
def test_add_data_count_bodies_are_refused_by_the_imports_route(actors, build, refused):
    # Pins why the sheet reads its counts from the Observe source preview:
    # this route declares no count, no filters and no sample.
    from model_hub.models.dataset_imports import DatasetImportJob

    a, _, client, _, provider = actors
    response = client.post(URL, build(a, str(uuid.uuid4())), format="json")
    assert response.status_code == 400, response.content
    details = response.json()["details"]
    assert set(refused) <= set(details), details
    for key, names in refused.items():
        for name in names:
            assert any(name in message for message in details[key]), details
    provider.assert_not_called()
    assert DatasetImportJob.objects.count() == 0


def test_estimate_has_no_count_for_the_sheet_to_read(actors):
    # estimate_only is the declared preview-without-rows flag, but it carries
    # no count, so it cannot replace count_only.
    a, _, client, _, _ = actors
    response = client.post(URL, payload(a, estimate_only=True), format="json")
    assert response.status_code == 200
    result = response.json()["result"]
    assert "total" not in result
    assert result["estimate"] is None


@pytest.mark.parametrize(
    "body",
    [
        {"source_kind": "sessions", "failures_only": True},
        {"source_kind": "sessions", "failures_only": False},
        {"source_kind": "traces", "failures_only": False},
        {
            "source_kind": "sessions",
            "failures_only": True,
            "session_ids": ["session-a", "session-b"],
        },
    ],
)
def test_add_data_count_bodies_fit_the_source_preview(body):
    from tracer.services.dataset_sources import DatasetSourcePreviewSerializer

    request = {"project": str(uuid.uuid4()), **body}
    serializer = DatasetSourcePreviewSerializer(data=request)
    assert serializer.is_valid(), serializer.errors
    assert set(request) <= set(serializer.fields)
    assert serializer.validated_data["failures_only"] is body["failures_only"]


def test_source_refresh_takes_from_the_same_preview_limit(
    actors, saved_source_response, monkeypatch
):
    from model_hub.models.dataset_imports import DatasetImportJob
    from model_hub.services import dataset_imports

    a, _, client, _, _ = actors
    # A small limit keeps the test fast; the window and refusal are the real ones.
    monkeypatch.setattr(dataset_imports, "PREVIEW_LIMIT", 3)
    source_id = saved_source_response.json()["result"]["id"]
    url = source_url(a["dataset"], f"{source_id}/refresh/")
    preview(client, a)
    first_key = str(uuid.uuid4())
    first = client.post(url, {"idempotency_key": first_key}, format="json")
    assert first.status_code == 202, first.content
    second = client.post(url, {"idempotency_key": str(uuid.uuid4())}, format="json")
    assert second.status_code == 202, second.content

    refused = client.post(url, {"idempotency_key": str(uuid.uuid4())}, format="json")

    assert refused.status_code == 429, refused.content
    assert int(refused["Retry-After"]) >= 1
    body = refused.json()
    assert body["status"] is False
    assert "Try again in" in (body.get("message") or body.get("detail") or "")
    # The refused refresh stored no preview or job.
    assert DatasetImportJob.objects.filter(user=a["user"]).count() == 3
    # Import previews and refreshes share one budget and one refusal shape.
    import_refused = client.post(URL, payload(a), format="json")
    assert import_refused.status_code == 429, import_refused.content
    assert set(import_refused.json()) == set(body)
    # A same-key retry starts no new preview, so it is not refused.
    retry = client.post(url, {"idempotency_key": first_key}, format="json")
    assert retry.status_code == 202, retry.content
    assert retry.json()["result"]["job_id"] == first.json()["result"]["job_id"]


def test_preview_routes_declare_the_preview_limit_refusal():
    from model_hub.serializers.contracts import ModelHubErrorResponseSerializer
    from model_hub.views.dataset_imports import (
        DatasetImportSourceRefreshView,
        DatasetImportsView,
    )

    for view in (DatasetImportsView, DatasetImportSourceRefreshView):
        responses = view.post._swagger_auto_schema["responses"]
        assert responses.get(429) is ModelHubErrorResponseSerializer, view.__name__
