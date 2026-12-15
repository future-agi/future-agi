"""Run-plan and Run warnings omit hidden suite cases for coding-agent callers."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models import OrgApiKey
from simulate.models import (
    HarnessSuiteMember,
    HarnessSuiteValidation,
    HostedHarnessJob,
)
from simulate.services.harness_verify import ensure_held_back
from simulate.services.harness_versioning.run_warnings import run_warnings
from simulate.services.harness_versioning.versions import record_authoring
from simulate.services.hosted_harness import resolve_run_pins
from simulate.tests.test_harness_agent_versions import _environment
from simulate.tests.test_harness_amend_archive import _key
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.tests.test_harness_versioning_record import _authoring

pytestmark = pytest.mark.django_db

BASE = "/simulate/api/harness-environments"
SIX_NAMES = (
    "book_ride_airport",
    "check_order_status",
    "explain_pin",
    "refund_late_order",
    "update_home_address",
    "report_lost_item",
)
NINE_NAMES = (
    *SIX_NAMES,
    "change_delivery_slot",
    "verify_invoice_total",
    "escalate_damaged_box",
)


@pytest.fixture(autouse=True)
def harness_test_seams(settings):
    """Enable harness versioning and stub workflow/usage transport seams."""
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    with (
        patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"),
        patch("simulate.services.harness_usage.require_harness_call_usage"),
    ):
        yield


def _api_key(user, workspace, kind: str, environment=None) -> OrgApiKey:
    return OrgApiKey.no_workspace_objects.create(
        name=kind,
        organization=user.organization,
        workspace=workspace,
        type=kind,
        **({"minted_by": user} if kind == "coding_agent" else {"user": user}),
        simulation_environment_id=environment.id if environment else None,
    )


def _suite_keys(environment: HostedHarnessJob) -> list[str]:
    return sorted(
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=environment.suite_version_id
        ).values_list("scenario_key", flat=True)
    )


def _build_environment(user, workspace, storage, slug: str, names=SIX_NAMES):
    env = _environment(user, workspace, slug, storage)
    record_authoring(env, _authoring(names=names), origin="manual", user=user)
    env.refresh_from_db()
    HarnessSuiteValidation.no_workspace_objects.filter(
        suite_version=env.suite_version
    ).delete()
    chosen = ensure_held_back(env)
    assert chosen is not None
    env.refresh_from_db()
    all_keys = _suite_keys(env)
    hidden = sorted(chosen.scenario_keys)
    visible = [key for key in all_keys if key not in hidden]
    keys = SimpleNamespace(
        coder=_api_key(user, workspace, "coding_agent", env),
        user=_api_key(user, workspace, "user"),
    )
    return env, keys, all_keys, visible, hidden


def _save_graded_change(version, revalidate_keys: list[str]) -> None:
    version.documents = {
        **(version.documents or {}),
        "review_changes": [
            {
                "id": "file:sub_goals.json",
                "kind": "file",
                "key": "sub_goals.json",
                "action": "changed",
                "decision": "accepted",
                "graded": True,
                "revalidate": list(revalidate_keys),
            }
        ],
    }
    version.save(update_fields=["documents"])


def _warning_by_code(warnings: list[dict], code: str) -> dict | None:
    for one in warnings:
        if one.get("code") == code:
            return one
    return None


def _assert_no_hidden_in_warnings(warnings: list[dict], hidden: list[str]) -> None:
    for warning in warnings:
        message = str(warning.get("message") or "")
        listed = list(warning.get("scenario_keys") or [])
        for secret_key in hidden:
            assert secret_key not in message
            assert secret_key not in listed


def _get_plan(api_client, key: OrgApiKey, env: HostedHarnessJob, params=None):
    return api_client.get(
        f"{BASE}/{env.id}/run-plan/",
        params or {},
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
    )


def _post_run(
    api_client,
    key: OrgApiKey,
    env: HostedHarnessJob,
    idempotency_key: str,
    body=None,
):
    return api_client.post(
        f"{BASE}/{env.id}/run/",
        body if body is not None else {"trials": 1},
        format="json",
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
        HTTP_IDEMPOTENCY_KEY=idempotency_key,
    )


def test_coder_run_plan_and_run_omit_hidden_keys_from_revalidation_warning(
    api_client, user, workspace, storage
):
    """With 6 cases (2 hidden) and all 6 marked for revalidation, coding-agent
    run-plan and Run responses omit hidden keys while human callers see all 6."""
    env, keys, all_keys, visible, hidden = _build_environment(
        user, workspace, storage, "rw-hidden-six"
    )
    assert len(all_keys) == 6
    assert len(hidden) == 2
    assert len(visible) == 4
    _save_graded_change(env.suite_version, all_keys)

    coder_plan = _get_plan(api_client, keys.coder, env)
    assert coder_plan.status_code == 200, coder_plan.content
    coder_plan_warnings = coder_plan.json()["warnings"]
    _assert_no_hidden_in_warnings(coder_plan_warnings, hidden)
    plan_reval = _warning_by_code(coder_plan_warnings, "scenarios_need_revalidation")
    assert plan_reval is not None
    assert plan_reval["scenario_keys"] == visible
    assert "4 scenarios are graded on" in plan_reval["message"]
    assert "6 scenarios" not in plan_reval["message"]
    for key in visible:
        assert key in plan_reval["message"]

    coder_run = _post_run(api_client, keys.coder, env, "rw-coder-run-1")
    assert coder_run.status_code == 202, coder_run.content
    coder_run_warnings = coder_run.json()["warnings"]
    _assert_no_hidden_in_warnings(coder_run_warnings, hidden)
    run_reval = _warning_by_code(coder_run_warnings, "scenarios_need_revalidation")
    assert run_reval is not None
    assert run_reval["scenario_keys"] == visible
    assert "4 scenarios are graded on" in run_reval["message"]

    # Idempotent replay with the same Idempotency-Key stays filtered too.
    coder_replay = _post_run(api_client, keys.coder, env, "rw-coder-run-1")
    assert coder_replay.status_code == 202, coder_replay.content
    _assert_no_hidden_in_warnings(coder_replay.json()["warnings"], hidden)
    replay_reval = _warning_by_code(
        coder_replay.json()["warnings"], "scenarios_need_revalidation"
    )
    assert replay_reval is not None
    assert replay_reval["scenario_keys"] == visible

    # Positive control: an ordinary user key still sees all 6 scenarios.
    human_plan = _get_plan(api_client, keys.user, env)
    assert human_plan.status_code == 200, human_plan.content
    human_plan_reval = _warning_by_code(
        human_plan.json()["warnings"], "scenarios_need_revalidation"
    )
    assert human_plan_reval is not None
    assert human_plan_reval["scenario_keys"] == all_keys
    assert "6 scenarios are graded on" in human_plan_reval["message"]
    assert "1 more" in human_plan_reval["message"]

    human_run = _post_run(api_client, keys.user, env, "rw-human-run-1")
    assert human_run.status_code == 202, human_run.content
    human_run_reval = _warning_by_code(
        human_run.json()["warnings"], "scenarios_need_revalidation"
    )
    assert human_run_reval is not None
    assert human_run_reval["scenario_keys"] == all_keys


def test_revalidation_and_partly_proved_omitted_when_only_hidden_unproved(
    api_client, user, workspace, storage, settings
):
    """When all visible cases are proved and only hidden cases remain unproved,
    coding-agent warnings omit scenarios_need_revalidation and suite_partly_proved."""
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
    env, keys, all_keys, visible, hidden = _build_environment(
        user, workspace, storage, "rw-only-hidden-unproved"
    )
    _save_graded_change(env.suite_version, all_keys)
    now = timezone.now().isoformat().replace("+00:00", "Z")
    proofs = {
        key: {"format": 2, "proved": True, "holds": True, "proved_at": now}
        for key in visible
    }
    for key in hidden:
        proofs[key] = {
            "format": 2,
            "proved": False,
            "blocked_reason": "validation_incomplete",
        }
    HarnessSuiteValidation.no_workspace_objects.create(
        suite_version=env.suite_version,
        environment_version=env.environment_version,
        status="failed",
        proofs=proofs,
        proved_at=timezone.now(),
    )

    coder_plan = _get_plan(api_client, keys.coder, env)
    assert coder_plan.status_code == 200, coder_plan.content
    coder_plan_warnings = coder_plan.json()["warnings"]
    _assert_no_hidden_in_warnings(coder_plan_warnings, hidden)
    assert _warning_by_code(coder_plan_warnings, "scenarios_need_revalidation") is None
    assert _warning_by_code(coder_plan_warnings, "suite_partly_proved") is None

    coder_run = _post_run(api_client, keys.coder, env, "rw-only-hidden-run")
    assert coder_run.status_code == 202, coder_run.content
    coder_run_warnings = coder_run.json()["warnings"]
    _assert_no_hidden_in_warnings(coder_run_warnings, hidden)
    assert _warning_by_code(coder_run_warnings, "scenarios_need_revalidation") is None
    assert _warning_by_code(coder_run_warnings, "suite_partly_proved") is None

    # Positive control: human user key sees both the 2 unproved hidden cases and counts.
    human_plan = _get_plan(api_client, keys.user, env)
    assert human_plan.status_code == 200, human_plan.content
    human_warnings = human_plan.json()["warnings"]
    human_reval = _warning_by_code(human_warnings, "scenarios_need_revalidation")
    assert human_reval is not None
    assert human_reval["scenario_keys"] == hidden
    human_partly = _warning_by_code(human_warnings, "suite_partly_proved")
    assert human_partly is not None
    assert "4 proved, 0 kept as written, 2 not proved" in human_partly["message"]


def test_suite_partly_proved_counts_only_visible_scenarios_for_coding_agent(
    api_client, user, workspace, storage, settings
):
    """suite_partly_proved counts only visible cases for a coding agent."""
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
    env, keys, all_keys, visible, hidden = _build_environment(
        user, workspace, storage, "rw-partly-counts"
    )
    _save_graded_change(env.suite_version, all_keys)
    now = timezone.now().isoformat().replace("+00:00", "Z")
    proofs = {
        key: {"format": 2, "proved": True, "holds": True, "proved_at": now}
        for key in visible[:-1]
    }
    proofs[visible[-1]] = {
        "format": 2,
        "proved": False,
        "blocked_reason": "negative_control_passed",
    }
    HarnessSuiteValidation.no_workspace_objects.create(
        suite_version=env.suite_version,
        environment_version=env.environment_version,
        status="failed",
        proofs=proofs,
        proved_at=timezone.now(),
    )

    coder_plan = _get_plan(api_client, keys.coder, env)
    assert coder_plan.status_code == 200, coder_plan.content
    coder_partly = _warning_by_code(
        coder_plan.json()["warnings"], "suite_partly_proved"
    )
    assert coder_partly is not None
    assert "3 proved, 0 kept as written, 1 not proved" in coder_partly["message"]

    coder_run = _post_run(api_client, keys.coder, env, "rw-partly-run")
    assert coder_run.status_code == 202, coder_run.content
    coder_run_partly = _warning_by_code(
        coder_run.json()["warnings"], "suite_partly_proved"
    )
    assert coder_run_partly is not None
    assert "3 proved, 0 kept as written, 1 not proved" in coder_run_partly["message"]
    _assert_no_hidden_in_warnings(coder_run.json()["warnings"], hidden)

    human_plan = _get_plan(api_client, keys.user, env)
    assert human_plan.status_code == 200, human_plan.content
    human_partly = _warning_by_code(
        human_plan.json()["warnings"], "suite_partly_proved"
    )
    assert human_partly is not None
    assert "3 proved, 0 kept as written, 3 not proved" in human_partly["message"]


def test_coder_run_plan_with_alternate_environment_version_omits_hidden_keys(
    api_client, user, workspace, storage, settings
):
    """Picking another environment_version_id without proofs still hides hidden keys."""
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
    env, keys, all_keys, visible, hidden = _build_environment(
        user, workspace, storage, "rw-alt-env-ver"
    )
    first_env_version = env.environment_version
    _save_graded_change(first_env_version, all_keys)

    # Create a newer environment version so first_env_version is a non-default pick.
    record_authoring(
        env,
        _authoring(
            names=SIX_NAMES,
            contract={"agent": "support-v2", "tools": []},
        ),
        origin="manual",
        user=user,
    )
    env.refresh_from_db()
    assert env.environment_version_id != first_env_version.id

    plan = _get_plan(
        api_client,
        keys.coder,
        env,
        {"environment_version_id": str(first_env_version.id)},
    )
    assert plan.status_code == 200, plan.content
    warnings = plan.json()["warnings"]
    _assert_no_hidden_in_warnings(warnings, hidden)
    reval = _warning_by_code(warnings, "scenarios_need_revalidation")
    assert reval is not None
    assert reval["scenario_keys"] == visible
    assert "4 scenarios are graded on" in reval["message"]


def test_more_overflow_count_excludes_hidden_keys(user, workspace, storage):
    """Overflow count ('N more') and scenario count reflect only visible keys."""
    env, _keys, all_keys, visible, hidden = _build_environment(
        user, workspace, storage, "rw-nine-overflow", names=NINE_NAMES
    )
    assert len(all_keys) == 9
    assert len(hidden) == 3
    assert len(visible) == 6
    _save_graded_change(env.suite_version, [_key(name) for name in NINE_NAMES])

    pins = resolve_run_pins(env)
    filtered = run_warnings(env, pins, hidden=hidden)
    _assert_no_hidden_in_warnings(filtered, hidden)
    filtered_reval = _warning_by_code(filtered, "scenarios_need_revalidation")
    assert filtered_reval is not None
    assert filtered_reval["scenario_keys"] == visible
    assert "6 scenarios are graded on" in filtered_reval["message"]
    assert filtered_reval["message"].endswith(", 1 more again")

    unfiltered = run_warnings(env, pins)
    unfiltered_reval = _warning_by_code(unfiltered, "scenarios_need_revalidation")
    assert unfiltered_reval is not None
    assert unfiltered_reval["scenario_keys"] == all_keys
    assert "9 scenarios are graded on" in unfiltered_reval["message"]
    assert unfiltered_reval["message"].endswith(", 4 more again")
