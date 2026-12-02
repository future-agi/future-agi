"""Release-backed versions of an environment started from a prebuilt one.

Such an environment runs sealed releases, not an authored archive. Each sealed release
it runs is indexed as a version, so a lock and a split run use the one lock model: its
environment release (the chain's tip) as an environment version, each suite release as
a suite version keyed to the environment's scenario rows. The job's default pointers
stay null: setting them would turn on every authored flow that tests them.

One function lands a pair, from database rows only, for every path: creating the
environment, publishing a chat's change, the migration that indexes existing ones and
the backfill command that re-runs it. Members are built from the scenario rows' columns
on each path, so all four write the same content.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, fields
from typing import Any, NamedTuple

import structlog
from django.db import transaction
from django.db.models import Q

from simulate.models.harness_versioning import (
    ArchiveLayout,
    HashKind,
    VersionOrigin,
    VersionStatus,
)
from simulate.services.harness_versioning.versions import _land, release_digests

logger = structlog.get_logger(__name__)

# The scenario row's columns a member's content takes, by MEMBER_FIELDS' names; an
# empty one is left out, as a member leaves out a field its scenario doesn't use.
ROW_MEMBER_FIELDS = (
    "name",
    "instruction",
    "use_case",
    "branch",
    "tests",
    "folder",
    "persona",
    "coverage",
    "sub_goals",
    "keywords",
    "background_noise",
    "max_turns",
    "actors",
    "faults",
)

# No archive of its own: the sealed release holds the bytes, so a read of one fails.
_NO_ARCHIVE = {
    "origin": VersionOrigin.RELEASE,
    "archive_layout": ArchiveLayout.RELEASE,
    "archive_object_key": "",
    "archive_sha256": "",
    "archive_size": 0,
}

# Environments read per page by the backfill; each is landed in its own transaction.
BACKFILL_PAGE = 200


@dataclass(frozen=True)
class ReleaseModels:
    """The models a land reads and writes, looked up in an app registry, so the
    migration passes its historical ones."""

    HarnessEnvironmentVersion: Any
    HarnessSuiteMember: Any
    HarnessSuiteRelease: Any
    HarnessSuiteVersion: Any
    HostedHarnessJob: Any
    HostedHarnessScenario: Any

    @classmethod
    def from_apps(cls, apps: Any) -> ReleaseModels:
        return cls(
            **{one.name: apps.get_model("simulate", one.name) for one in fields(cls)}
        )


def default_models() -> ReleaseModels:
    from django.apps import apps

    return ReleaseModels.from_apps(apps)


class LandedPair(NamedTuple):
    environment: Any
    suite: Any
    # Whether either version was written now.
    landed: bool


class ReleasePairError(Exception):
    """The environment's releases can't be indexed: a malformed composition, or a
    scenario the suite release lists that the environment has no row for."""


class UnnumberedScenarios(ReleasePairError):
    """Scenario rows with no number, which copies made before rows were numbered
    have. A member needs one, so such a copy isn't indexed."""


def _composition(job: Any) -> dict[str, Any] | None:
    value = ((job.payload or {}).get("metadata") or {}).get("release_composition")
    return value if isinstance(value, dict) else None


def _suite_keys(models: ReleaseModels, job: Any, digest: str) -> list[str]:
    """The scenario keys the suite release lists, in its order."""
    release = (
        models.HarnessSuiteRelease._base_manager.filter(digest=digest)
        .filter(
            Q(organization_id__isnull=True) | Q(organization_id=job.organization_id)
        )
        .values_list("manifest", flat=True)
        .first()
    )
    if release is None:
        raise ReleasePairError(f"no suite release {digest}")
    return [str(entry["key"]) for entry in (release or {}).get("scenarios") or []]


def _content(row: Any) -> dict[str, Any]:
    content: dict[str, Any] = {}
    for field in ROW_MEMBER_FIELDS:
        value = getattr(row, field)
        if value not in (None, "", [], {}):
            content[field] = value
    return content


def land_release_pair(
    job: Any,
    *,
    parent_suite_digest: str | None = None,
    models: ReleaseModels | None = None,
) -> LandedPair:
    """The release-backed environment and suite versions of ``job``'s current
    releases: the existing ones, else new ones numbered next. A revert to an earlier
    suite release finds its version again, and with it any lock of that pair.

    ``parent_suite_digest`` names the suite release a published change was sealed
    from, which becomes the new suite version's parent. The caller holds the job's row
    lock and a transaction; reads and writes are in the database only.
    """
    models = models or default_models()
    composition = _composition(job)
    if composition is None:
        raise ReleasePairError("not a composition")
    try:
        environment_digest, suite_digest = release_digests(composition)
    except (KeyError, IndexError, TypeError) as exc:
        raise ReleasePairError(f"malformed composition: {exc!r}") from exc
    keys = _suite_keys(models, job, suite_digest)
    rows = {
        row.scenario_key: row
        for row in models.HostedHarnessScenario._base_manager.filter(
            job_id=job.id, deleted=False, scenario_key__in=keys
        )
    }
    missing = [key for key in keys if key not in rows]
    if missing:
        raise ReleasePairError(f"no scenario rows for {', '.join(missing)}")
    unnumbered = [key for key in keys if rows[key].number is None]
    if unnumbered:
        raise UnnumberedScenarios(
            f"scenario rows with no number: {', '.join(unnumbered)}"
        )
    environment, environment_created = _land(
        models.HarnessEnvironmentVersion,
        job,
        hash=environment_digest,
        hash_kind=HashKind.RELEASE,
        # The copy's sub-goal catalogue is a suite file, so its environment version
        # has none: an empty catalogue grades every scenario.
        values={**_NO_ARCHIVE, "documents": {}},
    )
    parent = (
        models.HarnessSuiteVersion._base_manager.filter(
            deleted=False,
            job_id=job.id,
            hash=parent_suite_digest,
            hash_kind=HashKind.RELEASE,
            status=VersionStatus.ACTIVE,
        ).first()
        if parent_suite_digest
        else None
    )
    suite, created = _land(
        models.HarnessSuiteVersion,
        job,
        hash=suite_digest,
        hash_kind=HashKind.RELEASE,
        values={
            **_NO_ARCHIVE,
            "documents": {},
            "parent_id": parent.id if parent is not None else None,
            "authored_against_id": environment.id,
            "scenario_count": len(keys),
            "lifecycle_legacy": False,
        },
    )
    if created:
        models.HarnessSuiteMember._base_manager.bulk_create(
            [
                models.HarnessSuiteMember(
                    suite_version_id=suite.id,
                    scenario_id=rows[key].id,
                    scenario_key=key,
                    number=rows[key].number,
                    content=_content(rows[key]),
                )
                for key in keys
            ]
        )
    return LandedPair(environment, suite, environment_created or created)


@dataclass(frozen=True)
class ReleaseBackfillResult:
    job_id: str
    # "landed": a version was written; "present": both existed; "unnumbered": left
    # unindexed on purpose (see UnnumberedScenarios); "error": failed and skipped.
    outcome: str
    note: str = ""


def _heads(models: ReleaseModels, job_ids: list[Any] | None) -> Iterator[Any]:
    """Live, completed compositions' ids, a page at a time in id order, so no read
    holds more than a page however many there are. One whose creation failed has no
    scenarios to index and can never be locked."""
    heads = models.HostedHarnessJob._base_manager.filter(
        deleted=False,
        # The historical model has no State class.
        state="completed",
        environment__isnull=True,
        payload__metadata__has_key="release_composition",
    )
    if job_ids is not None:
        heads = heads.filter(id__in=job_ids)
    after = None
    while True:
        page = heads.order_by("id")
        if after is not None:
            page = page.filter(id__gt=after)
        ids = list(page.values_list("id", flat=True)[:BACKFILL_PAGE])
        yield from ids
        if len(ids) < BACKFILL_PAGE:
            return
        after = ids[-1]


def _backfill_one(models: ReleaseModels, job_id: Any) -> ReleaseBackfillResult:
    """Land one composition's pair in its own transaction, under its row lock."""
    try:
        with transaction.atomic():
            job = (
                models.HostedHarnessJob._base_manager.select_for_update()
                .filter(id=job_id, deleted=False)
                .first()
            )
            if job is None:
                return ReleaseBackfillResult(str(job_id), "present", "deleted")
            landed = land_release_pair(job, models=models).landed
    except UnnumberedScenarios as exc:
        logger.warning(
            "harness_release_versions_backfill_unnumbered",
            job_id=str(job_id),
            note=str(exc),
        )
        return ReleaseBackfillResult(str(job_id), "unnumbered", str(exc))
    except Exception as exc:  # noqa: BLE001 - one environment never stops the rest
        logger.warning(
            "harness_release_versions_backfill_failed",
            job_id=str(job_id),
            error=f"{type(exc).__name__}: {exc}",
        )
        return ReleaseBackfillResult(
            str(job_id), "error", f"{type(exc).__name__}: {exc}"
        )
    return ReleaseBackfillResult(str(job_id), "landed" if landed else "present")


def backfill_release_versions(
    job_ids: list[Any] | None = None, *, models: ReleaseModels | None = None
) -> Iterator[ReleaseBackfillResult]:
    """Land the pair of every live composition, or only these ids, one environment
    per transaction; re-running it lands only what is missing. One that can't be
    indexed is logged and skipped, never stopping the rest."""
    models = models or default_models()
    for job_id in _heads(models, job_ids):
        yield _backfill_one(models, job_id)
