"""Write services for creating, refreshing, and revoking run-level share links."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, TypedDict, cast
from urllib.parse import urlsplit

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from simulate.constants.live_view import TERMINAL_LIVE_RUN_STATUSES, LiveRunStatus
from simulate.models import HostedHarnessJob, SimulationRunShareLink, TestExecution
from simulate.selectors.run_share import (
    derive_run_status,
    invalidate_shared_run_report_cache,
)


class RunShareNotFinishedError(Exception):
    """Raised when attempting to share a run that has not reached a terminal status."""

    def __init__(self, run_status: LiveRunStatus) -> None:
        self.run_status = run_status
        super().__init__("Only finished runs can be shared; wait until this run ends.")


class RunSharePayload(TypedDict):
    token: str
    url: str
    expires_at: datetime | None
    created_at: datetime


def build_run_share_url(token: str, *, request: Any = None) -> str:
    """Build the shareable read-only report URL for a run share token."""
    base_url = (
        str(
            getattr(settings, "FRONTEND_BASE_URL", "")
            or getattr(settings, "APP_BASE_URL", "")
            or ""
        )
        .strip()
        .rstrip("/")
    )
    if base_url:
        return f"{base_url}/shared/runs/{token}"
    if request is not None:
        url = str(request.build_absolute_uri(f"/shared/runs/{token}"))
        if urlsplit(url).hostname == "testserver":
            return url.replace("://testserver", "://localhost", 1)
        return url
    return f"/shared/runs/{token}"


def serialize_run_share_link(
    link: SimulationRunShareLink, *, request: Any = None
) -> RunSharePayload:
    """Serialize a SimulationRunShareLink into RunShareResponseSerializer shape."""
    return RunSharePayload(
        token=link.token,
        url=build_run_share_url(link.token, request=request),
        expires_at=link.expires_at,
        created_at=link.created_at,
    )


def create_or_refresh_run_share_link(
    *,
    test_execution: TestExecution,
    user: Any,
    expires_in_days: int | None = None,
    now: datetime | None = None,
) -> SimulationRunShareLink:
    """Create or rotate the single active share link for a finished TestExecution."""
    actor = user if getattr(user, "is_authenticated", False) else None
    with transaction.atomic():
        locked_execution = (
            TestExecution.no_workspace_objects.select_for_update()
            .select_related("run_test", "run_test__organization")
            .get(pk=test_execution.pk)
        )
        job = HostedHarnessJob.no_workspace_objects.filter(
            test_execution_id=locked_execution.pk
        ).first()
        run_status = derive_run_status(locked_execution, job)
        if run_status not in TERMINAL_LIVE_RUN_STATUSES:
            raise RunShareNotFinishedError(run_status)

        current_time = now or timezone.now()
        prior_tokens = list(
            SimulationRunShareLink.no_workspace_objects.filter(
                test_execution=locked_execution,
                is_active=True,
            ).values_list("token", flat=True)
        )
        SimulationRunShareLink.no_workspace_objects.filter(
            test_execution=locked_execution,
            is_active=True,
        ).update(
            is_active=False,
            revoked_at=current_time,
            revoked_by=actor,
            updated_at=current_time,
        )
        invalidate_shared_run_report_cache(prior_tokens)

        expires_at = (
            current_time + timedelta(days=expires_in_days)
            if expires_in_days is not None
            else None
        )
        return cast(
            SimulationRunShareLink,
            SimulationRunShareLink.no_workspace_objects.create(
                test_execution=locked_execution,
                organization_id=locked_execution.run_test.organization_id,
                workspace_id=locked_execution.run_test.workspace_id,
                created_by=actor,
                expires_at=expires_at,
                is_active=True,
            ),
        )


def revoke_run_share_link(
    *,
    test_execution: TestExecution,
    user: Any = None,
    now: datetime | None = None,
) -> int:
    """Revoke any active share link for this TestExecution; returns revoked row count."""
    actor = user if getattr(user, "is_authenticated", False) else None
    current_time = now or timezone.now()
    with transaction.atomic():
        active_tokens = list(
            SimulationRunShareLink.no_workspace_objects.filter(
                test_execution=test_execution,
                is_active=True,
            ).values_list("token", flat=True)
        )
        revoked = int(
            SimulationRunShareLink.no_workspace_objects.filter(
                test_execution=test_execution,
                is_active=True,
            ).update(
                is_active=False,
                revoked_at=current_time,
                revoked_by=actor,
                updated_at=current_time,
            )
        )
        invalidate_shared_run_report_cache(active_tokens)
        return revoked


__all__ = [
    "RunShareNotFinishedError",
    "RunSharePayload",
    "build_run_share_url",
    "create_or_refresh_run_share_link",
    "revoke_run_share_link",
    "serialize_run_share_link",
]
