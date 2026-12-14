#!/usr/bin/env python3
"""Deterministic hybrid file-level shard plan for Backend CI's main suite.

Builds a JSON plan partitioning a suite's ``test_*.py`` files across ``N``
shards:
- Heavy files whose total recorded duration meets ``--heavy-threshold`` go into
  ``shared``: every shard collects them and splits their items deterministically
  across all ``N`` shards via least-duration bin packing.
- Every remaining file is assigned exclusively to one shard via longest
  processing time (LPT) bin packing so each shard imports only ~1/N of the
  suite instead of all 2,600+ modules.

Pure standard library so the plan job and CI unit tests can run it without
pytest or Django.

    shard_plan.py build BACKEND_ROOT DURATIONS SPLITS OUT [--suite main]
    shard_plan.py verify BACKEND_ROOT PLAN
"""

from __future__ import annotations

import argparse
import configparser
import hashlib
import heapq
import importlib.util
import json
import os
import shlex
import sys
from collections.abc import Callable, Mapping, Sequence
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, TypeVar


def _load_suite_paths():
    if "suite_paths" in sys.modules:
        return sys.modules["suite_paths"]
    path = Path(__file__).with_name("suite_paths.py")
    spec = importlib.util.spec_from_file_location("suite_paths", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["suite_paths"] = module
    spec.loader.exec_module(module)
    return module


suite_paths = _load_suite_paths()

SCHEMA_VERSION = 1
DEFAULT_HEAVY_THRESHOLD_SECONDS = 300.0
DEFAULT_EXTRA_IGNORES: tuple[str, ...] = ("tests/stress",)
# Pytest skips its own cache dir even when pytest.ini overrides norecursedirs.
_BUILTIN_SKIP_DIRS: frozenset[str] = frozenset({".pytest_cache"})
_CH25_IGNORE_REL = Path("tracer/tests/_ch25_ignore.txt")
_EE_CLOUD_DIR = "ee/cloud"

T = TypeVar("T")


class PlanError(ValueError):
    """A shard plan is malformed or does not match the checkout on disk."""


def _read_pytest_ini(backend_root: Path) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return (norecursedirs, --ignore prefixes) from ``backend_root/pytest.ini``."""
    ini_path = backend_root / "pytest.ini"
    if not ini_path.is_file():
        return (), ()
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(ini_path, encoding="utf-8")
    if "pytest" not in parser:
        return (), ()
    section = parser["pytest"]
    norecurse = tuple(section.get("norecursedirs", "").split())
    ignores: list[str] = []
    addopts = section.get("addopts", "")
    tokens = shlex.split(addopts)
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.startswith("--ignore="):
            ignores.append(token.split("=", 1)[1].strip("/"))
        elif token == "--ignore" and index + 1 < len(tokens):
            ignores.append(tokens[index + 1].strip("/"))
            index += 1
        index += 1
    return norecurse, tuple(ignores)


def _read_ch25_ignores(backend_root: Path) -> tuple[str, ...]:
    """Return ``collect_ignore_glob`` patterns from ``tracer/tests/_ch25_ignore.txt``."""
    ignore_file = backend_root / _CH25_IGNORE_REL
    if not ignore_file.is_file():
        return ()
    patterns = []
    for raw in ignore_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            patterns.append(line)
    return tuple(patterns)


def _matches_prefix(rel_path: str, prefixes: Sequence[str]) -> bool:
    return any(rel_path == p or rel_path.startswith(p + "/") for p in prefixes if p)


def discover_suite_files(
    backend_root: Path,
    suite: str = "main",
    *,
    extra_ignores: Sequence[str] = DEFAULT_EXTRA_IGNORES,
) -> list[str]:
    """Discover sorted futureagi-relative ``test_*.py`` files owned by ``suite``.

    Mirrors ``pytest.ini`` (``norecursedirs``, ``--ignore``), ``conftest.py``
    (``ee/cloud``, ``_ch25_ignore.txt``), ``suite_paths``, and CI's extra
    ``--ignore`` flags.
    """
    if suite not in suite_paths.SUITES:
        raise PlanError(f"unknown suite: {suite!r}")
    root = backend_root.resolve()
    norecurse, ini_ignores = _read_pytest_ini(root)
    all_ignores = (*ini_ignores, *(p.strip("/") for p in extra_ignores), _EE_CLOUD_DIR)
    ch25_globs = _read_ch25_ignores(root)
    discovered: list[str] = []

    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        rel_dir = "" if rel_dir == "." else rel_dir

        kept_dirs: list[str] = []
        for dirname in sorted(dirnames):
            if dirname in _BUILTIN_SKIP_DIRS or any(
                fnmatchcase(dirname, pattern) for pattern in norecurse
            ):
                continue
            child_rel = f"{rel_dir}/{dirname}" if rel_dir else dirname
            if _matches_prefix(child_rel, all_ignores):
                continue
            if suite_paths.should_ignore_for_suite(child_rel, is_dir=True, suite=suite):
                continue
            kept_dirs.append(dirname)
        dirnames[:] = kept_dirs

        for filename in sorted(filenames):
            if not (filename.startswith("test_") and filename.endswith(".py")):
                continue
            rel_file = f"{rel_dir}/{filename}" if rel_dir else filename
            if _matches_prefix(rel_file, all_ignores):
                continue
            if any(fnmatchcase(rel_file, pattern) for pattern in ch25_globs):
                continue
            if suite_paths.should_ignore_for_suite(rel_file, is_dir=False, suite=suite):
                continue
            discovered.append(rel_file)

    discovered.sort()
    return discovered


def load_durations(path: Path) -> dict[str, float]:
    """Read a pytest-split ``.test_durations`` JSON object."""
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        raw = dict(raw)
    if not isinstance(raw, dict):
        raise PlanError(f"{path}: expected a JSON object of nodeid -> seconds")
    result: dict[str, float] = {}
    for nodeid, seconds in raw.items():
        if isinstance(seconds, (int, float)) and not isinstance(seconds, bool):
            result[str(nodeid)] = max(0.0, float(seconds))
    return result


def build_plan(
    backend_root: Path,
    durations_path: Path,
    splits: int,
    *,
    suite: str = "main",
    heavy_threshold: float = DEFAULT_HEAVY_THRESHOLD_SECONDS,
    extra_ignores: Sequence[str] = DEFAULT_EXTRA_IGNORES,
) -> dict[str, Any]:
    """Build a deterministic hybrid file-level shard plan."""
    if type(splits) is not int or splits < 1:
        raise PlanError(f"splits must be a positive integer, got {splits!r}")
    if heavy_threshold <= 0:
        raise PlanError(f"heavy_threshold must be positive, got {heavy_threshold!r}")
    files = discover_suite_files(backend_root, suite=suite, extra_ignores=extra_ignores)
    if not files:
        raise PlanError(f"no test files discovered for suite {suite!r}")

    durations = load_durations(durations_path)
    file_seconds: dict[str, float] = {}
    for nodeid, seconds in durations.items():
        rel = nodeid.split("::", 1)[0]
        file_seconds[rel] = file_seconds.get(rel, 0.0) + seconds

    if splits == 1:
        shared: list[str] = []
        shards: dict[str, list[str]] = {"1": list(files)}
    else:
        shared = sorted(f for f in files if file_seconds.get(f, 0.0) >= heavy_threshold)
        shared_set = set(shared)
        owned = [f for f in files if f not in shared_set]
        known_owned = [file_seconds[f] for f in owned if f in file_seconds]
        fallback_weight = sum(known_owned) / len(known_owned) if known_owned else 1.0

        # LPT bin packing: heaviest files first, ties broken alphabetically.
        weighted = sorted(
            ((file_seconds.get(f, fallback_weight), f) for f in owned),
            key=lambda item: (-item[0], item[1]),
        )
        bins: list[tuple[float, int, int]] = [(0.0, 0, i) for i in range(1, splits + 1)]
        heapq.heapify(bins)
        buckets: dict[int, list[str]] = {i: [] for i in range(1, splits + 1)}
        for weight, rel in weighted:
            total, count, group = heapq.heappop(bins)
            buckets[group].append(rel)
            heapq.heappush(bins, (total + weight, count + 1, group))
        shards = {str(group): sorted(buckets[group]) for group in range(1, splits + 1)}

    plan: dict[str, Any] = {
        "version": SCHEMA_VERSION,
        "suite": suite,
        "splits": splits,
        "heavy_threshold_seconds": float(heavy_threshold),
        "shared": shared,
        "shards": shards,
    }
    validate_plan(plan, expected_suite=suite, expected_splits=splits)
    return plan


def canonical_bytes(plan: Mapping[str, Any]) -> bytes:
    """Canonical deterministic JSON encoding of ``plan``."""
    return json.dumps(plan, sort_keys=True, separators=(",", ":")).encode("utf-8")


def plan_digest(plan: Mapping[str, Any]) -> str:
    """SHA-256 hex digest of the canonical shard plan."""
    return hashlib.sha256(canonical_bytes(plan)).hexdigest()


def _valid_rel_py(value: object) -> bool:
    if not isinstance(value, str) or not value or value.startswith("/"):
        return False
    if not value.endswith(".py"):
        return False
    parts = value.split("/")
    return not any(part in ("", ".", "..") for part in parts)


def validate_plan(
    plan: object,
    *,
    expected_suite: str | None = None,
    expected_splits: int | None = None,
) -> tuple[frozenset[str], dict[int, frozenset[str]], frozenset[str]]:
    """Validate structure and disjointness of a shard plan.

    Returns ``(shared_files, shards_by_group, all_planned_files)``.
    """
    if not isinstance(plan, dict):
        raise PlanError("shard plan must be a JSON object")
    if plan.get("version") != SCHEMA_VERSION:
        raise PlanError(f"unsupported shard plan version: {plan.get('version')!r}")
    suite = plan.get("suite")
    if suite not in suite_paths.SUITES:
        raise PlanError(f"invalid shard plan suite: {suite!r}")
    if expected_suite is not None and suite != expected_suite:
        raise PlanError(
            f"shard plan is for suite {suite!r}, expected {expected_suite!r}"
        )
    splits = plan.get("splits")
    if type(splits) is not int or splits < 1:
        raise PlanError(f"invalid shard plan splits: {splits!r}")
    if expected_splits is not None and splits != expected_splits:
        raise PlanError(f"shard plan has {splits} splits, expected {expected_splits}")
    raw_shared = plan.get("shared")
    if not isinstance(raw_shared, list) or not all(
        _valid_rel_py(f) for f in raw_shared
    ):
        raise PlanError("shard plan 'shared' must be a list of relative .py paths")
    shared = frozenset(raw_shared)
    if len(shared) != len(raw_shared):
        raise PlanError("shard plan 'shared' contains duplicate paths")

    raw_shards = plan.get("shards")
    expected_keys = {str(i) for i in range(1, splits + 1)}
    if not isinstance(raw_shards, dict) or set(raw_shards) != expected_keys:
        raise PlanError(f"shard plan 'shards' must map '1'..'{splits}'")

    shards_by_group: dict[int, frozenset[str]] = {}
    seen: set[str] = set(shared)
    for group in range(1, splits + 1):
        entries = raw_shards[str(group)]
        if not isinstance(entries, list) or not all(_valid_rel_py(f) for f in entries):
            raise PlanError(
                f"shard plan group {group} must be a list of relative .py paths"
            )
        group_set = frozenset(entries)
        if len(group_set) != len(entries):
            raise PlanError(f"shard plan group {group} contains duplicate paths")
        overlap = seen & group_set
        if overlap:
            first = sorted(overlap)[0]
            raise PlanError(f"shard plan assigns {first!r} to more than one bucket")
        seen.update(group_set)
        shards_by_group[group] = group_set

    if not seen:
        raise PlanError("shard plan covers no test files")
    return shared, shards_by_group, frozenset(seen)


def verify_plan_covers_disk(
    plan: Mapping[str, Any],
    backend_root: Path,
    *,
    extra_ignores: Sequence[str] = DEFAULT_EXTRA_IGNORES,
) -> tuple[frozenset[str], dict[int, frozenset[str]], frozenset[str]]:
    """Verify the plan matches the exact suite files discovered on disk."""
    shared, shards_by_group, planned = validate_plan(plan)
    disk = frozenset(
        discover_suite_files(
            backend_root, suite=plan["suite"], extra_ignores=extra_ignores
        )
    )
    missing = sorted(disk - planned)
    if missing:
        raise PlanError(
            f"shard plan omits {len(missing)} test file(s) on disk; first: {missing[0]!r}"
        )
    extra = sorted(planned - disk)
    if extra:
        raise PlanError(
            f"shard plan lists {len(extra)} absent test file(s); first: {extra[0]!r}"
        )
    return shared, shards_by_group, planned


def ancestor_dirs(files: Sequence[str] | frozenset[str]) -> frozenset[str]:
    """Every ancestor directory (POSIX relative, including ``''``) of ``files``."""
    ancestors: set[str] = {""}
    for rel in files:
        parts = rel.split("/")[:-1]
        prefix = ""
        for part in parts:
            prefix = f"{prefix}/{part}" if prefix else part
            ancestors.add(prefix)
    return frozenset(ancestors)


def least_duration_split(
    items: Sequence[T],
    splits: int,
    group: int,
    durations: Mapping[str, float],
    key_fn: Callable[[T], str],
) -> tuple[list[T], list[T]]:
    """Deterministic least-duration split matching ``pytest-split``.

    Items are packed in descending duration order (ties broken by item key
    string, matching ``pytest_split.algorithms.LeastDurationAlgorithm``), and
    returned in their original collection order.
    """
    if splits < 1 or not 1 <= group <= splits:
        raise PlanError(f"invalid split group {group}/{splits}")
    if not items:
        return [], []
    keys = [key_fn(item) for item in items]
    relevant = [durations[k] for k in keys if k in durations]
    avg = (sum(relevant) / len(relevant)) if relevant else 1.0

    indexed = [
        (item, durations.get(key, avg), key, idx)
        for idx, (item, key) in enumerate(zip(items, keys, strict=True))
    ]
    indexed.sort(key=lambda row: row[2])
    indexed.sort(key=lambda row: row[1], reverse=True)

    heap: list[tuple[float, int]] = [(0.0, i) for i in range(splits)]
    heapq.heapify(heap)
    target = group - 1
    selected_indexed: list[tuple[int, T]] = []
    deselected: list[T] = []
    for item, item_duration, _key, orig_idx in indexed:
        total, bucket = heapq.heappop(heap)
        if bucket == target:
            selected_indexed.append((orig_idx, item))
        else:
            deselected.append(item)
        heapq.heappush(heap, (total + item_duration, bucket))

    selected_indexed.sort(key=lambda row: row[0])
    return [item for _, item in selected_indexed], deselected


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    build_cmd = sub.add_parser("build")
    build_cmd.add_argument("backend_root", type=Path)
    build_cmd.add_argument("durations", type=Path)
    build_cmd.add_argument("splits", type=int)
    build_cmd.add_argument("output", type=Path)
    build_cmd.add_argument("--suite", default="main")
    build_cmd.add_argument(
        "--heavy-threshold", type=float, default=DEFAULT_HEAVY_THRESHOLD_SECONDS
    )

    verify_cmd = sub.add_parser("verify")
    verify_cmd.add_argument("backend_root", type=Path)
    verify_cmd.add_argument("plan", type=Path)

    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            plan = build_plan(
                args.backend_root,
                args.durations,
                args.splits,
                suite=args.suite,
                heavy_threshold=args.heavy_threshold,
            )
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(
                json.dumps(plan, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            digest = plan_digest(plan)
            total = len(plan["shared"]) + sum(len(v) for v in plan["shards"].values())
            sys.stdout.write(
                f"Shard plan ({args.suite}, {args.splits} shards): {total} files "
                f"({len(plan['shared'])} shared, {total - len(plan['shared'])} owned), "
                f"sha256 {digest}\n"
            )
            return 0
        raw = json.loads(args.plan.read_text(encoding="utf-8"))
        shared, shards, planned = verify_plan_covers_disk(raw, args.backend_root)
        sys.stdout.write(
            f"Verified shard plan ({raw['suite']}, {len(shards)} shards): "
            f"{len(planned)} files ({len(shared)} shared), sha256 {plan_digest(raw)}\n"
        )
        return 0
    except (PlanError, OSError, json.JSONDecodeError) as exc:
        sys.stderr.write(f"shard plan: {exc}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
