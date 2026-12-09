"""Native runs pin a reference to each evaluator version, not its definition."""

import hashlib
import json

import pytest

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.evals_metric import EvalTemplateVersion
from model_hub.models.experiments import ExperimentRun
from model_hub.services import eval_version_definition as shared
from model_hub.services import eval_version_impact, native_run_binding
from model_hub.tests.eval_version_rewrite import allow_content_rewrites
from model_hub.tests.test_eval_version_impact import impact as impact  # noqa: F401
from model_hub.tests.test_eval_version_impact import read, result
from model_hub.tests.test_native_run_binding import add_native_eval, bind
from model_hub.tests.test_native_run_binding import native_world as native_world  # noqa: F401

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]

REASON = "definition_changed_since_run"
VALUE_FIELDS = ("criteria", "prompt_messages", "config_snapshot", "model")


def expected_sha(version):
    payload = {field: getattr(version, field) for field in shared.DEFINITION_FIELDS}
    return hashlib.sha256(
        json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    ).hexdigest()


def test_native_pin_carries_a_reference_and_no_definition_values(native_world):
    metric, version = add_native_eval(native_world)
    version.criteria = "RUBRIC-TEXT-NOT-FOR-THE-PIN"
    version.model = "judge-model-not-for-the-pin"
    version.prompt_messages = [{"role": "system", "content": "PROMPT-NOT-FOR-PIN"}]
    version.config_snapshot = {"external": {"higher_is_better": True}, "k": "SETTING"}
    with allow_content_rewrites():
        version.save()
    pin = bind(native_world).evaluator_versions[0]
    assert pin["evaluator_version_id"] == str(version.pk)
    assert pin["definition_sha256"] == expected_sha(version)
    for field in VALUE_FIELDS:
        assert field not in pin
    text = json.dumps(pin)
    for leaked in ("RUBRIC-TEXT", "judge-model-not", "PROMPT-NOT-FOR", "SETTING"):
        assert leaked not in text


def test_pin_and_impact_view_share_one_field_list_and_one_canonicaliser():
    assert eval_version_impact.DEFINITION_FIELDS is shared.DEFINITION_FIELDS
    assert native_run_binding.definition_sha256 is shared.definition_sha256
    assert eval_version_impact.definition_sha256 is shared.definition_sha256


def reference_pin(world, version):
    pin = {
        key: value for key, value in world.pin.items() if key not in set(VALUE_FIELDS)
    }
    pin["binding_config"] = {"sha256": "a" * 64}
    pin["evaluator_version_id"] = str(version.id)
    pin["definition_sha256"] = expected_sha(version)
    ExperimentRun.no_workspace_objects.filter(pk=world.run.pk).update(
        evaluator_versions=[pin]
    )
    return pin


def test_matching_hash_gives_the_full_diff(auth_client, impact):  # noqa: F811
    w = impact
    reference_pin(w, w.old)
    with allow_content_rewrites():
        EvalTemplateVersion._base_manager.filter(pk=w.target.pk).update(
            criteria="A different rubric", model="judge-b"
        )
    body = result(read(auth_client, w))
    assert body["definition_complete"] is True
    assert "definition_reason" not in body
    assert {c["field"]: (c["from"], c["to"]) for c in body["changes"]} == {
        "instructions": ("Saved rubric", "A different rubric"),
        "judge_model": ("judge-a", "judge-b"),
        "threshold": ("0.5", "0.75"),
    }


def mismatch_body(auth_client, w):
    body = result(read(auth_client, w))
    assert body["definition_complete"] is False
    assert body["definition_reason"] == REASON
    assert body["preview_complete"] is False
    assert body["would_flip"] == []
    assert body["uncomputed_cells"] == 4
    assert w.old.id.hex not in json.dumps(body).replace("-", "")
    assert expected_sha(w.old) not in json.dumps(body)
    return body


def test_in_place_edit_is_changed_since_run(auth_client, impact):  # noqa: F811
    w = impact
    reference_pin(w, w.old)
    with allow_content_rewrites():
        EvalTemplateVersion._base_manager.filter(pk=w.old.pk).update(criteria="Edited")
    body = mismatch_body(auth_client, w)
    assert body["changes"] == [
        {"field": "threshold", "label": "Pass bar", "from": "0.5", "to": "0.75"}
    ]


def test_deleted_version_answers_like_an_edit(auth_client, impact):  # noqa: F811
    w = impact
    reference_pin(w, w.old)
    with allow_content_rewrites():
        EvalTemplateVersion._base_manager.filter(pk=w.old.pk).update(criteria="Edited")
    edited = mismatch_body(auth_client, w)
    with allow_content_rewrites():
        EvalTemplateVersion._base_manager.filter(pk=w.old.pk).update(
            criteria="Saved rubric", deleted=True
        )
    assert mismatch_body(auth_client, w) == edited


@pytest.mark.parametrize("scope", ["organization", "workspace"])
def test_unreadable_version_gives_no_diff_and_no_hash_signal(
    auth_client,
    impact,  # noqa: F811
    organization,
    user,
    scope,
):
    """A version outside the caller's scope is refused by the existing evaluator
    scope gate before any hash is compared, so there is no diff and no signal."""
    w = impact
    reference_pin(w, w.old)
    org = (
        Organization.objects.create(name="Other")
        if scope == "organization"
        else organization
    )
    ws = Workspace.no_workspace_objects.create(
        organization=org, name="Other", is_active=True, created_by=user
    )
    with allow_content_rewrites():
        EvalTemplateVersion._base_manager.filter(pk=w.old.pk).update(
            organization=org, workspace=ws
        )
    response = read(auth_client, w)
    assert response.status_code == 404
    assert expected_sha(w.old) not in response.content.decode()
    assert "changes" not in str(response.json()["result"])
    assert "definition_complete" not in response.content.decode()


def test_referenced_lookup_is_scoped_to_the_caller_tenant(impact, organization, user):  # noqa: F811
    """The resolver itself (behind the gate) treats an out-of-scope version
    exactly like an edited one."""
    w = impact
    pin = reference_pin(w, w.old)
    ws = Workspace.no_workspace_objects.create(
        organization=organization, name="Other", is_active=True, created_by=user
    )
    resolve = eval_version_impact._referenced_definition
    edited = {**pin, "definition_sha256": "0" * 64}
    assert resolve(edited, w.template, organization, w.template.workspace) is None
    assert resolve(pin, w.template, organization, w.template.workspace) is not None
    assert resolve(pin, w.template, organization, ws) is None
