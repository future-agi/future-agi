"""Draft overlay for must_pass and negative_controls on versioned environments."""

from __future__ import annotations

import pytest
from django.core.cache import cache
from django.utils import timezone

from simulate.models import HarnessSuiteValidation
from simulate.services.harness_provider import _with_lifecycle
from simulate.services.harness_versioning import drafts
from simulate.services.harness_versioning.versions import record_authoring
from simulate.tests import test_harness_versioning_record as record_tests
from simulate.tests.test_harness_amend_archive import NAMES, _key
from simulate.tests.test_harness_must_pass_summary import PROVED_PROOF
from simulate.tests.test_harness_scenario_archive_api import _save
from simulate.tests.test_harness_scenario_runs import _complete_run
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.tests.test_harness_versioning_drafts import _amend
from simulate.tests.test_harness_versioning_drafts import (  # noqa: F401 - fixture
    versioning_on as versioning_on,
)
from simulate.tests.test_harness_versioning_rollback import _rows

pytestmark = pytest.mark.django_db
JOBS_BASE = "/simulate/api/harness-jobs"


def _seed_versioned_environment(user, workspace, auth_client, name: str):
    environment = record_tests._environment(user, workspace, name)
    record_authoring(environment, record_tests._authoring(NAMES), origin="authoring")
    environment.refresh_from_db()
    _rows(environment)
    _amend(auth_client, environment, NAMES[1], "must_pass", True)
    _save(environment, user, key=f"{name}-init")
    environment.refresh_from_db()
    keys = [_key(scenario_name) for scenario_name in NAMES]
    HarnessSuiteValidation.no_workspace_objects.update_or_create(
        suite_version=environment.suite_version,
        environment_version=environment.environment_version,
        defaults={
            "status": "completed",
            "proved_at": timezone.now(),
            "job": environment,
            "proofs": dict.fromkeys(keys, PROVED_PROOF),
        },
    )
    cache.clear()
    _complete_run(
        environment,
        {keys[1]: ["passed"]},
        key=f"{name}-run-1",
    )
    return environment, keys


def test_draft_amend_must_pass_and_negative_controls_reflect_immediately_before_save(
    user, workspace, storage, auth_client
):
    environment, keys = _seed_versioned_environment(
        user, workspace, auth_client, "draft-mp-overlay"
    )
    assert drafts.drafts_apply(environment) is True

    baseline = auth_client.get(f"{JOBS_BASE}/{environment.id}/scenarios/").json()
    assert baseline["must_pass_summary"] == {
        "total": 1,
        "not_protected": 0,
        "failing_now": 0,
        "not_proved": 0,
        "unrun": 0,
    }

    amend_response = _amend(auth_client, environment, NAMES[0], "must_pass", True)
    assert amend_response["receipts"][0]["outcome"] == "applied"
    assert amend_response["draft"] is not None

    listing = auth_client.get(f"{JOBS_BASE}/{environment.id}/scenarios/").json()
    by_key = {row["scenario_key"]: row for row in listing["results"]}
    assert by_key[keys[0]]["draft_change"] == "changed"
    # Toggling must_pass alone is non-behavioural: the proved scenario keeps its active
    # lifecycle view (not stamped as draft/Not proved) while overlaying must_pass=True.
    assert by_key[keys[0]]["lifecycle"]["state"] == "active"
    assert by_key[keys[0]]["lifecycle"]["must_pass"] is True
    assert by_key[keys[1]]["lifecycle"]["must_pass"] is True
    assert by_key[keys[2]]["lifecycle"]["must_pass"] is False
    assert listing["must_pass_summary"] == {
        "total": 2,
        "not_protected": 1,
        "failing_now": 0,
        "not_proved": 0,
        "unrun": 1,
    }

    active_only = auth_client.get(
        f"{JOBS_BASE}/{environment.id}/scenarios/?lifecycle=active"
    ).json()
    assert keys[0] in {row["scenario_key"] for row in active_only["results"]}
    draft_only = auth_client.get(
        f"{JOBS_BASE}/{environment.id}/scenarios/?lifecycle=draft"
    ).json()
    assert keys[0] not in {row["scenario_key"] for row in draft_only["results"]}

    only_must_pass = auth_client.get(
        f"{JOBS_BASE}/{environment.id}/scenarios/?must_pass=true"
    ).json()
    assert {row["scenario_key"] for row in only_must_pass["results"]} == {
        keys[0],
        keys[1],
    }
    not_must_pass = auth_client.get(
        f"{JOBS_BASE}/{environment.id}/scenarios/?must_pass=false"
    ).json()
    assert [row["scenario_key"] for row in not_must_pass["results"]] == [keys[2]]
    assert not_must_pass["must_pass_summary"]["total"] == 2

    control = {
        "name": "skip_identity_check",
        "why": "skips identity verification before acting",
        "steps": [{"tool": "refund_order", "args": {"order_id": "1"}}],
    }
    controls_response = _amend(
        auth_client, environment, NAMES[0], "negative_controls", [control]
    )
    assert controls_response["receipts"][0]["outcome"] == "applied"

    after_controls = auth_client.get(f"{JOBS_BASE}/{environment.id}/scenarios/").json()
    by_key = {row["scenario_key"]: row for row in after_controls["results"]}
    # A behavioural/re-proof edit (negative_controls) DOES drop the scenario to draft/Not proved.
    assert by_key[keys[0]]["lifecycle"]["state"] == "draft"
    assert by_key[keys[0]]["lifecycle"]["reason"] == "in_draft"
    assert by_key[keys[0]]["lifecycle"]["must_pass"] is True
    assert by_key[keys[0]]["lifecycle"]["negative_controls"] == [control]
    assert after_controls["must_pass_summary"]["not_proved"] == 1

    unset_response = _amend(auth_client, environment, NAMES[1], "must_pass", False)
    assert unset_response["receipts"][0]["outcome"] == "applied"

    after_unset = auth_client.get(f"{JOBS_BASE}/{environment.id}/scenarios/").json()
    by_key = {row["scenario_key"]: row for row in after_unset["results"]}
    assert by_key[keys[1]]["lifecycle"]["state"] == "active"
    assert by_key[keys[1]]["lifecycle"]["must_pass"] is False
    assert after_unset["must_pass_summary"] == {
        "total": 1,
        "not_protected": 1,
        "failing_now": 0,
        "not_proved": 1,
        "unrun": 1,
    }
    filtered_after_unset = auth_client.get(
        f"{JOBS_BASE}/{environment.id}/scenarios/?must_pass=true"
    ).json()
    assert [row["scenario_key"] for row in filtered_after_unset["results"]] == [keys[0]]


def test_draft_dropped_must_pass_scenario_excluded_from_must_pass_summary(
    user, workspace, storage, auth_client
):
    environment, keys = _seed_versioned_environment(
        user, workspace, auth_client, "draft-mp-drop"
    )
    published_docs = [
        dict(doc)
        for doc in (environment.suite_version.documents or {}).get("scenarios") or []
        if doc.get("name") in {NAMES[0], NAMES[2]}
    ]
    for doc in published_docs:
        if doc.get("name") == NAMES[0]:
            doc["must_pass"] = True
    write = drafts.write_suite_edit(environment, published_docs, user=user)
    assert write is not None and write.suite is not None

    listing = auth_client.get(f"{JOBS_BASE}/{environment.id}/scenarios/").json()
    assert {row["scenario_key"] for row in listing["results"]} == {keys[0], keys[2]}
    assert listing["must_pass_summary"] == {
        "total": 1,
        "not_protected": 1,
        "failing_now": 0,
        "not_proved": 0,
        "unrun": 1,
    }

    archived_listing = auth_client.get(
        f"{JOBS_BASE}/{environment.id}/scenarios/?lifecycle=archived"
    ).json()
    assert archived_listing["results"] == []
    assert archived_listing["must_pass_summary"] == listing["must_pass_summary"]


def test_with_lifecycle_applies_draft_must_pass_and_negative_controls():
    lifecycle = {
        "views": {},
        "archived_views": {},
        "resolve_sources": lambda by_key: {},
    }
    draft_controls = [
        {
            "name": "premature_refund",
            "why": "issues refund before verification",
            "steps": [{"tool": "refund_order", "args": {}}],
        }
    ]
    result = _with_lifecycle(
        {"scenario_key": "brand-new", "draft_change": "added"},
        lifecycle,
        draft_must_pass=True,
        draft_negative_controls=draft_controls,
    )
    assert result["lifecycle"]["state"] == "draft"
    assert result["lifecycle"]["reason"] == "in_draft"
    assert result["lifecycle"]["must_pass"] is True
    assert result["lifecycle"]["negative_controls"] == draft_controls
    assert result["lifecycle"]["negative_controls"][0] is not draft_controls[0]


def test_must_pass_toggle_and_save_carries_proof_and_keeps_pins_reviews_and_runs_fresh(
    user, workspace, storage, auth_client
):
    from simulate.models.harness_quality_review import QualityReviewStatus
    from simulate.selectors.harness_named_suites import get_named_suite
    from simulate.services import harness_named_suites as named_suite_services
    from simulate.services import harness_quality_review as quality_services

    environment, keys = _seed_versioned_environment(
        user, workspace, auth_client, "mp-carry-fresh"
    )
    # Give keys[0] a fresh passing run on v1, a pinned named suite, and a Looks good review.
    _complete_run(
        environment,
        {keys[0]: ["passed"], keys[1]: ["passed"]},
        key="mp-carry-run-1",
    )
    suite = named_suite_services.create_named_suite(
        environment=environment,
        name="Regression",
        scenario_keys=[keys[0]],
        user=user,
    )
    quality_services.set_quality_review(
        environment=environment,
        scenario_key=keys[0],
        status=QualityReviewStatus.LOOKS_GOOD,
        note="Verified v1",
        user=user,
    )

    # Toggle must_pass=True on keys[0] and Save (v2).
    amend_response = _amend(auth_client, environment, NAMES[0], "must_pass", True)
    assert amend_response["receipts"][0]["outcome"] == "applied"
    _save(environment, user, key="mp-carry-save-v2")
    environment.refresh_from_db()

    listing = auth_client.get(f"{JOBS_BASE}/{environment.id}/scenarios/").json()
    by_key = {row["scenario_key"]: row for row in listing["results"]}
    assert by_key[keys[0]]["lifecycle"]["state"] == "active"
    assert by_key[keys[0]]["lifecycle"]["must_pass"] is True
    assert by_key[keys[0]]["recent_runs"][0]["stale"] is False
    assert by_key[keys[0]]["quality_review"]["stale"] is False
    assert by_key[keys[0]]["named_suites"][0]["behind_latest"] is False
    assert listing["quality_review_counts"]["stale"] == 0
    assert listing["must_pass_summary"] == {
        "total": 2,
        "not_protected": 0,
        "failing_now": 0,
        "not_proved": 0,
        "unrun": 0,
    }
    loaded_suite = get_named_suite(environment=environment, suite_id=suite["id"])
    assert loaded_suite is not None
    assert loaded_suite["revs"][keys[0]]["behind_latest"] is False

    # A behavioural change (tests) + Save DOES flip suite pin, quality review, and run stale.
    _amend(auth_client, environment, NAMES[0], "tests", "Updated behavioural check")
    _save(environment, user, key="mp-carry-save-v3")
    environment.refresh_from_db()

    after_behav = auth_client.get(f"{JOBS_BASE}/{environment.id}/scenarios/").json()
    by_key = {row["scenario_key"]: row for row in after_behav["results"]}
    assert by_key[keys[0]]["recent_runs"][0]["stale"] is True
    assert by_key[keys[0]]["quality_review"]["stale"] is True
    assert by_key[keys[0]]["named_suites"][0]["behind_latest"] is True
    assert after_behav["quality_review_counts"]["stale"] == 1


def test_must_pass_toggle_keeps_unproved_scenario_draft_and_new_scenario_draft(
    user, workspace, storage, auth_client
):
    from simulate.services.harness_provider import _effective_lifecycle_views
    from simulate.tests.test_harness_must_pass_summary import FAILED_PROOF

    environment, keys = _seed_versioned_environment(
        user, workspace, auth_client, "mp-unproved-stays-draft"
    )
    # Mark keys[2] as unproved (proof failed) while keys[0] remains proved (active).
    HarnessSuiteValidation.no_workspace_objects.update_or_create(
        suite_version=environment.suite_version,
        environment_version=environment.environment_version,
        defaults={
            "status": "partial",
            "proved_at": timezone.now(),
            "job": environment,
            "proofs": {
                keys[0]: PROVED_PROOF,
                keys[1]: PROVED_PROOF,
                keys[2]: FAILED_PROOF,
            },
        },
    )
    cache.clear()

    # Toggling must_pass on unproved keys[2] must keep it draft (Not proved).
    amend_unproved = _amend(auth_client, environment, NAMES[2], "must_pass", True)
    assert amend_unproved["receipts"][0]["outcome"] == "applied"
    # Toggling must_pass on proved keys[0] keeps it active.
    amend_proved = _amend(auth_client, environment, NAMES[0], "must_pass", True)
    assert amend_proved["receipts"][0]["outcome"] == "applied"

    listing = auth_client.get(f"{JOBS_BASE}/{environment.id}/scenarios/").json()
    by_key = {row["scenario_key"]: row for row in listing["results"]}
    assert by_key[keys[0]]["lifecycle"]["state"] == "active"
    assert by_key[keys[0]]["lifecycle"]["must_pass"] is True
    assert by_key[keys[2]]["lifecycle"]["state"] == "draft"
    assert by_key[keys[2]]["lifecycle"]["reason"] == "no_negative_control"
    assert by_key[keys[2]]["lifecycle"]["must_pass"] is True
    assert listing["must_pass_summary"]["not_proved"] == 1

    # Behavioural edit (`tests`) on proved keys[0] drops it to draft/Not proved immediately.
    amend_behav = _amend(
        auth_client, environment, NAMES[0], "tests", "New behavioural requirement"
    )
    assert amend_behav["receipts"][0]["outcome"] == "applied"
    after_behav = auth_client.get(f"{JOBS_BASE}/{environment.id}/scenarios/").json()
    by_key = {row["scenario_key"]: row for row in after_behav["results"]}
    assert by_key[keys[0]]["lifecycle"]["state"] == "draft"
    assert by_key[keys[0]]["lifecycle"]["reason"] == "in_draft"
    assert after_behav["must_pass_summary"]["not_proved"] == 2

    # Direct unit verification of _effective_lifecycle_views and _with_lifecycle
    # for non-behavioural change vs behavioural change vs added scenario.
    from types import SimpleNamespace

    active_view = {
        "state": "active",
        "reason": None,
        "held_by": None,
        "reason_text": None,
        "warning": None,
        "warning_text": None,
        "legacy": False,
        "proof": None,
        "sources": [],
        "source_changed": [],
        "source_changed_version": None,
        "source_changed_version_id": None,
        "must_pass": False,
        "negative_controls": [],
    }
    lifecycle = {
        "views": {"case-meta": active_view, "case-behav": active_view},
        "archived_views": {},
        "resolve_sources": lambda by_key: {},
    }
    rows = [
        SimpleNamespace(
            scenario_key="case-meta",
            draft_change="changed",
            draft_behavioural_change=False,
            draft_must_pass=True,
        ),
        SimpleNamespace(
            scenario_key="case-behav",
            draft_change="changed",
            draft_behavioural_change=True,
            draft_must_pass=True,
        ),
        SimpleNamespace(
            scenario_key="case-new",
            draft_change="added",
            draft_behavioural_change=False,
            draft_must_pass=True,
        ),
    ]
    effective = _effective_lifecycle_views(lifecycle, rows)
    assert effective["case-meta"]["state"] == "active"
    assert effective["case-meta"]["must_pass"] is True
    assert active_view["must_pass"] is False  # original view not mutated
    assert effective["case-behav"]["state"] == "draft"
    assert effective["case-behav"]["reason"] == "in_draft"
    assert effective["case-new"]["state"] == "draft"
    assert effective["case-new"]["reason"] == "in_draft"

    non_behav_row = _with_lifecycle(
        {"scenario_key": "case-meta", "draft_change": "changed"},
        lifecycle,
        draft_must_pass=True,
        draft_behavioural_change=False,
    )
    assert non_behav_row["lifecycle"]["state"] == "active"
    assert non_behav_row["lifecycle"]["must_pass"] is True
    assert active_view["must_pass"] is False
