"""
Gate that prevents test execution unless every selected scenario is attached
to the run-test, belongs to the run-test's organization and workspace, and has
status == "Completed". Used by all three execute endpoints — chat, voice /
agent_definition, and prompt simulation — so direct API/SDK callers get the
same 400 the UI button blocks.

Empty / None `scenario_ids` is itself a 400: a run requires at least one
scenario.

Any scenario ID that is not attached to `run_test`, belongs to another
organization or workspace, is soft-deleted, or does not exist is rejected with
a uniform 400 response without disclosing foreign scenario details.
"""

import uuid

from model_hub.models.choices import StatusType
from simulate.models import Scenarios
from tfc.utils.base_model import workspace_scope_q
from tfc.utils.general_methods import GeneralMethods


def _invalid_scenarios_response():
    return GeneralMethods().bad_request(
        {
            "error": "Invalid scenarios",
            "detail": (
                "One or more selected scenarios are not attached to this run test."
            ),
            "scenarios": [],
        }
    )


def check_scenarios_incomplete(scenario_ids, run_test):
    """
    Return None when every scenario in `scenario_ids` is attached to
    `run_test` (within its organization and workspace) and has
    status == "Completed". Otherwise return a 400 Response.

    `scenario_ids` may be a list of UUIDs or strings. Empty / None is itself
    a 400 — a run needs at least one scenario.
    """
    if not scenario_ids:
        return GeneralMethods().bad_request(
            {
                "error": "No scenarios",
                "detail": "At least one scenario is required to execute the test.",
                "scenarios": [],
            }
        )

    requested_ids: set[uuid.UUID] = set()
    for raw_id in scenario_ids:
        if isinstance(raw_id, uuid.UUID):
            requested_ids.add(raw_id)
            continue
        try:
            requested_ids.add(uuid.UUID(str(raw_id)))
        except (ValueError, TypeError, AttributeError):
            return _invalid_scenarios_response()

    attached_qs = run_test.scenarios.filter(
        id__in=requested_ids,
        organization_id=run_test.organization_id,
        deleted=False,
    )
    if run_test.workspace is not None:
        attached_qs = attached_qs.filter(
            workspace_scope_q(Scenarios, run_test.workspace)
        )

    attached = list(attached_qs.values("id", "name", "status"))
    attached_ids = {s["id"] for s in attached}
    if requested_ids - attached_ids:
        return _invalid_scenarios_response()

    incomplete = [s for s in attached if s["status"] != StatusType.COMPLETED.value]
    if not incomplete:
        return None

    return GeneralMethods().bad_request(
        {
            "error": "Scenarios incomplete",
            "detail": (
                f"{len(incomplete)} scenario(s) are not completed. Wait for "
                "them to finish or remove them from the selection."
            ),
            "scenarios": [
                {"id": str(s["id"]), "name": s["name"], "status": s["status"]}
                for s in incomplete
            ],
        }
    )
