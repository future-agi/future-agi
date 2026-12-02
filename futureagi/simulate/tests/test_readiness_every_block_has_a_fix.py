"""What blocks a run says what to do: a failed check that names no row, every blocked
row, and an answer of blocked."""

from typing import Any

import pytest
from django.core.cache import cache
from django.utils import timezone

from simulate.models import (
    HarnessAgentVersionRuntime,
    HarnessAssembledBundle,
    HostedHarnessAttempt,
    HostedHarnessJob,
)
from simulate.services.harness_readiness import (
    catalogue,
    evidence,
    rules,
    selection,
    workers,
)
from simulate.services.harness_readiness import report as report_module
from simulate.services.harness_versioning import validation
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.test_harness_affected_scenarios import (
    LOOKUP_KEYS,
    _select,
    _ten_certified,
)
from simulate.tests.test_harness_readiness import (
    BASE,
    PRODUCTION_ONLY,
    WORLD,
    _built,
    _certify,
    _environment,
    _pairing,
    _report,
    _stopped,
    _tool,
    _with_a2,
)
from simulate.tests.test_harness_readiness_workers import (
    IN_PROCESS_DOOR,
    _bypass_call,
    _evidence,
    _limits,
)
from simulate.tests.test_harness_readiness_workers import _pairing as _worker_pairing
from simulate.tests.test_harness_versioning_assembly import _row
from simulate.tests.test_harness_versioning_backfill import storage as storage
from simulate.tests.test_harness_versioning_runs import _run

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("readiness_on")]

FAILED = {"code": "authoring_runtime_validation_failed", "source": "validation"}
REASON = "the agent did not pass this environment's checks"
ACTION = (
    "The check did not name what to change. Re-check these versions. If it fails"
    " again, rebuild this environment from this agent version, or pick the versions"
    " that last passed."
)


def _fail(environment, **error):
    HarnessAssembledBundle._base_manager.filter(id=_row(environment).id).update(
        state="failed", object_key=None, error={**FAILED, **error}
    )
    _built(environment)


class TestAFailedCheckThatNamesNoRow:
    @pytest.mark.parametrize(
        "error",
        [
            {},
            {"failed_actions": []},
            {"failed_actions": ["issue_refund"]},
            {"failed_actions": [{"reason": "live"}]},
            {"excerpt": "agent_startup_failed: no module named shop"},
            {"code": "certify_incomplete"},
        ],
        ids=["bare", "no_actions", "not_named", "no_name", "excerpt", "other_code"],
    )
    def test_it_says_what_to_do(self, user, workspace, storage, error):
        environment = _environment(user, workspace, storage, "fx-unnamed")
        _fail(environment, **error)

        report = _report(environment)

        assert report["validation"]["state"] == "failed"
        assert report["validation"]["error"]["fix"] == {
            "type": "pair_failed",
            "category": None,
            "target": None,
            "action": ACTION,
            "would": "These versions pass their check together and runs go ahead",
            "recheck": {
                "scope": "pair",
                "method": "POST",
                "path": f"{BASE}/{environment.id}/capabilities/recheck/",
            },
        }
        assert report["answer"]["reason_code"] == "pair_failed"
        assert "blocked" not in {row["status"] for row in report["rows"]}

    def test_the_api_sends_it(self, user, workspace, storage, auth_client):
        environment = _environment(user, workspace, storage, "fx-api")
        _fail(environment)

        body = auth_client.get(f"{BASE}/{environment.id}/capabilities/").json()

        assert body["validation"]["error"]["reason"] == REASON
        assert body["validation"]["error"]["fix"]["action"] == ACTION

    def test_its_recheck_starts_one(self, user, workspace, storage, auth_client):
        environment = _environment(user, workspace, storage, "fx-recheck")
        _fail(environment)
        recheck = _report(environment)["validation"]["error"]["fix"]["recheck"]

        response = getattr(auth_client, recheck["method"].lower())(
            recheck["path"], {}, format="json"
        )

        assert response.status_code == 202, response.content
        assert response.json()["validation"]["state"] == "validating"
        after = _report(environment)
        assert after["validation"]["error"] is None
        assert after["answer"]["kind"] == "validating"

    @pytest.mark.parametrize(
        ("preflight", "steps"),
        [
            (
                "passed",
                "Rebuild this environment from this agent version, or pick the"
                " versions that last passed.",
            ),
            *[
                (
                    status,
                    "Get the agent's start-up check to pass first, or pick the"
                    " versions that last passed.",
                )
                for status in ("failed", "pending")
            ],
        ],
        ids=["switched_off", "start_failed", "start_not_finished"],
    )
    def test_where_no_check_can_start_it_asks_for_none(
        self, user, workspace, storage, settings, auth_client, preflight, steps
    ):
        environment, a2 = _with_a2(user, workspace, storage, "fx-no-recheck")
        _built(environment)
        _certify(environment, storage, agent=a2)
        HarnessAssembledBundle._base_manager.filter(
            job_id=environment.id, agent_version_id=a2.id
        ).update(state="failed", object_key=None, error=FAILED)
        before = _report(environment, a2)["validation"]["error"]["fix"]
        assert before["recheck"] is not None
        if preflight == "passed":
            settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
        else:
            HarnessAgentVersionRuntime.no_workspace_objects.filter(
                agent_version=a2
            ).update(preflight_status=preflight)
        cache.clear()

        checked = _report(environment, a2)["validation"]
        started = auth_client.post(
            f"{BASE}/{environment.id}/capabilities/recheck/",
            {"agent_version_id": str(a2.id)},
            format="json",
        )

        assert started.json()["validation"]["state"] == "unavailable"
        assert checked["state"] == "failed"
        assert checked["error"]["fix"]["recheck"] is None
        assert checked["error"]["fix"]["action"] == (
            f"The check did not name what to change. {steps}"
        )

    def test_a_check_that_named_an_action_leaves_it_to_that_row(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage, "fx-named")
        _certify(environment, storage)
        _fail(
            environment, failed_actions=[{"action": "issue_refund", "reason": "live"}]
        )

        report = _report(environment)

        assert "fix" not in report["validation"]["error"]
        (routing,) = [row for row in report["rows"] if row["id"] == "tool_routing"]
        assert (routing["status"], bool(routing["fix"]["action"])) == ("blocked", True)

    @pytest.mark.parametrize(
        ("state", "error"),
        [
            ("ready", None),
            ("failed", {"code": "certify_incomplete"}),
            ("pending", {"last_attempt": {"code": validation.CHECK_UNAVAILABLE}}),
            ("pending", {"last_attempt": {"code": "x"}}),
            ("pending", None),
        ],
        ids=["ready", "a_runs_failure", "unavailable", "retry", "not_run"],
    )
    def test_no_other_ending_has_one(self, user, workspace, storage, state, error):
        environment = _environment(user, workspace, storage, "fx-other")
        fields = {"state": state, "error": error}
        if state != "ready":
            fields["object_key"] = None
        HarnessAssembledBundle._base_manager.filter(id=_row(environment).id).update(
            **fields
        )
        _built(environment)

        report = _report(environment)

        assert report["validation"]["state"] != "failed"
        assert "fix" not in (report["validation"]["error"] or {})

    def test_the_cases_it_holds_back_carry_the_reason_a_run_is_refused_with(
        self, user, workspace, storage
    ):
        environment = _ten_certified(user, workspace, storage, "fx-held")
        _fail(environment)
        pairing = _pairing(environment)

        chosen = _select(environment, pairing=pairing)["selection"]
        plan = selection.select_for_run(
            pairing, keys=chosen["held_back"]["keys"], trials=1
        ).view
        with pytest.raises(HostedHarnessError) as refused:
            _run(environment, key="fx-held")

        assert refused.value.code == "pair_failed"
        assert chosen["held_back"]["by"] == {"pair_failed": 10}
        said = refused.value.details
        assert said is not None
        assert chosen["reasons"]["pair_failed"] == said["reason"]
        assert plan["reasons"]["pair_failed"] == said["reason"]

    def test_a_pairing_that_did_not_fail_has_no_such_reason(
        self, user, workspace, storage
    ):
        environment = _ten_certified(user, workspace, storage, "fx-fine")
        assert "pair_failed" not in _select(environment)["selection"]["reasons"]

    def test_a_report_kept_under_the_older_rules_is_read_again(
        self, user, workspace, storage, monkeypatch
    ):
        environment = _environment(user, workspace, storage, "fx-kept")
        _fail(environment)
        monkeypatch.setattr(report_module, "RULES_VERSION", "15")
        older = _report(environment)["computed_at"]
        assert _report(environment)["computed_at"] == older

        monkeypatch.setattr(report_module, "RULES_VERSION", catalogue.RULES_VERSION)

        assert _report(environment)["computed_at"] != older


# Every code a reading, a preflight or a contract gives a row that can be Blocked, and
# one nobody has written yet.
_CODES = [
    "action_failed",
    "agent_tools_unread",
    "blocked_by",
    "message_failed",
    "new_code",
    "not_run",
    "preflight_failed",
    "preflight_pending",
    "probe_not_run",
    "production_only",
    "reset_failed",
    "start_failed",
    "state_failed",
    "tool_not_in_agent",
    "tool_not_in_world",
    "tool_not_routed",
    "tool_rejected",
    "tool_signature_changed",
    "tool_unreachable",
    *rules._UNKNOWN,
]
_BLOCKABLE = [one for one in catalogue.CATALOGUE if one.measured and one.id != "cancel"]


class TestEveryBlockedRow:
    @pytest.mark.parametrize("certified", [False, True])
    @pytest.mark.parametrize("named", [False, True], ids=["no_target", "target"])
    def test_it_has_a_fix(self, user, workspace, storage, named, certified):
        pairing = _pairing(_environment(user, workspace, storage, "fx-rows"))
        assert {one.id for one in _BLOCKABLE} == set(rules._FIXES)
        for capability in _BLOCKABLE:
            for code in _CODES:
                if code == "agent_tools_unread":
                    # Never Blocked: no reading of it is a failure.
                    continue
                row = rules._row(capability, "blocked", reason_code=code, reason="r")
                if named:
                    row["targets"] = [
                        {"kind": "tool", "name": "issue_refund", "result": "failed"},
                        {
                            "kind": "agent_tool",
                            "name": "issue_refund",
                            "result": "failed",
                        },
                    ]

                fix = rules._fix(pairing, row, certified=certified)

                assert fix is not None, (capability.id, code)
                assert fix["action"].strip() and fix["would"].strip()
                assert "{" not in fix["action"] + fix["would"], (capability.id, code)

    def test_a_stop_is_never_blocked(self, user, workspace, storage, monkeypatch):
        """The one measured row without a fix of its own, however a Stop ended."""
        environment = _environment(user, workspace, storage, "fx-stop")
        pairing = _pairing(environment)
        read = [evidence._cancel(pairing)]
        job = _stopped(environment, key="fx-stop-run")
        for where in ("sandbox", "provider", "remote"):
            monkeypatch.setattr(evidence, "connection", lambda _, one=where: one)
            for gone in (None, timezone.now()):
                HostedHarnessAttempt.no_workspace_objects.filter(job=job).update(
                    cleanup_verified_at=gone
                )
                for confirmed in ("", *HostedHarnessJob.CancelConfirmation.values):
                    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
                        cancel_confirmed_by=confirmed
                    )
                    read.append(evidence._cancel(pairing))

        assert {one.finding for one in read} == {"passed", "limited", "not_run"}
        assert "blocked" not in {rules._status(one)[0] for one in read}

    # Blocked with no fix today: what a person is told there is not decided yet.
    _KNOWN = {
        "tool_service_not_fronted",
        "in_process_unbound",
        "no_tool_service",
        "in_process_not_held",
    }

    @pytest.mark.parametrize(
        "door",
        [
            {"present": True, "surface": "tool_proxy"},
            IN_PROCESS_DOOR,
            {"present": False, "reason": "tool_service_not_fronted"},
            {"present": False, "reason": "in_process_unbound"},
            {"present": False},
            None,
        ],
    )
    @pytest.mark.parametrize("binding", ["separate", "shared"])
    @pytest.mark.parametrize("bypassed", [False, True])
    @pytest.mark.parametrize("permitted", [False, True])
    def test_a_blocked_worker_has_one_but_for_four_known_codes(
        self, door, binding, bypassed, permitted
    ):
        contract = {
            "workers": [
                {"id": one, "name": one, "tools": ["t"], "binding": binding}
                for one in ("order_lookup", "refund")
            ]
        }
        sealed: dict[str, Any] = {} if permitted else {"worker_permissions": {}}

        found = workers.worker_boundaries(
            _worker_pairing(contract),
            _evidence(door_outcome=door, worker_limits=_limits(), **sealed),
            [_bypass_call(1)] if bypassed else [],
        )

        without = {
            one["reason_code"]
            for one in found
            if one["status"] == "blocked"
            and not (one["fix"] and one["fix"].get("action"))
        }
        assert without <= self._KNOWN

    def test_the_four_known_codes_are_still_without_one(self):
        """One of them given a fix leaves the list above."""
        found = set()
        for door in (
            IN_PROCESS_DOOR,
            {"present": False, "reason": "tool_service_not_fronted"},
            {"present": False, "reason": "in_process_unbound"},
            {"present": False},
        ):
            found |= {
                one["reason_code"]
                for one in workers.worker_boundaries(
                    _worker_pairing(), _evidence(door_outcome=door), []
                )
                if one["status"] == "blocked" and one["fix"] is None
            }
        assert found == self._KNOWN


class TestAnAnswerOfBlocked:
    def _fixes(self, report):
        assert report["answer"]["kind"] == "blocked"
        rows = [one for one in report["rows"] if one["status"] == "blocked"]
        assert all(one["fix"] for one in rows)
        own = (report["validation"]["error"] or {}).get("fix")
        return [one["fix"]["action"] for one in rows] + ([own["action"]] if own else [])

    def test_after_a_failed_check_that_names_no_action(self, user, workspace, storage):
        environment = _environment(user, workspace, storage, "fx-answer-none")
        _fail(environment)
        assert self._fixes(_report(environment)) == [ACTION]

    def test_after_a_failed_check_that_names_one(self, user, workspace, storage):
        environment = _environment(user, workspace, storage, "fx-answer-named")
        _fail(
            environment, failed_actions=[{"action": "issue_refund", "reason": "live"}]
        )
        fixes = self._fixes(_report(environment))
        assert fixes and ACTION not in fixes

    def test_after_one_that_names_an_action_no_picked_scenario_uses(
        self, user, workspace, storage
    ):
        """The check holds the picked scenarios and the row naming the action holds
        none of them: the panel keeps that row, by its failed action."""
        environment = _ten_certified(user, workspace, storage, "fx-answer-unused")
        _fail(
            environment, failed_actions=[{"action": "issue_refund", "reason": "live"}]
        )

        report = _select(environment, keys=LOOKUP_KEYS)

        assert report["selection"]["held_back"]["by"] == {
            "pair_failed": len(LOOKUP_KEYS)
        }
        (row,) = [one for one in report["rows"] if one["id"] == "tool_routing"]
        assert (row["status"], row["affected"]["count"]) == ("blocked", 0)
        assert row["targets"] == [
            {"kind": "action", "name": "issue_refund", "result": "failed"}
        ]
        assert self._fixes(report)

    def test_for_a_blocked_worker_alone(self, user, workspace, storage, monkeypatch):
        """A worker is no row: the answer can be blocked by it alone."""
        blocked = workers.worker_boundaries(
            _worker_pairing(), _evidence(door_outcome={"present": False}), []
        )
        environment = _environment(user, workspace, storage, "fx-answer-worker")
        _certify(environment, storage)
        monkeypatch.setattr(report_module, "worker_boundaries", lambda *_: blocked)

        report = _report(environment)

        assert self._fixes(report) == []
        assert {one["status"] for one in report["workers"]} == {"blocked"}
        assert report["blockers"] == len(blocked)

    def test_with_both_a_blocked_row_and_a_failed_check(self, user, workspace, storage):
        environment = _environment(user, workspace, storage, "fx-answer-both")
        _fail(environment)
        _built(environment, contract=PRODUCTION_ONLY)
        fixes = self._fixes(_report(environment))
        assert ACTION in fixes and len(fixes) > 1

    @pytest.mark.parametrize("status", ["failed", "pending"])
    def test_when_the_agent_cannot_start(self, user, workspace, storage, status):
        environment, a2 = _with_a2(user, workspace, storage, f"fx-answer-{status}")
        HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=a2).update(
            preflight_status=status
        )
        _built(environment)
        assert self._fixes(_report(environment, a2))

    def test_when_the_agent_lacks_the_worlds_tools(self, user, workspace, storage):
        environment, a2 = _with_a2(
            user,
            workspace,
            storage,
            "fx-answer-tools",
            tools=(_tool("lookup_order", "order_id"),),
        )
        _built(environment, contract=WORLD)
        _certify(environment, storage, agent=a2)
        assert self._fixes(_report(environment, a2))

    def test_when_a_tool_reaches_production(self, user, workspace, storage):
        environment = _environment(user, workspace, storage, "fx-answer-live")
        _certify(environment, storage)
        _built(environment, contract=PRODUCTION_ONLY)
        assert self._fixes(_report(environment))
