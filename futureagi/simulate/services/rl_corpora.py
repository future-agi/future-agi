"""Lazy corpus rosters, read grants, license gates, and BYO bucket registration.

Platform does not import ``fi.alk``, so handle arithmetic mirrors ALK's
``fi.alk.harness.corpora.manifest.CorpusRoster`` and is pinned against the shared
``corpus_roster_vectors.json`` test fixture.

Key invariants:
- ``CorpusRoster.__iter__`` ALWAYS raises ``TypeError`` so no caller can accidentally
  materialize 12M+ handles in a web worker.
- System corpus releases must declare ``commercial_use: true`` and an SPDX license in
  ``HOSTABLE_CORPUS_LICENSES``. No flag overrides this.
- BYO corpus releases are gated behind ``settings.RL_BYO_CORPORA``, require a signed-in
  user (never an API key alone) to accept non-commercial licenses, and enforce an active
  acknowledged ``HarnessCorpusSource`` at every use (listing, session open, evaluation).
- Bucket credentials never enter a sandbox: S3/GCS/MinIO corpora receive short-lived
  presigned GET URLs (capped at 5,000 sources and 4 hours).
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import tarfile
import tempfile
from bisect import bisect_right
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import timedelta
from pathlib import Path, PurePosixPath
from typing import Any, NoReturn, overload
from urllib.parse import urlsplit

import requests
import structlog
import urllib3
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from minio import Minio
from minio.error import S3Error

from agentcc.services.url_safety import ensure_public_http_url
from simulate.models import (
    HarnessCorpusSource,
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
    HostedHarnessSecret,
)
from simulate.models.harness_versioning import TaskSplit
from simulate.models.rl_catalog import HOSTABLE_CORPUS_LICENSES
from simulate.services.hosted_harness import HostedHarnessError
from tfc.utils.ssrf_guard import BodyTooLarge, SsrfBlocked, safe_fetch

logger = structlog.get_logger(__name__)

CORPUS_SOURCE = "corpus"
CORPUS_DOCUMENT_SCHEMA = "futureagi.corpus.v1"
CORPUS_LOCK_SCHEMA = "futureagi.corpus-release-lock.v1"
CORPUS_PROOF_ENGINE = "corpus_index"

BYO_ONLY_CORPUS_LICENSES: frozenset[str] = frozenset({"CC-BY-NC-4.0"})
SYNTHETIC_CORPUS_LICENSE = "LicenseRef-FutureAGI-Synthetic"
_BYO_CORPUS_PROVIDERS: frozenset[str] = frozenset(
    {
        HarnessCorpusSource.Provider.S3,
        HarnessCorpusSource.Provider.GCS,
        HarnessCorpusSource.Provider.MINIO,
        HarnessCorpusSource.Provider.HF,
    }
)

MAX_CORPUS_SOURCES = 5_000
MAX_CORPUS_SHARDS = 2_000
MAX_GRANT_TTL_SECONDS = 4 * 60 * 60
MAX_TASK_LIST_HANDLES = 10_000
MAX_BLIND_TASKS = 400
MAX_BYO_ARCHIVE_BYTES = 32 * 1024 * 1024
MAX_BYO_ARCHIVE_MEMBERS = 256
MAX_PROBE_BODY_BYTES = 1 * 1024 * 1024
MAX_PROBE_SHARD_BYTES = 64 * 1024 * 1024
MAX_ENDPOINT_LEN = 2048
MAX_REGION_LEN = 64
MAX_BUCKET_LEN = 255
MAX_PREFIX_LEN = 1024
BYO_CORPUS_SECRET_PREFIX = "rl-corpus:"

_VALID_CORPUS_SPLITS = frozenset({"train", "validation", "test"})
_DIGEST_HEX_LEN = 64
_S3_REGION_RE = re.compile(r"^[a-z0-9-]{1,32}$")
_NC_LICENSE_RE = re.compile(r"(?:^|-)NC(?:$|[-.])", re.IGNORECASE)


def is_non_commercial_spdx(spdx: str) -> bool:
    """Case-insensitive non-commercial SPDX check covering all *-NC* / CC-BY-NC* patterns."""
    cleaned = str(spdx or "").strip()
    if not cleaned:
        return False
    upper = cleaned.upper()
    if upper in {lic.upper() for lic in BYO_ONLY_CORPUS_LICENSES}:
        return True
    if upper.startswith("CC-BY-NC"):
        return True
    return bool(_NC_LICENSE_RE.search(upper))


def _refuse(code: str, message: str, status_code: int = 400) -> HostedHarnessError:
    return HostedHarnessError(code, message, status_code=status_code)


def _snapshot12(snapshot: str) -> str:
    raw = str(snapshot or "").strip()
    if raw.startswith("sha256:"):
        raw = raw.removeprefix("sha256:")
    if len(raw) < 12 or any(c not in "0123456789abcdefABCDEF" for c in raw[:12]):
        raise ValueError(f"invalid corpus snapshot digest: {snapshot!r}")
    return raw[:12].lower()


def _safe_relative_path(raw: Any, *, field_name: str = "path") -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise _refuse(
            "release_invalid", f"corpus {field_name} must be a non-empty string"
        )
    cleaned = raw.strip()
    posix = PurePosixPath(cleaned)
    if (
        cleaned in {".", ".."}
        or cleaned.startswith("/")
        or posix.is_absolute()
        or ".." in posix.parts
        or "\\" in cleaned
        or "\x00" in cleaned
        or posix.as_posix() != cleaned
    ):
        raise _refuse("release_invalid", f"corpus {field_name} is unsafe: {raw!r}")
    return cleaned


def _parse_canonical_ordinal(raw: str) -> int | None:
    if not raw or not raw.isascii() or not raw.isdigit():
        return None
    if len(raw) > 1 and raw[0] == "0":
        return None
    return int(raw)


def _format_handle(snapshot12: str, split: str, group_key: str, ordinal: int) -> str:
    return f"{snapshot12}.{split}.{group_key}.{ordinal}"


class _LazySplitHandles(Sequence[str]):
    """Arithmetic O(log G) sequence over one corpus split's handles without materializing them."""

    def __init__(
        self,
        snapshot12: str,
        split: str,
        split_groups: Sequence[tuple[str, int]],
    ) -> None:
        self._snapshot12 = snapshot12
        self._split = split
        keys: list[str] = []
        starts: list[int] = []
        ends: list[int] = []
        counts_by_key: dict[str, int] = {}
        cursor = 0
        for key, count in split_groups:
            if count <= 0:
                continue
            keys.append(key)
            starts.append(cursor)
            cursor += count
            ends.append(cursor)
            counts_by_key[key] = count
        self._keys = tuple(keys)
        self._starts = tuple(starts)
        self._ends = tuple(ends)
        self._counts_by_key = counts_by_key
        self._total = cursor

    def __len__(self) -> int:
        return self._total

    def _at(self, index: int) -> str:
        group_idx = bisect_right(self._ends, index)
        ordinal = index - self._starts[group_idx]
        return _format_handle(
            self._snapshot12, self._split, self._keys[group_idx], ordinal
        )

    @overload
    def __getitem__(self, index: int) -> str: ...

    @overload
    def __getitem__(self, index: slice) -> list[str]: ...

    def __getitem__(self, index: int | slice) -> str | list[str]:
        if isinstance(index, slice):
            start, stop, step = index.indices(self._total)
            return [self._at(i) for i in range(start, stop, step)]
        if isinstance(index, bool) or not isinstance(index, int):
            raise TypeError(
                f"handle index must be int or slice, not {type(index).__name__}"
            )
        if index < 0:
            index += self._total
        if index < 0 or index >= self._total:
            raise IndexError(f"{self._split} task index out of range")
        return self._at(index)

    def __contains__(self, item: object) -> bool:
        if not isinstance(item, str):
            return False
        parts = item.split(".", 2)
        if len(parts) != 3:
            return False
        snap, split, rest = parts
        if snap != self._snapshot12 or split != self._split or "." not in rest:
            return False
        group_key, ord_str = rest.rsplit(".", 1)
        ordinal = _parse_canonical_ordinal(ord_str)
        if ordinal is None:
            return False
        count = self._counts_by_key.get(group_key)
        return count is not None and 0 <= ordinal < count


class _LazyTrainHandles(_LazySplitHandles):
    """Arithmetic O(log G) sequence over train handles without materializing them."""

    def __init__(
        self,
        snapshot12: str,
        train_groups: Sequence[tuple[str, int]],
    ) -> None:
        super().__init__(snapshot12, "train", train_groups)


class CorpusRoster(Mapping[str, str]):
    """Lazy, non-enumerable roster for a sealed corpus release.

    Handles follow ``<snapshot12>.<split>.<group_key>.<ordinal>``.
    ``train`` maps to ``TaskSplit.TRAIN``; ``validation`` and ``test`` map to
    ``TaskSplit.TEST``. Iterating the roster raises ``TypeError`` by design.
    """

    def __init__(
        self,
        *,
        snapshot: str,
        groups: Sequence[Mapping[str, Any]],
        blind: Sequence[str] = (),
        evaluation_only: bool = False,
    ) -> None:
        self._snapshot = str(snapshot or "").strip()
        self._snapshot12 = _snapshot12(self._snapshot)
        normalized_groups: list[dict[str, Any]] = []
        group_counts: dict[tuple[str, str], int] = {}
        train_pairs: list[tuple[str, int]] = []
        test_total = 0

        for raw in groups:
            if not isinstance(raw, Mapping):
                raise ValueError("corpus group entry must be a mapping")
            key = str(raw.get("key") or "").strip()
            split = str(raw.get("split") or "").strip()
            count = raw.get("count")
            if not key or split not in _VALID_CORPUS_SPLITS:
                raise ValueError(f"invalid corpus group: key={key!r}, split={split!r}")
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise ValueError(f"invalid corpus group count for {key!r}: {count!r}")
            if (split, key) in group_counts:
                raise ValueError(f"duplicate corpus group ({split!r}, {key!r})")
            labels = raw.get("labels")
            label_dict = dict(labels) if isinstance(labels, Mapping) else {}
            normalized_groups.append(
                {
                    "key": key,
                    "split": split,
                    "labels": label_dict,
                    "count": count,
                }
            )
            group_counts[(split, key)] = count
            if split == "train":
                train_pairs.append((key, count))
            else:
                test_total += count

        self._groups = tuple(normalized_groups)
        self._group_counts = group_counts
        self._train_seq = _LazyTrainHandles(self._snapshot12, train_pairs)
        self._test_total = test_total
        self._blind = tuple(str(h) for h in blind)
        self._blind_set = frozenset(self._blind)
        self._evaluation_only = bool(evaluation_only)

    @property
    def snapshot(self) -> str:
        return self._snapshot

    @property
    def snapshot12(self) -> str:
        return self._snapshot12

    @property
    def evaluation_only(self) -> bool:
        return self._evaluation_only

    def parse_handle(self, handle: str) -> tuple[str, str, str, int] | None:
        if not isinstance(handle, str) or not handle:
            return None
        parts = handle.split(".", 2)
        if len(parts) != 3:
            return None
        snap, split, rest = parts
        if (
            snap != self._snapshot12
            or split not in _VALID_CORPUS_SPLITS
            or "." not in rest
        ):
            return None
        group_key, ord_str = rest.rsplit(".", 1)
        if not group_key:
            return None
        ordinal = _parse_canonical_ordinal(ord_str)
        if ordinal is None:
            return None
        count = self._group_counts.get((split, group_key))
        if count is None or not (0 <= ordinal < count):
            return None
        return snap, split, group_key, ordinal

    def __getitem__(self, handle: str) -> str:
        parsed = self.parse_handle(handle)
        if parsed is None:
            raise KeyError(handle)
        _snap, split, _group_key, _ordinal = parsed
        if split == "train":
            return TaskSplit.TRAIN
        return TaskSplit.TEST

    def get(self, handle: Any, default: Any = None) -> Any:
        if not isinstance(handle, str):
            return default
        try:
            return self[handle]
        except KeyError:
            return default

    def __contains__(self, handle: object) -> bool:
        return isinstance(handle, str) and self.parse_handle(handle) is not None

    def __len__(self) -> int:
        return len(self._train_seq) + self._test_total

    def __iter__(self) -> NoReturn:
        raise TypeError("a corpus roster is not enumerable")

    def train(self) -> Sequence[str]:
        return self._train_seq

    def split_handles(self, split: str) -> Sequence[str]:
        """Lazy sequence of handles for an exact corpus split (``train``/``validation``/``test``)."""
        if split == "train":
            return self._train_seq
        if split not in _VALID_CORPUS_SPLITS:
            raise ValueError(f"unknown corpus split: {split!r}")
        pairs = [(g["key"], g["count"]) for g in self._groups if g["split"] == split]
        return _LazySplitHandles(self._snapshot12, split, pairs)

    def blind(self) -> list[str]:
        return list(self._blind)

    def is_blind(self, handle: str) -> bool:
        return handle in self._blind_set

    def counts(self) -> dict[str, int]:
        return {
            TaskSplit.TRAIN: len(self._train_seq),
            TaskSplit.TEST: len(self._blind),
        }

    def groups(self, split: str = TaskSplit.TRAIN) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        cursor = 0
        for group in self._groups:
            if group["split"] != split:
                continue
            count = group["count"]
            result.append(
                {
                    "key": group["key"],
                    "labels": dict(group["labels"]),
                    "start": cursor,
                    "count": count,
                }
            )
            cursor += count
        return result


# --- Suite inspection helpers ------------------------------------------------------------


def is_corpus_manifest(manifest: Any) -> bool:
    return isinstance(manifest, Mapping) and manifest.get("source") == CORPUS_SOURCE


def is_corpus_suite(suite: Any) -> bool:
    if suite is None:
        return False
    projected_source = getattr(suite, "_suite_source", None)
    if projected_source is not None:
        return bool(projected_source == CORPUS_SOURCE)
    return is_corpus_manifest(getattr(suite, "manifest", None))


def _corpus_meta_of(suite: Any) -> Mapping[str, Any]:
    projected = getattr(suite, "_corpus_meta", None)
    if isinstance(projected, Mapping):
        return projected
    manifest = getattr(suite, "manifest", None)
    if isinstance(manifest, Mapping):
        corpus = manifest.get("corpus")
        if isinstance(corpus, Mapping):
            return corpus
    return {}


def _blind_handles_of(suite: Any, corpus_meta: Mapping[str, Any]) -> list[str]:
    meta_blind = corpus_meta.get("blind")
    if isinstance(meta_blind, list):
        return [str(h) for h in meta_blind if isinstance(h, str) and h]
    raw_splits = getattr(suite, "splits", None)
    if isinstance(raw_splits, Mapping):
        handles = raw_splits.get("blind")
        if isinstance(handles, list):
            return [str(h) for h in handles if isinstance(h, str) and h]
    elif isinstance(raw_splits, list):
        return [str(h) for h in raw_splits if isinstance(h, str) and h]
    return []


def roster_for_suite(suite: HarnessSuiteRelease) -> CorpusRoster:
    corpus_meta = _corpus_meta_of(suite)
    snapshot = str(corpus_meta.get("snapshot") or "").strip()
    groups = corpus_meta.get("groups")
    if not snapshot or not isinstance(groups, list):
        raise _refuse(
            "release_invalid",
            "corpus suite manifest is missing snapshot or groups",
            422,
        )
    blind = _blind_handles_of(suite, corpus_meta)
    return CorpusRoster(
        snapshot=snapshot,
        groups=groups,
        blind=blind,
        evaluation_only=bool(corpus_meta.get("evaluation_only", False)),
    )


def parse_blind_document(raw: Any) -> list[str]:
    if isinstance(raw, list):
        handles = raw
    elif isinstance(raw, Mapping) and isinstance(raw.get("handles"), list):
        handles = raw["handles"]
    else:
        raise _refuse(
            "release_invalid",
            "blind.json must be a list of handles or {handles: [...]}",
        )
    if any(not isinstance(item, str) or not item for item in handles):
        raise _refuse("release_invalid", "blind.json entries must be non-empty strings")
    if len(set(handles)) != len(handles):
        raise _refuse("release_invalid", "blind.json contains duplicate handles")
    return list(handles)


# --- Sealed corpus validation (used by harness_releases._checked_suite & locks) ----------


def validate_corpus_license(
    license_doc: Any, *, is_system_release: bool, suite_name: str
) -> dict[str, Any]:
    if not isinstance(license_doc, Mapping):
        raise _refuse("release_invalid", "corpus manifest is missing a license block")
    spdx = str(license_doc.get("spdx") or "").strip()
    commercial_use = license_doc.get("commercial_use")
    text_sha256 = str(license_doc.get("text_sha256") or "").strip()
    attribution = str(license_doc.get("attribution") or "").strip()
    if (
        not spdx
        or not isinstance(commercial_use, bool)
        or len(text_sha256) != _DIGEST_HEX_LEN
        or any(c not in "0123456789abcdefABCDEF" for c in text_sha256)
    ):
        raise _refuse(
            "release_invalid",
            "corpus license must declare spdx, boolean commercial_use, and 64-hex text_sha256",
        )
    if is_non_commercial_spdx(spdx) and commercial_use:
        raise _refuse(
            "corpus_license_invalid",
            f"License {spdx!r} is non-commercial and cannot declare commercial_use=true.",
            422,
        )
    if is_system_release:
        if not commercial_use or spdx not in HOSTABLE_CORPUS_LICENSES:
            raise _refuse(
                "corpus_license_not_hostable",
                f"System corpus release {suite_name!r} has non-hostable license {spdx!r} "
                f"(commercial_use={commercial_use}); only commercial releases under "
                f"{sorted(HOSTABLE_CORPUS_LICENSES)} may be hosted.",
                422,
            )
    return {
        "spdx": spdx,
        "commercial_use": commercial_use,
        "text_sha256": text_sha256.lower(),
        "attribution": attribution,
    }


def validate_corpus_proofs(
    proofs_doc: Mapping[str, Any], *, environment_digest: str, suite_name: str
) -> None:
    if not isinstance(proofs_doc, Mapping):
        raise _refuse(
            "suite_runtime_unproved",
            f"{suite_name} has no corpus index proof",
            400,
        )
    if (
        "environment" in proofs_doc
        and proofs_doc.get("environment") is not None
        and proofs_doc.get("environment") != environment_digest
    ):
        raise _refuse(
            "release_invalid",
            "corpus proofs.json environment digest does not match environment release",
            400,
        )
    candidates = [
        proofs_doc,
        proofs_doc.get("corpus")
        if isinstance(proofs_doc.get("corpus"), Mapping)
        else None,
        proofs_doc.get("runtime")
        if isinstance(proofs_doc.get("runtime"), Mapping)
        else None,
    ]
    section = next(
        (
            c
            for c in candidates
            if isinstance(c, Mapping) and c.get("engine") == CORPUS_PROOF_ENGINE
        ),
        None,
    )
    if section is None:
        raise _refuse(
            "suite_runtime_unproved",
            f"{suite_name} has no passing {CORPUS_PROOF_ENGINE} proof",
            400,
        )
    overlap = section.get("document_overlap")
    blind_failures = section.get("blind_load_failures")
    if (
        isinstance(overlap, bool)
        or overlap != 0
        or isinstance(blind_failures, bool)
        or blind_failures != 0
    ):
        raise _refuse(
            "suite_runtime_unproved",
            f"{suite_name} failed corpus proof checks "
            f"(document_overlap={overlap!r}, blind_load_failures={blind_failures!r})",
            400,
        )


def validate_corpus_documents(
    *,
    suite_manifest: Mapping[str, Any],
    corpus_doc: Mapping[str, Any],
    blind_raw: Any,
    proofs_doc: Mapping[str, Any],
    environment_digest: str,
    is_system_release: bool,
) -> tuple[CorpusRoster, dict[str, Any]]:
    """Validate corpus manifest, corpus.json, blind.json, and proofs.json together."""
    suite_name = str(suite_manifest.get("name") or "")
    listed_files = {
        record.get("path")
        for record in (suite_manifest.get("files") or [])
        if isinstance(record, Mapping)
    }
    for required_file in ("corpus.json", "blind.json", "proofs.json"):
        if required_file not in listed_files:
            raise _refuse(
                "release_invalid",
                f"corpus suite.json must list {required_file!r} in files",
            )
    if suite_manifest.get("scenarios") != []:
        raise _refuse(
            "release_invalid",
            "corpus suite.json must declare an empty scenarios list",
        )

    corpus_meta = suite_manifest.get("corpus")
    if not isinstance(corpus_meta, Mapping):
        raise _refuse("release_invalid", "corpus suite.json is missing a corpus block")

    license_info = validate_corpus_license(
        corpus_meta.get("license"),
        is_system_release=is_system_release,
        suite_name=suite_name,
    )

    if (
        not isinstance(corpus_doc, Mapping)
        or corpus_doc.get("schema_version") != CORPUS_DOCUMENT_SCHEMA
    ):
        raise _refuse(
            "release_invalid",
            f"corpus.json must declare schema_version={CORPUS_DOCUMENT_SCHEMA!r}",
        )

    snapshot = str(corpus_meta.get("snapshot") or "").strip()
    doc_snapshot = str(corpus_doc.get("snapshot") or "").strip()
    if not snapshot or snapshot != doc_snapshot:
        raise _refuse(
            "release_invalid", "suite.json and corpus.json snapshots do not match"
        )

    groups = corpus_meta.get("groups")
    doc_groups = corpus_doc.get("groups")
    if not isinstance(groups, list) or not groups or groups != doc_groups:
        raise _refuse(
            "release_invalid",
            "suite.json and corpus.json group tables must be non-empty and identical",
        )

    sources = corpus_doc.get("sources")
    if not isinstance(sources, list) or len(sources) > MAX_CORPUS_SOURCES:
        raise _refuse(
            "release_invalid",
            f"corpus.json sources must be a list of at most {MAX_CORPUS_SOURCES} entries",
        )
    for src in sources:
        if not isinstance(src, Mapping):
            raise _refuse(
                "release_invalid", "corpus.json source entry must be an object"
            )
        _safe_relative_path(src.get("path"), field_name="source path")
        size = src.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise _refuse(
                "release_invalid",
                "corpus.json source size must be a non-negative integer",
            )
        if not (src.get("etag") or src.get("sha256")):
            raise _refuse(
                "release_invalid", "corpus.json source must declare etag or sha256"
            )

    shards = corpus_doc.get("shards")
    if not isinstance(shards, list) or len(shards) > MAX_CORPUS_SHARDS:
        raise _refuse(
            "release_invalid",
            f"corpus.json shards must be a list of at most {MAX_CORPUS_SHARDS} entries",
        )
    shards_by_group: dict[int, list[tuple[int, int]]] = {
        i: [] for i in range(len(groups))
    }
    for shard in shards:
        if not isinstance(shard, Mapping):
            raise _refuse(
                "release_invalid", "corpus.json shard entry must be an object"
            )
        g_idx = shard.get("group")
        first = shard.get("first")
        count = shard.get("count")
        size = shard.get("size")
        sha = str(shard.get("sha256") or "")
        if (
            isinstance(g_idx, bool)
            or not isinstance(g_idx, int)
            or not (0 <= g_idx < len(groups))
        ):
            raise _refuse(
                "release_invalid",
                f"corpus.json shard references invalid group {g_idx!r}",
            )
        if (
            isinstance(first, bool)
            or not isinstance(first, int)
            or isinstance(count, bool)
            or not isinstance(count, int)
            or first < 0
            or count < 0
            or isinstance(size, bool)
            or not isinstance(size, int)
            or size < 0
        ):
            raise _refuse(
                "release_invalid", "corpus.json shard has invalid first/count/size"
            )
        if len(sha) != _DIGEST_HEX_LEN or any(
            c not in "0123456789abcdefABCDEF" for c in sha
        ):
            raise _refuse(
                "release_invalid", "corpus.json shard sha256 must be 64 hex chars"
            )
        _safe_relative_path(shard.get("path"), field_name="shard path")
        shards_by_group[g_idx].append((first, count))

    for idx, group in enumerate(groups):
        cursor = 0
        for first, count in sorted(shards_by_group[idx], key=lambda item: item[0]):
            if first != cursor:
                raise _refuse(
                    "release_invalid",
                    f"corpus.json shards for group {idx} are not contiguous (expected first={cursor}, got {first})",
                )
            cursor += count
        expected_count = group.get("count") if isinstance(group, Mapping) else None
        if cursor != expected_count:
            raise _refuse(
                "release_invalid",
                f"corpus group {idx} count ({expected_count}) does not match shard counts ({cursor})",
            )

    blind_handles = parse_blind_document(blind_raw)
    if len(blind_handles) > MAX_BLIND_TASKS:
        raise _refuse(
            "release_invalid",
            f"corpus blind set exceeds maximum of {MAX_BLIND_TASKS} tasks",
        )
    declared_blind_count = corpus_meta.get("blind_count")
    if declared_blind_count is not None and declared_blind_count != len(blind_handles):
        raise _refuse(
            "release_invalid",
            f"suite.json blind_count ({declared_blind_count}) does not match blind.json ({len(blind_handles)})",
        )

    try:
        roster = CorpusRoster(
            snapshot=snapshot,
            groups=groups,
            blind=blind_handles,
            evaluation_only=bool(corpus_meta.get("evaluation_only", False)),
        )
    except ValueError as exc:
        raise _refuse("release_invalid", str(exc)) from exc

    for handle in blind_handles:
        if roster.get(handle) != TaskSplit.TEST:
            raise _refuse(
                "release_invalid",
                f"blind.json handle {handle!r} is not a valid validation/test handle in this corpus",
            )

    validate_corpus_proofs(
        proofs_doc,
        environment_digest=environment_digest,
        suite_name=suite_name,
    )
    return roster, license_info


# --- Use-time license & source enforcement -----------------------------------------------


def require_corpus_source(
    suite: HarnessSuiteRelease | None, organization: Any
) -> HarnessCorpusSource | None:
    """Enforce corpus availability and license acknowledgement on EVERY use.

    - Non-corpus suites: no-op, returns ``None``.
    - System corpus releases (``organization_id is None``): verifies non-deleted and
      commercial hostable license (defense-in-depth), returns ``None``.
    - Org BYO corpus releases: requires an active non-deleted ``HarnessCorpusSource``
      owned by ``organization`` with ``commercial_use or acknowledged_at is not None``.
      Refuses ``release_removed`` (410) or ``corpus_license_unacknowledged`` (403).
    """
    if not is_corpus_suite(suite) or suite is None:
        return None
    if suite.deleted or (
        getattr(suite, "environment", None) is not None and suite.environment.deleted
    ):
        raise _refuse(
            "release_removed",
            "This corpus release is no longer available.",
            410,
        )
    if suite.organization_id is None:
        corpus_meta = _corpus_meta_of(suite)
        license_doc = corpus_meta.get("license")
        if not isinstance(license_doc, Mapping):
            raise _refuse(
                "corpus_license_not_hostable",
                f"System corpus release {suite.name!r} is missing a license declaration.",
                403,
            )
        spdx = str(license_doc.get("spdx") or "").strip()
        commercial = license_doc.get("commercial_use") is True
        if not commercial or spdx not in HOSTABLE_CORPUS_LICENSES:
            raise _refuse(
                "corpus_license_not_hostable",
                f"System corpus release {suite.name!r} has non-hostable license {spdx!r}.",
                403,
            )
        return None

    org_id = getattr(organization, "id", organization)
    if org_id is None or suite.organization_id != org_id:
        raise _refuse(
            "release_removed",
            "This corpus release is not available to this organization.",
            410,
        )
    source = (
        HarnessCorpusSource.no_workspace_objects.filter(
            suite=suite,
            organization_id=org_id,
            deleted=False,
        )
        .order_by("-created_at")
        .first()
    )
    if source is None:
        raise _refuse(
            "release_removed",
            "The bucket source for this corpus release has been removed.",
            410,
        )
    if not (source.commercial_use or source.acknowledged_at is not None):
        raise _refuse(
            "corpus_license_unacknowledged",
            "Non-commercial corpus license must be acknowledged before use.",
            403,
        )
    return source


def byo_corpus_suites(
    organization: Any,
    *,
    environment_name_filter: str | None = None,
    suite_name_filter: str | None = None,
) -> Iterator[HarnessSuiteRelease]:
    """Yield caller's own BYO corpus suites that pass ``require_corpus_source`` and split minimums."""
    if not getattr(settings, "RL_BYO_CORPORA", False) or organization is None:
        return
    from simulate.services.harness_versioning.locked_versions import MIN_TEST_TASKS

    org_id = getattr(organization, "id", organization)
    filters: dict[str, Any] = {
        "organization_id": org_id,
        "deleted": False,
        "environment__deleted": False,
        "environment__parent__isnull": True,
        "manifest__source": CORPUS_SOURCE,
    }
    if environment_name_filter is not None:
        filters["environment__name"] = environment_name_filter
    if suite_name_filter is not None:
        filters["name"] = suite_name_filter

    queryset = (
        HarnessSuiteRelease.no_workspace_objects.filter(**filters)
        .select_related("environment")
        .order_by("-created_at")
    )
    for suite in queryset:
        try:
            require_corpus_source(suite, organization)
            roster = roster_for_suite(suite)
            counts = roster.counts()
        except (HostedHarnessError, ValueError) as exc:
            logger.warning(
                "skipping_malformed_or_disallowed_byo_corpus",
                suite_id=str(getattr(suite, "id", "")),
                suite_name=str(getattr(suite, "name", "")),
                error=str(exc),
            )
            continue
        if counts[TaskSplit.TEST] >= MIN_TEST_TASKS and (
            counts[TaskSplit.TRAIN] > 0 or roster.evaluation_only
        ):
            yield suite


def lookup_byo_corpus_suite(
    organization: Any,
    *,
    environment_name: str,
    suite_name: str,
) -> HarnessSuiteRelease | None:
    """Resolve one org BYO corpus suite by name, raising 403/410 if its source is unacknowledged/deleted."""
    if not getattr(settings, "RL_BYO_CORPORA", False) or organization is None:
        return None
    from simulate.services.harness_versioning.locked_versions import MIN_TEST_TASKS

    org_id = getattr(organization, "id", organization)
    suite = (
        HarnessSuiteRelease.no_workspace_objects.filter(
            organization_id=org_id,
            deleted=False,
            environment__deleted=False,
            environment__parent__isnull=True,
            environment__name=environment_name,
            name=suite_name,
            manifest__source=CORPUS_SOURCE,
        )
        .select_related("environment")
        .order_by("-created_at")
        .first()
    )
    if suite is None:
        return None
    # Enforces active source + license acknowledgement (raises 403 or 410 if violated).
    require_corpus_source(suite, organization)
    roster = roster_for_suite(suite)
    counts = roster.counts()
    if counts[TaskSplit.TEST] < MIN_TEST_TASKS or (
        counts[TaskSplit.TRAIN] <= 0 and not roster.evaluation_only
    ):
        return None
    return suite


# --- Per-session read grants (no bucket credentials ever enter a sandbox) ----------------


def _join_prefix(prefix: str, relative_path: str) -> str:
    clean_prefix = prefix.strip().strip("/")
    clean_rel = relative_path.lstrip("/")
    return f"{clean_prefix}/{clean_rel}" if clean_prefix else clean_rel


def _https_remote_url(entry: Mapping[str, Any]) -> str | None:
    """Return a cleaned ``https://`` ``remote_url`` from a corpus source entry, or ``None``."""
    raw = entry.get("remote_url")
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return None
    if parsed.scheme != "https" or not parsed.hostname:
        return None
    return cleaned


def _collect_grant_paths(corpus_doc: Mapping[str, Any]) -> list[str]:
    sources = corpus_doc.get("sources") or []
    shards = corpus_doc.get("shards") or []
    if len(sources) > MAX_CORPUS_SOURCES:
        raise _refuse(
            "corpus_too_many_sources",
            f"Corpus declares {len(sources)} sources (maximum {MAX_CORPUS_SOURCES}).",
            422,
        )
    if len(shards) > MAX_CORPUS_SHARDS:
        raise _refuse(
            "corpus_too_many_shards",
            f"Corpus declares {len(shards)} shards (maximum {MAX_CORPUS_SHARDS}).",
            422,
        )
    paths: list[str] = []
    seen: set[str] = set()
    for entry in (*shards, *sources):
        if not isinstance(entry, Mapping):
            continue
        rel = _safe_relative_path(entry.get("path"), field_name="object path")
        if rel not in seen:
            seen.add(rel)
            paths.append(rel)
    return paths


def _byo_secret_payload(source: HarnessCorpusSource) -> dict[str, Any]:
    if not source.secret_name:
        return {}
    secret = (
        HostedHarnessSecret.no_workspace_objects.filter(
            organization_id=source.organization_id,
            name=source.secret_name,
            deleted=False,
        )
        .order_by("-created_at")
        .first()
    )
    if secret is None:
        raise _refuse(
            "corpus_credentials_missing",
            "Credentials for this BYO corpus source are no longer available.",
            410,
        )
    raw = secret.get_value()
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, Mapping):
            return dict(parsed)
    except ValueError:
        pass
    return {"token": raw}


def _validate_byo_region(region: str) -> str:
    cleaned = region.strip()
    if not cleaned:
        return ""
    if len(cleaned) > MAX_REGION_LEN or not _S3_REGION_RE.fullmatch(cleaned):
        raise _refuse(
            "corpus_region_invalid",
            "region must match ^[a-z0-9-]{1,32}$ (lowercase letters, digits, hyphens).",
            400,
        )
    return cleaned


def _resolved_byo_endpoint_url(
    provider: str, endpoint: str, region: str, bucket: str
) -> str:
    cleaned = endpoint.strip()
    if provider == HarnessCorpusSource.Provider.HF:
        return cleaned or f"https://huggingface.co/datasets/{bucket.strip().strip('/')}"
    if cleaned:
        return cleaned
    if provider == HarnessCorpusSource.Provider.GCS:
        return "https://storage.googleapis.com"
    if provider == HarnessCorpusSource.Provider.S3:
        valid_region = _validate_byo_region(region) or "us-east-1"
        return f"https://s3.{valid_region}.amazonaws.com"
    raise _refuse(
        "corpus_endpoint_invalid",
        "MinIO BYO corpus sources must declare a public HTTP(S) endpoint.",
        400,
    )


def _build_byo_minio_client(
    source: HarnessCorpusSource, creds: Mapping[str, Any]
) -> Minio:
    valid_region = _validate_byo_region(source.region)
    endpoint_url = _resolved_byo_endpoint_url(
        source.provider, source.endpoint, valid_region, source.bucket
    )
    try:
        ensure_public_http_url(
            endpoint_url,
            "Corpus storage endpoint must be a public HTTP(S) URL.",
            allow_unresolvable=bool(getattr(settings, "TESTING", False)),
        )
    except ValueError as exc:
        raise _refuse("corpus_endpoint_invalid", str(exc), 400) from exc
    parsed = urlsplit(endpoint_url)
    host = parsed.netloc or parsed.path
    secure = parsed.scheme != "http"
    return Minio(
        host,
        access_key=str(creds.get("access_key") or ""),
        secret_key=str(creds.get("secret_key") or ""),
        session_token=str(creds.get("session_token") or "") or None,
        region=valid_region or "us-east-1",
        secure=secure,
    )


def _hf_base_url(source: HarnessCorpusSource) -> str:
    if source.endpoint.strip():
        return source.endpoint.strip().rstrip("/")
    revision = source.prefix.strip().strip("/") or "main"
    bucket = source.bucket.strip().strip("/")
    return f"https://huggingface.co/datasets/{bucket}/resolve/{revision}"


def _platform_corpus_bucket() -> str:
    bucket = str(
        getattr(settings, "RL_CORPUS_BUCKET", "")
        or os.getenv("RL_CORPUS_BUCKET", "")
        or os.getenv("S3_BUCKET", "")
    ).strip()
    if not bucket:
        raise _refuse(
            "corpus_bucket_unconfigured",
            "RL_CORPUS_BUCKET (or S3_BUCKET) is not configured for hosted corpus releases.",
            503,
        )
    return bucket


def _validate_platform_source_prefix(source: HarnessCorpusSource, org_id: Any) -> str:
    """Enforce org-scoped prefix containment for Platform-hosted synthetic corpora."""
    clean_prefix = source.prefix.strip().strip("/")
    expected_root = f"synthetic/{org_id}/"
    if not clean_prefix or "\\" in clean_prefix or "\x00" in clean_prefix:
        raise _refuse(
            "corpus_prefix_invalid",
            "Platform corpus source prefix must stay within the organization's synthetic namespace.",
            403,
        )
    posix = PurePosixPath(clean_prefix)
    if (
        posix.is_absolute()
        or ".." in posix.parts
        or posix.as_posix() != clean_prefix
        or not f"{clean_prefix}/".startswith(expected_root)
    ):
        raise _refuse(
            "corpus_prefix_invalid",
            "Platform corpus source prefix must stay within the organization's synthetic namespace.",
            403,
        )
    return clean_prefix


def _presign_platform_corpus_bucket(
    *,
    bucket: str,
    prefix: str,
    corpus_doc: Mapping[str, Any],
    paths: Sequence[str],
    expires: timedelta,
    egress_hosts: set[str],
    redact_values: list[str],
) -> dict[str, Any]:
    """Presign every shard and non-remote source object from Platform's ``RL_CORPUS_BUCKET``."""
    from tfc.utils.storage_client import get_presigned_object_url

    shard_paths: set[str] = set()
    for shard in corpus_doc.get("shards") or []:
        if isinstance(shard, Mapping):
            shard_paths.add(
                _safe_relative_path(shard.get("path"), field_name="object path")
            )
    remote_source_paths: set[str] = set()
    for src in corpus_doc.get("sources") or []:
        if not isinstance(src, Mapping):
            continue
        remote_url = _https_remote_url(src)
        if remote_url is None:
            continue
        rel = _safe_relative_path(src.get("path"), field_name="object path")
        if rel not in shard_paths:
            remote_source_paths.add(rel)
        remote_host = urlsplit(remote_url).hostname
        if remote_host:
            egress_hosts.add(remote_host)

    urls: dict[str, str] = {}
    for rel_path in paths:
        if rel_path in remote_source_paths:
            continue
        object_key = _join_prefix(prefix, rel_path)
        signed = get_presigned_object_url(bucket, object_key, expires=expires)
        urls[rel_path] = signed
        host = urlsplit(signed).hostname
        if host:
            egress_hosts.add(host)
        redact_values.append(signed)
    return {
        "grant": {"urls": urls},
        "egress_hosts": sorted(egress_hosts),
        "redact_values": redact_values,
    }


def read_grant(
    playable: Any,
    *,
    ttl_seconds: int,
    organization: Any = None,
) -> dict[str, Any] | None:
    """Build a per-session read grant for a corpus playable, or ``None`` for non-corpora.

    Returns ``{"grant": dict, "egress_hosts": list[str], "redact_values": list[str]}``.
    Bucket credentials never enter the returned ``grant``; S3/GCS/MinIO/Platform objects are
    presigned with ``expires <= 4 hours`` and at most ``5,000`` sources.
    """
    suite = getattr(playable, "suite_release", None)
    if not is_corpus_suite(suite) or suite is None:
        return None

    from simulate.services.harness_releases import _download, archive_files

    clamped_ttl = max(1, min(int(ttl_seconds), MAX_GRANT_TTL_SECONDS))
    expires = timedelta(seconds=clamped_ttl)

    files = archive_files(_download(suite.object_key))
    raw_corpus = files.get("corpus.json")
    if raw_corpus is None:
        raise _refuse(
            "release_invalid", "corpus release archive is missing corpus.json", 422
        )
    try:
        corpus_doc = json.loads(raw_corpus.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise _refuse(
            "release_invalid", "corpus.json is not valid UTF-8 JSON", 422
        ) from exc

    paths = _collect_grant_paths(corpus_doc)
    egress_hosts: set[str] = set()
    redact_values: list[str] = []

    if suite.organization_id is None:
        # System hosted corpus: presign every shard and non-remote source object from
        # RL_CORPUS_BUCKET (falling back to S3_BUCKET when RL_CORPUS_BUCKET is unset).
        # Sources declaring a pinned https:// remote_url are omitted from grant["urls"]
        # so ALK falls back to source.remote_url, while their hostnames are added to
        # egress_hosts so the sandbox allowlist permits fetching them.
        require_corpus_source(suite, None)
        bucket = _platform_corpus_bucket()
        prefix = str(
            corpus_doc.get("prefix")
            or getattr(settings, "RL_CORPUS_PREFIX", "")
            or os.getenv("RL_CORPUS_PREFIX", "")
            or ""
        ).strip()
        suite_name = str(getattr(suite, "name", None) or "").strip()
        if not prefix and suite_name:
            prefix = f"rl-catalog/{suite_name}"
        return _presign_platform_corpus_bucket(
            bucket=bucket,
            prefix=prefix,
            corpus_doc=corpus_doc,
            paths=paths,
            expires=expires,
            egress_hosts=egress_hosts,
            redact_values=redact_values,
        )

    # Org corpus (BYO or Platform-hosted synthetic): enforce live acknowledged source at boot time.
    effective_org = organization if organization is not None else suite.organization
    source = require_corpus_source(suite, effective_org)
    assert source is not None

    if source.provider == HarnessCorpusSource.Provider.PLATFORM:
        bucket = _platform_corpus_bucket()
        if source.bucket and source.bucket.strip() != bucket:
            raise _refuse(
                "corpus_bucket_invalid",
                "Platform corpus source bucket does not match configured corpus bucket.",
                403,
            )
        org_id = getattr(effective_org, "id", effective_org)
        clean_prefix = _validate_platform_source_prefix(source, org_id)
        return _presign_platform_corpus_bucket(
            bucket=bucket,
            prefix=clean_prefix,
            corpus_doc=corpus_doc,
            paths=paths,
            expires=expires,
            egress_hosts=egress_hosts,
            redact_values=redact_values,
        )

    creds = _byo_secret_payload(source)

    if source.provider == HarnessCorpusSource.Provider.HF:
        base_url = _hf_base_url(source)
        host = urlsplit(base_url).hostname
        if host:
            egress_hosts.add(host)
        headers: dict[str, str] = {}
        token = str(creds.get("token") or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
            redact_values.append(token)
        grant: dict[str, Any] = {"base_url": base_url}
        if headers:
            grant["headers"] = headers
        return {
            "grant": grant,
            "egress_hosts": sorted(egress_hosts),
            "redact_values": redact_values,
        }

    # BYO S3 / GCS / MinIO: presign locally, never pass bucket credentials into sandbox.
    client = _build_byo_minio_client(source, creds)
    urls = {}
    for rel_path in paths:
        object_key = _join_prefix(source.prefix, rel_path)
        signed = client.presigned_get_object(
            source.bucket,
            object_key,
            expires=expires,
        )
        urls[rel_path] = signed
        host = urlsplit(signed).hostname
        if host:
            egress_hosts.add(host)
        redact_values.append(signed)
    for secret_val in (
        creds.get("access_key"),
        creds.get("secret_key"),
        creds.get("session_token"),
    ):
        if isinstance(secret_val, str) and secret_val:
            redact_values.append(secret_val)
    return {
        "grant": {"urls": urls},
        "egress_hosts": sorted(egress_hosts),
        "redact_values": redact_values,
    }


# --- BYO Corpus Registration (P4) --------------------------------------------------------


def _safe_extract_byo_archive(archive_bytes: bytes, dest: Path) -> tuple[Path, Path]:
    if not archive_bytes:
        raise _refuse("release_invalid", "corpus archive is empty")
    if len(archive_bytes) > MAX_BYO_ARCHIVE_BYTES:
        raise _refuse(
            "release_invalid",
            f"corpus archive exceeds {MAX_BYO_ARCHIVE_BYTES} bytes",
        )
    try:
        tf = tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz")
    except (tarfile.TarError, OSError) as exc:
        raise _refuse(
            "release_invalid", "corpus archive is not a valid tar.gz file"
        ) from exc

    with tf:
        members = tf.getmembers()
        if len(members) > MAX_BYO_ARCHIVE_MEMBERS:
            raise _refuse("release_invalid", "corpus archive contains too many members")
        total_unpacked = 0
        root_resolved = dest.resolve()
        for member in members:
            if member.issym() or member.islnk() or member.isdev():
                raise _refuse(
                    "release_invalid", f"unsupported archive member: {member.name!r}"
                )
            posix = PurePosixPath(member.name)
            if posix.is_absolute() or ".." in posix.parts:
                raise _refuse(
                    "release_invalid", f"unsafe archive path: {member.name!r}"
                )
            target = (dest / posix).resolve()
            if not target.is_relative_to(root_resolved):
                raise _refuse(
                    "release_invalid", f"archive path escapes root: {member.name!r}"
                )
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                total_unpacked += member.size
                if total_unpacked > MAX_BYO_ARCHIVE_BYTES:
                    raise _refuse(
                        "release_invalid", "unpacked corpus archive exceeds size limit"
                    )
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise _refuse(
                        "release_invalid",
                        f"could not read archive member: {member.name!r}",
                    )
                target.write_bytes(extracted.read())

    env_dir = dest / "environment"
    suite_dir = dest / "suite"
    if not env_dir.is_dir() or not suite_dir.is_dir():
        raise _refuse(
            "release_invalid",
            "corpus archive must contain environment/ and suite/ directories",
        )
    return env_dir, suite_dir


def _validate_byo_endpoint(
    provider: str, endpoint: str, bucket: str, *, region: str = ""
) -> str:
    cleaned = endpoint.strip()
    if len(cleaned) > MAX_ENDPOINT_LEN:
        raise _refuse(
            "corpus_endpoint_invalid",
            f"endpoint must be at most {MAX_ENDPOINT_LEN} characters.",
            400,
        )
    valid_region = _validate_byo_region(region)
    final_url = _resolved_byo_endpoint_url(provider, cleaned, valid_region, bucket)
    try:
        ensure_public_http_url(
            final_url,
            "Corpus storage endpoint must be a public HTTP(S) URL.",
            allow_unresolvable=bool(getattr(settings, "TESTING", False)),
        )
    except ValueError as exc:
        raise _refuse("corpus_endpoint_invalid", str(exc), 400) from exc
    if provider == HarnessCorpusSource.Provider.HF:
        host = (urlsplit(final_url).hostname or "").lower()
        if host != "huggingface.co" and not host.endswith(".huggingface.co"):
            raise _refuse(
                "corpus_endpoint_invalid",
                "Hugging Face corpus endpoints must target huggingface.co.",
                400,
            )
    return cleaned


def _verify_license_acknowledgement(
    license_info: Mapping[str, Any],
    acknowledgement: Mapping[str, Any] | None,
) -> bool:
    """Verify acknowledgement matches manifest SPDX & text_sha256.

    Returns True when an explicit matching acknowledgement was supplied.
    """
    commercial = bool(license_info["commercial_use"])
    if acknowledgement is None:
        if not commercial:
            raise _refuse(
                "corpus_license_unacknowledged",
                "Non-commercial corpus requires an explicit license_acknowledgement matching "
                "the manifest spdx, text_sha256, and non_commercial_use_only=true.",
                400,
            )
        return False
    if not isinstance(acknowledgement, Mapping):
        raise _refuse(
            "corpus_license_unacknowledged",
            "license_acknowledgement must be an object.",
            400,
        )
    ack_spdx = str(acknowledgement.get("spdx") or "").strip()
    ack_sha = str(acknowledgement.get("text_sha256") or "").strip().lower()
    if ack_spdx != license_info["spdx"] or ack_sha != license_info["text_sha256"]:
        raise _refuse(
            "corpus_license_unacknowledged",
            "license_acknowledgement spdx and text_sha256 must match the corpus manifest exactly.",
            400,
        )
    if not commercial and acknowledgement.get("non_commercial_use_only") is not True:
        raise _refuse(
            "corpus_license_unacknowledged",
            "Non-commercial corpus acknowledgement must set non_commercial_use_only=true.",
            400,
        )
    return True


def _probe_fetch(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    max_bytes: int = MAX_PROBE_BODY_BYTES,
) -> Any:
    """DNS-rebinding-safe, size-bounded GET used for BYO corpus probes.

    Never echoes the target or presigned URL in raised error messages.
    """
    try:
        return safe_fetch(
            url,
            method="GET",
            headers=dict(headers or {}),
            timeout=20.0,
            total_timeout=25.0,
            max_bytes=max_bytes,
            follow_redirects=False,
        )
    except SsrfBlocked as exc:
        raise _refuse(
            "corpus_endpoint_invalid",
            "Corpus storage endpoint must resolve to a public HTTP(S) address.",
            400,
        ) from exc
    except BodyTooLarge as exc:
        raise _refuse(
            "corpus_source_probe_failed",
            f"Probed corpus object exceeded the {max_bytes}-byte probe limit.",
            400,
        ) from exc
    except (
        requests.RequestException,
        urllib3.exceptions.HTTPError,
        TimeoutError,
        OSError,
        ValueError,
    ) as exc:
        raise _refuse(
            "corpus_source_probe_failed",
            "Could not reach corpus storage endpoint during probe.",
            400,
        ) from exc


def _hf_get_no_auth_redirect(
    url: str,
    *,
    headers: Mapping[str, str],
    max_bytes: int = MAX_PROBE_BODY_BYTES,
) -> Any:
    """GET a Hugging Face URL without forwarding Authorization to any redirect target."""
    resp = _probe_fetch(url, headers=headers, max_bytes=max_bytes)
    if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("Location"):
        redirect_url = resp.headers["Location"]
        stripped = {k: v for k, v in headers.items() if k.lower() != "authorization"}
        resp = _probe_fetch(redirect_url, headers=stripped, max_bytes=max_bytes)
    return resp


def _default_probe_byo_source(
    *,
    provider: str,
    endpoint: str,
    region: str,
    bucket: str,
    prefix: str,
    credentials: Mapping[str, Any],
    corpus_doc: Mapping[str, Any],
) -> None:
    """Probe one index shard and one Parquet footer against the customer's bucket."""
    shards = corpus_doc.get("shards") or []
    sources = corpus_doc.get("sources") or []
    if not shards or not sources:
        return
    first_shard = shards[0]
    first_source = sources[0]
    shard_size = int(first_shard["size"])
    if shard_size <= 0 or shard_size > MAX_PROBE_SHARD_BYTES:
        raise _refuse(
            "corpus_source_probe_failed",
            f"Declared index shard size ({shard_size} bytes) must be between 1 and "
            f"{MAX_PROBE_SHARD_BYTES} bytes.",
            400,
        )

    dummy_source = HarnessCorpusSource(
        provider=provider,
        endpoint=endpoint,
        region=region,
        bucket=bucket,
        prefix=prefix,
    )
    if provider == HarnessCorpusSource.Provider.HF:
        base_url = _hf_base_url(dummy_source)
        token = str(credentials.get("token") or "").strip()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        shard_url = f"{base_url}/{first_shard['path'].lstrip('/')}"
        src_url = f"{base_url}/{first_source['path'].lstrip('/')}"
        shard_resp = _hf_get_no_auth_redirect(
            shard_url, headers=headers, max_bytes=shard_size
        )
        if shard_resp.status_code != 200:
            raise _refuse(
                "corpus_source_probe_failed",
                f"Could not read shard from Hugging Face (status {shard_resp.status_code}).",
                400,
            )
        if (
            hashlib.sha256(shard_resp.content).hexdigest()
            != str(first_shard["sha256"]).lower()
        ):
            raise _refuse(
                "corpus_source_probe_failed",
                "Probed shard SHA-256 does not match corpus.json.",
                400,
            )
        tail_start = max(0, int(first_source["size"]) - 8)
        footer_resp = _hf_get_no_auth_redirect(
            src_url,
            headers={
                **headers,
                "Range": f"bytes={tail_start}-{int(first_source['size']) - 1}",
            },
            max_bytes=MAX_PROBE_BODY_BYTES,
        )
        if footer_resp.status_code != 206 or not footer_resp.content.endswith(b"PAR1"):
            raise _refuse(
                "corpus_source_probe_failed",
                "Probed Parquet source failed HTTP 206 Range / PAR1 footer verification.",
                400,
            )
        return

    client = _build_byo_minio_client(dummy_source, credentials)
    try:
        shard_url = client.presigned_get_object(
            bucket,
            _join_prefix(prefix, first_shard["path"]),
            expires=timedelta(minutes=5),
        )
        src_url = client.presigned_get_object(
            bucket,
            _join_prefix(prefix, first_source["path"]),
            expires=timedelta(minutes=5),
        )
    except (S3Error, ValueError, OSError) as exc:
        raise _refuse(
            "corpus_source_probe_failed",
            "Could not sign probe request against the configured storage bucket.",
            400,
        ) from exc
    shard_resp = _probe_fetch(shard_url, max_bytes=shard_size)
    if shard_resp.status_code != 200:
        raise _refuse(
            "corpus_source_probe_failed",
            f"Could not read shard from bucket (status {shard_resp.status_code}).",
            400,
        )
    if (
        hashlib.sha256(shard_resp.content).hexdigest()
        != str(first_shard["sha256"]).lower()
    ):
        raise _refuse(
            "corpus_source_probe_failed",
            "Probed shard SHA-256 does not match corpus.json.",
            400,
        )
    tail_start = max(0, int(first_source["size"]) - 8)
    footer_resp = _probe_fetch(
        src_url,
        headers={"Range": f"bytes={tail_start}-{int(first_source['size']) - 1}"},
        max_bytes=MAX_PROBE_BODY_BYTES,
    )
    if footer_resp.status_code != 206 or not footer_resp.content.endswith(b"PAR1"):
        raise _refuse(
            "corpus_source_probe_failed",
            "Probed Parquet source failed HTTP 206 Range / PAR1 footer verification.",
            400,
        )


def require_byo_registration_allowed(*, user: Any, api_key: Any = None) -> None:
    """Single canonical flag + signed-in user gate for BYO corpus registration."""
    if not getattr(settings, "RL_BYO_CORPORA", False):
        raise _refuse(
            "byo_corpora_disabled",
            "BYO corpus registration is not enabled.",
            404,
        )
    if (
        api_key is not None
        or user is None
        or not getattr(user, "is_authenticated", False)
        or getattr(user, "is_anonymous", False)
    ):
        raise _refuse(
            "user_session_required",
            "A signed-in user is required to register a BYO corpus and accept its license; "
            "API keys are not accepted.",
            403,
        )


def register_byo_corpus(
    *,
    organization: Any,
    user: Any,
    api_key: Any = None,
    archive_bytes: bytes,
    provider: str,
    bucket: str,
    endpoint: str = "",
    region: str = "",
    prefix: str = "",
    credentials: Mapping[str, Any] | None = None,
    license_acknowledgement: Mapping[str, Any] | None = None,
    probe_fn: Callable[..., None] | None = _default_probe_byo_source,
) -> tuple[HarnessEnvironmentRelease, HarnessSuiteRelease, HarnessCorpusSource]:
    """Verify and register a customer's BYO corpus release + bucket source atomically."""
    require_byo_registration_allowed(user=user, api_key=api_key)
    if organization is None:
        raise _refuse("organization_required", "Organization context is required.", 403)

    provider_clean = str(provider or "").strip().lower()
    if provider_clean not in _BYO_CORPUS_PROVIDERS:
        raise _refuse(
            "corpus_provider_invalid",
            f"Unsupported BYO corpus provider {provider!r}; expected one of {sorted(_BYO_CORPUS_PROVIDERS)}.",
            400,
        )
    bucket_clean = str(bucket or "").strip()
    if not bucket_clean or len(bucket_clean) > MAX_BUCKET_LEN:
        raise _refuse(
            "corpus_bucket_invalid",
            f"bucket is required and must be at most {MAX_BUCKET_LEN} characters.",
            400,
        )
    region_clean = _validate_byo_region(str(region or ""))
    prefix_clean = str(prefix or "").strip()
    if len(prefix_clean) > MAX_PREFIX_LEN:
        raise _refuse(
            "corpus_prefix_invalid",
            f"prefix must be at most {MAX_PREFIX_LEN} characters.",
            400,
        )
    endpoint_clean = _validate_byo_endpoint(
        provider_clean, str(endpoint or ""), bucket_clean, region=region_clean
    )
    creds_dict = dict(credentials) if isinstance(credentials, Mapping) else {}

    from simulate.services import harness_releases as releases

    with tempfile.TemporaryDirectory(prefix="byo-corpus-") as tmpdir:
        env_dir, suite_dir = _safe_extract_byo_archive(archive_bytes, Path(tmpdir))
        env_manifest = releases._checked_environment(env_dir)
        suite_manifest, personas = releases._checked_suite(
            suite_dir,
            env_manifest["digest"],
            environment_manifest=env_manifest,
            organization=organization,
        )
        if not is_corpus_manifest(suite_manifest):
            raise _refuse(
                "not_a_corpus_release",
                "Uploaded release is not a corpus suite (source != 'corpus').",
                400,
            )

        # Refuse shadowing any system ready release by environment name (case-insensitive).
        env_name = str(env_manifest.get("name") or "")
        if HarnessEnvironmentRelease.no_workspace_objects.filter(
            organization__isnull=True,
            deleted=False,
            name__iexact=env_name,
        ).exists():
            raise _refuse(
                "corpus_name_conflicts_system",
                f"Corpus environment name {env_name!r} conflicts with a system release.",
                409,
            )

        corpus_doc = releases._read_object(suite_dir, "corpus.json")
        blind_raw = releases._read(suite_dir, "blind.json")
        proofs_doc = releases._read_object(suite_dir, "proofs.json")
        _roster, license_info = validate_corpus_documents(
            suite_manifest=suite_manifest,
            corpus_doc=corpus_doc,
            blind_raw=blind_raw,
            proofs_doc=proofs_doc,
            environment_digest=env_manifest["digest"],
            is_system_release=False,
        )
        acknowledged = _verify_license_acknowledgement(
            license_info, license_acknowledgement
        )

        if probe_fn is not None:
            probe_fn(
                provider=provider_clean,
                endpoint=endpoint_clean,
                region=region_clean,
                bucket=bucket_clean,
                prefix=prefix_clean,
                credentials=creds_dict,
                corpus_doc=corpus_doc,
            )

        secret_name = ""
        with releases.owned_by_organization(organization), transaction.atomic():
            if creds_dict:
                secret_name = f"{BYO_CORPUS_SECRET_PREFIX}{suite_manifest['digest']}"
                secret_payload = json.dumps(
                    creds_dict, sort_keys=True, separators=(",", ":")
                )
                existing_secret = HostedHarnessSecret._base_manager.filter(
                    organization=organization,
                    name=secret_name,
                    version="1",
                ).first()
                if existing_secret is None:
                    HostedHarnessSecret.no_workspace_objects.create(
                        organization=organization,
                        name=secret_name,
                        version="1",
                        encrypted_value=secret_payload,
                    )
                else:
                    existing_secret.deleted = False
                    existing_secret.deleted_at = None
                    existing_secret.encrypted_value = secret_payload
                    existing_secret.save()

            environment = releases._store_environment(
                organization, env_dir, env_manifest
            )
            suite = releases._store_suite(
                organization, suite_dir, suite_manifest, personas, environment
            )
            # Soft-delete any prior active source for the same suite digest before binding the new one.
            for prior in HarnessCorpusSource.no_workspace_objects.filter(
                suite=suite, deleted=False
            ):
                prior.delete()
            source = HarnessCorpusSource.no_workspace_objects.create(
                organization=organization,
                suite=suite,
                provider=provider_clean,
                endpoint=endpoint_clean,
                region=region_clean,
                bucket=bucket_clean,
                prefix=prefix_clean,
                secret_name=secret_name,
                license_spdx=license_info["spdx"],
                commercial_use=license_info["commercial_use"],
                license_sha256=license_info["text_sha256"],
                acknowledged_by=user if acknowledged else None,
                acknowledged_at=timezone.now() if acknowledged else None,
            )
            return environment, suite, source
