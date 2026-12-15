"""Archive takes a case out of future runs at once, with no draft change, and keeps its identity; the next
Save leaves it out. Restore brings a still-saved case back at once, or a saved-out one back as a draft."""

import json
from unittest.mock import patch

import pytest
from django.test import override_settings

from simulate.models import HostedHarnessScenario
from simulate.services.harness_versioning import drafts
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.test_harness_amend_archive import NAMES, _key
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.tests.test_harness_versioning_drafts import _draft
from simulate.tests.test_harness_versioning_drafts import (  # noqa: F401 - fixture
    versioning_on as versioning_on,
)
from simulate.tests.test_harness_versioning_record import _save_drafts
from simulate.tests.test_harness_versioning_rollback import _amend_drop, _built

pytestmark = pytest.mark.django_db
BASE = "/simulate/api/harness-environments"


def _archive(client, environment, key, reason="retired route"):
    return client.post(
        f"{BASE}/{environment.id}/scenarios/{key}/archive/",
        {"reason": reason},
        format="json",
    )


def _restore(client, environment, key):
    return client.post(
        f"{BASE}/{environment.id}/scenarios/{key}/restore/", {}, format="json"
    )


def _save(environment, user, key="save", *, reviewed=None):
    """Save, as `_amend_drop` does: a Scenarios-tab edit is left for its first run to certify."""
    versions = "simulate.services.harness_versioning.versions"
    with (
        override_settings(HARNESS_BUNDLE_CERTIFY_ENABLED=True),
        patch(f"{versions}._default_runtime", return_value=object()),
        patch(f"{versions}._cached_sealed", return_value=(None, "")),
    ):
        if reviewed is None:
            return _save_drafts(environment, user=user, key=key)
        suite = reviewed["drafts"]["suite"]
        request = drafts.SaveRequest(
            suite["parent_id"], suite["revision"], reviewed["review_digest"]
        )
        return drafts.save_drafts(
            environment, {"suite": request}, idempotency_key=key, user=user
        )


def _draft_keys(environment):
    rows = drafts.draft_rows(environment)
    return [one.scenario_key for one in rows or []]


def _draft_with_a_new_case(environment, user):
    """A suite draft that adds one case, so a Save has something to save."""
    files = drafts.edit_sides(environment)["suite"]
    suite = drafts.suite_documents(files)
    drafts.write_suite_edit(
        environment,
        [*suite, {**suite[0], "name": "brand_new", "scenario_key": "brand-new"}],
        user=user,
        restored_files=_copied_folder(files, suite[0], "brand_new"),
    )


def _saved_keys(environment):
    from simulate.models import HarnessSuiteMember

    environment.refresh_from_db()
    return set(
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=environment.suite_version_id
        ).values_list("scenario_key", flat=True)
    )


def test_archive_once_and_twice_is_refused(user, workspace, storage, auth_client):
    environment = _built(user, workspace, "ar-once")
    key = _key(NAMES[1])

    first = _archive(auth_client, environment, key)
    second = _archive(auth_client, environment, key)

    assert first.status_code == 200, first.content
    assert first.json()["lifecycle"]["state"] == "archived"
    row = HostedHarnessScenario.no_workspace_objects.get(
        job=environment, scenario_key=key
    )
    assert row.archive_reason == "retired route" and row.archived_content
    assert (second.status_code, second.json()["error"]) == (409, "scenario_archived")


def test_archive_leaves_no_draft_change(user, workspace, storage, auth_client):
    from simulate.services.harness_scenario_lifecycle import (
        runnable,
        scenario_lifecycle,
    )

    environment = _built(user, workspace, "ar-no-draft")
    key = _key(NAMES[1])

    response = _archive(auth_client, environment, key)

    assert response.status_code == 200, response.content
    assert _draft(environment) is None
    assert not drafts.draft_rows(environment)
    environment.refresh_from_db()
    view = scenario_lifecycle(
        environment,
        suite_version=environment.suite_version,
        environment_version=environment.environment_version,
        keys=[key],
    )[key]
    # Selection holds an archived case back at once: it is still in the saved suite, archived.
    assert view["state"] == "archived" and runnable(view) is False


def test_save_drops_an_archived_member(user, workspace, storage, auth_client):
    environment = _built(user, workspace, "ar-save-drops")
    key = _key(NAMES[1])
    _archive(auth_client, environment, key)
    assert key in _saved_keys(environment)
    _draft_with_a_new_case(environment, user)

    _save(environment, user)

    saved = _saved_keys(environment)
    assert key not in saved and "brand-new" in saved


def test_reviewed_save_without_validate_drops_archived_member(
    user, workspace, storage, auth_client
):
    from simulate.services.harness_versioning import review

    environment = _built(user, workspace, "ar-reviewed-save")
    key = _key(NAMES[1])
    archived = _archive(auth_client, environment, key)
    assert archived.status_code == 200, archived.content
    _draft_with_a_new_case(environment, user)
    assert key in _draft_keys(environment)

    before = review.draft_review(environment)
    reviewed = review.record_decisions(
        environment,
        [{"remaining": True, "decision": "accepted"}],
        expected_revisions={"suite": before["drafts"]["suite"]["revision"]},
        user=user,
    )
    with patch.object(drafts, "validation_available", return_value=False):
        with pytest.raises(HostedHarnessError) as stale:
            _save(environment, user, key="stale", reviewed=before)
        assert (stale.value.status_code, stale.value.code) == (409, "review_stale")
        _save(environment, user, reviewed=reviewed)

    saved = _saved_keys(environment)
    assert key not in saved and "brand-new" in saved
    changes = environment.suite_version.documents["review_changes"]
    assert changes == review.review_changes(reviewed, "suite")
    assert any(
        one["id"] == "scenario:brand_new" and one["decision"] == "accepted"
        for one in changes
    )


def test_validate_builds_the_suite_without_an_archived_case(
    user, workspace, storage, auth_client
):
    """Saving after Validate saves the candidates Validate built, so they leave an archived case out as a plain Save
    does; the draft itself is not written."""
    from simulate.services.harness_versioning import candidates, review
    from simulate.services.harness_versioning.draft_pieces import piece_files

    environment = _built(user, workspace, "ar-validate-drops")
    key = _key(NAMES[1])
    _archive(auth_client, environment, key)
    _draft_with_a_new_case(environment, user)
    environment.refresh_from_db()

    built = candidates.create_candidates(
        environment,
        drafts.open_drafts(environment),
        review.draft_review(environment),
        user=user,
    )

    validated = {
        one["scenario_key"]
        for one in drafts.suite_documents(
            piece_files(environment, "suite", built["suite"])
        )
    }
    assert key not in validated and "brand-new" in validated
    assert key in _draft_keys(environment)


def test_restore_of_a_live_member_reads_its_lifecycle(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "ar-restore-live")
    key = _key(NAMES[1])
    _archive(auth_client, environment, key)

    restored = _restore(auth_client, environment, key)

    assert restored.status_code == 200, restored.content
    assert restored.json()["live"] is True
    assert restored.json()["lifecycle"]["reason"] != "in_draft"
    assert restored.json()["lifecycle"]["state"] != "archived"
    assert _draft(environment) is None


def test_restore_puts_the_same_key_back_in_draft(user, workspace, storage, auth_client):
    environment = _built(user, workspace, "ar-restore")
    key = _key(NAMES[1])
    _archive(auth_client, environment, key)
    _draft_with_a_new_case(environment, user)
    _save(environment, user)

    restored = _restore(auth_client, environment, key)

    assert restored.status_code == 200, restored.content
    assert restored.json()["lifecycle"]["reason"] == "in_draft"
    assert key in _draft_keys(environment)
    assert (
        HostedHarnessScenario.no_workspace_objects.get(
            job=environment, scenario_key=key
        ).archived_at
        is None
    )


def test_restore_keeps_setup_files_changed_before_archive(
    user, workspace, storage, auth_client
):
    """Restoring after a Save uses the exact folder present when the case was archived."""
    from simulate.services.harness_versioning import archives
    from simulate.services.harness_versioning.versions import record_authoring
    from simulate.tests import test_harness_versioning_record as record_tests
    from simulate.tests.test_harness_versioning_rollback import _rows

    environment = record_tests._environment(user, workspace, "ar-restore-folder")
    name = NAMES[1]
    key = _key(name)
    folder = f"scenarios/{name}/"
    setup = folder + "setup.py"
    tree = archives.read_archive(
        record_tests._authoring(**{setup: "def setup(world):\n    return 1\n"})
    )
    record_authoring(environment, archives.pack_archive(tree), origin="authoring")
    environment.refresh_from_db()
    _rows(environment)

    doc = folder + "scenario.json"
    instruction = "use the updated fixture"
    tree[doc] = json.dumps(
        {**json.loads(tree[doc]), "instruction": instruction}
    ).encode()
    tree[setup] = b"def setup(world):\n    return 2\n"
    del tree[folder + "ready.py"]
    drafts.record_draft(
        environment, archives.pack_archive(tree), origin="chat", user=user
    )
    archived = _archive(auth_client, environment, key)
    assert archived.status_code == 200, archived.content
    _save(environment, user)
    assert key not in _saved_keys(environment)

    restored = _restore(auth_client, environment, key)

    assert restored.status_code == 200, restored.content
    files = drafts.edit_sides(environment)["suite"]
    assert json.loads(files[doc])["instruction"] == instruction
    assert files[setup] == tree[setup]
    assert folder + "ready.py" not in files


def test_a_new_scenario_with_an_archived_key_is_refused(
    user, workspace, storage, auth_client
):
    from simulate.services.harness_versioning.versions import _refuse_retired_keys

    environment = _built(user, workspace, "ar-key")
    key = _key(NAMES[1])
    _archive(auth_client, environment, key)
    _draft_with_a_new_case(environment, user)
    _save(environment, user)

    with pytest.raises(HostedHarnessError) as refused:
        _refuse_retired_keys(environment, [{"scenario_key": key, "name": "again"}])

    assert (refused.value.code, refused.value.status_code) == (
        "scenario_key_archived",
        422,
    )


def test_a_concurrent_suite_edit_is_draft_changed(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "ar-race")
    key = _key(NAMES[1])
    _archive(auth_client, environment, key)
    _draft_with_a_new_case(environment, user)
    _save(environment, user)
    refused = HostedHarnessError("draft_changed", "edited elsewhere", status_code=409)

    with patch.object(drafts, "write_suite_edit", side_effect=refused):
        response = _restore(auth_client, environment, key)

    assert (response.status_code, response.json()["error"]) == (409, "draft_changed")
    assert (
        HostedHarnessScenario.no_workspace_objects.get(
            job=environment, scenario_key=key
        ).archived_at
        is not None
    )


def test_restore_not_archived_409(user, workspace, storage, auth_client):
    environment = _built(user, workspace, "ar-not")
    response = _restore(auth_client, environment, _key(NAMES[0]))
    assert (response.status_code, response.json()["error"]) == (
        409,
        "scenario_not_archived",
    )


def _copied_folder(files, document, name):
    """The first scenario's folder copied under ``name``, its scenario.json renamed."""
    source = next(
        path.split("/")[1]
        for path, body in files.items()
        if path.startswith("scenarios/")
        and path.endswith("/scenario.json")
        and json.loads(body).get("name") == document["name"]
    )
    copied = {}
    for path, body in files.items():
        if path.startswith(f"scenarios/{source}/"):
            target = f"scenarios/{name}/" + path.split("/", 2)[2]
            if target.endswith("/scenario.json"):
                body = json.dumps(
                    {**json.loads(body), "name": name, "scenario_key": "brand-new"}
                ).encode()
            copied[target] = body
    return copied


def test_archive_unsaved_added_row_409(user, workspace, storage, auth_client):
    environment = _built(user, workspace, "ar-unsaved")
    files = drafts.edit_sides(environment)["suite"]
    suite = drafts.suite_documents(files)
    drafts.write_suite_edit(
        environment,
        [*suite, {**suite[0], "name": "brand_new", "scenario_key": "brand-new"}],
        user=user,
        restored_files=_copied_folder(files, suite[0], "brand_new"),
    )
    assert _draft(environment) is not None

    response = _archive(auth_client, environment, "brand-new")

    assert (response.status_code, response.json()["error"]) == (409, "scenario_unsaved")


def test_prune_keeps_archived_rows(user, workspace, storage, auth_client):
    from simulate.services.harness_versioning.versions import record_authoring
    from simulate.tests import test_harness_versioning_record as record_tests
    from simulate.tests.test_harness_versioning_rollback import _rows

    # Three scenarios, so one archived and one dropped still leave a suite.
    environment = record_tests._environment(user, workspace, "ar-prune")
    record_authoring(environment, record_tests._authoring(NAMES), origin="authoring")
    environment.refresh_from_db()
    _rows(environment)
    archived, dropped = _key(NAMES[1]), _key(NAMES[2])
    _archive(auth_client, environment, archived)
    # The drop's own Save makes both changes live.
    _amend_drop(auth_client, environment, NAMES[2])

    rows = {
        row.scenario_key: row
        for row in HostedHarnessScenario.all_objects.filter(job=environment)
    }
    assert rows[archived].deleted is False and rows[archived].archived_at is not None
    assert rows[dropped].deleted is True


def _bulk_archive(client, environment, keys, reason="bulk retired"):
    return client.post(
        f"{BASE}/{environment.id}/scenarios/archive/",
        {"scenario_keys": keys, "reason": reason},
        format="json",
    )


def test_bulk_archive_archives_multiple_keys_and_reports_skipped(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "ar-bulk-mix")
    first, second = _key(NAMES[0]), _key(NAMES[1])
    _archive(auth_client, environment, second, reason="already done")
    _draft_with_a_new_case(environment, user)

    response = _bulk_archive(
        auth_client,
        environment,
        [first, second, "brand-new", "missing-key"],
        reason="retired batch",
    )

    assert response.status_code == 200, response.content
    body = response.json()
    assert [one["scenario_key"] for one in body["archived"]] == [first]
    assert body["archived"][0]["lifecycle"]["state"] == "archived"
    assert {(one["scenario_key"], one["code"]) for one in body["skipped"]} == {
        (second, "scenario_archived"),
        ("brand-new", "scenario_unsaved"),
        ("missing-key", "scenario_not_found"),
    }
    row = HostedHarnessScenario.no_workspace_objects.get(
        job=environment, scenario_key=first
    )
    assert row.archive_reason == "retired batch" and row.archived_at is not None


def test_bulk_archive_validates_bounds_and_versioning_and_viewer_role(
    organization, user, workspace, storage, auth_client, settings
):
    from accounts.tests.test_rbac_regressions import _viewer_client

    environment = _built(user, workspace, "ar-bulk-guards")

    empty = _bulk_archive(auth_client, environment, [])
    assert empty.status_code == 400

    too_many = _bulk_archive(auth_client, environment, [f"k-{i}" for i in range(51)])
    assert too_many.status_code == 400

    viewer = _viewer_client(organization, workspace)
    denied = _bulk_archive(viewer, environment, [_key(NAMES[0])])
    assert denied.status_code == 403
    assert denied.json()["code"] == "viewer_read_only"
    assert denied.json()["action"] == "archive scenarios"

    settings.HARNESS_VERSIONING_ENABLED = False
    disabled = _bulk_archive(auth_client, environment, [_key(NAMES[0])])
    assert (disabled.status_code, disabled.json()["error"]) == (
        404,
        "versioning_disabled",
    )


def test_archive_discards_prepacked_snapshot_when_suite_changes_before_lock(
    user, workspace, storage, auth_client
):
    from simulate.services.harness_versioning import versions

    environment = _built(user, workspace, "ar-stale-prepack")
    key = _key(NAMES[0])
    real_lock = versions.lock_environment
    mutated = {"done": False}

    def mutate_then_lock(env):
        if not mutated["done"]:
            mutated["done"] = True
            files = drafts.edit_sides(env)["suite"]
            suite = drafts.suite_documents(files)
            updated = [
                {**doc, "tests": "edited-during-upload"}
                if doc.get("name") == NAMES[0]
                else doc
                for doc in suite
            ]
            drafts.write_suite_edit(env, updated, user=user)
        return real_lock(env)

    with patch.object(versions, "lock_environment", side_effect=mutate_then_lock):
        response = _archive(auth_client, environment, key, reason="concurrent edit")

    assert response.status_code == 200, response.content
    row = HostedHarnessScenario.no_workspace_objects.get(
        job=environment, scenario_key=key
    )
    assert isinstance(row.archived_content, list)
    assert row.archived_content[0]["tests"] == "edited-during-upload"


def test_bulk_archive_reports_duplicate_token_and_echoes_caller_key(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "ar-bulk-token-dup")
    first = _key(NAMES[0])
    alias = (
        first.upper().replace("_", "-")
        if "_" in first
        else first.upper().replace("-", "_")
    )
    assert alias != first

    response = _bulk_archive(auth_client, environment, [first, alias], reason="dedup")

    assert response.status_code == 200, response.content
    body = response.json()
    assert [one["scenario_key"] for one in body["archived"]] == [first]
    assert [(one["scenario_key"], one["code"]) for one in body["skipped"]] == [
        (alias, "scenario_archived")
    ]

    again = _bulk_archive(auth_client, environment, [alias], reason="again")
    assert again.status_code == 200, again.content
    assert again.json()["archived"] == []
    assert [(one["scenario_key"], one["code"]) for one in again.json()["skipped"]] == [
        (alias, "scenario_archived")
    ]
