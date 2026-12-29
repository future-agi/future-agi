import copy
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from simulate.models import HarnessNudge, HostedHarnessAttempt, HostedHarnessJob
from simulate.services.agent_compatibility import compare_contracts
from simulate.services.harness_versioning import first_build, nudges
from simulate.services.hosted_harness import BUILD_PIN_KEY, HostedHarnessError
from simulate.tests.test_harness_agent_versions import _a1, _create, _shared
from simulate.tests.test_harness_agent_versions import (
    scheduled as scheduled,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_versioning_backfill import (
    storage as storage,  # noqa: F401 - fixture
)

BASE = "/simulate/api/harness-environments"


@pytest.fixture(autouse=True)
def nudges_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_VERSIONING_NUDGES_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False


def _tool(name, **arg_types):
    return {"name": name, "args": list(arg_types), "arg_types": arg_types}


def _contract(tools=(), rules=(), commit="a"):
    return {
        "reading_inputs": {"commit": commit},
        "tools": list(tools),
        "hard_constraints": list(rules),
    }


def _checked(version):
    from simulate.models import HarnessAgentVersionRuntime

    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=version
    ).update(preflight_status="passed")
    return version


def _stopped_first_build(user, workspace, storage, key):
    [environment] = _shared(user, workspace, storage, key, count=1)
    a1 = _a1(environment)
    a2 = _checked(_create(a1, environment, secret_values={"OPENAI_API_KEY": "v2"}))
    environment.refresh_from_db()
    payload = copy.deepcopy(environment.payload)
    payload.setdefault("metadata", {})[BUILD_PIN_KEY] = str(a1.id)
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        state=HostedHarnessJob.State.FAILED,
        environment_version=None,
        suite_version=None,
        payload=payload,
        failure={"domain": "agent", "code": "health_check_failed", "retryable": True},
    )
    HostedHarnessAttempt.no_workspace_objects.filter(job=environment).update(
        cleanup_verified_at=timezone.now()
    )
    environment.refresh_from_db()
    return environment, a1, a2


def _cards(environment, **filters):
    return list(
        HarnessNudge.no_workspace_objects.filter(
            job=environment, facts__first_build=True, **filters
        ).order_by("created_at")
    )


def _offered(user, workspace, storage, key, reuse=None):
    environment, a1, a2 = _stopped_first_build(user, workspace, storage, key)
    assert nudges.reconcile_environment_nudges(environment.id) == "first_build"
    [card] = _cards(environment)
    if reuse is not None:
        HarnessNudge.no_workspace_objects.filter(id=card.id).update(
            facts={**card.facts, "reuse": reuse}
        )
        card.refresh_from_db()
    return environment, a1, a2, card


def _answering(retry=None):
    stack = ExitStack()
    stack.enter_context(
        patch("simulate.services.harness_usage.require_harness_authoring")
    )
    stack.enter_context(
        patch("simulate.services.harness_build_retry._refuse_while_workflow_exits")
    )
    stack.enter_context(
        patch(
            "simulate.services.hosted_harness_ingress._public_base_url",
            return_value="https://app.example.com",
        )
    )
    mocked = stack.enter_context(
        patch(
            "simulate.services.harness_build_retry.retry_failed_build",
            **(retry or {}),
        )
    )
    reading = stack.enter_context(
        patch("simulate.services.agent_versions._start_contract_reading")
    )
    return stack, mocked, reading


KEEP = {
    "status": "keep",
    "runs_again_from": "validation",
    "steps_again": ["validation", "checks"],
    "reason": "same_reading",
}


class TestCompareContracts:
    def test_wording_alone_is_clean(self):
        before = _contract([_tool("book", date="string")], ["Never refund"])
        after = copy.deepcopy(before)
        after["tools"][0]["description"] = "Books a table"

        assert compare_contracts(before, after)["status"] == "clean"

    def test_a_new_tool_a_changed_argument_and_a_new_rule_are_named(self):
        before = _contract([_tool("book", date="string")], ["Never refund"])

        added = _contract(
            [_tool("book", date="string"), _tool("cancel", id="string")],
            ["Never refund"],
        )
        changed = _contract([_tool("book", date="integer")], ["Never refund"])
        ruled = _contract(
            [_tool("book", date="string")], ["Never refund", "Ask for an ID"]
        )

        assert compare_contracts(before, added)["status"] == "new_tool"
        assert compare_contracts(before, changed)["status"] == (
            "tool_removed_or_changed"
        )
        assert compare_contracts(before, ruled)["status"] == "new_rule"


class TestDecideReuse:
    def _decide(
        self, *, review, contract, point="validation", previous=None, read=None
    ):
        environment = SimpleNamespace(id="env", payload={})
        base = SimpleNamespace(id="v1")
        new = SimpleNamespace(id="v2")
        with (
            patch(
                "simulate.services.harness_design_review.stored_review",
                return_value=review,
            ),
            patch(
                "simulate.services.harness_design_review.review_applies",
                return_value=True,
            ),
            patch(
                "simulate.services.agent_contracts.stored_read_contract",
                return_value=contract,
            ),
            patch(
                "simulate.services.agent_contracts.read_contract",
                return_value=read,
            ),
            patch("simulate.services.harness_agent_versions._side_row"),
            patch(
                "simulate.services.harness_build_retry.resume_point",
                return_value=point,
            ),
        ):
            return first_build.decide_reuse(environment, base, new, previous=previous)

    def _approved(self, contract):
        from simulate.services.agent_contracts import reading_digest

        return {
            "status": "approved",
            "agent_version_id": "v1",
            "reviewed_contract_key": "environment-contracts/o/e/x.json",
            "source_reading": reading_digest(contract),
        }

    def test_the_same_reading_keeps_the_design_and_resumes_from_the_checkpoint(self):
        contract = _contract([_tool("book", date="string")])

        reuse = self._decide(review=self._approved(contract), contract=contract)

        assert reuse == {
            "status": "keep",
            "runs_again_from": "validation",
            "steps_again": ["validation", "checks"],
            "reason": "same_reading",
        }

    def test_a_new_reading_with_the_same_tools_and_rules_keeps(self):
        before = _contract([_tool("book", date="string")], ["Never refund"])
        after = _contract([_tool("book", date="string")], ["Never refund"], "b")

        reuse = self._decide(
            review=self._approved(before), contract=after, point="world", read=before
        )

        assert reuse["status"] == "keep"
        assert reuse["reason"] == "no_tool_or_rule_change"
        assert reuse["steps_again"] == ["world", "scenarios", "validation", "checks"]

    def test_changed_tools_start_over_and_design_again(self):
        before = _contract([_tool("book", date="string")])
        after = _contract([_tool("book", date="integer")], commit="b")

        reuse = self._decide(review=self._approved(before), contract=after, read=before)

        assert reuse == {
            "status": "start_over",
            "runs_again_from": "start",
            "steps_again": [
                "reading",
                "design",
                "world",
                "scenarios",
                "validation",
                "checks",
            ],
            "reason": "tool_removed_or_changed",
        }

    def test_no_reading_of_the_version_is_checking(self):
        before = _contract([_tool("book", date="string")])

        reuse = self._decide(review=self._approved(before), contract=None)

        assert reuse["status"] == "checking"
        assert reuse["runs_again_from"] is None

    def test_a_reading_that_failed_is_not_asked_for_again(self):
        before = _contract([_tool("book", date="string")])
        previous = {
            "status": "start_over",
            "runs_again_from": "start",
            "steps_again": ["reading"],
            "reason": first_build.VERSION_NOT_READ,
        }

        reuse = self._decide(
            review=self._approved(before), contract=None, previous=previous
        )

        assert reuse == previous

    def test_keeping_with_nothing_to_resume_starts_over(self):
        contract = _contract([_tool("book", date="string")])

        reuse = self._decide(
            review=self._approved(contract), contract=contract, point="start"
        )

        assert reuse["status"] == "start_over"
        assert reuse["reason"] == "nothing_kept"

    def test_a_failed_reading_starts_over(self):
        reuse = self._decide(
            review={"status": "reading_failed", "agent_version_id": "v1"},
            contract=None,
        )

        assert reuse["status"] == "start_over"
        assert reuse["reason"] == "reading_failed"


@pytest.mark.django_db
class TestOffer:
    def test_a_stopped_first_build_is_offered_the_newer_passed_version(
        self, user, workspace, storage, scheduled, auth_client
    ):
        environment, a1, a2, card = _offered(user, workspace, storage, "fb-offer")

        assert card.state == "pending"
        assert card.target == "environment"
        assert card.trigger_agent_version_id == a2.id
        assert card.base_agent_version_id == a1.id
        assert card.base_environment_version_id is None
        assert card.facts["first_build"] is True
        assert card.facts["reuse"]["status"] in ("keep", "start_over")
        body = auth_client.get(f"{BASE}/{environment.id}/nudges/").json()
        [item] = [one for one in body if one["id"] == str(card.id)]
        assert item["facts"]["first_build"] is True
        assert set(item["facts"]["reuse"]) == {
            "status",
            "runs_again_from",
            "steps_again",
            "reason",
        }

    def test_one_offer_stands_and_a_reconcile_does_not_raise_another(
        self, user, workspace, storage, scheduled
    ):
        environment, _a1, _a2, card = _offered(user, workspace, storage, "fb-once")

        nudges.reconcile_environment_nudges(environment.id)

        assert [one.id for one in _cards(environment)] == [card.id]

    def test_a_skipped_offer_is_not_raised_again(
        self, user, workspace, storage, scheduled
    ):
        environment, _a1, _a2, card = _offered(user, workspace, storage, "fb-skip")
        nudges.answer_nudge(environment, card.id, answer="no", user=user)

        nudges.reconcile_environment_nudges(environment.id)

        assert [one.state for one in _cards(environment)] == ["answered_no"]

    @pytest.mark.parametrize(
        "state", [HostedHarnessJob.State.RUNNING, HostedHarnessJob.State.QUEUED]
    )
    def test_a_build_still_running_is_not_offered(
        self, user, workspace, storage, scheduled, state
    ):
        environment, _a1, _a2 = _stopped_first_build(
            user, workspace, storage, f"fb-run-{state}"
        )
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            state=state
        )

        assert not first_build.never_built_failed(
            HostedHarnessJob.no_workspace_objects.get(id=environment.id)
        )
        nudges.reconcile_environment_nudges(environment.id)

        assert _cards(environment) == []

    def test_a_built_environment_gets_no_first_build_offer(
        self, user, workspace, storage, scheduled
    ):
        [environment] = _shared(user, workspace, storage, "fb-built", count=1)
        a1 = _a1(environment)
        _checked(_create(a1, environment, secret_values={"OPENAI_API_KEY": "v2"}))
        environment.refresh_from_db()

        assert not first_build.never_built_failed(environment)
        nudges.reconcile_environment_nudges(environment.id)

        assert _cards(environment) == []

    def test_a_version_that_passes_preflight_is_offered_to_a_stopped_first_build(
        self, user, workspace, storage, scheduled
    ):
        environment, a1, a2 = _stopped_first_build(user, workspace, storage, "fb-raise")

        nudge = nudges.raise_environment_nudge(
            environment.id, a2.id, default_moved=False
        )

        [card] = _cards(environment)
        assert nudge is not None and nudge.id == card.id
        assert card.state == "pending"
        assert card.trigger_agent_version_id == a2.id
        assert card.base_agent_version_id == a1.id

    def test_a_build_that_landed_closes_its_open_offer(
        self, user, workspace, storage, scheduled
    ):
        [built] = _shared(user, workspace, storage, "fb-landed-built", count=1)
        environment, _a1, _a2, card = _offered(user, workspace, storage, "fb-landed")
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            state=HostedHarnessJob.State.COMPLETED,
            environment_version_id=built.environment_version_id,
        )

        first_build.close_stale_cards(environment.id)

        card.refresh_from_db()
        assert card.state == "replaced"

    def test_a_version_with_no_reading_is_read_and_its_card_waits(
        self, user, workspace, storage, scheduled, django_capture_on_commit_callbacks
    ):
        environment, _a1, a2 = _stopped_first_build(user, workspace, storage, "fb-chk")
        checking = {
            "status": "checking",
            "runs_again_from": None,
            "steps_again": [],
            "reason": "reading_version",
        }
        with (
            patch.object(first_build, "decide_reuse", return_value=checking),
            patch(
                "simulate.services.agent_versions._start_contract_reading"
            ) as reading,
            django_capture_on_commit_callbacks(execute=True),
        ):
            nudges.reconcile_environment_nudges(environment.id)

        reading.assert_called_once_with(str(a2.id))
        [card] = _cards(environment)
        assert card.facts["reuse"]["status"] == "checking"

        first_build.after_version_read(a2.id, read=False)

        card.refresh_from_db()
        assert card.facts["reuse"]["status"] == "start_over"
        assert card.facts["reuse"]["reason"] == first_build.VERSION_NOT_READ

    def test_a_reading_that_lands_refreshes_its_card(
        self, user, workspace, storage, scheduled
    ):
        environment, _a1, a2, _card = _offered(
            user,
            workspace,
            storage,
            "fb-read",
            reuse={
                "status": "checking",
                "runs_again_from": None,
                "steps_again": [],
                "reason": "reading_version",
            },
        )

        with patch.object(nudges, "schedule_reconcile") as reconcile:
            first_build.after_version_read(a2.id, read=True)

        reconcile.assert_called_once_with(environment.id)


@pytest.mark.django_db
class TestAnswer:
    def test_yes_on_keep_moves_the_default_and_pin_and_resumes_from_the_checkpoint(
        self, user, workspace, storage, scheduled
    ):
        from simulate.services import harness_agent_versions

        environment, _a1, a2, card = _offered(
            user, workspace, storage, "fb-keep", reuse=KEEP
        )
        stack, retry, reading = _answering(
            {"side_effect": lambda job, **_: (job, "validation")}
        )
        with (
            stack,
            patch.object(
                harness_agent_versions,
                "apply_agent_version",
                wraps=harness_agent_versions.apply_agent_version,
            ) as applied,
        ):
            item = nudges.answer_nudge(
                environment, card.id, answer="yes", user=user, request=object()
            )

        environment.refresh_from_db()
        metadata = environment.payload["metadata"]
        assert environment.agent_version_id == a2.id
        assert metadata[BUILD_PIN_KEY] == str(a2.id)
        assert metadata[harness_agent_versions.HAND_MOVE_KEY]["to"] == str(a2.id)
        assert first_build.BASE_KEY not in metadata
        if applied.called:
            assert applied.call_args.args[1].agent_version_id == a2.id
        assert retry.call_args.kwargs["start_over"] is False
        reading.assert_not_called()
        assert item["state"] == "applied"
        card.refresh_from_db()
        assert card.summary["runs_again_from"] == "validation"
        assert card.answered_by_id == user.id

    def test_yes_on_start_over_drops_what_was_frozen_and_starts_from_step_one(
        self, user, workspace, storage, scheduled
    ):
        environment, _a1, a2, card = _offered(
            user,
            workspace,
            storage,
            "fb-over",
            reuse={
                "status": "start_over",
                "runs_again_from": "start",
                "steps_again": ["reading", "world", "scenarios", "checks"],
                "reason": "new_tool",
            },
        )
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            payload={
                **environment.payload,
                "metadata": {
                    **environment.payload["metadata"],
                    "authoring_object_key": "harness/authoring/old.tar.gz",
                },
            }
        )
        stack, retry, _reading = _answering(
            {"side_effect": lambda job, **_: (job, "start")}
        )
        with stack:
            item = nudges.answer_nudge(
                environment, card.id, answer="yes", user=user, request=object()
            )

        environment.refresh_from_db()
        assert environment.agent_version_id == a2.id
        assert "authoring_object_key" not in environment.payload["metadata"]
        assert retry.call_args.kwargs["start_over"] is True
        assert item["state"] == "applied"

    def test_yes_while_checking_is_refused(self, user, workspace, storage, scheduled):
        environment, a1, _a2, card = _offered(
            user,
            workspace,
            storage,
            "fb-wait",
            reuse={
                "status": "checking",
                "runs_again_from": None,
                "steps_again": [],
                "reason": "reading_version",
            },
        )
        stack, retry, _reading = _answering()
        with stack, pytest.raises(HostedHarnessError) as refused:
            nudges.answer_nudge(
                environment, card.id, answer="yes", user=user, request=object()
            )

        assert (refused.value.code, refused.value.status_code) == (
            "first_build_still_checking",
            409,
        )
        retry.assert_not_called()
        environment.refresh_from_db()
        assert environment.agent_version_id == a1.id

    def test_yes_once_the_build_runs_again_is_refused(
        self, user, workspace, storage, scheduled
    ):
        environment, _a1, _a2, card = _offered(
            user, workspace, storage, "fb-gone", reuse=KEEP
        )
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            state=HostedHarnessJob.State.RUNNING
        )
        stack, retry, _reading = _answering()
        with stack, pytest.raises(HostedHarnessError) as refused:
            nudges.answer_nudge(
                environment, card.id, answer="yes", user=user, request=object()
            )

        assert refused.value.code == "first_build_not_stopped"
        retry.assert_not_called()

    def test_a_retry_that_could_not_start_leaves_the_card_open(
        self, user, workspace, storage, scheduled
    ):
        environment, _a1, _a2, card = _offered(
            user, workspace, storage, "fb-503", reuse=KEEP
        )
        stack, _retry, _reading = _answering(
            {
                "side_effect": HostedHarnessError(
                    "scheduler_unavailable", "later", status_code=503
                )
            }
        )
        with stack, pytest.raises(HostedHarnessError):
            nudges.answer_nudge(
                environment, card.id, answer="yes", user=user, request=object()
            )

        card.refresh_from_db()
        assert card.state == "pending"

    @pytest.mark.parametrize("with_sandbox", [False, True])
    def test_first_build_offer_browser_gate_respects_browser_sandbox(
        self, user, workspace, storage, scheduled, with_sandbox
    ):
        from simulate.services.agent_setup import store_agent
        from simulate.tests.test_agent_setup_service import source_agent

        environment, _a1, a2, card = _offered(
            user,
            workspace,
            storage,
            f"fb-browser-{'on' if with_sandbox else 'off'}",
            reuse=KEEP,
        )
        assert store_agent(
            agent_version_id=a2.id,
            agent=source_agent(
                extension={
                    "contract": {
                        "modality": "chat",
                        "environment_needs": ["browser"],
                    }
                }
            ),
            sdk_version="0.2.3",
        )
        if with_sandbox:
            HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
                payload={
                    **(environment.payload or {}),
                    "metadata": {
                        **((environment.payload or {}).get("metadata") or {}),
                        "surface_works_by": "page",
                        "browser_local_world": True,
                    },
                }
            )
            environment.refresh_from_db()

        stack, retry, _reading = _answering(
            {"side_effect": lambda job, **_: (job, "start")}
        )
        if with_sandbox:
            with stack:
                item = nudges.answer_nudge(
                    environment, card.id, answer="yes", user=user, request=object()
                )
            assert item["state"] == "applied"
            retry.assert_called_once()
        else:
            with stack, pytest.raises(HostedHarnessError) as refused:
                nudges.answer_nudge(
                    environment, card.id, answer="yes", user=user, request=object()
                )
            assert (refused.value.code, refused.value.status_code) == (
                "agent_type_unsupported",
                409,
            )
            retry.assert_not_called()


@pytest.mark.django_db
class TestMakeDefault:
    def test_a_stopped_first_build_moves_its_default_and_build_pin(
        self, user, workspace, storage, scheduled, auth_client
    ):
        environment, a1, a2 = _stopped_first_build(user, workspace, storage, "fb-md")

        response = auth_client.post(
            f"{BASE}/{environment.id}/versions/agent/{a2.id}/default/",
            {"expected_default_id": str(a1.id)},
            format="json",
        )

        assert response.status_code == 200, response.content
        environment.refresh_from_db()
        metadata = environment.payload["metadata"]
        assert environment.agent_version_id == a2.id
        assert metadata[BUILD_PIN_KEY] == str(a2.id)
        assert metadata[first_build.BASE_KEY] == str(a1.id)

    def test_a_building_environment_is_still_refused(
        self, user, workspace, storage, scheduled, auth_client
    ):
        environment, a1, a2 = _stopped_first_build(
            user, workspace, storage, "fb-md-busy"
        )
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            state=HostedHarnessJob.State.RUNNING
        )

        response = auth_client.post(
            f"{BASE}/{environment.id}/versions/agent/{a2.id}/default/",
            {"expected_default_id": str(a1.id)},
            format="json",
        )

        assert response.status_code == 409
        assert response.json()["error"] == "environment_busy"
        environment.refresh_from_db()
        assert environment.agent_version_id == a1.id
        assert environment.payload["metadata"][BUILD_PIN_KEY] == str(a1.id)

    def test_after_make_default_the_card_offers_the_new_default_from_the_old_base(
        self, user, workspace, storage, scheduled, auth_client
    ):
        environment, a1, a2 = _stopped_first_build(
            user, workspace, storage, "fb-md-card"
        )
        auth_client.post(
            f"{BASE}/{environment.id}/versions/agent/{a2.id}/default/",
            {"expected_default_id": str(a1.id)},
            format="json",
        )

        nudges.reconcile_environment_nudges(environment.id)

        [card] = _cards(environment, state="pending")
        assert card.trigger_agent_version_id == a2.id
        assert card.base_agent_version_id == a1.id
        assert card.facts["agent_default_moved"] is True


CHECKING = {
    "status": "checking",
    "runs_again_from": None,
    "steps_again": [],
    "reason": "reading_version",
}
START_OVER = {
    "status": "start_over",
    "runs_again_from": "start",
    "steps_again": ["reading", "world", "scenarios", "validation", "checks"],
    "reason": "new_tool",
}


def _made_default(auth_client, user, workspace, storage, key, **metadata):
    environment, a1, a2 = _stopped_first_build(user, workspace, storage, key)
    if metadata:
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            payload={
                **environment.payload,
                "metadata": {**environment.payload["metadata"], **metadata},
            }
        )
    response = auth_client.post(
        f"{BASE}/{environment.id}/versions/agent/{a2.id}/default/",
        {"expected_default_id": str(a1.id)},
        format="json",
    )
    assert response.status_code == 200, response.content
    environment.refresh_from_db()
    return environment, a1, a2


def _retrying(**decide):
    stack = ExitStack()
    stack.enter_context(
        patch("simulate.services.harness_usage.require_harness_authoring")
    )
    stack.enter_context(
        patch("simulate.services.harness_build_retry._refuse_while_workflow_exits")
    )
    queued = stack.enter_context(
        patch(
            "simulate.services.harness_build_retry._queue_and_start",
            side_effect=lambda job, **kwargs: (
                job,
                "start" if kwargs["start_over"] else "validation",
                None,
            ),
        )
    )
    decided = stack.enter_context(patch.object(first_build, "decide_reuse", **decide))
    reading = stack.enter_context(
        patch("simulate.services.agent_versions._start_contract_reading")
    )
    removed = stack.enter_context(patch("simulate.services.harness_releases._remove"))
    return stack, queued, decided, reading, removed


def _retry(environment, user, start_over=False):
    from simulate.services.harness_build_retry import retry_failed_build

    return retry_failed_build(
        HostedHarnessJob.no_workspace_objects.get(id=environment.id),
        user=user,
        base_url="https://app.example.com",
        request=object(),
        start_over=start_over,
    )


@pytest.mark.django_db
class TestPlainRetryAfterMakeDefault:
    @pytest.fixture(autouse=True)
    def nudges_off(self, settings):
        settings.HARNESS_VERSIONING_NUDGES_ENABLED = False

    def test_keep_carries_the_design_and_resumes_with_the_card_switched_off(
        self, user, workspace, storage, scheduled, auth_client
    ):
        from simulate.services.harness_design_review import REVIEW_KEY

        environment, a1, a2 = _made_default(
            auth_client, user, workspace, storage, "fb-plain-keep"
        )
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            payload={
                **environment.payload,
                "metadata": {
                    **environment.payload["metadata"],
                    REVIEW_KEY: {"status": "approved", "agent_version_id": str(a1.id)},
                },
            }
        )
        stack, queued, decided, reading, _removed = _retrying(return_value=KEEP)
        with stack:
            _job, point = _retry(environment, user)

        assert not nudges.nudges_enabled()
        assert _cards(environment) == []
        assert decided.call_args.args[1].id == a1.id
        assert decided.call_args.args[2].id == a2.id
        assert queued.call_args.kwargs["start_over"] is False
        assert point == "validation"
        reading.assert_not_called()
        environment.refresh_from_db()
        metadata = environment.payload["metadata"]
        assert metadata[REVIEW_KEY]["agent_version_id"] == str(a2.id)
        assert metadata[REVIEW_KEY]["carried_from_agent_version_id"] == str(a1.id)
        assert first_build.BASE_KEY not in metadata
        assert metadata[BUILD_PIN_KEY] == str(a2.id)

    def test_start_over_drops_the_checkpoint_and_frozen_build_of_the_old_version(
        self, user, workspace, storage, scheduled, auth_client
    ):
        from simulate.services.harness_build_checkpoint import BUILD_CHECKPOINT_KEY

        environment, _a1, _a2 = _made_default(
            auth_client,
            user,
            workspace,
            storage,
            "fb-plain-over",
            authoring_object_key="harness/authoring/old.tar.gz",
        )
        checkpoint = (
            f"harness-build-checkpoints/{environment.organization_id}"
            f"/{environment.id}/old.tar.gz"
        )
        environment.payload["metadata"][BUILD_CHECKPOINT_KEY] = {
            "object_key": checkpoint,
            "resume_stage": "validation",
        }
        environment.save(update_fields=["payload"])
        stack, queued, _decided, _reading, removed = _retrying(return_value=START_OVER)
        with stack:
            _job, point = _retry(environment, user)

        assert queued.call_args.kwargs["start_over"] is True
        assert point == "start"
        removed.assert_called_once_with(checkpoint)
        environment.refresh_from_db()
        metadata = environment.payload["metadata"]
        assert "authoring_object_key" not in metadata
        assert BUILD_CHECKPOINT_KEY not in metadata
        assert first_build.BASE_KEY not in metadata

    def test_a_version_not_read_yet_is_refused_and_read_then_starts_over_if_it_fails(
        self, user, workspace, storage, scheduled, auth_client
    ):
        environment, _a1, a2 = _made_default(
            auth_client, user, workspace, storage, "fb-plain-chk"
        )
        stack, queued, _decided, reading, _removed = _retrying(
            side_effect=lambda job, base, new, previous=None: previous or CHECKING
        )
        with stack:
            with pytest.raises(HostedHarnessError) as refused:
                _retry(environment, user)

            assert (refused.value.code, refused.value.status_code) == (
                "first_build_still_checking",
                409,
            )
            reading.assert_called_once_with(str(a2.id))
            queued.assert_not_called()
            environment.refresh_from_db()
            assert first_build.BASE_KEY in environment.payload["metadata"]

            first_build.after_version_read(a2.id, read=False)
            environment.refresh_from_db()
            assert environment.payload["metadata"][first_build.UNREAD_KEY] == str(a2.id)

            _job, point = _retry(environment, user)

        assert queued.call_args.kwargs["start_over"] is True
        assert point == "start"
        environment.refresh_from_db()
        assert first_build.UNREAD_KEY not in environment.payload["metadata"]

    def test_a_reviewed_build_that_must_start_over_reads_its_design_again_on_v2(
        self,
        user,
        workspace,
        storage,
        scheduled,
        auth_client,
        django_capture_on_commit_callbacks,
    ):
        from simulate.services.harness_design_review import READING, REVIEW_KEY

        environment, a1, a2 = _made_default(
            auth_client, user, workspace, storage, "fb-plain-redesign"
        )
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            payload={
                **environment.payload,
                "metadata": {
                    **environment.payload["metadata"],
                    REVIEW_KEY: {"status": "approved", "agent_version_id": str(a1.id)},
                },
            }
        )
        stack, queued, _decided, _reading, _removed = _retrying(return_value=START_OVER)
        with (
            stack,
            patch(
                "simulate.services.harness_design_review.review_applies",
                return_value=True,
            ),
            patch("simulate.services.connected_agent_config.refuse_unready_pin"),
            patch("simulate.services.harness_design_review._start_reading") as design,
            django_capture_on_commit_callbacks(execute=True),
        ):
            job, point = _retry(environment, user)

        assert point == "start"
        queued.assert_not_called()
        design.assert_called_once_with(str(environment.id))
        assert job.state == HostedHarnessJob.State.RECEIVED
        review = job.payload["metadata"][REVIEW_KEY]
        assert review["status"] == READING
        assert review["agent_version_id"] == str(a2.id)

    def test_asking_to_start_over_does_not_wait_for_the_reading(
        self, user, workspace, storage, scheduled, auth_client
    ):
        environment, _a1, _a2 = _made_default(
            auth_client, user, workspace, storage, "fb-plain-asked"
        )
        stack, queued, decided, reading, _removed = _retrying(return_value=CHECKING)
        with stack:
            _retry(environment, user, start_over=True)

        decided.assert_not_called()
        reading.assert_not_called()
        assert queued.call_args.kwargs["start_over"] is True

    def test_a_stopped_build_whose_default_never_moved_retries_as_before(
        self, user, workspace, storage, scheduled
    ):
        environment, _a1, _a2 = _stopped_first_build(
            user, workspace, storage, "fb-plain-unmoved"
        )
        stack, queued, decided, _reading, _removed = _retrying(return_value=CHECKING)
        with stack:
            _retry(environment, user)

        decided.assert_not_called()
        assert queued.call_args.kwargs["start_over"] is False

    def test_moving_back_to_the_base_clears_the_move(
        self, user, workspace, storage, scheduled, auth_client
    ):
        environment, a1, a2 = _made_default(
            auth_client, user, workspace, storage, "fb-plain-back"
        )

        response = auth_client.post(
            f"{BASE}/{environment.id}/versions/agent/{a1.id}/default/",
            {"expected_default_id": str(a2.id)},
            format="json",
        )

        assert response.status_code == 200, response.content
        environment.refresh_from_db()
        metadata = environment.payload["metadata"]
        assert metadata[BUILD_PIN_KEY] == str(a1.id)
        assert first_build.BASE_KEY not in metadata
        assert first_build.moved_build(environment) is None
