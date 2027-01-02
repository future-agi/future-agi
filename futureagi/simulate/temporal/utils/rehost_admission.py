"""Admission before recording downloads and storage, never just before billing."""

import importlib.util
from datetime import datetime
from uuid import UUID

import structlog
from django.db import Error as DatabaseFailure

logger = structlog.get_logger(__name__)

# Applied by the update that brings the current prices and usage limits.
PRICING_UPDATE_MIGRATION = (
    "usage",
    "0044_grandfather_existing_org_security_and_retention",
)


class RecordingRehostRefused(RuntimeError):
    """A typed refusal retained in the converter's structured failure log."""

    def __init__(self, error_code: str, reason: str):
        super().__init__(reason)
        self.error_code = error_code


def existed_before_pricing_update(created_at: datetime) -> bool:
    """Whether a row was there when this install took over the current prices.

    An install without a record of that migration has not finished the update,
    so everything on it was there before.
    """
    from tfc.utils.upgrade_time import migration_applied_at

    updated_at = migration_applied_at(*PRICING_UPDATE_MIGRATION)
    return updated_at is None or created_at < updated_at


def _recording_owner(
    project_id: str | None, call_execution_id: str | None
) -> tuple[UUID, datetime] | None:
    """The owning organization of a recording and when it was created."""
    if project_id:
        from tracer.models.project import Project

        # Background activities have no request workspace, and simulation
        # projects are billable too. Include both project kinds.
        return (
            Project.with_simulation.filter(id=project_id, deleted=False)
            .values_list("organization_id", "organization__created_at")
            .first()
        )
    if call_execution_id:
        from simulate.models.test_execution import CallExecution

        # A simulation need not have an observability provider/project.
        # Resolve its tenant from the owning run, never an arbitrary org hint.
        return (
            CallExecution.all_objects.filter(
                id=call_execution_id,
                deleted=False,
                test_execution__deleted=False,
                test_execution__run_test__deleted=False,
            )
            .values_list(
                "test_execution__run_test__organization_id",
                "test_execution__run_test__organization__created_at",
            )
            .first()
        )
    raise ValueError("Recording rehost requires a project or owning call")


def require_recording_rehost_admission(
    project_id: str | None, *, amount: int = 0, call_execution_id: str | None = None
) -> None:
    """Check the canonical project or call's organization afresh for each action.

    OSS is explicitly nonbillable. An absent tenant is refused. An organization
    from before the pricing update keeps its recordings copied whatever its
    limits say; the storage is metered as before. While the database cannot say
    who owns the recording, it is copied as well, because an existing
    organization cannot be told from a new one then. Once the organization is
    known to be newer, a broken EE import, missing store or failed usage check
    is never an implicit allow.
    Call from a sync thread; the async converter delegates this DB/Redis work.
    """
    try:
        try:
            from ee.usage.deployment import DeploymentMode
        except ImportError:
            if importlib.util.find_spec("ee") is None:
                return
            raise

        if DeploymentMode.is_oss():
            return

        try:
            owner = _recording_owner(project_id, call_execution_id)
            if owner is not None and existed_before_pricing_update(owner[1]):
                return
        except DatabaseFailure as exc:
            # Without an answer an existing organization looks like a new one,
            # and a recording not copied now can be gone from the provider by
            # the next poll. A copy made here is metered like any other.
            logger.warning(
                "recording_rehost_owner_unread", error_type=type(exc).__name__
            )
            return
        if owner is None:
            raise ValueError("Recording organization is unavailable")

        from ee.usage.services.metering import check_usage

        event_type = "observe_add" if project_id else "voice_recording_storage"
        check = check_usage(str(owner[0]), event_type, amount=amount)
        if not check.allowed:
            raise RecordingRehostRefused(check.error_code, check.reason)
    except RecordingRehostRefused:
        raise
    except Exception:  # noqa: BLE001 - fail closed when admission check fails
        raise RecordingRehostRefused(
            "BUDGET_CHECK_UNAVAILABLE",
            "Recording storage admission is unavailable.",
        ) from None
