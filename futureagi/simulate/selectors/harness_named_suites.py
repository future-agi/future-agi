"""Read-only selectors for versioned, pinned-revision named scenario suites."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, TypedDict, TypeVar
from uuid import UUID

from django.db.models import QuerySet

from simulate.models.harness_named_suites import (
    MAX_NAMED_SUITES_PER_ENVIRONMENT,
    HarnessNamedSuite,
    HarnessNamedSuiteMember,
)
from simulate.models.harness_versioning import HarnessSuiteMember, VersionStatus
from simulate.models.hosted_harness import HostedHarnessJob, HostedHarnessScenario
from simulate.services.canonical_json import canonical_digest

if TYPE_CHECKING:
    from simulate.services.harness_scenarios import ScenarioRows

_Rows = TypeVar("_Rows", "QuerySet[HostedHarnessScenario]", "ScenarioRows")


class ScenarioRevisionSnapshot(TypedDict):
    revision: int | None
    digest: str
    suite_version_id: UUID | None


class NamedSuiteRevisionState(TypedDict):
    revision: int | None
    digest: str
    suite_version_id: str | None
    behind_latest: bool


class NamedSuiteItem(TypedDict):
    id: str
    name: str
    description: str
    version: int
    scenario_keys: list[str]
    revs: dict[str, NamedSuiteRevisionState]
    updated_at: str


class ScenarioNamedSuiteRef(TypedDict):
    id: str
    name: str
    version: int
    behind_latest: bool


def current_scenario_revisions(
    *,
    environment: HostedHarnessJob,
    scenario_keys: Iterable[str],
) -> dict[str, ScenarioRevisionSnapshot]:
    """Latest revision count, canonical digest, and suite version per published scenario key."""
    wanted = list(dict.fromkeys(str(key) for key in scenario_keys if key))
    if not wanted:
        return {}

    member_rows = (
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version__job_id=environment.id,
            suite_version__status=VersionStatus.ACTIVE,
            suite_version__deleted=False,
            suite_version__fix_run__isnull=True,
            scenario_key__in=wanted,
        )
        .order_by("suite_version__version_number", "suite_version__created_at")
        .values_list("scenario_key", "suite_version_id", "content")
    )

    snapshots: dict[str, ScenarioRevisionSnapshot] = {}
    for scenario_key, suite_version_id, content in member_rows:
        payload = content if isinstance(content, Mapping) else {}
        digest = canonical_digest(payload)
        existing = snapshots.get(scenario_key)
        if existing is None:
            snapshots[scenario_key] = ScenarioRevisionSnapshot(
                revision=1,
                digest=digest,
                suite_version_id=suite_version_id,
            )
        elif existing["digest"] == digest:
            existing["suite_version_id"] = suite_version_id
        else:
            existing["revision"] = (existing["revision"] or 0) + 1
            existing["digest"] = digest
            existing["suite_version_id"] = suite_version_id

    return snapshots


def latest_scenario_digests(
    *,
    environment: HostedHarnessJob,
    scenario_keys: Iterable[str],
) -> dict[str, str]:
    """Latest canonical content digest per published scenario key (1 row per key)."""
    wanted = list(dict.fromkeys(str(key) for key in scenario_keys if key))
    if not wanted:
        return {}

    latest_rows = (
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version__job_id=environment.id,
            suite_version__status=VersionStatus.ACTIVE,
            suite_version__deleted=False,
            suite_version__fix_run__isnull=True,
            scenario_key__in=wanted,
        )
        .order_by(
            "scenario_key",
            "-suite_version__version_number",
            "-suite_version__created_at",
            "-id",
        )
        .distinct("scenario_key")
        .values_list("scenario_key", "content")
    )
    return {
        scenario_key: canonical_digest(content if isinstance(content, Mapping) else {})
        for scenario_key, content in latest_rows
    }


def _is_behind_latest(
    pinned_digest: str,
    current_snapshot: ScenarioRevisionSnapshot | None,
) -> bool:
    if current_snapshot is None or not current_snapshot["digest"]:
        return False
    if not pinned_digest:
        return True
    return pinned_digest != current_snapshot["digest"]


def serialize_named_suite(
    *,
    suite: HarnessNamedSuite,
    members: Iterable[HarnessNamedSuiteMember],
    current_revisions: Mapping[str, ScenarioRevisionSnapshot],
) -> NamedSuiteItem:
    ordered_members = sorted(members, key=lambda member: member.scenario_key)
    scenario_keys: list[str] = []
    revs: dict[str, NamedSuiteRevisionState] = {}
    for member in ordered_members:
        scenario_keys.append(member.scenario_key)
        revs[member.scenario_key] = NamedSuiteRevisionState(
            revision=member.pinned_revision,
            digest=member.pinned_digest,
            suite_version_id=(
                str(member.pinned_suite_version_id)
                if member.pinned_suite_version_id
                else None
            ),
            behind_latest=_is_behind_latest(
                member.pinned_digest,
                current_revisions.get(member.scenario_key),
            ),
        )
    return NamedSuiteItem(
        id=str(suite.id),
        name=suite.name,
        description=suite.description,
        version=suite.version,
        scenario_keys=scenario_keys,
        revs=revs,
        updated_at=suite.updated_at.isoformat(),
    )


def list_named_suites(*, environment: HostedHarnessJob) -> list[NamedSuiteItem]:
    """Every active named suite in an environment, newest updated first."""
    suites = list(
        HarnessNamedSuite.no_workspace_objects.filter(environment=environment).order_by(
            "-updated_at", "name"
        )[:MAX_NAMED_SUITES_PER_ENVIRONMENT]
    )
    if not suites:
        return []

    suite_ids = [suite.id for suite in suites]
    members_by_suite: dict[UUID, list[HarnessNamedSuiteMember]] = {
        suite_id: [] for suite_id in suite_ids
    }
    all_keys: list[str] = []
    for member in HarnessNamedSuiteMember.no_workspace_objects.filter(
        named_suite_id__in=suite_ids
    ).order_by("scenario_key"):
        members_by_suite[member.named_suite_id].append(member)
        all_keys.append(member.scenario_key)

    revisions = current_scenario_revisions(
        environment=environment,
        scenario_keys=all_keys,
    )
    return [
        serialize_named_suite(
            suite=suite,
            members=members_by_suite[suite.id],
            current_revisions=revisions,
        )
        for suite in suites
    ]


def get_named_suite(
    *,
    environment: HostedHarnessJob,
    suite_id: UUID,
) -> NamedSuiteItem | None:
    suite = HarnessNamedSuite.no_workspace_objects.filter(
        environment=environment,
        id=suite_id,
    ).first()
    if suite is None:
        return None
    members = list(
        HarnessNamedSuiteMember.no_workspace_objects.filter(named_suite=suite).order_by(
            "scenario_key"
        )
    )
    revisions = current_scenario_revisions(
        environment=environment,
        scenario_keys=[member.scenario_key for member in members],
    )
    return serialize_named_suite(
        suite=suite,
        members=members,
        current_revisions=revisions,
    )


def named_suites_by_scenario(
    *,
    environment: HostedHarnessJob,
    scenario_keys: Iterable[str],
    current_revisions: Mapping[str, ScenarioRevisionSnapshot] | None = None,
) -> dict[str, list[ScenarioNamedSuiteRef]]:
    """Every named suite containing each scenario key, with staleness indicator."""
    wanted = list(dict.fromkeys(str(key) for key in scenario_keys if key))
    if not wanted:
        return {}

    members = list(
        HarnessNamedSuiteMember.no_workspace_objects.filter(
            named_suite__environment=environment,
            named_suite__deleted=False,
            scenario_key__in=wanted,
        )
        .select_related("named_suite")
        .order_by("named_suite__name", "named_suite_id")
    )
    if not members:
        return {}

    revisions = (
        current_revisions
        if current_revisions is not None
        else current_scenario_revisions(
            environment=environment,
            scenario_keys=[member.scenario_key for member in members],
        )
    )

    by_scenario: dict[str, list[ScenarioNamedSuiteRef]] = {}
    for member in members:
        suite = member.named_suite
        by_scenario.setdefault(member.scenario_key, []).append(
            ScenarioNamedSuiteRef(
                id=str(suite.id),
                name=suite.name,
                version=suite.version,
                behind_latest=_is_behind_latest(
                    member.pinned_digest,
                    revisions.get(member.scenario_key),
                ),
            )
        )
    return by_scenario


def scenario_keys_for_named_suite(
    *,
    environment: HostedHarnessJob,
    suite_id: str | UUID,
) -> set[str] | None:
    """All scenario keys belonging to one active named suite, or None if not found."""
    try:
        parsed_id = suite_id if isinstance(suite_id, UUID) else UUID(str(suite_id))
    except ValueError:
        return None

    exists = HarnessNamedSuite.no_workspace_objects.filter(
        environment=environment,
        id=parsed_id,
    ).exists()
    if not exists:
        return None

    return set(
        HarnessNamedSuiteMember.no_workspace_objects.filter(
            named_suite_id=parsed_id,
        ).values_list("scenario_key", flat=True)
    )


def filter_by_named_suite(
    *,
    environment: HostedHarnessJob,
    rows: _Rows,
    suite_id: str | UUID | None,
) -> _Rows:
    """Restrict scenario rows to members of ``suite_id``; unknown suite yields empty."""
    from simulate.services.harness_scenarios import ScenarioRows

    if not suite_id:
        return rows

    member_keys = scenario_keys_for_named_suite(
        environment=environment,
        suite_id=suite_id,
    )
    if not member_keys:
        return ScenarioRows(()) if isinstance(rows, ScenarioRows) else rows.none()

    if isinstance(rows, ScenarioRows):
        return ScenarioRows(row for row in rows if row.scenario_key in member_keys)
    return rows.filter(scenario_key__in=member_keys)
