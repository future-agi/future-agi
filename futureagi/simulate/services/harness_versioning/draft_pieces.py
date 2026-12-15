"""The pieces of an environment's drafts that Save, Validate and review share: which model holds a piece, a piece's
files, a tree prepared as draft content, and the refusals every write and save makes.

Nothing here writes a default or reads a review; ``drafts``, ``review`` and ``candidates`` build on it.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import structlog
from minio.error import S3Error
from urllib3.exceptions import HTTPError as Urllib3HTTPError

from simulate.models import (
    HarnessEnvironmentVersion,
    HarnessSuiteVersion,
    HostedHarnessJob,
)
from simulate.models.harness_versioning import DiscardReason, HashKind, VersionStatus
from simulate.services.harness_versioning import archives
from simulate.services.harness_versioning.versions import (
    SCENARIO_COUNT_MAX,
    USER_ORIGINS,
    _refuse_retired_keys,
    _refuse_taken_keys,
    _stage_outputs,
    environment_change,
    prepare_pieces,
    suite_change,
)
from simulate.services.hosted_harness import HostedHarnessError

DRAFT_PIECES = ("environment", "suite")
_MISSING_ARCHIVE_CODES = frozenset({"NoSuchKey", "NoSuchBucket"})
logger = structlog.get_logger(__name__)

# Version archive keys are content-addressed (sha256 of body), so a key's bytes never
# change; the mutable own_authoring_key fallback is memoized only for one request for a
# consistent snapshot. Each decoded archive is capped by archives.MAX_ARCHIVE_INFLATED_BYTES
# (512 MiB). Callers never mutate the returned dict.
# shortcut: memo lives for one request only; upgrade to a size-bounded process LRU
# keyed by content hash if Validate still shows repeated downloads.
_ARCHIVE_MEMO: ContextVar[dict[str, dict[str, bytes]] | None] = ContextVar(
    "harness_version_archive_memo", default=None
)


@contextmanager
def reading_once() -> Iterator[None]:
    """Memoize decoded version archives by storage key for this scope. Re-entrant: outer scope wins."""
    if _ARCHIVE_MEMO.get() is not None:
        yield
        return
    token = _ARCHIVE_MEMO.set({})
    try:
        yield
    finally:
        _ARCHIVE_MEMO.reset(token)


def _archive_files(key: str) -> dict[str, bytes]:
    memo = _ARCHIVE_MEMO.get()
    if memo is not None and key in memo:
        return memo[key]
    files = archives.read_archive(archives.get_archive(key))
    if memo is not None:
        memo[key] = files
    return files


def _is_missing_archive_error(exc: S3Error) -> bool:
    return exc.code in _MISSING_ARCHIVE_CODES


def _unavailable_archive_error(
    environment: HostedHarnessJob,
    piece: str,
    archive_key: str,
    exc: Urllib3HTTPError,
    *,
    fallback_key: str = "",
) -> HostedHarnessError:
    logger.warning(
        "harness_version_archive_unavailable",
        environment_id=str(environment.id),
        piece=piece,
        archive_object_key=archive_key,
        fallback_object_key=fallback_key,
        error_type=type(exc).__name__,
        error=str(exc),
    )
    return HostedHarnessError(
        "version_storage_unavailable",
        "Couldn't read this version from storage. Try again in a moment.",
        status_code=503,
        retryable=True,
    )


def _missing_archive_error(
    environment: HostedHarnessJob,
    piece: str,
    archive_key: str,
    exc: S3Error,
    *,
    fallback_key: str = "",
) -> HostedHarnessError:
    logger.warning(
        "harness_version_archive_missing",
        environment_id=str(environment.id),
        piece=piece,
        archive_object_key=archive_key,
        fallback_object_key=fallback_key,
        error_code=exc.code,
    )
    return HostedHarnessError(
        "version_archive_missing",
        f"The {piece} version archive is missing from storage.",
        status_code=409,
    )


def piece_model(piece: str) -> Any:
    return HarnessEnvironmentVersion if piece == "environment" else HarnessSuiteVersion


def piece_of(version: Any) -> str:
    return "environment" if isinstance(version, HarnessEnvironmentVersion) else "suite"


def version_error(
    code: str, message: str, status_code: int, **details: Any
) -> HostedHarnessError:
    return HostedHarnessError(code, message, status_code=status_code, details=details)


def open_draft(
    environment: HostedHarnessJob, piece: str, *, lock: bool = False
) -> Any | None:
    """The piece's open draft, fresh or stale."""
    drafts = piece_model(piece).no_workspace_objects.filter(
        job_id=environment.id, status=VersionStatus.DRAFT
    )
    if lock:
        drafts = drafts.select_for_update()
    return drafts.first()


def is_stale(draft: Any, environment: HostedHarnessJob) -> bool:
    """A draft started from a default that has moved since."""
    return bool(
        draft.parent_id != getattr(environment, f"{piece_of(draft)}_version_id")
    )


def piece_side(files: Mapping[str, bytes], piece: str) -> dict[str, bytes]:
    split = archives.split_authoring(files)
    return split.environment if piece == "environment" else split.suite


def piece_files(
    environment: HostedHarnessJob, piece: str, version: Any
) -> dict[str, bytes]:
    """A version's files; an environment with no version yet or a backfilled version
    without its own archive reads the default authoring archive (or returns ``{}``
    when no version exists yet or for immutable locked public benchmark releases)."""
    fallback = archives.own_authoring_key(environment)
    archive_key = (
        getattr(version, "archive_object_key", "") if version is not None else ""
    )
    if not archive_key:
        if fallback:
            try:
                return piece_side(_archive_files(fallback), piece)
            except Urllib3HTTPError as exc:
                raise _unavailable_archive_error(
                    environment, piece, fallback, exc
                ) from exc
            except S3Error as exc:
                if not _is_missing_archive_error(exc):
                    raise
                from simulate.services.public_benchmarks import (
                    is_public_benchmark_environment,
                )

                if is_public_benchmark_environment(environment):
                    return {}
                raise _missing_archive_error(environment, piece, fallback, exc) from exc
        if version is None:
            return {}
        from simulate.services.public_benchmarks import (
            is_public_benchmark_environment,
        )

        if is_public_benchmark_environment(environment):
            return {}
        raise HostedHarnessError(
            "version_archive_missing",
            f"The {piece} version has no stored archive.",
            status_code=409,
        )
    try:
        return piece_side(_archive_files(archive_key), piece)
    except Urllib3HTTPError as exc:
        raise _unavailable_archive_error(environment, piece, archive_key, exc) from exc
    except (S3Error, HostedHarnessError) as exc:
        missing_exc = (
            exc if isinstance(exc, S3Error) and _is_missing_archive_error(exc) else None
        )
        if fallback and fallback != archive_key:
            try:
                return piece_side(_archive_files(fallback), piece)
            except Urllib3HTTPError as fallback_exc:
                raise _unavailable_archive_error(
                    environment,
                    piece,
                    archive_key,
                    fallback_exc,
                    fallback_key=fallback,
                ) from fallback_exc
            except S3Error as fallback_exc:
                if missing_exc is not None and _is_missing_archive_error(fallback_exc):
                    raise _missing_archive_error(
                        environment,
                        piece,
                        archive_key,
                        fallback_exc,
                        fallback_key=fallback,
                    ) from fallback_exc
                raise exc from fallback_exc
        if missing_exc is not None:
            raise _missing_archive_error(
                environment, piece, archive_key, missing_exc
            ) from missing_exc
        raise


def document_token(document: Mapping[str, Any]) -> str:
    from simulate.services.harness_starting_records import scenario_token

    return scenario_token(document.get("scenario_key") or document.get("name"))


def exempted_keys(draft: Any) -> set[str]:
    if draft is None:
        return set()
    return {str(one) for one in (draft.documents or {}).get("exempt_keys") or []}


def refuse_scenario_keys(
    locked: HostedHarnessJob,
    scenarios: list[dict[str, Any]],
    *,
    origin: str,
    exempt: set[str],
) -> None:
    """A person's edit may not reuse a dropped key or take another scenario's; a
    nudge's may not take one. Keys Extend placed in this draft are not refused again."""
    checked = [one for one in scenarios if document_token(one) not in exempt]
    if origin in USER_ORIGINS:
        _refuse_retired_keys(locked, checked)
    if origin in USER_ORIGINS or origin == "nudge":
        _refuse_taken_keys(locked, checked)


def prepare_tree(
    environment: HostedHarnessJob, files: Mapping[str, bytes], *, built: bool = False
):
    """Both pieces of an edited tree, prepared as a draft stores them. ``built``: the tree's sealed bundle was resealed
    from this very tree by the chat, so the draft runs the contract it sealed."""
    split = archives.split_authoring(files)
    if "contract.json" not in split.environment or not any(
        path.startswith(archives.SUITE_ROOTS) for path in split.suite
    ):
        raise HostedHarnessError(
            "authoring_incomplete",
            "the authoring archive has no contract or no scenarios to version",
            status_code=422,
        )
    pair_body = archives.pack_archive(archives.compose(split.environment, split.suite))
    prepared = prepare_pieces(
        environment,
        split,
        outputs=_stage_outputs(pair_body),
        authoring_revision="",
        built=built,
        # A chat's save reseals its tree; it is no full build.
        full_build=False,
    )
    # A draft stands for no authoring revision until it is saved.
    prepared.environment_documents["authoring_revisions"] = []
    prepared.suite_documents["authoring_revisions"] = []
    return split, prepared


def draft_content(
    locked: HostedHarnessJob,
    piece: str,
    prepared: Any,
    *,
    origin: str,
    default: Any,
) -> dict[str, Any]:
    """A draft row's content fields: archive, hash, documents and diff against the default."""
    if piece == "environment":
        diff, summary = environment_change(
            default, prepared.contract, prepared.environment_documents
        )
        return {
            **prepared.environment_fields,
            "documents": dict(prepared.environment_documents),
            "hash": prepared.environment_hash,
            "hash_kind": HashKind.TREE_V1,
            "summary": summary,
            "diff": diff,
            "agent_version_id": locked.agent_version_id,
        }
    diff, summary = suite_change(
        default,
        prepared.scenarios,
        origin,
        prepared.suite_documents.get("dropped"),
    )
    return {
        **prepared.suite_fields,
        "documents": dict(prepared.suite_documents),
        "hash": prepared.suite_hash,
        "hash_kind": HashKind.TREE_V1,
        "summary": summary,
        "diff": diff,
        "scenario_count": min(len(prepared.scenarios), SCENARIO_COUNT_MAX),
    }


def discard_version(
    draft: Any,
    *,
    user: Any = None,
    reason: DiscardReason = DiscardReason.USER,
    **documents: Any,
) -> None:
    draft.status = VersionStatus.DISCARDED
    draft.discard_reason = reason
    fields = ["status", "discard_reason", "updated_at"]
    if user is not None:
        draft.last_edited_by = user
        fields.append("last_edited_by")
    if documents:
        draft.documents = {**(draft.documents or {}), **documents}
        fields.append("documents")
    draft.save(update_fields=fields)


def active_twin(
    model: Any, locked: HostedHarnessJob, content_hash: Any, hash_kind: Any
) -> Any | None:
    """The newest active version of the piece with this content, to reuse rather than make another. A suite
    version private to a fix's check runs is never reused for the environment."""
    versions = model.no_workspace_objects.filter(
        job=locked,
        hash=content_hash,
        hash_kind=hash_kind,
        status=VersionStatus.ACTIVE,
        evidence_import__isnull=True,
    )
    if model is HarnessSuiteVersion:
        versions = versions.filter(fix_run__isnull=True)
    return versions.order_by("-version_number").first()


def draft_changed(**details: Any) -> HostedHarnessError:
    return version_error(
        "draft_changed",
        "the unsaved changes were edited elsewhere while this chat was working; ask "
        "again to make the change on top of them",
        409,
        **details,
    )
