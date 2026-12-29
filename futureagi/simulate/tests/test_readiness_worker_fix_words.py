"""A case held on worker limits, and a blocked worker row, say what would change it: the words a person reads in the
run dialog's held-back box, in a refused run's message and on the row's fix."""

import pytest

from simulate.services.harness_readiness import selection, workers
from simulate.tests.test_harness_readiness_workers import (
    CONTRACT,
    IN_PROCESS_DOOR,
    _evidence,
    _limits,
    _pairing,
    _placed,
    _scenario,
)

pytestmark = pytest.mark.usefixtures("readiness_on")

# Where the test's tool gateway stands in front of an agent's tools: what the agent kit looks for.
TOOL_SERVICE = (
    "a tool service the agent calls over HTTP, run in its source as a service named"
    " tools-api or declared as its runtime's tool service"
)
THEN = "then save an agent version and rebuild the environment"
FRONT = (
    "run it in the agent's source as a service named tools-api, or declare it as its"
    f" runtime's tool service, {THEN}"
)
SERVE = f"serve them from {TOOL_SERVICE}, {THEN}"
SERVE_APART = (
    f"serve the agent's tools from {TOOL_SERVICE}, give each worker its own address"
    f" for it, {THEN}"
)

CAUSES = {
    "tool_service_not_fronted": (
        f"the agent's tool service does not run behind the test's tool gateway; {FRONT}"
    ),
    "no_tool_proxy": (
        f"the agent's tools are not reached through the test's tool gateway; {SERVE}"
    ),
    "in_process": (
        "the test's tool gateway inside the agent cannot tell the workers' calls apart;"
        f" {SERVE_APART}"
    ),
    "shared_worker": (
        "a worker wired as shared cannot be told apart by the world; give it its own"
        f" address for its tools and record it as separate in the contract, {THEN}"
    ),
    "sealed_before_worker_limits": (
        "the environment was built before worker limits; rebuild it to hold them"
    ),
}


def _held_for(cause):
    sealed = _scenario(held=True, workers=["refund"], cause=cause, unheld=["refund"])
    return _placed(
        "refund-1", evidence=_evidence(worker_limits=_limits({"refund-1": sealed}))
    )


class TestAHeldCaseSaysWhatWouldChangeIt:
    @pytest.mark.parametrize("cause", sorted(CAUSES))
    def test_each_cause_ALK_seals_reads_with_its_fix(self, cause):
        placed = _held_for(cause)

        assert (placed.bucket, placed.by) == ("blocked", ["worker:refund"])
        assert placed.hold.reason == CAUSES[cause]

    def test_the_reason_in_the_held_back_box_is_the_cause_with_its_fix(self):
        placed = _held_for("tool_service_not_fronted")

        assert selection._worker_reasons([placed], []) == {
            "worker:refund": CAUSES["tool_service_not_fronted"]
        }

    @pytest.mark.parametrize("cause", [None, ""], ids=["none", "empty"])
    def test_a_cause_not_recorded_asks_for_a_rebuild_that_records_it(self, cause):
        placed = _held_for(cause)

        assert placed.hold.reason == (
            "the world cannot hold the limits this case relies on, and its build did not"
            " record why; rebuild the environment so the build records it"
        )

    def test_a_cause_left_out_reads_as_not_recorded(self):
        sealed = _scenario(held=True, workers=["refund"], unheld=["refund"])
        del sealed["cause"]
        placed = _placed(
            "refund-1", evidence=_evidence(worker_limits=_limits({"refund-1": sealed}))
        )

        assert placed.hold.reason == _held_for(None).hold.reason

    def test_a_cause_this_version_does_not_know_is_named_and_promises_no_fix(self):
        placed = _held_for("a_newer_kits_cause")

        assert placed.hold.reason == (
            "the environment's build gave a cause this version does not know"
            " (a_newer_kits_cause)"
        )

    def test_a_long_word_is_cut(self):
        placed = _held_for("x" * 500)

        assert placed.hold.reason == (
            f"the environment's build gave a cause this version does not know ({'x' * 80})"
        )


def _row(door, worker="order_lookup"):
    rows = workers.worker_boundaries(_pairing(), _evidence(door_outcome=door), [])
    return {one["worker_id"]: one for one in rows}[worker]


def _fix(action, kind="serve_tools", name="Order-lookup worker"):
    return {
        "type": kind,
        "category": "tool_routing",
        "target": "order_lookup",
        "action": action[:1].upper() + action[1:],
        "would": f"{name}'s calls are held to its own tools",
        "recheck": None,
    }


class TestABlockedWorkerRowNamesAFix:
    @pytest.mark.parametrize(
        "door, code, action",
        [
            (
                {"present": False, "reason": "tool_service_not_fronted"},
                "tool_service_not_fronted",
                f"run the agent's tool service in its source as a service named"
                f" tools-api, or declare it as its runtime's tool service, {THEN}",
            ),
            (
                {"present": False, "reason": "in_process_unbound"},
                "in_process_unbound",
                f"serve the agent's tools from {TOOL_SERVICE}, {THEN}",
            ),
            (
                {"present": False, "reason": "no_tool_service"},
                "no_tool_service",
                f"serve the agent's tools from {TOOL_SERVICE}, {THEN}",
            ),
            (
                {**IN_PROCESS_DOOR, "workers": ["refund"]},
                "in_process_not_held",
                SERVE_APART,
            ),
        ],
        ids=[
            "tool_service_not_fronted",
            "in_process_unbound",
            "no_tool_service",
            "in_process_not_held",
        ],
    )
    def test_each_of_the_four_codes(self, door, code, action):
        row = _row(door)

        assert (row["status"], row["reason_code"]) == ("blocked", code)
        assert row["fix"] == _fix(action)

    @pytest.mark.parametrize(
        "door", [{"present": False}, {"present": False, "reason": ""}]
    )
    def test_no_reason_recorded_says_so_and_asks_for_a_rebuild(self, door):
        row = _row(door)

        assert (row["status"], row["reason_code"]) == ("blocked", "no_tool_service")
        assert row["reason"] == (
            "This environment's build did not record why no tool gateway stands in front"
            " of the agent's tools, so no worker's limits are held."
        )
        assert row["fix"] == {
            **_fix(
                "rebuild the environment so its build records why",
                kind="rebuild_environment",
            ),
            "would": (
                "The build records why no tool gateway stands in front of the agent's"
                " tools, and this row then names what would hold Order-lookup worker's"
                " limits"
            ),
        }

    def test_a_reason_this_version_does_not_know_is_named_with_the_fix_for_no_gateway(
        self,
    ):
        row = _row({"present": False, "reason": "a_newer_kits_reason"})

        assert (row["status"], row["reason_code"]) == ("blocked", "no_tool_service")
        assert row["reason"] == (
            "This environment's build gave a reason this version does not know"
            " (a_newer_kits_reason), and no tool gateway stands in front of the agent's"
            " tools, so no worker's limits are held."
        )
        assert row["fix"] == _fix(
            f"serve the agent's tools from {TOOL_SERVICE}, {THEN}"
        )

    def test_a_shared_binding_says_what_the_shared_worker_cause_says(self):
        shared = {
            "workers": [{**one, "binding": "shared"} for one in CONTRACT["workers"]]
        }
        rows = workers.worker_boundaries(_pairing(shared), _evidence(), [])
        row = {one["worker_id"]: one for one in rows}["refund"]

        fix = row["fix"]
        assert (row["status"], row["reason_code"]) == ("blocked", "shared_binding")
        assert fix is not None
        assert fix["action"] == (
            "Give Refund worker its own address for its tools and record it as separate"
            f" in the contract, {THEN}"
        )
