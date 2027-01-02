import json
import uuid
from pathlib import Path

import pytest
from django.db.models import Q
from rest_framework import status as http_status

from accounts.models.workspace import Workspace
from model_hub.models.prompt_label import LabelTypeChoices, PromptLabel
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from tfc.utils.api_errors import ApiErrorCode


def _repo_root():
    return Path(__file__).resolve().parents[3]


def _swagger():
    with (_repo_root() / "api_contracts" / "openapi" / "swagger.json").open() as f:
        return json.load(f)


def _operation(path, method):
    return _swagger()["paths"][path][method.lower()]


def _response_ref(operation, status_code="200"):
    return operation["responses"][status_code]["schema"]["$ref"].rsplit("/", 1)[-1]


def test_prompt_label_error_responses_use_typed_contracts():
    assert (
        _response_ref(_operation("/model-hub/prompt-labels/", "GET"), "400")
        == "ModelHubTextErrorResponse"
    )
    assert (
        _response_ref(
            _operation("/model-hub/prompt-labels/create-system-labels/", "POST"),
            "500",
        )
        == "ModelHubTextErrorResponse"
    )
    assert (
        _response_ref(
            _operation(
                "/model-hub/prompt-labels/{template_id}/{label_id}/assign-label-by-id/",
                "POST",
            ),
            "404",
        )
        == "ModelHubTextErrorResponse"
    )


@pytest.mark.django_db
def test_create_system_prompt_labels_endpoint_is_idempotent(auth_client):
    response = auth_client.post("/model-hub/prompt-labels/create-system-labels/")

    assert response.status_code == http_status.HTTP_200_OK
    result = response.json()["result"]
    assert set(result) == {"created", "count"}


@pytest.mark.django_db
def test_prompt_label_validation_errors_use_general_envelope(auth_client):
    response = auth_client.get("/model-hub/prompt-labels/get-by-name/")

    assert response.status_code == http_status.HTTP_400_BAD_REQUEST
    data = response.json()
    assert data["status"] is False
    assert data["result"] == "'name' is required"


@pytest.mark.django_db
def test_get_by_name_requires_version_or_label_with_stable_code(
    auth_client, organization, workspace, user
):
    template = PromptTemplate.objects.create(
        name="Prompt Label Missing Selector",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    PromptVersion.objects.create(
        original_template=template,
        template_version="v1",
        is_default=True,
    )

    response = auth_client.get(
        "/model-hub/prompt-labels/get-by-name/",
        {"name": template.name},
    )

    assert response.status_code == http_status.HTTP_400_BAD_REQUEST
    data = response.json()
    assert data["status"] is False
    assert data["code"] == ApiErrorCode.PROMPT_VERSION_OR_LABEL_REQUIRED.value
    assert data["result"] == "Provide either 'version' or 'label'"
    assert data["message"] == "Provide either 'version' or 'label'"


def _label_rows(response):
    payload = response.json()
    if isinstance(payload, list):
        return payload
    if isinstance(payload.get("results"), list):
        return payload["results"]
    if isinstance(payload.get("result"), list):
        return payload["result"]
    return []


def _result(response):
    payload = response.json()
    return payload.get("result", payload)


@pytest.mark.django_db
def test_prompt_label_crud_persists_workspace_and_scopes_custom_labels(
    auth_client, organization, workspace, user
):
    other_workspace = Workspace.objects.create(
        name="Prompt Label Other Workspace",
        organization=organization,
        created_by=user,
    )
    other_label = PromptLabel.no_workspace_objects.create(
        name="Other workspace label",
        type=LabelTypeChoices.CUSTOM.value,
        organization=organization,
        workspace=other_workspace,
    )

    create_response = auth_client.post(
        "/model-hub/prompt-labels/",
        {
            "name": "Journey label",
            "type": LabelTypeChoices.CUSTOM.value,
            "metadata": {"color": "blue"},
        },
        format="json",
    )

    assert create_response.status_code == http_status.HTTP_201_CREATED
    label_id = create_response.json()["id"]
    created_label = PromptLabel.no_workspace_objects.get(id=label_id)
    assert created_label.organization == organization
    assert created_label.workspace == workspace
    assert created_label.type == LabelTypeChoices.CUSTOM.value

    list_response = auth_client.get("/model-hub/prompt-labels/")
    assert list_response.status_code == http_status.HTTP_200_OK
    listed_ids = {row["id"] for row in _label_rows(list_response)}
    assert label_id in listed_ids
    assert str(other_label.id) not in listed_ids

    detail_response = auth_client.get(f"/model-hub/prompt-labels/{label_id}/")
    assert detail_response.status_code == http_status.HTTP_200_OK
    assert detail_response.json()["name"] == "Journey label"

    other_detail_response = auth_client.get(
        f"/model-hub/prompt-labels/{other_label.id}/"
    )
    assert other_detail_response.status_code == http_status.HTTP_404_NOT_FOUND

    patch_response = auth_client.patch(
        f"/model-hub/prompt-labels/{label_id}/",
        {"name": "Journey label patched"},
        format="json",
    )
    assert patch_response.status_code == http_status.HTTP_200_OK
    created_label.refresh_from_db()
    assert created_label.name == "Journey label patched"
    assert created_label.workspace == workspace

    put_response = auth_client.put(
        f"/model-hub/prompt-labels/{label_id}/",
        {
            "name": "Journey label replaced",
            "type": LabelTypeChoices.CUSTOM.value,
            "metadata": {"color": "green"},
        },
        format="json",
    )
    assert put_response.status_code == http_status.HTTP_200_OK
    created_label.refresh_from_db()
    assert created_label.name == "Journey label replaced"
    assert created_label.workspace == workspace
    assert created_label.metadata == {"color": "green"}

    system_response = auth_client.post("/model-hub/prompt-labels/create-system-labels/")
    assert system_response.status_code == http_status.HTTP_200_OK

    duplicate_system_response = auth_client.post(
        "/model-hub/prompt-labels/",
        {"name": "Production", "type": LabelTypeChoices.CUSTOM.value},
        format="json",
    )
    assert duplicate_system_response.status_code == http_status.HTTP_400_BAD_REQUEST

    delete_response = auth_client.delete(f"/model-hub/prompt-labels/{label_id}/")
    assert delete_response.status_code == http_status.HTTP_204_NO_CONTENT
    created_label.refresh_from_db()
    assert created_label.deleted is True
    assert created_label.deleted_at is not None


@pytest.mark.django_db
def test_prompt_label_assignment_default_and_lookup_lifecycle(
    auth_client, organization, workspace, user
):
    template = PromptTemplate.objects.create(
        name="Prompt Label Lifecycle",
        description="Prompt label lifecycle coverage",
        organization=organization,
        workspace=workspace,
        created_by=user,
        variable_names=["customer"],
    )
    version_one = PromptVersion.objects.create(
        original_template=template,
        template_version="v1",
        prompt_config_snapshot={"messages": [{"role": "user", "content": "v1"}]},
        variable_names={"customer": ["Ada"]},
        output=[],
        is_default=True,
    )
    version_two = PromptVersion.objects.create(
        original_template=template,
        template_version="v2",
        prompt_config_snapshot={"messages": [{"role": "user", "content": "v2"}]},
        variable_names={"customer": ["Grace"]},
        output=[],
        is_default=False,
    )
    other_template = PromptTemplate.objects.create(
        name="Prompt Label Other Template",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    other_version = PromptVersion.objects.create(
        original_template=other_template,
        template_version="v2",
        is_default=False,
    )

    system_response = auth_client.post("/model-hub/prompt-labels/create-system-labels/")
    assert system_response.status_code == http_status.HTTP_200_OK
    production_label = PromptLabel.no_workspace_objects.get(
        name="Production",
        organization__isnull=True,
        type=LabelTypeChoices.SYSTEM.value,
    )

    custom_response = auth_client.post(
        "/model-hub/prompt-labels/",
        {
            "name": "Lifecycle label",
            "type": LabelTypeChoices.CUSTOM.value,
            "metadata": {"kind": "lifecycle"},
        },
        format="json",
    )
    assert custom_response.status_code == http_status.HTTP_201_CREATED
    custom_label_id = custom_response.json()["id"]

    assign_multiple_response = auth_client.post(
        "/model-hub/prompt-labels/assign-multiple-labels/",
        {
            "template_version_id": str(version_one.id),
            "label_ids": [custom_label_id, str(production_label.id)],
        },
        format="json",
    )
    assert assign_multiple_response.status_code == http_status.HTTP_200_OK
    version_one.refresh_from_db()
    assert set(version_one.labels.values_list("name", flat=True)) == {
        "Lifecycle label",
        "Production",
    }

    template_labels_response = auth_client.get(
        "/model-hub/prompt-labels/template-labels/",
        {"template_id": str(template.id)},
    )
    assert template_labels_response.status_code == http_status.HTTP_200_OK
    template_label_rows = _result(template_labels_response)
    assert any(
        row["version"] == "v1"
        and "Lifecycle label" in row["labels"]
        and "Production" in row["labels"]
        for row in template_label_rows
    )

    by_label_response = auth_client.get(
        "/model-hub/prompt-labels/get-by-name/",
        {"name": template.name, "label": "Lifecycle label"},
    )
    assert by_label_response.status_code == http_status.HTTP_200_OK
    assert _result(by_label_response)["version"] == "v1"

    by_version_response = auth_client.get(
        "/model-hub/prompt-labels/get-by-name/",
        {"name": template.name, "version": "v2"},
    )
    assert by_version_response.status_code == http_status.HTTP_200_OK
    assert _result(by_version_response)["version"] == "v2"

    assign_by_id_response = auth_client.post(
        f"/model-hub/prompt-labels/{template.id}/{custom_label_id}/assign-label-by-id/",
        {"version": "v2"},
        format="json",
    )
    assert assign_by_id_response.status_code == http_status.HTTP_200_OK
    assign_by_id_result = _result(assign_by_id_response)
    assert assign_by_id_result["version"] == "v2"
    assert assign_by_id_result["moved_from_versions"] == ["v1"]
    version_one.refresh_from_db()
    version_two.refresh_from_db()
    assert not version_one.labels.filter(id=custom_label_id).exists()
    assert version_two.labels.filter(id=custom_label_id).exists()

    set_default_response = auth_client.post(
        "/model-hub/prompt-labels/set-default/",
        {"template_name": template.name, "version": "v2"},
        format="json",
    )
    assert set_default_response.status_code == http_status.HTTP_200_OK
    version_one.refresh_from_db()
    version_two.refresh_from_db()
    other_version.refresh_from_db()
    assert version_one.is_default is False
    assert version_two.is_default is True
    assert other_version.is_default is False

    remove_response = auth_client.post(
        "/model-hub/prompt-labels/remove/",
        {"label_id": custom_label_id, "version_id": str(version_two.id)},
        format="json",
    )
    assert remove_response.status_code == http_status.HTTP_200_OK
    assert not version_two.labels.filter(id=custom_label_id).exists()


def _version_label_ids(version):
    return set(
        PromptVersion.labels.through.objects.filter(
            promptversion_id=version.id
        ).values_list("promptlabel_id", flat=True)
    )


@pytest.mark.django_db
def test_assign_multiple_labels_rejects_version_from_other_workspace(
    auth_client, organization, workspace, user
):
    system_response = auth_client.post("/model-hub/prompt-labels/create-system-labels/")
    assert system_response.status_code == http_status.HTTP_200_OK
    production_label = PromptLabel.no_workspace_objects.get(
        name="Production",
        organization__isnull=True,
        type=LabelTypeChoices.SYSTEM.value,
    )

    other_workspace = Workspace.objects.create(
        name="Prompt Label Assign Other Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    other_template = PromptTemplate.no_workspace_objects.create(
        name="Prompt Label Assign Other Template",
        organization=organization,
        workspace=other_workspace,
        created_by=user,
    )
    other_v1 = PromptVersion.no_workspace_objects.create(
        original_template=other_template,
        template_version="v1",
        is_default=True,
    )
    other_v2 = PromptVersion.no_workspace_objects.create(
        original_template=other_template,
        template_version="v2",
        is_default=False,
    )
    other_v1.labels.add(production_label)

    hidden_response = auth_client.post(
        "/model-hub/prompt-labels/assign-multiple-labels/",
        {
            "template_version_id": str(other_v2.id),
            "label_ids": [str(production_label.id)],
        },
        format="json",
    )

    assert hidden_response.status_code == http_status.HTTP_400_BAD_REQUEST
    assert "Template version does not exist" in str(hidden_response.json()["result"])
    assert _version_label_ids(other_v1) == {production_label.id}
    assert _version_label_ids(other_v2) == set()

    own_template = PromptTemplate.no_workspace_objects.create(
        name="Prompt Label Assign Own Template",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    own_v1 = PromptVersion.no_workspace_objects.create(
        original_template=own_template,
        template_version="v1",
        is_default=True,
    )
    own_v2 = PromptVersion.no_workspace_objects.create(
        original_template=own_template,
        template_version="v2",
        is_default=False,
    )
    own_v1.labels.add(production_label)

    own_response = auth_client.post(
        "/model-hub/prompt-labels/assign-multiple-labels/",
        {
            "template_version_id": str(own_v2.id),
            "label_ids": [str(production_label.id)],
        },
        format="json",
    )

    assert own_response.status_code == http_status.HTTP_200_OK
    assert _result(own_response) == {
        "message": "Labels assigned successfully",
        "moved_from_versions": {"Production": ["v1"]},
    }
    assert _version_label_ids(own_v1) == set()
    assert _version_label_ids(own_v2) == {production_label.id}
    assert _version_label_ids(other_v1) == {production_label.id}


def test_workspace_filter_matches_request_workspace_filter(monkeypatch):
    from types import SimpleNamespace

    from accounts.models import Organization
    from model_hub.utils.workspace_scope import (
        request_workspace_filter,
        workspace_filter,
    )

    monkeypatch.setattr(
        "model_hub.utils.workspace_scope.workspace_read_allowed",
        lambda *_args, **_kwargs: True,
    )

    # Unsaved model instances: hashable, so Q equality can compare them.
    organization_id = uuid.uuid4()
    organization = Organization(id=organization_id)
    default_workspace = Workspace(
        id=uuid.uuid4(), organization_id=organization_id, is_default=True
    )
    other_workspace = Workspace(
        id=uuid.uuid4(), organization_id=organization_id, is_default=False
    )

    for candidate in (default_workspace, other_workspace):
        for field_name in ("workspace", "original_template__workspace"):
            assert workspace_filter(
                candidate, field_name=field_name
            ) == request_workspace_filter(
                SimpleNamespace(organization=organization, workspace=candidate),
                field_name=field_name,
            )

    assert workspace_filter(other_workspace) == Q(workspace=other_workspace)
    assert workspace_filter(None) == Q()


def _template_with_two_versions(organization, workspace, user, name):
    template = PromptTemplate.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    first = PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version="v1",
        is_default=True,
    )
    second = PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version="v2",
        is_default=False,
    )
    label = PromptLabel.no_workspace_objects.create(
        name=f"{name} Label",
        organization=organization,
        workspace=workspace,
        type=LabelTypeChoices.CUSTOM.value,
    )
    return template, first, second, label


def _label_version_ids(label):
    return set(
        PromptVersion.labels.through.objects.filter(
            promptlabel_id=label.id
        ).values_list("promptversion_id", flat=True)
    )


@pytest.mark.django_db
def test_assign_labels_locks_parent_template_before_version(
    organization, workspace, user
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from model_hub.services.prompt_label import assign_labels_to_version

    _, _, second, label = _template_with_two_versions(
        organization, workspace, user, "Prompt Label Lock Order"
    )

    with CaptureQueriesContext(connection) as captured:
        assign_labels_to_version(str(second.id), [str(label.id)], user, workspace)

    locking = [
        query["sql"]
        for query in captured.captured_queries
        if "FOR UPDATE" in query["sql"] or "FOR NO KEY UPDATE" in query["sql"]
    ]
    assert len(locking) >= 3, locking
    assert 'FROM "model_hub_prompttemplate"' in locking[0]
    assert 'FOR NO KEY UPDATE OF "model_hub_prompttemplate"' in locking[0]
    assert 'FROM "model_hub_promptversion"' in locking[1]
    assert 'FOR NO KEY UPDATE OF "model_hub_promptversion"' in locking[1]
    assert 'FROM "model_hub_promptlabelhead"' in locking[-1]
    assert "FOR UPDATE" in locking[-1]
    assert _label_version_ids(label) == {second.id}


@pytest.mark.django_db(transaction=True)
def test_concurrent_label_assignments_keep_label_on_one_version(
    organization, workspace, user
):
    """Two assignments of one label to sibling versions must not both stick.

    The first call pauses after writing its label row, inside its transaction,
    until the second call is either waiting on a lock or has finished. Without
    a shared lock on the parent template, the second call commits next to the
    first one and the label ends up on both versions.
    """
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import close_old_connections, connection

    from model_hub.services.prompt_label import assign_labels_to_version

    _, first, second, label = _template_with_two_versions(
        organization, workspace, user, "Prompt Label Concurrent Assign"
    )
    first_written = Event()
    second_done = Event()
    second_pid = []

    def second_waiting_on_lock():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = %s AND NOT granted)",
                [second_pid[0]],
            )
            return cursor.fetchone()[0]

    def pause_after_label_write(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if (
            not first_written.is_set()
            and 'INSERT INTO "model_hub_promptversion_labels"' in sql
        ):
            first_written.set()
            deadline = time.monotonic() + 10
            while not second_done.is_set():
                if second_pid and second_waiting_on_lock():
                    break
                assert time.monotonic() < deadline, (
                    "Second assignment neither waited nor finished"
                )
                time.sleep(0.05)
        return result

    def run_first():
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '8s'")
            with connection.execute_wrapper(pause_after_label_write):
                assign_labels_to_version(
                    str(first.id), [str(label.id)], user, workspace
                )
        finally:
            connection.close()

    def run_second():
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '8s'")
                cursor.execute("SELECT pg_backend_pid()")
                second_pid.append(cursor.fetchone()[0])
            assert first_written.wait(10), "First assignment did not write its label"
            try:
                assign_labels_to_version(
                    str(second.id), [str(label.id)], user, workspace
                )
            finally:
                second_done.set()
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_call = pool.submit(run_first)
        second_call = pool.submit(run_second)
        first_call.result(timeout=30)
        second_call.result(timeout=30)

    assert first_written.is_set() and second_done.is_set()
    assert _label_version_ids(label) == {second.id}


@pytest.mark.django_db
def test_get_by_name_ignores_deleted_label_after_same_name_recreate(
    auth_client, organization, workspace, user
):
    template, version_one, version_two, _ = _template_with_two_versions(
        organization, workspace, user, "Prompt Label Deleted Lookup"
    )
    keep_label = PromptLabel.no_workspace_objects.create(
        name="Unrelated active label",
        organization=organization,
        workspace=workspace,
        type=LabelTypeChoices.CUSTOM.value,
    )
    version_two.labels.add(keep_label)

    create_response = auth_client.post(
        "/model-hub/prompt-labels/",
        {"name": "canary", "type": LabelTypeChoices.CUSTOM.value},
        format="json",
    )
    assert create_response.status_code == http_status.HTTP_201_CREATED
    old_label_id = create_response.json()["id"]
    assign_response = auth_client.post(
        f"/model-hub/prompt-labels/{template.id}/{old_label_id}/assign-label-by-id/",
        {"version": "v2"},
        format="json",
    )
    assert assign_response.status_code == http_status.HTTP_200_OK

    lookup = {"name": template.name, "label": "canary"}
    live_response = auth_client.get("/model-hub/prompt-labels/get-by-name/", lookup)
    assert live_response.status_code == http_status.HTTP_200_OK
    assert _result(live_response)["version"] == "v2"

    delete_response = auth_client.delete(f"/model-hub/prompt-labels/{old_label_id}/")
    assert delete_response.status_code == http_status.HTTP_204_NO_CONTENT

    # The soft-deleted label keeps its version link but must no longer resolve,
    # even though v2 still carries another active label.
    deleted_response = auth_client.get("/model-hub/prompt-labels/get-by-name/", lookup)
    assert deleted_response.status_code == http_status.HTTP_400_BAD_REQUEST
    assert "No version found for label" in deleted_response.json()["result"]

    # Recreate the same name; until it is assigned nothing resolves.
    recreate_response = auth_client.post(
        "/model-hub/prompt-labels/",
        {"name": "canary", "type": LabelTypeChoices.CUSTOM.value},
        format="json",
    )
    assert recreate_response.status_code == http_status.HTTP_201_CREATED
    new_label_id = recreate_response.json()["id"]
    assert new_label_id != old_label_id
    unassigned_response = auth_client.get(
        "/model-hub/prompt-labels/get-by-name/", lookup
    )
    assert unassigned_response.status_code == http_status.HTTP_400_BAD_REQUEST

    # Assign the new label to the older v1: lookup follows only the new label,
    # not the stale link on the newer v2.
    reassign_response = auth_client.post(
        f"/model-hub/prompt-labels/{template.id}/{new_label_id}/assign-label-by-id/",
        {"version": "v1"},
        format="json",
    )
    assert reassign_response.status_code == http_status.HTTP_200_OK
    new_response = auth_client.get("/model-hub/prompt-labels/get-by-name/", lookup)
    assert new_response.status_code == http_status.HTTP_200_OK
    new_result = _result(new_response)
    assert new_result["version"] == "v1"
    assert {row["name"] for row in new_result["labels"]} == {"canary"}

    template_labels_response = auth_client.get(
        "/model-hub/prompt-labels/template-labels/",
        {"template_id": str(template.id)},
    )
    assert template_labels_response.status_code == http_status.HTTP_200_OK
    assert any(
        row["version"] == "v1" and "canary" in row["labels"]
        for row in _result(template_labels_response)
    )


@pytest.mark.django_db
@pytest.mark.parametrize("route", ["set_default", "commit"])
def test_template_default_writers_lock_template_first(
    route, auth_client, organization, workspace, user
):
    """The prompt-template default writers take the same template lock as the
    label endpoints, so every default change serialises in one lock order."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    template, (_, version_two, version_three) = _three_version_template(
        organization, workspace, user, f"Prompt Template {route} Lock"
    )

    for target in (version_two, version_three):
        body = {"version_name": target.template_version}
        if route == "commit":
            body.update(
                {"message": "make default", "is_draft": False, "set_default": True}
            )
        with CaptureQueriesContext(connection) as captured:
            response = auth_client.post(
                f"/model-hub/prompt-templates/{template.id}/{route}/",
                body,
                format="json",
            )
        assert response.status_code == http_status.HTTP_200_OK, response.content
        _assert_template_lock_first(
            captured.captured_queries, 'UPDATE "model_hub_promptversion" SET'
        )
        defaults = list(
            PromptVersion.no_workspace_objects.filter(
                original_template=template, is_default=True
            ).values_list("id", flat=True)
        )
        assert defaults == [target.id]


def _three_version_template(organization, workspace, user, name):
    template = PromptTemplate.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    versions = [
        PromptVersion.no_workspace_objects.create(
            original_template=template,
            template_version=f"v{number}",
            is_default=number == 1,
        )
        for number in (1, 2, 3)
    ]
    return template, versions


def _production_label(auth_client):
    response = auth_client.post("/model-hub/prompt-labels/create-system-labels/")
    assert response.status_code == http_status.HTTP_200_OK
    return PromptLabel.no_workspace_objects.get(
        name="Production",
        organization__isnull=True,
        type=LabelTypeChoices.SYSTEM.value,
    )


def _run_overlapping_assignments(first_call, second_call):
    """Run two label writes so the second starts while the first is mid-write.

    The first call pauses right after it inserts its label row, inside its
    transaction, until the second is waiting on a lock or has finished. Without
    a shared lock on the parent template the second commits next to the first.
    """
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import close_old_connections, connection

    first_written = Event()
    second_done = Event()
    second_pid = []

    def second_waiting_on_lock():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = %s AND NOT granted)",
                [second_pid[0]],
            )
            return cursor.fetchone()[0]

    def pause_after_label_write(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if (
            not first_written.is_set()
            and 'INSERT INTO "model_hub_promptversion_labels"' in sql
        ):
            first_written.set()
            deadline = time.monotonic() + 10
            while not second_done.is_set():
                if second_pid and second_waiting_on_lock():
                    break
                assert time.monotonic() < deadline, (
                    "Second assignment neither waited nor finished"
                )
                time.sleep(0.05)
        return result

    def run_first():
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '8s'")
            with connection.execute_wrapper(pause_after_label_write):
                first_call()
        finally:
            connection.close()

    def run_second():
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '8s'")
                cursor.execute("SELECT pg_backend_pid()")
                second_pid.append(cursor.fetchone()[0])
            assert first_written.wait(10), "First assignment did not write its label"
            try:
                second_call()
            finally:
                second_done.set()
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_future = pool.submit(run_first)
        second_future = pool.submit(run_second)
        first_future.result(timeout=30)
        second_future.result(timeout=30)

    assert first_written.is_set() and second_done.is_set()


@pytest.mark.django_db(transaction=True)
def test_concurrent_assign_label_by_id_keeps_label_on_one_version(
    auth_client, organization, workspace, user
):
    template, (_, version_two, version_three) = _three_version_template(
        organization, workspace, user, "Prompt Label Concurrent Single Assign"
    )
    label = PromptLabel.no_workspace_objects.create(
        name="Concurrent single label",
        organization=organization,
        workspace=workspace,
        type=LabelTypeChoices.CUSTOM.value,
    )
    version_three.labels.add(label)
    url = f"/model-hub/prompt-labels/{template.id}/{label.id}/assign-label-by-id/"
    statuses = []

    def assign(version):
        def call():
            response = auth_client.post(url, {"version": version}, format="json")
            statuses.append(response.status_code)

        return call

    _run_overlapping_assignments(assign("v1"), assign("v2"))

    assert statuses == [http_status.HTTP_200_OK] * 2
    # The second call ran after the first one committed, so v2 holds the label.
    assert _label_version_ids(label) == {version_two.id}
    lookup = auth_client.get(
        "/model-hub/prompt-labels/get-by-name/",
        {"name": template.name, "label": label.name},
    )
    assert lookup.status_code == http_status.HTTP_200_OK
    assert _result(lookup)["version"] == "v2"


@pytest.mark.django_db(transaction=True)
def test_concurrent_single_and_bulk_assign_keep_label_on_one_version(
    auth_client, organization, workspace, user
):
    from model_hub.services.prompt_label import assign_labels_to_version

    template, (_, version_two, _) = _three_version_template(
        organization, workspace, user, "Prompt Label Concurrent Mixed Assign"
    )
    label = PromptLabel.no_workspace_objects.create(
        name="Concurrent mixed label",
        organization=organization,
        workspace=workspace,
        type=LabelTypeChoices.CUSTOM.value,
    )
    url = f"/model-hub/prompt-labels/{template.id}/{label.id}/assign-label-by-id/"
    statuses = []

    def single_assign():
        response = auth_client.post(url, {"version": "v1"}, format="json")
        statuses.append(response.status_code)

    def bulk_assign():
        assign_labels_to_version(str(version_two.id), [str(label.id)], user, workspace)

    _run_overlapping_assignments(single_assign, bulk_assign)

    assert statuses == [http_status.HTTP_200_OK]
    assert _label_version_ids(label) == {version_two.id}


def _assert_template_lock_first(queries, write_marker):
    """The parent template row is locked before the first matching write."""
    lock_index = next(
        (
            index
            for index, query in enumerate(queries)
            if 'FOR UPDATE OF "model_hub_prompttemplate"' in query["sql"]
        ),
        None,
    )
    assert lock_index is not None, [query["sql"] for query in queries]
    write_index = next(
        index for index, query in enumerate(queries) if write_marker in query["sql"]
    )
    assert lock_index < write_index


@pytest.mark.django_db
def test_assign_label_by_id_keeps_label_on_one_version_and_locks_template(
    auth_client, organization, workspace, user
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    template, (version_one, version_two, version_three) = _three_version_template(
        organization, workspace, user, "Prompt Label Single Assign Lock"
    )
    production = _production_label(auth_client)
    url = f"/model-hub/prompt-labels/{template.id}/{production.id}/assign-label-by-id/"

    # Production starts on no version, then moves v2 -> v3 -> v1.
    for target in ("v2", "v3", "v1"):
        with CaptureQueriesContext(connection) as captured:
            response = auth_client.post(url, {"version": target}, format="json")
        assert response.status_code == http_status.HTTP_200_OK
        _assert_template_lock_first(
            captured.captured_queries, 'INSERT INTO "model_hub_promptversion_labels"'
        )
        labelled = PromptVersion.labels.through.objects.filter(
            promptlabel_id=production.id,
            promptversion__original_template=template,
        ).values_list("promptversion__template_version", flat=True)
        assert list(labelled) == [target]

    lookup = auth_client.get(
        "/model-hub/prompt-labels/get-by-name/",
        {"name": template.name, "label": "Production"},
    )
    assert lookup.status_code == http_status.HTTP_200_OK
    assert _result(lookup)["version"] == "v1"


@pytest.mark.django_db
def test_remove_label_locks_template_before_detaching(
    auth_client, organization, workspace, user
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    template, (_, version_two, _) = _three_version_template(
        organization, workspace, user, "Prompt Label Remove Lock"
    )
    production = _production_label(auth_client)
    version_two.labels.add(production)

    with CaptureQueriesContext(connection) as captured:
        response = auth_client.post(
            "/model-hub/prompt-labels/remove/",
            {"label_id": str(production.id), "version_id": str(version_two.id)},
            format="json",
        )
    assert response.status_code == http_status.HTTP_200_OK
    _assert_template_lock_first(
        captured.captured_queries, 'DELETE FROM "model_hub_promptversion_labels"'
    )
    assert not version_two.labels.filter(id=production.id).exists()


@pytest.mark.django_db
def test_set_default_twice_leaves_one_default_and_locks_template(
    auth_client, organization, workspace, user
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    template, (version_one, version_two, version_three) = _three_version_template(
        organization, workspace, user, "Prompt Label Set Default Lock"
    )

    for target in (version_two, version_three):
        with CaptureQueriesContext(connection) as captured:
            response = auth_client.post(
                "/model-hub/prompt-labels/set-default/",
                {"template_name": template.name, "version": target.template_version},
                format="json",
            )
        assert response.status_code == http_status.HTTP_200_OK
        _assert_template_lock_first(
            captured.captured_queries, 'UPDATE "model_hub_promptversion" SET'
        )
        defaults = list(
            PromptVersion.no_workspace_objects.filter(
                original_template=template, is_default=True
            ).values_list("id", flat=True)
        )
        assert defaults == [target.id]


@pytest.mark.django_db
def test_request_checks_keep_the_error_texts_of_the_web_calls(
    auth_client, organization, workspace, user
):
    """The declared serializers now check these bodies before the view runs."""
    template, _ = _three_version_template(
        organization, workspace, user, "Prompt Template Error Texts"
    )
    response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/set_default/", {}, format="json"
    )
    assert response.status_code == http_status.HTTP_400_BAD_REQUEST
    assert response.json()["result"] == (
        "{'version': [ErrorDetail(string='Send either version_name or version_id.', "
        "code='invalid')]}"
    )

    response = auth_client.post(
        "/tracer/dataset/add_to_existing_dataset/", {}, format="json"
    )
    assert response.status_code == http_status.HTTP_400_BAD_REQUEST
    assert response.json()["result"] == (
        "Error adding to existing dataset {'dataset_id': "
        "[ErrorDetail(string='This field is required.', code='required')]}"
    )
