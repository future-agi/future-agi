"""Single source of truth for Backend CI pytest suite path ownership.

Every Backend CI shard runs one of three complementary suites:
- ``metrics``: the Metrics modules under ``tracer/tests/``
- ``agentic_eval``: the enterprise agentic-eval modules under ``ee/tests/agentic_eval/``
- ``main``: every other backend test module

``tracer/tests/conftest.py`` and ``ee/tests/agentic_eval/conftest.py`` import
these predicates so marker assignment and collection-time path pruning cannot
drift apart. Pure standard library so CI self-tests and planning tools can load
this module without pytest or Django.
"""

from __future__ import annotations

import re
from fnmatch import fnmatchcase
from pathlib import Path

SUITES: tuple[str, ...] = ("main", "metrics", "agentic_eval")

METRICS_DIR = "tracer/tests"
METRICS_SUITE_MODULES: tuple[str, ...] = (
    "test_derived_metric_*.py",
    "test_metric_*.py",
)
# Matches the patterns above but predates Metrics: monitor/list filter builders.
NOT_METRICS_SUITE_MODULES: tuple[str, ...] = ("test_metric_filters_comprehensive.py",)

AGENTIC_EVAL_DIR = "ee/tests/agentic_eval"

# Production modules named ``test_*.py`` outside any ``tests/`` directory that
# contain zero tests (verified by AST inspection in test_suite_paths.py).
# Ignoring them during discovery prevents wasted imports and hundreds of
# PytestCollectionWarning emissions per shard.
NON_TEST_MODULES: frozenset[str] = frozenset(
    {
        "ee/voice/tasks/test_monitor.py",
        "model_hub/services/skills_hub/v11/test_runs.py",
        "simulate/models/test_execution.py",
        "simulate/serializers/requests/test_execution.py",
        "simulate/serializers/response/test_execution.py",
        "simulate/serializers/test_execution.py",
        "simulate/services/test_executor.py",
        "simulate/temporal/activities/test_execution.py",
        "simulate/temporal/types/test_execution.py",
        "simulate/temporal/workflows/test_execution_workflow.py",
        "simulate/utils/test_execution.py",
        "simulate/utils/test_execution_utils.py",
    }
)

_METRICS_ANCESTORS: frozenset[str] = frozenset({"", "tracer", METRICS_DIR})
_AGENTIC_EVAL_ANCESTORS: frozenset[str] = frozenset({"", "ee", "ee/tests"})
_OR_RE = re.compile(r"\bor\b")
_NOT_GROUP_RE = re.compile(r"\bnot\s*\(")
_TERM_RE = re.compile(r"\b(?:not\s+)?[A-Za-z_][A-Za-z0-9_]*\b")


def normalize_relpath(path: Path | str, root: Path) -> str | None:
    """Return POSIX path of ``path`` relative to ``root``, or None if outside."""
    candidate = Path(path)
    try:
        rel = candidate.relative_to(root)
    except ValueError:
        try:
            rel = candidate.resolve().relative_to(root.resolve())
        except (OSError, ValueError):
            return None
    text = rel.as_posix()
    return "" if text == "." else text


def is_metrics_relpath(rel_path: str) -> bool:
    """Whether a futureagi-relative POSIX path belongs to the Metrics suite."""
    parent, _, name = rel_path.rpartition("/")
    return (
        parent == METRICS_DIR
        and name not in NOT_METRICS_SUITE_MODULES
        and any(fnmatchcase(name, pattern) for pattern in METRICS_SUITE_MODULES)
    )


def is_metrics_module(path: Path, root: Path) -> bool:
    """Whether ``path`` (under ``root``) is a Metrics suite test module."""
    rel = normalize_relpath(path, root)
    return rel is not None and is_metrics_relpath(rel)


def is_agentic_eval_relpath(rel_path: str) -> bool:
    """Whether a futureagi-relative POSIX path belongs to ``ee/tests/agentic_eval``."""
    return rel_path == AGENTIC_EVAL_DIR or rel_path.startswith(AGENTIC_EVAL_DIR + "/")


def is_agentic_eval_module(path: Path, root: Path) -> bool:
    """Whether ``path`` (under ``root``) lives inside ``ee/tests/agentic_eval``."""
    rel = normalize_relpath(path, root)
    return rel is not None and is_agentic_eval_relpath(rel)


def is_non_test_relpath(rel_path: str) -> bool:
    """Whether ``rel_path`` is a verified non-test production module named ``test_*.py``."""
    return rel_path in NON_TEST_MODULES


def suite_for_relpath(rel_path: str) -> str:
    """Return the owning suite name for a futureagi-relative POSIX path."""
    if is_metrics_relpath(rel_path):
        return "metrics"
    if is_agentic_eval_relpath(rel_path):
        return "agentic_eval"
    return "main"


def infer_suite_from_markexpr(markexpr: str | None) -> str | None:
    """Infer the Backend CI suite from a pytest ``-m`` expression, or None.

    Only prunes when the expression is a pure conjunction (no ``or``, no
    negated parenthesized groups) that unambiguously targets one suite. Any
    other expression returns None so collection stays unpruned.
    """
    if not markexpr or not markexpr.strip():
        return None
    expr = markexpr.strip()
    if _OR_RE.search(expr) or _NOT_GROUP_RE.search(expr):
        return None
    positive: set[str] = set()
    negated: set[str] = set()
    for token in _TERM_RE.findall(expr):
        parts = token.split()
        if len(parts) == 2 and parts[0] == "not":
            negated.add(parts[1])
        elif len(parts) == 1 and parts[0] not in ("and", "not"):
            positive.add(parts[0])
    if "metrics" in positive and "agentic_eval" in positive:
        return None
    if "metrics" in positive and "metrics" not in negated:
        return "metrics"
    if "agentic_eval" in positive and "agentic_eval" not in negated:
        return "agentic_eval"
    if "metrics" in negated and "agentic_eval" in negated:
        return "main"
    return None


def should_ignore_for_suite(rel_path: str, *, is_dir: bool, suite: str) -> bool:
    """Whether pytest collection for ``suite`` should ignore ``rel_path``.

    Never returns True for non-test files such as ``conftest.py`` so ancestor
    fixtures and hooks in kept directories always load.
    """
    if suite not in SUITES:
        raise ValueError(f"unknown suite: {suite!r}")
    if not is_dir:
        if is_non_test_relpath(rel_path):
            return True
        name = rel_path.rpartition("/")[2]
        if not (name.startswith("test_") and name.endswith(".py")):
            return False
    if suite == "metrics":
        if is_dir:
            return rel_path not in _METRICS_ANCESTORS
        return not is_metrics_relpath(rel_path)
    if suite == "agentic_eval":
        if is_dir:
            return (
                rel_path not in _AGENTIC_EVAL_ANCESTORS
                and not is_agentic_eval_relpath(rel_path)
            )
        return not is_agentic_eval_relpath(rel_path)
    # main suite
    if is_dir:
        return is_agentic_eval_relpath(rel_path)
    return is_metrics_relpath(rel_path) or is_agentic_eval_relpath(rel_path)
