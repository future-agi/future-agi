import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from model_hub.management.commands.backfill_eval_usage_version import (
    _ensure_default_version,
)
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.services.eval_template_as_of import (
    COMPOSITE,
    SAVE_ADDED_MODEL_KEY,
    counts_as_differing,
    differing_graded_fields,
    save_row_as_first_version,
)

pytestmark = pytest.mark.django_db

CREATE_V2_URL = "/model-hub/eval-templates/create-v2/"


def _update_url(template_id):
    return f"/model-hub/eval-templates/{template_id}/update/"


def _versions_create_url(template_id):
    return f"/model-hub/eval-templates/{template_id}/versions/create/"


def _restore_url(template_id, version_id):
    return f"/model-hub/eval-templates/{template_id}/versions/{version_id}/restore/"


def _valid_payload(**overrides):
    payload = {
        "name": "my-test-eval",
        "eval_type": "llm",
        "instructions": "Evaluate if {{response}} matches {{expected}}.",
        "model": "turing_large",
        "output_type": "pass_fail",
        "pass_threshold": 0.5,
        "description": "A test eval",
        "tags": ["test"],
        "check_internet": False,
    }
    payload.update(overrides)
    return payload


def _live_versions(template_id):
    return EvalTemplateVersion.objects.filter(
        eval_template_id=template_id, deleted=False
    )


def _newest_live_version(template_id):
    return _live_versions(template_id).order_by("-version_number").first()


@pytest.mark.parametrize(
    ("name_suffix", "overrides"),
    [
        ("default", {}),
        (
            "deterministic",
            {
                "output_type": "deterministic",
                "choice_scores": {"yes": 1.0, "no": 0.0, "maybe": 0.5},
                "pass_threshold": 0.6,
            },
        ),
        ("agent", {"eval_type": "agent"}),
    ],
)
def test_p1_create_v2_gives_the_row_back(auth_client, name_suffix, overrides):
    before_count = 0
    payload = _valid_payload(name=f"p1-create-v2-{name_suffix}", **overrides)
    resp = auth_client.post(CREATE_V2_URL, payload, format="json")
    assert resp.status_code == 200, resp.data

    template_id = resp.data["result"]["id"]
    assert _live_versions(template_id).count() == before_count + 1
    new_version = _newest_live_version(template_id)
    assert new_version is not None

    fresh_row = EvalTemplate.all_objects.get(id=template_id)
    if name_suffix == "deterministic":
        assert fresh_row.choices
        assert new_version.choices == fresh_row.choices
    assert differing_graded_fields(fresh_row, new_version) == []


def test_p2_first_publish_gives_the_row_back(auth_client):
    create_resp = auth_client.post(
        CREATE_V2_URL,
        _valid_payload(name="p2-first-publish-eval", is_draft=True),
        format="json",
    )
    assert create_resp.status_code == 200, create_resp.data
    template_id = create_resp.data["result"]["id"]

    before_count = _live_versions(template_id).count()
    assert before_count == 0

    publish_resp = auth_client.put(
        _update_url(template_id),
        {"publish": True},
        format="json",
    )
    assert publish_resp.status_code == 200, publish_resp.data

    assert _live_versions(template_id).count() == before_count + 1
    new_version = _newest_live_version(template_id)
    assert new_version is not None

    fresh_row = EvalTemplate.all_objects.get(id=template_id)
    assert differing_graded_fields(fresh_row, new_version) == []


@pytest.mark.parametrize(
    (
        "row_config",
        "body",
        "expected_criteria",
        "expected_model",
    ),
    [
        (
            {"output": "Pass/Fail"},
            {},
            "Check {{response}}",
            "turing_large",
        ),
        (
            {"output": "Pass/Fail"},
            {"criteria": "New instructions {{var}}", "model": "turing_flash"},
            "New instructions {{var}}",
            "turing_flash",
        ),
        (
            {"output": "Pass/Fail", "model": "turing_large"},
            {},
            "Check {{response}}",
            "turing_large",
        ),
    ],
)
def test_p3_save_gives_the_row_back(
    auth_client,
    organization,
    workspace,
    row_config,
    body,
    expected_criteria,
    expected_model,
):
    template = EvalTemplate.no_workspace_objects.create(
        name="p3-save-eval",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config=dict(row_config),
        eval_tags=["llm"],
        criteria="Check {{response}}",
        model="turing_large",
        visible_ui=True,
    )
    before_count = _live_versions(template.id).count()
    assert before_count == 0

    resp = auth_client.post(_versions_create_url(template.id), body, format="json")
    assert resp.status_code == 200, resp.data

    assert _live_versions(template.id).count() == before_count + 1
    new_version = _newest_live_version(template.id)
    assert new_version is not None

    fresh_row = EvalTemplate.all_objects.get(id=template.id)
    diffs = differing_graded_fields(fresh_row, new_version)
    assert diffs == []
    assert counts_as_differing(diffs) is False
    assert fresh_row.criteria == expected_criteria
    assert fresh_row.model == expected_model
    assert fresh_row.config["model"] == expected_model
    assert new_version.criteria == expected_criteria
    assert new_version.model == expected_model


def test_differing_graded_fields_still_names_save_added_model_key(
    organization, workspace, user
):
    template = EvalTemplate.no_workspace_objects.create(
        name="p3-legacy-save-model-key",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "Pass/Fail"},
        eval_tags=["llm"],
        criteria="Check {{response}}",
        model="turing_large",
        visible_ui=True,
    )
    version = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot={"output": "Pass/Fail", "model": "turing_large"},
        criteria="Check {{response}}",
        model="turing_large",
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=True,
    )
    diffs = differing_graded_fields(template, version)
    assert diffs == [SAVE_ADDED_MODEL_KEY]
    assert counts_as_differing(diffs) is False


def test_p4_restore_gives_the_row_back(auth_client, organization, workspace, user):
    template = EvalTemplate.no_workspace_objects.create(
        name="p4-restore-eval",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "choices"},
        eval_tags=["llm"],
        criteria="Pick {{response}}",
        model="turing_large",
        choices=["A", "B"],
        multi_choice=False,
        visible_ui=True,
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot=template.config,
        criteria=template.criteria,
        model=template.model,
        user=user,
        organization=organization,
        workspace=workspace,
    )

    template.choices = ["C"]
    template.multi_choice = True
    template.save()
    EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot=template.config,
        criteria=template.criteria,
        model=template.model,
        user=user,
        organization=organization,
        workspace=workspace,
    )

    before_count = _live_versions(template.id).count()
    assert before_count == 2

    resp = auth_client.post(_restore_url(template.id, v1.id), {}, format="json")
    assert resp.status_code == 200, resp.data

    assert _live_versions(template.id).count() == before_count + 1
    new_version = _newest_live_version(template.id)
    assert new_version is not None

    fresh_row = EvalTemplate.all_objects.get(id=template.id)
    assert fresh_row.choices == ["A", "B"]
    assert fresh_row.multi_choice is False
    assert differing_graded_fields(fresh_row, new_version) == []


def test_p7_custom_eval_create_gives_the_row_back(auth_client):
    before_count = 0
    data = {
        "name": "p7-custom-eval",
        "description": "A new custom evaluation",
        "template_type": "Futureagi",
        "output_type": "Pass/Fail",
        "required_keys": ["response"],
        "criteria": "Check {{response}} quality",
        "tags": ["custom", "test"],
    }
    resp = auth_client.post("/model-hub/create_custom_evals/", data, format="json")
    assert resp.status_code == 200, resp.data

    response_data = resp.json()
    result = response_data.get("result") or response_data.get("data")
    template_id = result["eval_template_id"]

    assert _live_versions(template_id).count() == before_count + 1
    new_version = _newest_live_version(template_id)
    assert new_version is not None

    fresh_row = EvalTemplate.all_objects.get(id=template_id)
    assert differing_graded_fields(fresh_row, new_version) == []


def test_p8_eval_template_create_gives_the_row_back(auth_client, organization):
    before_count = 0
    data = {
        "name": "p8-new-template",
        "owner": OwnerChoices.USER.value,
        "config": {
            "required_keys": ["response"],
            "eval_type_id": "OutputEvaluator",
        },
        "eval_tags": ["test"],
    }
    resp = auth_client.post("/model-hub/eval-template/create/", data, format="json")
    assert resp.status_code == 200, resp.data

    fresh_row = EvalTemplate.all_objects.get(
        name="p8-new-template", organization=organization
    )
    assert _live_versions(fresh_row.id).count() == before_count + 1
    new_version = _newest_live_version(fresh_row.id)
    assert new_version is not None

    assert differing_graded_fields(fresh_row, new_version) == []


def test_p10_the_backfill_gives_the_row_back(organization, workspace):
    template = EvalTemplate.no_workspace_objects.create(
        name="p10-backfill-eval",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "choices", "eval_type_id": "CustomPromptEvaluator"},
        criteria="Judge {{response}}",
        model="turing_large",
        choices=["Yes", "No"],
        choice_scores={"Yes": 1.0, "No": 0.0},
        multi_choice=True,
        pass_threshold=0.6,
        output_type_normalized="deterministic",
        eval_tags=["llm"],
        visible_ui=True,
    )
    before_count = _live_versions(template.id).count()
    assert before_count == 0

    _ensure_default_version(template)

    assert _live_versions(template.id).count() == before_count + 1
    new_version = _newest_live_version(template.id)
    assert new_version is not None

    fresh_row = EvalTemplate.all_objects.get(id=template.id)
    assert differing_graded_fields(fresh_row, new_version) == []


def test_saving_the_row_as_first_version_gives_the_row_back(
    organization, workspace, user
):
    template = EvalTemplate.no_workspace_objects.create(
        name="first-version-helper-eval",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={
            "output": "choices",
            "eval_type_id": "CustomPromptEvaluator",
            "messages": [{"role": "system", "content": "Grade fairly."}],
        },
        criteria="Judge {{response}}",
        model="turing_large",
        choices=["Yes", "No"],
        choice_scores={"Yes": 1.0, "No": 0.0},
        multi_choice=True,
        pass_threshold=0.7,
        output_type_normalized="deterministic",
        eval_tags=["llm"],
        visible_ui=True,
    )
    before_count = _live_versions(template.id).count()
    assert before_count == 0

    created = save_row_as_first_version(template, user=user)

    assert _live_versions(template.id).count() == before_count + 1
    new_version = _newest_live_version(template.id)
    assert new_version is not None
    assert new_version.id == created.id
    assert new_version.is_default is True

    fresh_row = EvalTemplate.all_objects.get(id=template.id)
    assert differing_graded_fields(fresh_row, new_version) == []

    # Calling again on a template that already has a live version raises and saves nothing.
    with pytest.raises(ValueError):
        save_row_as_first_version(template, user=user)
    assert _live_versions(template.id).count() == 1

    # Calling on a composite raises the exact message and saves nothing.
    composite = EvalTemplate.no_workspace_objects.create(
        name="first-version-composite",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        template_type=COMPOSITE,
        config={},
        visible_ui=True,
    )
    with pytest.raises(ValueError, match="a composite's first version is not its row"):
        save_row_as_first_version(composite, user=user)
    assert _live_versions(composite.id).count() == 0


def test_save_row_as_first_version_locks_template_before_checking_exists(
    organization, workspace, user
):
    template = EvalTemplate.no_workspace_objects.create(
        name="first-version-lock-order-eval",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "Pass/Fail"},
        criteria="Check {{response}}",
        model="turing_large",
        visible_ui=True,
    )

    with CaptureQueriesContext(connection) as first_ctx:
        created = save_row_as_first_version(template, user=user)

    first_sql = [q["sql"].upper() for q in first_ctx.captured_queries]
    lock_idx = next(
        (i for i, sql in enumerate(first_sql) if "FOR UPDATE" in sql),
        None,
    )
    exists_idx = next(
        (
            i
            for i, sql in enumerate(first_sql)
            if "MODEL_HUB_EVAL_TEMPLATE_VERSION" in sql and sql.startswith("SELECT")
        ),
        None,
    )
    assert lock_idx is not None
    assert exists_idx is not None
    assert lock_idx < exists_idx

    # Mutating template.config in memory must not mutate the stored snapshot.
    template.config["mutated"] = True
    assert "mutated" not in created.config_snapshot

    # Duplicate call also locks the template row before raising ValueError.
    with CaptureQueriesContext(connection) as second_ctx:
        with pytest.raises(ValueError, match="already has a live version"):
            save_row_as_first_version(template, user=user)

    second_sql = [q["sql"].upper() for q in second_ctx.captured_queries]
    second_lock_idx = next(
        (i for i, sql in enumerate(second_sql) if "FOR UPDATE" in sql),
        None,
    )
    second_exists_idx = next(
        (
            i
            for i, sql in enumerate(second_sql)
            if "MODEL_HUB_EVAL_TEMPLATE_VERSION" in sql and sql.startswith("SELECT")
        ),
        None,
    )
    assert second_lock_idx is not None
    assert second_exists_idx is not None
    assert second_lock_idx < second_exists_idx
    assert _live_versions(template.id).count() == 1
