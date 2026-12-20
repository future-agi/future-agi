"""Release-backed versions of an environment started from a prebuilt one.

Such an environment runs sealed releases, not an authored archive. Each sealed release
it runs is indexed as a version, so a lock and a split run use the one lock model: its
environment release (the chain's tip) as an environment version, each suite release as
a suite version keyed to the environment's scenario rows. The job's default pointers
stay null: setting them would turn on every authored flow that tests them.

One function lands a pair, in the database only, for every live path: creating the
environment, publishing a chat's change and the backfill command. The migration that
indexed existing ones keeps a frozen copy of it. Members are built from the scenario
rows' columns and, for the fields no column holds, from the sealed scenario documents
the path has read, so all of them write the same content. The suite version keeps those
documents, so History and its diffs read them as they read an authored suite's. Every
suite version landed without them, as the migration landed each and an older build's
publish landed its child, takes them when the backfill runs.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any, NamedTuple

import structlog
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from simulate.models import (
    HarnessEnvironmentVersion,
    HarnessNamedSuiteMember,
    HarnessScenarioQualityReview,
    HarnessSuiteMember,
    HarnessSuiteRelease,
    HarnessSuiteVersion,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.models.harness_versioning import (
    ArchiveLayout,
    HashKind,
    VersionOrigin,
    VersionStatus,
)
from simulate.selectors.harness_named_suites import (
    latest_scenario_digests,
    scenario_content_digest,
)
from simulate.services.harness_versioning.versions import (
    MEMBER_FIELDS,
    _land,
    release_digests,
    suite_change,
)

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

# The rest of an authored member's fields, read from the sealed scenario documents: a
# row has no column for most of them. An empty one is left out, as an authored member
# leaves it out.
SEALED_MEMBER_FIELDS = tuple(
    field for field in MEMBER_FIELDS if field not in ROW_MEMBER_FIELDS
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


def _suite_releases(job: Any, digest: str) -> Any:
    """The suite releases with this digest ``job`` may read: a system one or its
    organization's."""
    return HarnessSuiteRelease._base_manager.filter(digest=digest).filter(
        Q(organization_id__isnull=True) | Q(organization_id=job.organization_id)
    )


def _suite_keys(job: Any, digest: str) -> list[str]:
    """The scenario keys the suite release lists, in its order."""
    release = _suite_releases(job, digest).values_list("manifest", flat=True).first()
    if release is None:
        raise ReleasePairError(f"no suite release {digest}")
    return [str(entry["key"]) for entry in (release or {}).get("scenarios") or []]


def _sealed_content(document: Mapping[str, Any]) -> dict[str, Any]:
    """The fields of a sealed scenario document no row column holds, as an authored
    member takes them."""
    return {
        field: document[field] for field in SEALED_MEMBER_FIELDS if document.get(field)
    }


def _content(row: Any, document: Mapping[str, Any] | None = None) -> dict[str, Any]:
    content: dict[str, Any] = {}
    for field in ROW_MEMBER_FIELDS:
        value = getattr(row, field)
        if value not in (None, "", [], {}):
            content[field] = value
    return {**content, **_sealed_content(document or {})}


def _fill(
    job: Any,
    suite: Any,
    sealed: Mapping[str, Mapping[str, Any]],
    held: dict[str, Any],
) -> None:
    """Give a suite version landed without its sealed scenario documents what they add:
    each member's fields no row column holds, and the documents themselves.

    A scenario's quality review and its named suites' pins hold the digest of the
    content they were taken at. One taken at a member's content as its rows alone gave
    it moves with that content, unless the scenario's latest content still reads that
    way: a scenario that did not change never reads as changed."""
    members = list(HarnessSuiteMember._base_manager.filter(suite_version_id=suite.id))
    moved: dict[str, tuple[str, str]] = {}
    for member in members:
        before = scenario_content_digest(member.content)
        member.content = {
            **(member.content or {}),
            **_sealed_content(sealed.get(member.scenario_key) or {}),
        }
        after = scenario_content_digest(member.content)
        if after != before:
            moved[member.scenario_key] = (before, after)
    HarnessSuiteMember._base_manager.bulk_update(members, ["content"])
    suite.documents = {**(suite.documents or {}), **held}
    suite.save(update_fields=["documents", "updated_at"])
    latest = latest_scenario_digests(environment=job, scenario_keys=list(moved))
    _carry_digests(
        job, {key: pair for key, pair in moved.items() if latest.get(key) != pair[0]}
    )


def _carry_digests(job: Any, moved: Mapping[str, tuple[str, str]]) -> None:
    """Move each quality review and named suite pin of ``job`` held at a scenario's
    content before (the first digest) to its content now (the second)."""
    if not moved:
        return
    reviews = [
        review
        for review in HarnessScenarioQualityReview._base_manager.filter(
            environment=job, scenario_key__in=list(moved)
        )
        if review.reviewed_digest == moved[review.scenario_key][0]
    ]
    for review in reviews:
        review.reviewed_digest = moved[review.scenario_key][1]
    HarnessScenarioQualityReview._base_manager.bulk_update(reviews, ["reviewed_digest"])
    pins = [
        pin
        for pin in HarnessNamedSuiteMember._base_manager.filter(
            named_suite__environment=job, scenario_key__in=list(moved)
        )
        if pin.pinned_digest == moved[pin.scenario_key][0]
    ]
    for pin in pins:
        pin.pinned_digest = moved[pin.scenario_key][1]
    HarnessNamedSuiteMember._base_manager.bulk_update(pins, ["pinned_digest"])


def number_unnumbered_scenarios(job: Any) -> int:
    """Assign sequential numbers to unnumbered live scenario rows of ``job`` in its
    current suite release's order, starting after the highest existing number on ``job``
    (including soft-deleted rows). Returns how many rows were numbered."""
    composition = _composition(job)
    if composition is None:
        raise ReleasePairError("not a composition")
    try:
        _environment_digest, suite_digest = release_digests(composition)
    except (KeyError, IndexError, TypeError) as exc:
        raise ReleasePairError(f"malformed composition: {exc!r}") from exc
    keys = _suite_keys(job, suite_digest)
    all_rows = list(
        HostedHarnessScenario._base_manager.filter(job_id=job.id).order_by(
            "created_at", "id"
        )
    )
    next_number = (
        max((row.number for row in all_rows if row.number is not None), default=0) + 1
    )
    live_by_key = {row.scenario_key: row for row in all_rows if not row.deleted}
    to_number: list[Any] = []
    seen_ids: set[Any] = set()
    for key in keys:
        row = live_by_key.get(key)
        if row is not None and row.number is None and row.id not in seen_ids:
            to_number.append(row)
            seen_ids.add(row.id)
    for row in all_rows:
        if not row.deleted and row.number is None and row.id not in seen_ids:
            to_number.append(row)
            seen_ids.add(row.id)
    if not to_number:
        return 0
    now = timezone.now()
    for row in to_number:
        row.number = next_number
        row.updated_at = now
        next_number += 1
    HostedHarnessScenario._base_manager.bulk_update(
        to_number, ["number", "updated_at"]
    )
    return len(to_number)


def land_release_pair(
    job: Any,
    *,
    parent_suite_digest: str | None = None,
    documents: list[dict[str, Any]] | None = None,
) -> LandedPair:
    """The release-backed environment and suite versions of ``job``'s current
    releases: the existing ones, else new ones numbered next. A revert to an earlier
    suite release finds its version again, and with it any lock of that pair.

    ``parent_suite_digest`` names the suite release a published change was sealed
    from, which becomes the new suite version's parent. The caller holds the job's row
    lock and a transaction; reads and writes are in the database only.

    ``documents`` are the current suite release's scenario documents, as the scenario
    index reads them: each member also takes its document's fields no row column holds,
    and the suite version keeps the documents. A suite version landed without them
    takes them now. A new child of a parent that holds its own records its change, as
    an authored suite's version does. Without them, members take the rows' columns
    only.
    """
    composition = _composition(job)
    if composition is None:
        raise ReleasePairError("not a composition")
    try:
        environment_digest, suite_digest = release_digests(composition)
    except (KeyError, IndexError, TypeError) as exc:
        raise ReleasePairError(f"malformed composition: {exc!r}") from exc
    keys = _suite_keys(job, suite_digest)
    rows = {
        row.scenario_key: row
        for row in HostedHarnessScenario._base_manager.filter(
            job_id=job.id, deleted=False, scenario_key__in=keys
        )
    }
    missing = [key for key in keys if key not in rows]
    if missing:
        raise ReleasePairError(f"no scenario rows for {', '.join(missing)}")
    numbers = {key: row.number for key, row in rows.items() if row.number is not None}
    unnumbered = [key for key in keys if key not in numbers]
    if unnumbered:
        raise UnnumberedScenarios(
            f"scenario rows with no number: {', '.join(unnumbered)}"
        )
    sealed = {
        str(document.get("scenario_key")): document for document in documents or []
    }
    scenarios = [sealed[key] for key in keys if key in sealed]
    held: dict[str, Any] = {"scenarios": scenarios} if scenarios else {}
    environment, environment_created = _land(
        HarnessEnvironmentVersion,
        job,
        hash=environment_digest,
        hash_kind=HashKind.RELEASE,
        # The copy's sub-goal catalogue is a suite file, so its environment version
        # has none: an empty catalogue grades every scenario.
        values={**_NO_ARCHIVE, "documents": {}},
    )
    parent = (
        HarnessSuiteVersion._base_manager.filter(
            deleted=False,
            job_id=job.id,
            hash=parent_suite_digest,
            hash_kind=HashKind.RELEASE,
            status=VersionStatus.ACTIVE,
        ).first()
        if parent_suite_digest
        else None
    )
    change: dict[str, Any] = {}
    if held and parent is not None and "scenarios" in (parent.documents or {}):
        # What the published change changed, as History shows it; a parent landed
        # without its scenarios has none to compare them with.
        diff, summary = suite_change(parent, scenarios, "chat")
        change = {"diff": diff, "summary": summary}
    suite, created = _land(
        HarnessSuiteVersion,
        job,
        hash=suite_digest,
        hash_kind=HashKind.RELEASE,
        values={
            **_NO_ARCHIVE,
            "documents": held,
            **change,
            "parent_id": parent.id if parent is not None else None,
            "authored_against_id": environment.id,
            "scenario_count": len(keys),
            "lifecycle_legacy": False,
        },
    )
    if created:
        HarnessSuiteMember._base_manager.bulk_create(
            [
                HarnessSuiteMember(
                    suite_version_id=suite.id,
                    scenario_id=rows[key].id,
                    scenario_key=key,
                    number=numbers[key],
                    content=_content(rows[key], sealed.get(key)),
                )
                for key in keys
            ]
        )
    if held and not created and "scenarios" not in (suite.documents or {}):
        _fill(job, suite, sealed, held)
    return LandedPair(environment, suite, environment_created or created)


@dataclass(frozen=True)
class ReleaseBackfillResult:
    job_id: str
    # "landed": a version was written; "filled": a suite version took the sealed
    # scenario documents it was landed without; "present": nothing was missing;
    # "unnumbered": left unindexed on purpose (see UnnumberedScenarios); "error": failed
    # and skipped; or, for an id named that is no live, completed copy, one of
    # NOT_A_COPY.
    outcome: str
    # Why it failed or was skipped; or, beside any other outcome, SEALED_UNREAD.
    note: str = ""


# Why a named id was not indexed: the command exits with status 1 on any of them.
NOT_A_COPY = frozenset(
    {"not_found", "not_environment", "not_composition", "not_completed"}
)
FAILED_OUTCOMES = NOT_A_COPY | {"error"}
# A suite version's sealed scenario documents couldn't be read: it keeps the rows'
# content, and the next run reads them again.
SEALED_UNREAD = "sealed scenarios unreadable"


def _not_a_copy(job_id: Any) -> str:
    """Why a named id is not one ``_heads`` reads."""
    job = (
        HostedHarnessJob._base_manager.filter(id=job_id, deleted=False)
        .only("id", "environment_id", "state", "payload")
        .first()
    )
    if job is None:
        return "not_found"
    if job.environment_id is not None:
        return "not_environment"
    if _composition(job) is None:
        return "not_composition"
    return "not_completed"


def _heads(job_ids: list[Any] | None) -> Iterator[Any]:
    """Live, completed compositions' ids, a page at a time in id order, so no read
    holds more than a page however many there are. One whose creation failed has no
    scenarios to index and can never be locked."""
    heads = HostedHarnessJob._base_manager.filter(
        deleted=False,
        state=HostedHarnessJob.State.COMPLETED,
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


def _read_sealed(job: Any, digest: str) -> list[dict[str, Any]] | None:
    """The scenario documents the suite release with this digest sealed, in its order,
    read from its archive in object storage; None when they can't be read."""
    from simulate.services.harness_releases import release_scenario_documents

    release = _suite_releases(job, digest).first()
    if release is None:
        return None
    try:
        return release_scenario_documents(release)
    except Exception:
        # An archive that can't be read never stops indexing.
        logger.warning(
            "harness_release_versions_sealed_unreadable",
            job_id=str(job.id),
            digest=digest,
            exc_info=True,
        )
        return None


def _fill_sealed(job: Any) -> tuple[bool, bool]:
    """Give each of ``job``'s release-backed suite versions landed without its sealed
    scenario documents those documents, read from its own suite release: whether any
    took them, and whether any couldn't be read and keeps the rows' content.

    One with default pointers takes none: a locked public benchmark points at its
    versions, which authored flows read through that pointer; it was landed from its
    rows and keeps their content."""
    if job.suite_version_id is not None:
        return False, False
    filled = unread = False
    versions = (
        HarnessSuiteVersion._base_manager.filter(
            deleted=False,
            job_id=job.id,
            hash_kind=HashKind.RELEASE,
            status=VersionStatus.ACTIVE,
        )
        .exclude(documents__has_key="scenarios")
        .order_by("-version_number")
    )
    for version in versions:
        documents = _read_sealed(job, version.hash)
        if documents is None:
            unread = True
            continue
        sealed = {str(document.get("scenario_key")): document for document in documents}
        _fill(job, version, sealed, {"scenarios": documents})
        filled = True
    return filled, unread


def _backfill_one(
    job_id: Any, *, number_unnumbered: bool = False
) -> ReleaseBackfillResult:
    """Land one composition's pair in its own transaction, under its row lock, and give
    its suite versions the scenario documents their suite releases sealed."""
    try:
        with transaction.atomic():
            job = (
                HostedHarnessJob._base_manager.select_for_update()
                .filter(id=job_id, deleted=False)
                .first()
            )
            if job is None:
                return ReleaseBackfillResult(str(job_id), "present", "deleted")
            if number_unnumbered:
                number_unnumbered_scenarios(job)
            landed = land_release_pair(job).landed
            filled, unread = _fill_sealed(job)
    except UnnumberedScenarios as exc:
        logger.warning(
            "harness_release_versions_backfill_unnumbered",
            job_id=str(job_id),
            note=str(exc),
        )
        return ReleaseBackfillResult(str(job_id), "unnumbered", str(exc))
    except Exception as exc:  # noqa: BLE001 - one environment never stops the rest
        logger.exception("harness_release_versions_backfill_failed", job_id=str(job_id))
        return ReleaseBackfillResult(
            str(job_id), "error", f"{type(exc).__name__}: {exc}"
        )
    outcome = "landed" if landed else "filled" if filled else "present"
    return ReleaseBackfillResult(str(job_id), outcome, SEALED_UNREAD if unread else "")


def backfill_release_versions(
    job_ids: list[Any] | None = None,
    *,
    number_unnumbered: bool = False,
) -> Iterator[ReleaseBackfillResult]:
    """Land the pair of every live composition, or only these ids, one environment
    per transaction; re-running it lands only what is missing. One that can't be
    indexed is logged and skipped, never stopping the rest. A named id that is no live,
    completed copy is reported with the reason, never dropped.

    When ``number_unnumbered`` is true, legacy copies whose scenario rows predate
    numbering have their unnumbered live rows numbered in suite-release order before
    landing their release-backed versions."""
    read = set()
    for job_id in _heads(job_ids):
        read.add(job_id)
        yield _backfill_one(job_id, number_unnumbered=number_unnumbered)
    for job_id in dict.fromkeys(job_ids or []):
        if job_id not in read:
            yield ReleaseBackfillResult(str(job_id), _not_a_copy(job_id))
