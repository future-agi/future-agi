"""Held-back accounting at the credential/dispatch boundary, independent of the view."""

import ast
import base64
import json
import os
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from django.db import connection, router, transaction
from django.db.models.functions import Now
from django.utils import timezone
from rest_framework.exceptions import APIException
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import Organization, Workspace
from mcp_server.api_executor import APIExecutionError, MCPRequestContext, executor
from mcp_server.generated_registry import registry
from mcp_server.held_back import NO_CASE_DATA_TOOLS
from mcp_server.mcp_app import _authenticate_via_oauth, _clear_context
from mcp_server.oauth_utils import generate_oauth_token
from simulate.held_back_metadata import FULL_SCOPE_READ_AT, HELD_BACK_METADATA_KEY
from simulate.models import (
    HarnessSuiteMember,
    HarnessSuiteVersion,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.selectors.held_back import verify_result
from simulate.services.agent_versions import set_environment_policy
from simulate.services.evidence_import import _record_add
from simulate.services.harness_agent_versions import POLICY_PINNED
from simulate.services.harness_verify import (
    _unread_selection,
    ensure_held_back,
    mark_full_scope_read,
    read_held_back,
    start_verify,
)
from simulate.services.harness_versioning.backfill import backfill_environment
from simulate.services.hosted_harness import HostedHarnessError, provision_job_scenarios
from simulate.services.hosted_harness_gateway import guest_job_document
from simulate.tests.test_coding_agent_key import _job, _run, _versioned
from simulate.tests.test_harness_amend_archive import NAMES, _key
from simulate.tests.test_harness_job_serializer import RESERVED_MESSAGE, _errors
from simulate.tests.test_harness_verify import (
    KEYS,
    _api_key,
    _as,
    _hold,
    _lock,
    _new_default_suite,
    _revert,
)
from simulate.tests.test_harness_verify import (  # noqa: F401 - fixtures
    environment as environment,
)
from simulate.tests.test_harness_verify import storage as storage
from simulate.tests.test_harness_verify import temporal as temporal
from simulate.tests.test_harness_verify import versioning_on as versioning_on
from simulate.tests.test_harness_versioning_backfill import _legacy
from simulate.tests.test_harness_versioning_picks import _second_agent

pytestmark = pytest.mark.django_db
FULL = frozenset({"simulation", "context", "datasets"})


def _context(user, workspace):
    return MCPRequestContext(user, user.organization, workspace, oauth_scopes=FULL)


def _other_workspace(user):
    return Workspace.no_workspace_objects.create(
        organization=user.organization, name="Sibling", created_by=user
    )


def _seeded(workspace):
    job = _versioned(_job(workspace))
    job.payload["metadata"][HELD_BACK_METADATA_KEY] = {
        "suite_version_id": str(job.suite_version_id),
        "scenario_keys": ["hidden"],
        "seen_keys": ["shown"],
    }
    job.save(update_fields=["payload"])
    return job


def _other_org_job(user):
    return _seeded(
        Workspace.no_workspace_objects.create(
            organization=Organization.objects.create(name="Other organization"),
            name="Other default",
            created_by=user,
            is_default=True,
        )
    )


def _stamp(job):
    payload = HostedHarnessJob.no_workspace_objects.values_list(
        "payload", flat=True
    ).get(pk=job.pk)
    value = payload["metadata"].get(FULL_SCOPE_READ_AT)
    return datetime.fromisoformat(value) if value is not None else None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("name", ["list_datasets", "new_catalog_entry"])
def test_every_set_is_committed_before_the_handler_even_if_it_raises(
    user, workspace, name, request
):
    first, second = _seeded(workspace), _seeded(workspace)
    sibling = _seeded(_other_workspace(user))
    unrelated = _other_org_job(user)
    legacy = _seeded(workspace)
    HostedHarnessJob.no_workspace_objects.filter(pk=legacy.pk).update(workspace=None)
    tool = replace(registry.get("list_datasets"), name=name)

    during = []

    def failing_handler(request):
        assert connection.get_autocommit()
        for job in (first, second, legacy, sibling):
            assert _stamp(job) is not None
        during.append(_stamp(first))
        raise RuntimeError("tool stopped")

    token, _ = generate_oauth_token(
        user.pk,
        user.organization_id,
        workspace.pk,
        "test",
        sorted(FULL),
        session_hash=user.get_session_auth_hash(),
    )
    request.addfinalizer(_clear_context)
    context = _authenticate_via_oauth(token)
    assert context is not None
    match = SimpleNamespace(func=failing_handler, args=(), kwargs={})
    with patch("mcp_server.api_executor.resolve", return_value=match):
        with pytest.raises(RuntimeError, match="tool stopped"):
            executor.execute_sync(tool, {}, context)
        assert _stamp(first) > during[0]
    assert _stamp(unrelated) is None


def test_failed_batch_does_not_dispatch_or_commit_a_partial_mark(user, workspace):
    first, second = sorted(
        (_seeded(workspace), _seeded(workspace)), key=lambda job: job.pk
    )
    save = HostedHarnessJob.save
    handler = Mock()

    def fail_second(job, *args, **kwargs):
        if job.pk == second.pk:
            raise RuntimeError("mark failed")
        return save(job, *args, **kwargs)

    with (
        patch.object(HostedHarnessJob, "save", fail_second),
        patch(
            "mcp_server.api_executor.resolve",
            return_value=SimpleNamespace(func=handler),
        ),
        pytest.raises(RuntimeError, match="mark failed"),
    ):
        executor.execute_sync(
            registry.get("list_datasets"), {}, _context(user, workspace)
        )
    handler.assert_not_called()
    assert _stamp(first) is None
    assert _stamp(second) is None


@pytest.mark.django_db(transaction=True)
def test_caller_transaction_refuses_dispatch_before_the_handler(user, workspace):
    job = _seeded(workspace)
    handler = Mock()
    match = SimpleNamespace(func=handler, args=(), kwargs={})
    with (
        transaction.atomic(),
        patch("mcp_server.api_executor.resolve", return_value=match),
        pytest.raises(RuntimeError, match="durable atomic block"),
    ):
        executor.execute_sync(
            registry.get("list_datasets"), {}, _context(user, workspace)
        )
    handler.assert_not_called()
    assert _stamp(job) is None


def test_closing_mark_failure_discards_successful_result(user, workspace):
    job = _seeded(workspace)
    save = HostedHarnessJob.save
    handler = Mock(return_value=Response({"returned": True}))
    match = SimpleNamespace(func=handler, args=(), kwargs={})

    def fail_after_handler(row, *args, **kwargs):
        if handler.called:
            raise RuntimeError("closing mark failed")
        return save(row, *args, **kwargs)

    with (
        patch.object(HostedHarnessJob, "save", fail_after_handler),
        patch("mcp_server.api_executor.resolve", return_value=match),
        pytest.raises(RuntimeError, match="closing mark failed"),
    ):
        executor.execute_sync(
            registry.get("list_datasets"), {}, _context(user, workspace)
        )
    handler.assert_called_once()
    assert _stamp(job) is not None


@pytest.mark.parametrize("name", sorted(NO_CASE_DATA_TOOLS))
def test_exempt_tool_neither_marks_nor_returns_a_held_back_key(
    user, workspace, environment, name
):
    chosen = ensure_held_back(environment)
    result = executor.execute_sync(registry.get(name), {}, _context(user, workspace))
    assert set(result) == {
        "reading_enabled",
        "github_app_configured",
        "hosted_runner_ready",
        "hosted_runner_blockers",
    }
    assert type(result["reading_enabled"]) is bool
    assert type(result["github_app_configured"]) is bool
    assert type(result["hosted_runner_ready"]) is bool
    assert isinstance(result["hosted_runner_blockers"], list)
    assert chosen.scenario_keys
    assert all(key not in json.dumps(result) for key in chosen.scenario_keys)
    assert _stamp(environment) is None


def test_first_full_access_dispatch_accounts_for_an_as_yet_unsampled_suite(
    user, workspace, environment
):
    assert HELD_BACK_METADATA_KEY not in environment.payload["metadata"]
    executor.execute_sync(registry.get("whoami"), {}, _context(user, workspace))
    assert _stamp(environment) is not None
    with pytest.raises(HostedHarnessError, match="session with full access"):
        start_verify(environment, agent_version_id=uuid4(), trials=1)


def test_nondefault_suite_read_still_counts_after_promotion(
    user, workspace, environment
):
    old_suite = environment.suite_version_id
    # Nothing sampled from this default could account for the old version's cases.
    _new_default_suite(environment, user, [NAMES[2], "check_balance"])
    assert environment.suite_version_id != old_suite
    page = executor.execute_sync(
        registry.get("list_suite_version_members"),
        {"id": str(environment.pk), "version_id": str(old_suite)},
        _context(user, workspace),
    )
    assert {row["scenario_key"] for row in page["items"]} == set(KEYS)
    _revert(environment, old_suite)
    with pytest.raises(HostedHarnessError, match="session with full access"):
        start_verify(environment, agent_version_id=uuid4(), trials=1)


def test_closing_stamp_covers_suite_created_during_handler(
    user, workspace, environment
):
    during = []

    def handler(request):
        _new_default_suite(environment, user, list(NAMES))
        during.append(_stamp(environment))
        return Response({"ok": True})

    match = SimpleNamespace(func=handler, args=(), kwargs={})
    with patch("mcp_server.api_executor.resolve", return_value=match):
        result = executor.execute_sync(
            registry.get("list_datasets"), {}, _context(user, workspace)
        )
    assert result == {"ok": True}
    assert during[0] < _stamp(environment)
    with pytest.raises(HostedHarnessError, match="session with full access"):
        start_verify(environment, agent_version_id=uuid4(), trials=1)


def _member_ids(environment):
    return dict(
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=environment.suite_version_id
        ).values_list("scenario_key", "scenario_id")
    )


def test_child_suite_reuses_old_rows_and_applies_margin_per_new_row(user, environment):
    before = _member_ids(environment)
    mark_full_scope_read(environment.organization_id)
    stamp = _stamp(environment)
    _new_default_suite(environment, user, [*NAMES, "on_boundary", "after_boundary"])
    members = _member_ids(environment)
    assert before.items() <= members.items()
    rows = HostedHarnessScenario.no_workspace_objects.filter(job=environment)
    # Pin the fixture's chronology independently of the test worker's wall clock.
    assert rows.filter(pk__in=before.values()).update(
        created_at=stamp - timedelta(hours=1)
    ) == len(before)
    edge = stamp + timedelta(minutes=10)
    for name, created in (
        (NAMES[2], stamp + timedelta(minutes=5)),
        ("on_boundary", edge),
        ("after_boundary", edge + timedelta(microseconds=1)),
    ):
        assert rows.filter(pk=members[_key(name)]).update(created_at=created) == 1
    _hold(environment, members)
    assert _unread_selection(environment)[1] == [_key("after_boundary")]


def test_locked_verify_omits_and_counts_only_exposed_test_members(environment):
    mark_full_scope_read(environment.organization_id)
    stamp = _stamp(environment)
    environment.refresh_from_db()
    members = _member_ids(environment)
    HostedHarnessScenario.no_workspace_objects.filter(pk=members[KEYS[1]]).update(
        created_at=stamp + timedelta(minutes=11)
    )
    _lock(environment, test=KEYS, train=[])
    run = start_verify(
        environment, agent_version_id=_second_agent(environment).pk, trials=1
    )
    assert run.payload["metadata"]["selected_scenario_keys"] == [KEYS[1]]
    assert verify_result(run)["read_cases_left_out"] == 1


def test_unexposed_off_roster_case_cannot_replace_an_exposed_test_case(
    environment, temporal
):
    _hold(environment, [KEYS[1]])
    _lock(environment, test=[KEYS[0]], train=[])
    mark_full_scope_read(environment.organization_id)
    stamp = _stamp(environment)
    members = _member_ids(environment)
    HostedHarnessScenario.no_workspace_objects.filter(pk=members[KEYS[1]]).update(
        created_at=stamp + timedelta(hours=1)
    )
    assert set(ensure_held_back(environment).scenario_keys) == set(KEYS)
    with pytest.raises(HostedHarnessError, match="session with full access") as refused:
        start_verify(environment, agent_version_id=uuid4(), trials=1)
    assert refused.value.code == "held_back_empty"
    temporal.usage.assert_not_called()
    assert not HostedHarnessJob.no_workspace_objects.filter(
        verify_of=environment
    ).exists()


def test_first_suite_backfill_preserves_pre_read_scenario_identities(
    user, workspace, storage
):
    environment = _legacy(user, workspace, "unversioned-read", storage)
    rows = HostedHarnessScenario.no_workspace_objects.filter(job=environment)
    before = dict(rows.values_list("scenario_key", "pk"))
    assert before and environment.suite_version_id is None
    mark_full_scope_read(environment.organization_id)
    stamp = _stamp(environment)
    assert stamp is not None
    assert backfill_environment(environment.id).outcome == "versioned"
    environment.refresh_from_db()
    assert _member_ids(environment) == before
    # Even a backfill long after the skew margin doesn't create new identities.
    HarnessSuiteVersion.no_workspace_objects.filter(
        pk=environment.suite_version_id
    ).update(created_at=stamp + timedelta(days=1))
    with pytest.raises(HostedHarnessError, match="session with full access"):
        start_verify(environment, agent_version_id=uuid4(), trials=1)


def test_provision_count_preserves_a_stamp_newer_than_the_loaded_job(environment):
    environment.scenario_count = len(KEYS) + 1
    environment.save(update_fields=["scenario_count"])
    mark_full_scope_read(environment.organization_id)
    newer = _stamp(environment)
    assert newer is not None
    assert FULL_SCOPE_READ_AT not in environment.payload["metadata"]

    provision_job_scenarios(
        environment, {"personas": [{"scenario_key": key} for key in KEYS]}
    )

    environment.refresh_from_db()
    assert environment.scenario_count == len(KEYS)
    assert environment.payload["scenario_count"] == len(KEYS)
    assert _stamp(environment) == newer


@pytest.mark.parametrize("scoped_read", [False, True])
def test_recorded_read_wins_over_held_back_membership(
    environment, temporal, scoped_read
):
    _hold(environment, [KEYS[0]])
    stored = environment.payload["metadata"][HELD_BACK_METADATA_KEY]
    stored["read_keys"] = [KEYS[0]]
    environment.save(update_fields=["payload"])
    if scoped_read:
        read_held_back(environment)
    with pytest.raises(HostedHarnessError) as refused:
        start_verify(environment, agent_version_id=uuid4(), trials=1)
    assert refused.value.code == "held_back_empty"
    temporal.usage.assert_not_called()
    temporal.start.assert_not_called()


def test_stamp_uses_primary_database_clock(workspace):
    job = _seeded(workspace)
    clock = HostedHarnessJob.no_workspace_objects.filter(pk=job.pk).values_list(
        Now(), flat=True
    )
    before = clock.get()
    with patch("django.utils.timezone.now", return_value=before + timedelta(days=90)):
        mark_full_scope_read(job.organization_id)
    assert before <= _stamp(job) <= clock.get()


def test_later_stamp_is_not_moved_back(user, workspace):
    job = _seeded(workspace)
    later = timezone.now() + timedelta(days=1)
    job.payload["metadata"][FULL_SCOPE_READ_AT] = later.isoformat()
    job.save(update_fields=["payload"])
    executor.execute_sync(registry.get("whoami"), {}, _context(user, workspace))
    assert _stamp(job) == later


@pytest.mark.parametrize("key", [HELD_BACK_METADATA_KEY, FULL_SCOPE_READ_AT])
def test_job_create_rejects_server_owned_metadata(key):
    assert _errors({key: None})["metadata"] == [RESERVED_MESSAGE]


@pytest.mark.parametrize("malformed", [None, {"scenario_keys": 5}])
def test_malformed_existing_set_still_gets_stamped(user, workspace, malformed):
    job = _job(workspace, {HELD_BACK_METADATA_KEY: malformed})
    good = _seeded(workspace)
    with patch("simulate.services.harness_verify.logger.warning") as warning:
        executor.execute_sync(registry.get("whoami"), {}, _context(user, workspace))
    warning.assert_any_call("malformed_held_back_metadata", environment=str(job.pk))
    assert _stamp(job) is not None and _stamp(good) is not None
    job.refresh_from_db()
    assert job.payload["metadata"][HELD_BACK_METADATA_KEY] == malformed


def _stored_row(job):
    return HostedHarnessJob.no_workspace_objects.values_list(
        "payload", "updated_at"
    ).get(pk=job.pk)


def _store_payload(job, payload):
    HostedHarnessJob.no_workspace_objects.filter(pk=job.pk).update(payload=payload)


def _assert_full_access_call_refused(user, workspace):
    handler = Mock()
    match = SimpleNamespace(func=handler, args=(), kwargs={})
    with (
        patch("mcp_server.api_executor.resolve", return_value=match),
        pytest.raises(APIException) as refused,
    ):
        executor.execute_sync(
            registry.get("list_datasets"), {}, _context(user, workspace)
        )
    handler.assert_not_called()
    assert refused.value.status_code == 503
    assert refused.value.get_codes() == "read_accounting_unavailable"


def _assert_every_case_counts_as_read(environment, temporal):
    with pytest.raises(HostedHarnessError, match="session with full access") as refused:
        start_verify(environment, agent_version_id=uuid4(), trials=1)
    assert refused.value.code == "held_back_empty"
    temporal.usage.assert_not_called()
    temporal.start.assert_not_called()


@pytest.mark.parametrize(
    "payload",
    [
        {"source": {}, "metadata": "not a mapping"},
        {"source": {}, "metadata": ""},
        {"source": {}, "metadata": ["scenario_keys", "hidden"]},
        {"source": {}, "metadata": []},
        {"source": {}, "metadata": 123},
        {"source": {}, "metadata": 0},
        {"source": {}, "metadata": True},
        {"source": {}, "metadata": False},
        "not a mapping",
        ["metadata"],
        [],
    ],
    ids=[
        "string-metadata",
        "empty-string-metadata",
        "list-metadata",
        "empty-list-metadata",
        "int-metadata",
        "zero-metadata",
        "true-metadata",
        "false-metadata",
        "string-payload",
        "list-payload",
        "empty-list-payload",
    ],
)
def test_full_access_call_is_refused_while_a_job_cannot_hold_a_stamp(
    user, workspace, payload
):
    job = _job(workspace)
    _store_payload(job, payload)
    sibling = _seeded(workspace)
    before = [_stored_row(row) for row in (job, sibling)]

    with patch("simulate.services.harness_verify.logger.warning") as warning:
        _assert_full_access_call_refused(user, workspace)

    assert [_stored_row(row) for row in (job, sibling)] == before
    warning.assert_called_once_with(
        "malformed_environment_metadata", environment=str(job.pk)
    )


def test_result_is_withheld_if_a_job_stops_holding_a_stamp_during_the_call(
    user, workspace
):
    job = _seeded(workspace)
    replaced = {"source": {}, "metadata": []}

    def handler(request):
        _store_payload(job, replaced)
        return Response({"returned": True})

    match = SimpleNamespace(func=handler, args=(), kwargs={})
    with (
        patch("mcp_server.api_executor.resolve", return_value=match),
        pytest.raises(APIException) as refused,
    ):
        executor.execute_sync(
            registry.get("list_datasets"), {}, _context(user, workspace)
        )
    assert refused.value.get_codes() == "read_accounting_unavailable"
    assert _stored_row(job)[0] == replaced


@pytest.mark.parametrize(
    "payload",
    [
        {"source": {}},
        {"source": {}, "metadata": None},
        {"source": {}, "metadata": {}},
        {"source": {}, "metadata": {"name": "example"}},
        {
            "source": {},
            "metadata": {
                HELD_BACK_METADATA_KEY: {
                    "suite_version_id": "00000000-0000-0000-0000-000000000001",
                    "scenario_keys": ["hidden"],
                    "seen_keys": ["shown"],
                }
            },
        },
        {"source": {}, "metadata": {HELD_BACK_METADATA_KEY: "not a set"}},
        {"source": {}, "metadata": {HELD_BACK_METADATA_KEY: ["hidden"]}},
        {"source": {}, "metadata": {HELD_BACK_METADATA_KEY: None}},
    ],
    ids=[
        "absent-metadata",
        "null-metadata",
        "empty-metadata",
        "other-fields",
        "held-back-set",
        "string-set",
        "list-set",
        "null-set",
    ],
)
def test_full_scope_mark_keeps_stored_fields_beside_the_stamp(workspace, payload):
    job = _job(workspace)
    _store_payload(job, payload)

    mark_full_scope_read(workspace.organization_id)

    stored, _ = _stored_row(job)
    stamp = stored["metadata"][FULL_SCOPE_READ_AT]
    assert datetime.fromisoformat(stamp).utcoffset() is not None
    assert stored == {
        **payload,
        "metadata": {**(payload.get("metadata") or {}), FULL_SCOPE_READ_AT: stamp},
    }


def _pin_agent_version(environment, user):
    set_environment_policy(environment, policy=POLICY_PINNED, user=user)


def _record_evidence_add(environment, user):
    _record_add(environment.pk, SimpleNamespace(id=uuid4()), {"case"}, True, "add")


@pytest.mark.parametrize("write", [_pin_agent_version, _record_evidence_add])
def test_read_of_null_metadata_stays_recorded_through_a_later_write(
    user, workspace, environment, temporal, write
):
    _store_payload(environment, {**environment.payload, "metadata": None})
    executor.execute_sync(registry.get("whoami"), {}, _context(user, workspace))
    stamp = _stamp(environment)
    assert stamp is not None

    write(environment, user)

    assert _stamp(environment) == stamp
    _assert_every_case_counts_as_read(environment, temporal)


@pytest.mark.parametrize("write", [_pin_agent_version, _record_evidence_add])
@pytest.mark.parametrize("metadata", [[], ""], ids=["empty-list", "empty-string"])
def test_no_read_goes_unrecorded_when_a_write_makes_metadata_a_mapping_again(
    user, workspace, environment, temporal, metadata, write
):
    _store_payload(environment, {**environment.payload, "metadata": metadata})
    _assert_full_access_call_refused(user, workspace)
    with pytest.raises(HostedHarnessError) as refused:
        start_verify(environment, agent_version_id=uuid4(), trials=1)
    assert (refused.value.code, refused.value.status_code) == ("held_back_invalid", 409)

    write(environment, user)

    # The first call served since then is the first read, and it leaves its stamp.
    executor.execute_sync(registry.get("whoami"), {}, _context(user, workspace))
    assert _stamp(environment) is not None
    _assert_every_case_counts_as_read(environment, temporal)


@pytest.mark.parametrize(
    "bad_set", [None, {}, {"suite_version_id": "not-a-uuid", "scenario_keys": []}]
)
def test_verify_refuses_a_malformed_set_before_admission(
    environment, temporal, bad_set
):
    environment.payload["metadata"][HELD_BACK_METADATA_KEY] = bad_set
    environment.save(update_fields=["payload"])
    with pytest.raises(
        HostedHarnessError, match="stored held-back set is malformed"
    ) as error:
        start_verify(environment, agent_version_id=uuid4(), trials=1)
    assert (error.value.code, error.value.status_code) == ("held_back_invalid", 409)
    temporal.usage.assert_not_called()
    temporal.start.assert_not_called()


@pytest.mark.parametrize(
    "malformed",
    [
        # Read as no set at all, a scoped read would sample and store a new one.
        lambda environment: [str(environment.suite_version_id), KEYS[0]],
        # Coerced to ("a", "b", "c"), a scoped read would store those as read keys.
        lambda environment: {
            "suite_version_id": str(environment.suite_version_id),
            "scenario_keys": [KEYS[0]],
            "seen_keys": [KEYS[1]],
            "read_keys": "abc",
        },
    ],
    ids=["not-a-mapping", "read-keys-not-a-list"],
)
def test_scoped_read_refuses_a_malformed_set_without_rewriting_it(
    environment, temporal, malformed
):
    value = malformed(environment)
    metadata = {**environment.payload["metadata"], HELD_BACK_METADATA_KEY: value}
    HostedHarnessJob.no_workspace_objects.filter(pk=environment.pk).update(
        payload={**environment.payload, "metadata": metadata}
    )
    environment.refresh_from_db()
    with pytest.raises(HostedHarnessError) as refused:
        read_held_back(environment, [KEYS[1]])
    assert refused.value.code == "held_back_invalid"
    stored = HostedHarnessJob.no_workspace_objects.values_list(
        "payload", flat=True
    ).get(pk=environment.pk)
    assert stored["metadata"][HELD_BACK_METADATA_KEY] == value
    environment.refresh_from_db()
    with pytest.raises(HostedHarnessError) as verify:
        start_verify(environment, agent_version_id=uuid4(), trials=1)
    assert (verify.value.code, verify.value.status_code) == ("held_back_invalid", 409)
    temporal.usage.assert_not_called()


def test_guest_document_does_not_carry_either_receipt_or_change_stored_metadata():
    metadata = {
        "name": "example",
        FULL_SCOPE_READ_AT: timezone.now().isoformat(),
        HELD_BACK_METADATA_KEY: {"full_scope_read": {"keys": ["hidden"]}},
    }
    guest = guest_job_document({"metadata": metadata})
    assert guest == {"metadata": {"name": "example"}}
    assert FULL_SCOPE_READ_AT in metadata
    assert "full_scope_read" in metadata[HELD_BACK_METADATA_KEY]


def test_full_token_cannot_select_another_workspace_even_when_user_can(user, workspace):
    sibling = _other_workspace(user)
    job = _seeded(sibling)
    with pytest.raises(APIExecutionError) as refused:
        executor.execute_sync(
            registry.get("get_workspace"),
            {"workspace_id": str(sibling.pk)},
            _context(user, workspace),
        )
    assert refused.value.status_code == 403
    assert _stamp(job) is None
    with pytest.raises(APIExecutionError) as unbound:
        executor.execute_sync(registry.get("whoami"), {}, _context(user, None))
    assert unbound.value.status_code == 403
    assert _stamp(job) is None
    with pytest.raises(APIExecutionError) as not_found:
        executor.execute_sync(
            registry.get("get_harness_environment"),
            {"id": str(job.pk)},
            _context(user, workspace),
        )
    assert not_found.value.status_code == 404
    assert _stamp(job) is not None  # Accounting didn't grant sibling access.


@pytest.mark.parametrize("locked", [True, False])
def test_verify_explains_the_mark_but_job_metadata_never_returns_it(
    auth_client, user, workspace, environment, temporal, locked
):
    if locked:
        _lock(environment, test=[KEYS[0]], train=[KEYS[1]])
    chosen = ensure_held_back(environment)
    path = f"/simulate/api/harness-jobs/{environment.pk}/"
    plain = auth_client.get(path)
    assert plain.status_code == 200
    assert _stamp(environment) is None

    executor.execute_sync(registry.get("whoami"), {}, _context(user, workspace))
    assert chosen.scenario_keys and _stamp(environment) is not None
    # The caller still holds its copy from before dispatch.
    with pytest.raises(HostedHarnessError, match="session with full access") as refused:
        start_verify(environment, agent_version_id=uuid4(), trials=1)
    assert refused.value.code == "held_back_empty"
    temporal.usage.assert_not_called()
    assert not HostedHarnessJob.no_workspace_objects.filter(
        verify_of=environment
    ).exists()
    read = auth_client.get(path)
    assert read.status_code == 200
    assert FULL_SCOPE_READ_AT not in read.json()["job"]["metadata"]
    assert read.json()["job"]["metadata"] == plain.json()["job"]["metadata"]


def test_a_mark_during_admission_prevents_the_verify_run(
    user, workspace, environment, temporal, settings
):
    def full_access_during_usage_check(_environment):
        executor.execute_sync(registry.get("whoami"), {}, _context(user, workspace))

    temporal.usage.side_effect = full_access_during_usage_check
    # No replica connection in this test. An unpinned suite/member query at
    # either the usage check or the final locked selection cannot succeed.
    settings.READ_REPLICA_OPT_IN = [
        "HarnessSuiteMember",
        "HostedHarnessScenario",
        "EvidenceImportCase",
    ]
    with patch("tfc.routers._replica_configured", return_value=True):
        assert router.db_for_read(HarnessSuiteMember) == "replica"
        with pytest.raises(
            HostedHarnessError, match="session with full access"
        ) as refused:
            start_verify(environment, agent_version_id=uuid4(), trials=1)
    assert refused.value.code == "held_back_empty"
    temporal.start.assert_not_called()
    assert not HostedHarnessJob.no_workspace_objects.filter(
        verify_of=environment
    ).exists()


@pytest.fixture
def closing_middleware(settings):
    # The stripped-down test settings omit some production middleware.
    boundary = "tfc.middleware.workspace_context.WorkspaceContextMiddleware"
    if boundary not in settings.MIDDLEWARE:
        settings.MIDDLEWARE = [*settings.MIDDLEWARE, boundary]


def test_mcp_key_csv_export_refused_before_the_view_body_runs(
    api_client, user, workspace, closing_middleware
):
    job = _seeded(workspace)
    run = _run(job)
    key = _api_key(user, workspace, "mcp")
    path = f"/simulate/v3/test-executions/{run.execution.pk}/export/"
    # The view body's first read: it never runs, so no generator is ever built.
    with (
        patch("simulate.views.run_results_v3._execution_for_request") as body,
        patch("simulate.views.run_results_v3.build_evaluation_catalog") as catalog,
    ):
        response = _as(api_client, key, "post", path, {})
    assert response.status_code == 403
    assert not response.streaming
    assert response.json()["code"] == "mcp_key_route_refused"
    body.assert_not_called()
    catalog.assert_not_called()
    assert _stamp(job) is not None


@pytest.mark.parametrize(
    "method, route",
    [
        ("post", "/simulate/api/rl/v1/call"),
        ("get", "/simulate/api/rl/v1/tools"),
        ("post", "/simulate/api/rl/v1/create_session"),
        ("get", "/simulate/api/rl/v1/check_key"),
    ],
)
def test_mcp_key_is_refused_on_trainer_routes_before_any_relay(
    api_client, user, workspace, method, route
):
    key = _api_key(user, workspace, "mcp")
    with (
        patch("simulate.services.rl_sessions._upstream") as upstream,
        patch("simulate.services.rl_sessions.live_session") as live,
    ):
        response = getattr(api_client, method)(
            route,
            {},
            format="json",
            HTTP_X_API_KEY=f"{key.api_key}:{key.secret_key}",
        )
    assert response.status_code == 403
    assert response.json()["code"] == "mcp_key_route_refused"
    upstream.assert_not_called()
    live.assert_not_called()


def test_relay_releases_the_upstream_even_if_its_response_is_never_iterated():
    from simulate.services import rl_sessions

    upstream = Mock(status_code=200, headers={"Content-Type": "text/event-stream"})
    with patch.object(
        rl_sessions, "_send_upstream", return_value=(upstream, b"", False)
    ):
        response = rl_sessions.relay(
            SimpleNamespace(id=uuid4()), "GET", "retail/tools", b""
        )
    assert upstream.close in response._resource_closers
    # What Django's close() runs, without its request_finished signal.
    for closer in response._resource_closers:
        closer()
    upstream.close.assert_called()
    upstream.iter_content.assert_not_called()


def test_closing_mark_no_longer_replaces_a_stream_but_still_withholds_on_failure():
    from django.http import StreamingHttpResponse
    from django.test import RequestFactory

    from tfc.middleware.workspace_context import WorkspaceContextMiddleware

    def body():
        raise AssertionError("the body was read")
        yield b""  # pragma: no cover

    middleware = WorkspaceContextMiddleware(lambda request: None)
    request = RequestFactory().get("/tracer/users/")
    stream = StreamingHttpResponse(body())
    request._close_mcp_key_read = Mock()
    assert middleware.process_response(request, stream) is stream
    request._close_mcp_key_read.assert_called_once_with()

    request._close_mcp_key_read = Mock(side_effect=RuntimeError("closing mark failed"))
    withheld = middleware.process_response(request, StreamingHttpResponse(body()))
    assert withheld.status_code == 503
    assert not withheld.streaming


def test_refusal_applies_to_dedicated_mcp_keys_only():
    from rest_framework.exceptions import PermissionDenied

    from accounts.permissions import RefusesMcpKey

    permission = RefusesMcpKey()
    for kind in ("user", "system", "coding_agent", "rl_trainer"):
        request = SimpleNamespace(org_api_key=SimpleNamespace(type=kind))
        assert permission.has_permission(request, None) is True
    assert permission.has_permission(SimpleNamespace(), None) is True
    with pytest.raises(PermissionDenied) as refused:
        permission.has_permission(
            SimpleNamespace(org_api_key=SimpleNamespace(type="mcp")), None
        )
    assert refused.value.get_codes() == "mcp_key_route_refused"


# Every streaming or file response outside tests, by file and enclosing function,
# and how a dedicated MCP key is kept from a body read after its closing mark.
# "trainer": TrainerApiKeyAuthentication refuses the key before the view runs.
# "reading_model": ReadingModelAuthentication accepts only sandbox reading-model tokens.
# "media_cookie": AttachmentMediaView uses SameSite=Strict playback cookies, not API keys.
# "helper": shared CSV helper with no direct route.
STREAMING_SITES = {
    "agentcc/views/gateway.py::AgentccGatewayViewSet.test_playground_stream": "refused",
    "agentcc/views/managed_credits.py::_csv_response": "refused",
    "agentcc/views/mcp_tool_calls.py::MCPToolCallExportView.get": "refused",
    "agentcc/views/request_log.py::AgentccRequestLogViewSet.export": "refused",
    "model_hub/utils/kb_download.py::download_knowledge_base_file": "refused",
    "model_hub/views/annotation_queues.py::AnnotationQueueViewSet.export_download": "refused",
    "model_hub/views/develop_dataset.py::DownloadDatasetView.get": "refused",
    "model_hub/views/develop_dataset.py::DownloadComparisonDatasetView.post": "refused",
    "model_hub/views/experiments.py::DownloadExperimentsView.get": "refused",
    "simulate/services/rl_sessions.py::relay": "trainer",
    "simulate/views/reading_model.py::AgentReadingModelView.post": "reading_model",
    "simulate/views/rl_front_door.py::CreateSessionView.post": "trainer",
    "simulate/views/run_results_v3.py::RunExportV3View.post": "refused",
    "tfc/services/csv_export.py::ExportService.build_streaming_csv_response": "helper",
    "tracer/views/attachment_media.py::media_response": "media_cookie",
    "tracer/views/instant_eval_scale.py::InstantEvalExportView.get": "refused",
    "tracer/views/project_version.py::ProjectVersionView.get_export_data": "allowed",
    "tracer/views/trace.py::UsersView.get": "allowed",
}
_STREAM_CONSTRUCTORS = {
    "StreamingHttpResponse",
    "IncrementalStreamingHttpResponse",
    "FileResponse",
    "DatasetCSVFileResponse",
    "_StorageStreamingResponse",
}
_STREAM_NEEDLES = (*_STREAM_CONSTRUCTORS, "text/event-stream")
_SKIPPED_DIRS = {"venv", "node_modules", "__pycache__", "site-packages"}
# Fixed, so every worker collects the same test ids.
_ID = "00000000-0000-4000-8000-000000000001"


def _is_stream(call):
    func = call.func
    name = getattr(func, "id", None) or getattr(func, "attr", None)
    if name in _STREAM_CONSTRUCTORS:
        return True
    return any(
        keyword.arg == "content_type"
        and isinstance(keyword.value, ast.Constant)
        and str(keyword.value.value).startswith("text/event-stream")
        for keyword in call.keywords
    )


def _stream_calls(node, scope=()):
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield from _stream_calls(child, (*scope, child.name))
            continue
        if isinstance(child, ast.Call) and _is_stream(child):
            yield ".".join(scope)
        yield from _stream_calls(child, scope)


def test_every_streaming_response_is_classified_for_mcp_keys():
    root = Path(__file__).resolve().parents[2]
    found = set()
    for directory, subdirectories, files in os.walk(root):
        if "pyvenv.cfg" in files:
            # A virtualenv: Django's own FileResponse lives in it.
            subdirectories[:] = []
            continue
        subdirectories[:] = [
            name
            for name in subdirectories
            if name not in _SKIPPED_DIRS and not name.startswith((".", "test"))
        ]
        for name in files:
            if name.startswith("test") or name == "conftest.py":
                continue
            if not name.endswith(".py"):
                continue
            path = Path(directory, name)
            source = path.read_text(encoding="utf-8", errors="replace")
            if not any(needle in source for needle in _STREAM_NEEDLES):
                continue
            relative = path.relative_to(root).as_posix()
            tree = ast.parse(source)
            found.update(f"{relative}::{scope}" for scope in _stream_calls(tree))
    # A new streaming view must be refused for MCP keys or proven and allow-listed.
    assert found == set(STREAMING_SITES)


@pytest.mark.parametrize(
    "path, method, handler, expected",
    [
        (
            f"/simulate/v3/test-executions/{_ID}/export/",
            "post",
            "simulate.views.run_results_v3.RunExportV3View.post",
            "refused",
        ),
        (
            f"/model-hub/develops/{_ID}/download_dataset/",
            "get",
            "model_hub.views.develop_dataset.DownloadDatasetView.get",
            "refused",
        ),
        (
            f"/model-hub/datasets/{_ID}/compare-datasets/download/",
            "post",
            "model_hub.views.develop_dataset.DownloadComparisonDatasetView.post",
            "refused",
        ),
        (
            f"/model-hub/experiments/{_ID}/download/",
            "get",
            "model_hub.views.experiments.DownloadExperimentsView.get",
            "refused",
        ),
        (
            f"/model-hub/experiments/v2/{_ID}/download/",
            "get",
            "model_hub.views.experiments.DownloadExperimentsView.get",
            "refused",
        ),
        (
            f"/model-hub/kb/{_ID}/download-file/",
            "get",
            "model_hub.views.kb.KnowledgeBaseViewSet.download_file",
            "refused",
        ),
        (
            "/agentcc/request-logs/export/",
            "get",
            "agentcc.views.request_log.AgentccRequestLogViewSet.export",
            "refused",
        ),
        (
            "/tracer/instant-eval/export/",
            "get",
            "tracer.views.instant_eval_scale.InstantEvalExportView.get",
            "refused",
        ),
        (
            "/tracer/instant-eval/export/",
            "post",
            "tracer.views.instant_eval_scale.InstantEvalExportView.post",
            "refused",
        ),
        (
            "/tracer/project-version/get_export_data/",
            "post",
            "tracer.views.project_version.ProjectVersionView.get_export_data",
            "allowed",
        ),
        ("/tracer/users/", "get", "tracer.views.trace.UsersView.get", "allowed"),
        # Sibling actions of a refused export keep serving MCP keys.
        (
            "/agentcc/request-logs/",
            "get",
            "agentcc.views.request_log.AgentccRequestLogViewSet.list",
            "sibling",
        ),
        (
            f"/model-hub/kb/{_ID}/",
            "get",
            "model_hub.views.kb.KnowledgeBaseViewSet.retrieve",
            "sibling",
        ),
    ],
)
def test_streaming_routes_refuse_mcp_keys_unless_allow_listed(
    path, method, handler, expected
):
    from django.urls import resolve

    from accounts.permissions import MCP_KEY_STREAMING_ALLOWED, RefusesMcpKey

    view = resolve(path).func
    actions = getattr(view, "actions", None)
    name = actions[method] if actions else method
    assert f"{view.cls.__module__}.{view.cls.__qualname__}.{name}" == handler
    permissions = view.initkwargs.get("permission_classes", view.cls.permission_classes)
    assert (RefusesMcpKey in permissions) == (expected == "refused")
    assert (handler in MCP_KEY_STREAMING_ALLOWED) == (expected == "allowed")


def test_allow_list_names_exactly_the_allowed_streaming_sites():
    from accounts.permissions import MCP_KEY_STREAMING_ALLOWED

    allowed = set()
    for site, how in STREAMING_SITES.items():
        if how == "allowed":
            path, scope = site.split("::")
            allowed.add(f"{path.removesuffix('.py').replace('/', '.')}.{scope}")
    assert allowed == MCP_KEY_STREAMING_ALLOWED


@pytest.mark.parametrize("fail_closing_write", [False, True])
def test_mcp_key_rest_closes_after_a_case_returning_view(
    api_client, user, workspace, environment, closing_middleware, fail_closing_write
):
    key = _api_key(user, workspace, "mcp")
    path = (
        f"/simulate/api/harness-environments/{environment.pk}/versions/suite/"
        f"{environment.suite_version_id}/members/"
    )
    finalize = APIView.finalize_response
    save = HostedHarnessJob.save
    at_response = []

    def observe_response(view, request, response, *args, **kwargs):
        result = finalize(view, request, response, *args, **kwargs)
        assert result.status_code == 200
        assert {row["scenario_key"] for row in result.data} == set(KEYS)
        at_response.append(_stamp(environment))
        return result

    def write(job, *args, **kwargs):
        if at_response and fail_closing_write:
            raise RuntimeError("closing mark failed")
        return save(job, *args, **kwargs)

    with (
        patch.object(APIView, "finalize_response", observe_response),
        patch.object(HostedHarnessJob, "save", write),
    ):
        read = _as(api_client, key, "get", path)
    [opened] = at_response
    assert opened is not None
    if fail_closing_write:
        assert read.status_code == 503
        assert all(key.encode() not in read.content for key in KEYS)
        assert _stamp(environment) == opened
    else:
        assert read.status_code == 200
        assert {row["scenario_key"] for row in read.json()} == set(KEYS)
        assert _stamp(environment) > opened


def test_mcp_key_rest_is_refused_while_a_job_cannot_hold_a_stamp(
    api_client, user, workspace, environment, closing_middleware
):
    payload = {**environment.payload, "metadata": []}
    _store_payload(environment, payload)
    key = _api_key(user, workspace, "mcp")
    path = (
        f"/simulate/api/harness-environments/{environment.pk}/versions/suite/"
        f"{environment.suite_version_id}/members/"
    )
    read = _as(api_client, key, "get", path)
    assert read.status_code == 503
    assert read.json()["code"] == "read_accounting_unavailable"
    assert all(case.encode() not in read.content for case in KEYS)
    assert _stored_row(environment)[0] == payload


@pytest.mark.parametrize("basic", [False, True])
@pytest.mark.parametrize("bound", [True, False])
def test_dedicated_mcp_key_accounts_for_org_scoped_sdk_reads(
    api_client, user, workspace, basic, bound
):
    sibling = _other_workspace(user)
    jobs = [_seeded(workspace), _seeded(sibling)]
    unrelated = _other_org_job(user)
    key = _api_key(user, workspace if bound else None, "mcp")
    if basic:
        pair = base64.b64encode(f"{key.api_key}:{key.secret_key}".encode()).decode()
        read = api_client.get("/api/public/health", HTTP_AUTHORIZATION=f"Basic {pair}")
    else:
        read = api_client.get(
            "/sdk/api/v1/simulation/runs/",
            {"execution_id": str(uuid4())},
            HTTP_X_API_KEY=key.api_key,
            HTTP_X_SECRET_KEY=key.secret_key,
        )
    assert read.status_code == (200 if basic else 404)
    assert all(_stamp(job) is not None for job in jobs)
    assert _stamp(unrelated) is None


@pytest.mark.parametrize(
    "path",
    [
        "/api/public/traces",
        "/sdk/api/v1/simulation/runs/",
        "/simulate/api/harness-jobs/",
    ],
)
def test_mcp_oauth_bearer_is_not_an_api_session(api_client, user, workspace, path):
    job = _seeded(workspace)
    token, _ = generate_oauth_token(
        user.pk,
        user.organization_id,
        workspace.pk,
        "test",
        sorted(FULL),
        session_hash=user.get_session_auth_hash(),
    )
    assert api_client.get(path, HTTP_AUTHORIZATION=f"Bearer {token}").status_code == 401
    assert _stamp(job) is None
