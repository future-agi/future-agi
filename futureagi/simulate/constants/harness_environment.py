"""The values the environments surface reports, shared by its read model and its serializers."""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Literal

# The list's status-pill states; the pipeline's finer stage travels alongside as ``stage``.
STATUS_READING = "reading"
STATUS_READING_SOURCES = "reading_sources"
STATUS_APPLYING_SOURCES = "applying_sources"
STATUS_SOURCE_FAILED = "source_failed"
STATUS_NEEDS_REVIEW = "needs_review"
# Fine-grained stages when an open source review gates approval.
STAGE_READING_SOURCES = STATUS_READING_SOURCES
STAGE_APPLYING_SOURCES = STATUS_APPLYING_SOURCES
STAGE_SOURCE_READ_FAILED = "source_read_failed"
STAGE_SOURCE_NEEDS_REPAIR = "source_needs_repair"
STAGE_CANCELLING = "cancelling"
# A design waits for a person: the design review's, or an adaptation's in review, until it is approved.
STATUS_AWAITING_APPROVAL = "awaiting_approval"
# How agent-learning-kit's adaptation workbench opens its approval question (`approval_question`).
# The question being open is what "awaiting approval" means for an adaptation: before it, the mapping
# is still being checked and there is nothing to approve.
ADAPTATION_APPROVAL_PREFIX = "Use this binding for "
# The answers that workbench takes as yes (`_YES`); any other keeps the binding open.
ADAPTATION_APPROVALS = frozenset({"yes", "y", "true", "approve", "approved", "ok"})
STATUS_BUILDING = "building"
STATUS_NEEDS_INPUT = "needs_input"
STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
# An unfinished design before anything is built: drafting, or waiting on the person.
STATUS_DESIGNING = "designing"
# Where an adaptation (connecting an agent) stands, as Review the design and an environment's
# overview report it. Canceled reads as failed.
ADAPTATION_STATES = (
    "checking",
    "needs_input",
    STATUS_AWAITING_APPROVAL,
    STATUS_BUILDING,
    "ready",
    STATUS_FAILED,
)

AGENT_TYPE_VOICE = "voice"
AGENT_TYPE_CHAT = "chat"
# A chat agent whose contract says it needs a browser from its environment.
AGENT_TYPE_BROWSER = "browser"
# An agent whose contract says it needs a desktop / computer-use environment.
AGENT_TYPE_COMPUTER = "computer"

RUN_KIND_ENVIRONMENT = "environment"
RUN_KIND_SIMULATE = "simulate"

# Whether the Actors tab shows: edited, listed read-only, or (null) not at all.
ActorsTab = Literal["edit", "list"]
ACTORS_TABS: tuple[ActorsTab, ...] = ("edit", "list")


# Why a worker row reads as it does, first rule first (`workers.worker_boundaries`).
WORKER_REASON_CODES = (
    "evidence_unreadable",
    "worker_channel_bypassed",
    "sealed_before_worker_limits",
    "tool_service_not_fronted",
    "in_process_unbound",
    "no_tool_service",
    "in_process_door",
    "shared_binding",
    "held_at_world_cooperative",
    "worker_not_sealed",
)


ARCHIVE_KEYS_MAX = 50


class ScenarioRunOutcomeChoice(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    FLAKY = "flaky"
    INCONCLUSIVE = "inconclusive"


class HistoryKindChoice(StrEnum):
    RUN = "run"
    SUITE_VERSION = "suite_version"
    ENVIRONMENT_VERSION = "environment_version"
    EVIDENCE_IMPORT = "evidence_import"


class BulkArchiveSkipCode(StrEnum):
    SCENARIO_ARCHIVED = "scenario_archived"
    SCENARIO_UNSAVED = "scenario_unsaved"
    SCENARIO_NOT_FOUND = "scenario_not_found"


NON_BEHAVIOURAL_SCENARIO_FIELDS: frozenset[str] = frozenset(
    {"name", "sources", "must_pass"}
)


# The id a page makes to follow a fit while it runs (`harness-releases/fit/progress/{id}/`): a UUID
# where the browser can make one, else another short random key.
FIT_PROGRESS_ID_CHARS = r"[A-Za-z0-9_-]{1,64}"
FIT_PROGRESS_ID_PATTERN = rf"^{FIT_PROGRESS_ID_CHARS}$"

# What a hand edit of an environment's contract changes, and how.
HAND_EDIT_KINDS = ("rule", "use_case", "objective", "tool")
HAND_EDIT_OPS = ("add", "edit", "remove")

_ENVIRONMENT_NAME_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_ENVIRONMENT_NAME_DISALLOWED_RE = re.compile(r"(?:\.{2,}|[/\\@\x00-\x1f\x7f])")


def environment_name_error(value: str) -> str | None:
    """Return an error message if an environment name uses disallowed characters."""
    cleaned = value.strip()
    if not cleaned:
        return None
    if (
        "/" in cleaned
        or "\\" in cleaned
        or ".." in cleaned
        or cleaned == "."
        or "@" in cleaned
    ):
        return "Environment name cannot contain '/', '\\', '..', '@', or be '.'."
    if _ENVIRONMENT_NAME_CONTROL_CHARS.search(cleaned):
        return "Environment name cannot contain control characters."
    return None


def sanitize_environment_name(value: str) -> str:
    """Replace disallowed characters in a product-filled environment name with '-'."""
    cleaned = value.strip()
    if not cleaned:
        return cleaned
    if cleaned == ".":
        return "-"
    return _ENVIRONMENT_NAME_DISALLOWED_RE.sub("-", cleaned)
