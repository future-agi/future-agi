"""Ask Temporal whether an SDK evaluation's workflow exists."""

RUNNING = "running"
ABSENT = "absent"
UNKNOWN = "unknown"


def workflow_state(evaluation_id: str) -> str:
    """Return RUNNING / ABSENT / UNKNOWN for the evaluation's workflow.

    Only ABSENT (not found, or already closed) allows a row to be failed; any
    other lookup error is UNKNOWN so a Temporal outage never fails rows.
    """
    from tfc.temporal.evaluations.client import _get_evaluation_workflow_id

    return workflow_id_state(_get_evaluation_workflow_id(evaluation_id))


def workflow_id_state(workflow_id: str) -> str:
    """Return RUNNING / ABSENT / UNKNOWN for one workflow ID, matching ``workflow_state``."""
    from temporalio.service import RPCError, RPCStatusCode

    from tfc.temporal.common.client import _run_async_in_sync_context, get_client

    async def _describe() -> str:
        try:
            client = await get_client()
            description = await client.get_workflow_handle(workflow_id).describe()
        except RPCError as e:
            if e.status == RPCStatusCode.NOT_FOUND:
                return ABSENT
            return UNKNOWN
        except Exception:  # noqa: BLE001 - Temporal client boundary; any error is UNKNOWN
            return UNKNOWN
        if description.status is not None and description.status.name == "RUNNING":
            return RUNNING
        return ABSENT

    try:
        return _run_async_in_sync_context(_describe)
    except Exception:  # noqa: BLE001 - sync bridge boundary; a failed lookup is UNKNOWN
        return UNKNOWN
