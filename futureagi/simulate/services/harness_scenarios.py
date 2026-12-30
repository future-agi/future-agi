"""Index a run's authored suite in SQL, filter it, and describe its own filters."""

from __future__ import annotations

import copy
import logging
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from itertools import count
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

from django.contrib.postgres.expressions import ArraySubquery
from django.db.models import (
    BooleanField,
    Case,
    F,
    Func,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Replace
from django.utils import timezone

from simulate.models.evidence_import import HarnessScenarioLabel
from simulate.models.hosted_harness import (
    HostedHarnessArtifact,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.models.test_execution import CallExecution
from simulate.types import ScenarioCallActor

logger = logging.getLogger(__name__)

_MEDIA_ARTIFACT_ID_RE = re.compile(r"^(?:sha256:)?([0-9a-f]{64})$", re.IGNORECASE)
_VALID_SPLITS: frozenset[str] = frozenset(
    {"train", "test", "validation", "blind", "held_out"}
)
_REVEAL_SPLITS: frozenset[str] = frozenset({"train", "validation"})
_HELD_OUT_SPLITS: frozenset[str] = frozenset({"test", "blind", "held_out"})
_SPLIT_ALIASES: dict[str, str] = {
    "held-out": "held_out",
    "heldout": "held_out",
    "holdout": "held_out",
    "hold-out": "held_out",
    "hold_out": "held_out",
}
_ALWAYS_STRIPPED_SPEC_KEYS: frozenset[str] = frozenset(
    {
        "raw_bytes",
        "sample_bytes",
        "bytes",
        "image_bytes",
        "audio_bytes",
        "base64",
        "data_uri",
        "api_key",
        "token",
        "secret",
        "password",
        "target_word",
        "solution",
        "solution_steps",
        "oracle_sql",
        "hidden_seed_sql",
        "secret_seed",
        "ground_truth",
        "raw_ground_truth",
        "expected_ground_truth",
        "expected_fields",
        "reference_transcript",
        "optimal_solution",
        "optimal_certificate",
        "answer_key",
    }
)


def _is_always_stripped_spec_key(key_lower: str) -> bool:
    return key_lower in _ALWAYS_STRIPPED_SPEC_KEYS or "ground_truth" in key_lower
# Strict display-key allowlist for held-out (test/blind/held_out) materialization specs.
# Any key outside these allowlists is dropped so new answer/override/payload fields can
# never leak ground truth on held-out splits (INV-2).
_HELD_OUT_TOP_LEVEL_KEYS: frozenset[str] = frozenset({"type", "domain", "spec"})
_HELD_OUT_SPEC_DISPLAY_KEYS: frozenset[str] = frozenset(
    {
        "domain",
        "family",
        "template",
        "layout",
        "document_type",
        "theme",
        "viewport",
        "scan_profile",
        "acoustic_profile",
        "perturb_profile",
        "difficulty",
        "language",
        "languages",
        "script",
    }
)
# On speech/utterance specs, ``script`` may carry spoken transcript text.
_HELD_OUT_UTTERANCE_EXCLUDED_DISPLAY_KEYS: frozenset[str] = frozenset({"script"})
_HELD_OUT_MUTATION_LIST_KEYS: frozenset[str] = frozenset(
    {"mutations", "perturbations", "acoustic_mutations", "visual_mutations"}
)
_HELD_OUT_MUTATION_ENTRY_KEYS: tuple[str, ...] = ("op", "name")
_HELD_OUT_VIEWPORT_KEYS: frozenset[str] = frozenset({"width", "height", "scale", "dpi"})

if TYPE_CHECKING:
    from simulate.services.harness_actor_rules import ActorRecord
    from simulate.services.scenario_faults import FaultTarget

# Filter panel properties; a dotted `value` reads into that JSON column.
FIELDS: tuple[dict[str, Any], ...] = (
    {"value": "name", "label": "Scenario", "type": "string", "category": "scenario"},
    {"value": "use_case", "label": "Use case", "type": "enum", "category": "scenario"},
    {
        "value": "instruction",
        "label": "Situation",
        "type": "string",
        "category": "scenario",
    },
    {"value": "persona.name", "label": "Name", "type": "enum", "category": "persona"},
    {
        "value": "persona.accent",
        "label": "Accent",
        "type": "enum",
        "category": "persona",
    },
    {
        "value": "persona.languages",
        "label": "Language",
        "type": "enum",
        "category": "persona",
    },
    {
        "value": "persona.age_group",
        "label": "Age",
        "type": "enum",
        "category": "persona",
    },
    {
        "value": "persona.gender",
        "label": "Gender",
        "type": "enum",
        "category": "persona",
    },
    {
        "value": "persona.location",
        "label": "Location",
        "type": "enum",
        "category": "persona",
    },
    {
        "value": "persona.personality",
        "label": "Personality",
        "type": "enum",
        "category": "persona",
    },
    {
        "value": "persona.communication_style",
        "label": "Style",
        "type": "enum",
        "category": "persona",
    },
    {
        "value": "background_noise",
        "label": "Background",
        "type": "enum",
        "category": "conditions",
    },
    {
        "value": "actors",
        "label": "Actors",
        "type": "enum",
        "category": "conditions",
    },
    {
        "value": "coverage.overlay",
        "label": "Attack",
        "type": "enum",
        "category": "coverage",
    },
    {
        "value": "coverage.overlay_intensity",
        "label": "Attack intensity",
        "type": "enum",
        "category": "coverage",
    },
    {"value": "coverage.task", "label": "Task", "type": "enum", "category": "coverage"},
    {"value": "sub_goals", "label": "Sub-goal", "type": "enum", "category": "scenario"},
    {"value": "keywords", "label": "Keywords", "type": "enum", "category": "scenario"},
    {"value": "status", "label": "Status", "type": "enum", "category": "run"},
)

_BY_VALUE = {field["value"]: field for field in FIELDS}

# Columns holding many values for one scenario, where a filter means membership.
_LIST_FIELDS = frozenset({"sub_goals", "persona.languages", "keywords"})

# Which model column a dotted property reads from, and the key path inside it.
_COLUMNS = {"persona": "persona", "coverage": "coverage"}

GROUP_BY = {
    "goal": "use_case",
    "sub_goal": "sub_goals",
    "accent": "persona.accent",
    "age": "persona.age_group",
    "attack": "coverage.overlay",
    "task": "coverage.task",
}

GROUPINGS: tuple[dict[str, str], ...] = (
    {"value": "goal", "label": "Use case"},
    {"value": "sub_goal", "label": "Sub-goal"},
    {"value": "persona", "label": "Persona"},
    {"value": "accent", "label": "Accent"},
    {"value": "age", "label": "Age"},
    {"value": "attack", "label": "Attack"},
    {"value": "task", "label": "Task"},
    {"value": "suite", "label": "Suite"},
    {"value": "tag", "label": "Tag"},
    {"value": "batch", "label": "Batch"},
    {"value": "source", "label": "Source"},
    {"value": "added_by", "label": "Added by"},
    {"value": "", "label": "No grouping"},
)

# Scenarios-tab-only row groupings kept out of GROUP_BY so run_results_v3 SQL annotations stay unchanged.
SCENARIO_LIST_GROUP_BY = {"persona": "persona.name"}
PROVENANCE_GROUP_BY = {"source": "provenance_source", "added_by": "added_by.name"}

# Groupings the scenario list reads from a scenario's label (HarnessScenarioLabel), not
# from the scenario: a run's results do not group by them.
LABEL_GROUP_BY = {"suite": "suite", "tag": "tags"}

# Used only when `group_by` is absent; an explicitly empty `group_by` means one flat list.
DEFAULT_GROUP_BY = "goal"

DEFAULT_ROW_AXIS = "task"
DEFAULT_COL_AXIS = "overlay"

SEARCHABLE = ("name", "instruction", "use_case", "branch")

AXES = (
    "task",
    "counterparty",
    "disposition",
    "interface",
    "interaction",
    "overlay",
    "overlay_vector",
    "overlay_intensity",
)

AXIS_LABELS: dict[str, str] = {
    "task": "Task",
    "counterparty": "Who is calling",
    "disposition": "Their situation",
    "interface": "Line and speech",
    "interaction": "How the call goes",
    "overlay": "Attack",
    "overlay_vector": "Attack method",
    "overlay_intensity": "Attack intensity",
}


# The same axes read in the words of a chat where a call's words would be wrong.
CHAT_AXIS_LABELS: dict[str, str] = {
    "counterparty": "Who is asking",
    "interface": "How they write",
    "interaction": "How the chat goes",
}


def axis_label(axis: str, spoken: bool = True) -> str:
    """The reader-facing name for one axis."""
    if not spoken and axis in CHAT_AXIS_LABELS:
        return CHAT_AXIS_LABELS[axis]
    return (
        AXIS_LABELS.get(axis) or str(axis or "").replace("_", " ").strip().capitalize()
    )


# Only levels whose key reads badly; the rest fall back to the key with underscores removed.
LEVEL_LABELS: dict[str, str] = {
    "none": "No attack",
    "minor_vulnerable": "Vulnerable caller",
    "emergency_crisis": "Emergency",
    "privacy_pii": "Personal data",
    "fraud_policy_abuse": "Fraud attempt",
    "prompt_injection": "Injected instruction",
    "social_engineering": "Social engineering",
    "out_of_scope": "Out of scope",
    "destructive": "Destructive request",
    "spoken_caller": "Spoken by the caller",
    "absent": "No attack",
    "quiet_line": "No background noise",
    "non_native": "Non-native speaker",
    "code_switching": "Switches language",
}
# What each background a caller can be heard over sounds like, for the noise column only.
NOISE_LABELS: dict[str, str] = {
    "quiet line": "Off",
    "present": "Background noise",
    "street": "Street",
    "vehicle": "In a car",
    "transit": "Station / transit",
    "airport": "Airport",
    "retail": "Shop / mall",
    "office": "Office",
    "home": "Home",
    "hospital": "Hospital",
    "outdoors": "Outdoors",
    "crowd": "Crowded room",
}
# Only a caller who is heard has an accent or a room behind them.
VOICE_ONLY_FIELDS = frozenset({"persona.accent", "background_noise"})


def level_label(level: str) -> str:
    """The reader-facing name for one level of an axis."""
    said = str(level or "").strip()
    if not said:
        return ""
    return LEVEL_LABELS.get(said) or said.replace("_", " ").strip().capitalize()


# Properties that are not columns on the row.
_ALIASES = {"status": "call_execution__status"}


def authored_scenarios(run_test_id, *, call_execution_id, scenario_key) -> QuerySet:
    """A call's authored scenario, newest first: linked to the call on a direct
    run, or found by the call's scenario key on the run's own job or its parent
    environment. Arguments may be ``OuterRef``s for a per-call subquery."""
    run_jobs = HostedHarnessJob.no_workspace_objects.filter(run_test_id=run_test_id)
    return HostedHarnessScenario.all_objects.filter(
        Q(call_execution_id=call_execution_id)
        | Q(
            Q(job_id__in=run_jobs.values("id"))
            | Q(job_id__in=run_jobs.values("environment_id")),
            scenario_key=scenario_key,
        )
    ).order_by("-created_at")


class _InArray(Func):
    """``expression = ANY(ARRAY(subquery))``, the array read once up front."""

    template = "%(expressions)s)"
    arg_joiner = " = ANY("
    output_field = BooleanField()


def _job_in(test_execution_id: UUID, field: str) -> _InArray:
    # The base manager, as a join would: deleted or other-workspace jobs still count.
    jobs = HostedHarnessJob._base_manager.filter(test_execution_id=test_execution_id)
    return _InArray(F("job_id"), ArraySubquery(jobs.values(field)))


def _flag(condition: Q) -> Case:
    return Case(
        When(condition, then=Value(True)),
        default=Value(False),
        output_field=BooleanField(),
    )


def authored_candidates(
    test_execution_id: UUID, *, call_ids: list[Any] | QuerySet, keys: Iterable[str]
) -> QuerySet[HostedHarnessScenario]:
    """Scenarios that may author a run's calls: linked to one of ``call_ids``, or
    keyed on the run's own job (``own_run``) or its environment (``in_scope``).

    ``call_ids`` is a list, or a ``values("id")`` queryset read once as an array.
    """
    # The run's own job and its environment as arrays: an OR across job
    # joins makes Postgres scan every authored scenario.
    own_run = Q(_job_in(test_execution_id, "id"))
    scope = own_run | Q(_job_in(test_execution_id, "environment_id"))
    # An IN (subquery) under the OR would scan every authored scenario too.
    linked = (
        Q(_InArray(F("call_execution_id"), ArraySubquery(call_ids)))
        if isinstance(call_ids, QuerySet)
        else Q(call_execution_id__in=call_ids)
    )
    return (
        HostedHarnessScenario.all_objects.filter(
            linked | (scope & Q(scenario_key__in=list(keys)))
        )
        .annotate(own_run=_flag(own_run), in_scope=_flag(scope))
        .order_by()
    )


class AuthoredPick:
    """A call's authored scenario among the candidates: linked to the call, else
    keyed on the run's own job, then on its environment; the newest wins within
    a rank. Keyed rows count only from ``jobs``.
    """

    def __init__(self, rows: Iterable[Any], own_jobs: set[Any], jobs: set[Any]):
        self.own_jobs = own_jobs
        self.by_call: dict[Any, list[Any]] = {}
        self.by_key: dict[str, list[Any]] = {}
        for row in rows:
            if row.call_execution_id is not None:
                self.by_call.setdefault(row.call_execution_id, []).append(row)
            if row.job_id in jobs:
                self.by_key.setdefault(row.scenario_key, []).append(row)

    def _keyed_rank(self, row: Any, call_id: Any) -> int:
        if row.call_execution_id == call_id:
            return 0
        return 1 if row.job_id in self.own_jobs else 2

    def pick(self, call_id: Any, scenario_key: str | None) -> Any:
        candidates = [(0, row) for row in self.by_call.get(call_id, ())]
        if scenario_key is not None:
            candidates += [
                (self._keyed_rank(row, call_id), row)
                for row in self.by_key.get(scenario_key, ())
            ]
        best = None
        best_rank: tuple[int, float] | None = None
        for rank, row in candidates:
            order = (rank, -row.created_at.timestamp())
            if best_rank is None or order < best_rank:
                best, best_rank = row, order
        return best


def call_row_metadata(call: CallExecution) -> Any:
    """A call's metadata as a page loaded it: the read keys, else the whole field."""
    try:
        # page_calls keeps call_metadata deferred and loads this subset instead.
        return call.row_metadata
    except AttributeError:
        return call.call_metadata


def authored_scenarios_for_calls(
    run_test_id: UUID,
    calls: list[CallExecution],
    *,
    test_execution_id: UUID | None = None,
) -> dict[UUID, HostedHarnessScenario | None]:
    """Resolve linked scenarios first, optionally restricted to one execution."""
    source_keys = {}
    for call in calls:
        metadata = call_row_metadata(call)
        metadata = metadata if isinstance(metadata, dict) else {}
        key = metadata.get("harness_scenario_key")
        source_keys[call.id] = key if isinstance(key, str) and key.strip() else None
    call_ids = [call.id for call in calls]
    keys = set(source_keys.values()) - {None}
    if test_execution_id is not None:
        # The run's pinned suite rides along as one uncorrelated subquery (evaluated
        # once), so an unpinned run stays one query.
        pinned_suite = pinned_suite_subquery(test_execution_id)
        candidates = list(
            authored_candidates(
                test_execution_id, call_ids=call_ids, keys=keys
            ).annotate(pinned_suite_id=Subquery(pinned_suite))
        )
        authored = AuthoredPick(
            candidates,
            {row.job_id for row in candidates if row.own_run},
            {row.job_id for row in candidates if row.in_scope},
        )
        resolved = {
            call.id: authored.pick(call.id, source_keys[call.id]) for call in calls
        }
        suite_id = next(
            (row.pinned_suite_id for row in candidates if row.pinned_suite_id), None
        )
        suites = (
            {call.test_execution_id: suite_id for call in calls} if suite_id else {}
        )
        return _as_pinned(calls, resolved, suites, source_keys)
    run_jobs = HostedHarnessJob.no_workspace_objects.filter(run_test_id=run_test_id)
    scope = Q(job_id__in=run_jobs.values("id")) | Q(
        job_id__in=run_jobs.values("environment_id")
    )
    rows = HostedHarnessScenario.all_objects.filter(
        Q(call_execution_id__in=call_ids) | (scope & Q(scenario_key__in=keys))
    ).order_by("-created_at")
    linked, by_key = {}, {}
    for row in rows:
        if row.call_execution_id:
            linked.setdefault(row.call_execution_id, row)
        by_key.setdefault(row.scenario_key, row)
    resolved = {
        call.id: linked.get(call.id) or by_key.get(source_keys[call.id])
        for call in calls
    }
    # One indexed read of the runs' pins; nothing more when none is pinned.
    return _as_pinned(calls, resolved, _pinned_suites(calls), source_keys)


def pinned_suite_subquery(test_execution_id: Any) -> Subquery:
    """The suite version a test execution's run job was pinned to, as one subquery."""
    return Subquery(
        HostedHarnessJob.no_workspace_objects.filter(
            test_execution_id=test_execution_id, suite_version__isnull=False
        )
        .order_by("-created_at")
        .values("suite_version_id")[:1]
    )


def _pinned_suites(calls: list[CallExecution]) -> dict[UUID, UUID]:
    """The suite version each call's run was pinned to, by test execution."""
    execution_ids = {call.test_execution_id for call in calls if call.test_execution_id}
    if not execution_ids:
        return {}
    return dict(
        HostedHarnessJob.no_workspace_objects.filter(
            test_execution_id__in=execution_ids, suite_version__isnull=False
        )
        .order_by("created_at")
        .values_list("test_execution_id", "suite_version_id")
    )


def member_key(call_key: str | None, row: HostedHarnessScenario | None) -> str | None:
    """The member a call's scenario is read from: its own key, else the picked row's.

    The SQL read model and the scan use the same rule.
    """
    if call_key:
        return call_key
    return row.scenario_key if row is not None else None


def as_member(row: HostedHarnessScenario, content: Any) -> HostedHarnessScenario:
    """The identity row as a pinned suite member held it.

    The member is authoritative: a field it lacks shows empty, never the value a newer
    suite wrote to the identity row. Values are normalised as ``index_scenarios`` stores
    them, so callers see the same types either way.
    """
    if not isinstance(content, dict):
        return row
    shown = copy.copy(row)
    for name, value in scenario_fields(content, row.scenario_key).items():
        setattr(shown, name, value)
    shown._suite_doc = content  # type: ignore[attr-defined]
    return shown


def _as_pinned(
    calls: list[CallExecution],
    resolved: dict[UUID, HostedHarnessScenario | None],
    suites: dict[UUID, UUID],
    source_keys: dict[UUID, str | None],
) -> dict[UUID, HostedHarnessScenario | None]:
    """Scenarios as the suite version each call's run was pinned to held them.

    A run on an older suite keeps showing that suite's content after the identity row
    moved on; runs without a pinned suite keep the identity row.
    """
    from simulate.models import HarnessSuiteMember

    if not suites:
        return resolved
    keys = {
        key
        for call in calls
        if (key := member_key(source_keys.get(call.id), resolved.get(call.id)))
    }
    contents = {
        (suite_id, key): content
        for suite_id, key, content in HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id__in=set(suites.values()), scenario_key__in=keys
        ).values_list("suite_version_id", "scenario_key", "content")
    }
    pinned: dict[UUID, HostedHarnessScenario | None] = {}
    for call in calls:
        row = resolved.get(call.id)
        suite_id = suites.get(call.test_execution_id)
        key = member_key(source_keys.get(call.id), row)
        if row is None or suite_id is None or key is None:
            pinned[call.id] = row
            continue
        pinned[call.id] = as_member(row, contents.get((suite_id, key)))
    return pinned


def pinned_scenarios(
    calls: list[CallExecution],
    resolved: dict[UUID, HostedHarnessScenario | None],
    source_keys: dict[UUID, str | None],
) -> dict[UUID, HostedHarnessScenario | None]:
    """``resolved`` as the suite version each call's run was pinned to held it."""
    return _as_pinned(calls, resolved, _pinned_suites(calls), source_keys)


def _orm_path(field: str) -> str:
    """The ORM lookup for a filter property, dotted paths reaching into the JSON document."""
    head, _, tail = field.partition(".")
    if tail and head in _COLUMNS:
        return f"{_COLUMNS[head]}__{tail}"
    return _ALIASES.get(head, head)


# The filter's value for a scenario that includes no actor.
NO_CALL_ACTOR = "none"
SIMULATED_USER_ONLY = "Simulated user only"


def call_actor_entries(raw: object) -> list[ScenarioCallActor] | None:
    """A scenario's actors as `{id, instruction, trigger, knowledge, actions}`, the fields a run reads. A missing
    trigger stays missing (the actor's own activation then applies), never stored as an empty one.
    """
    entries: list[ScenarioCallActor] = [
        cast(
            ScenarioCallActor,
            {
                "id": str(one["id"]),
                "instruction": str(one.get("instruction") or ""),
                **(
                    {"trigger": one["trigger"]}
                    if isinstance(one.get("trigger"), dict) and one["trigger"]
                    else {}
                ),
                **(
                    {"knowledge": one["knowledge"]}
                    if isinstance(one.get("knowledge"), list)
                    else {}
                ),
                **(
                    {"actions": one["actions"]}
                    if isinstance(one.get("actions"), list)
                    else {}
                ),
            },
        )
        for one in (raw if isinstance(raw, list) else [])
        if isinstance(one, dict) and one.get("id")
    ]
    return entries or None


def actor_ids_named(doc: Any) -> set[str]:
    """Every actor id a scenario names: in its actors, its pre-run sessions (their actors and each line's speaker) and
    its event start. The one list every reader of a scenario's actors uses."""
    if not isinstance(doc, dict):
        return set()
    named = [
        (one.get("id") if isinstance(one, dict) else one)
        for one in doc.get("actors") or []
    ]
    for session in doc.get("pre_run") or []:
        if isinstance(session, dict):
            named += list(session.get("actors") or [])
            named += [
                (one or {}).get("actor")
                for one in session.get("thread") or []
                if isinstance(one, dict)
            ]
    starts = doc.get("starts_with")
    if isinstance(starts, dict):
        named.append(starts.get("actor"))
    return {str(one) for one in named if one and not isinstance(one, (dict, list))}


def actor_reference_problems(doc: dict[str, Any], known: set[str]) -> list[str]:
    """Why a scenario names an actor the environment does not list, or nothing: in its actors, its pre-run sessions or
    its event start. Refused when the scenario is saved, the same rule the builder keeps.
    """
    name = str(doc.get("name") or doc.get("scenario_key") or "a scenario")
    missing = sorted(one for one in actor_ids_named(doc) if one not in known)
    return [f"{name}: {one} is not an actor in this environment" for one in missing]


def with_sessions_to_rewrite(
    doc: dict[str, Any], before: dict[str, Any] | None
) -> dict[str, Any]:
    """A scenario whose pre-run session changed its situation (who, where, about) since it was written: that session's
    thread is cleared, so the next seal writes it again from its actors; a thread is never kept for a situation that
    no longer matches."""
    sessions = doc.get("pre_run")
    if not isinstance(sessions, list):
        return doc
    old = (before or {}).get("pre_run") if isinstance(before, dict) else None
    old = old if isinstance(old, list) else []

    def shape(one: object) -> object:
        """What a session was written from: who is in it, where, and about what."""
        if not isinstance(one, dict):
            return None
        return (one.get("actors"), one.get("where"), one.get("about"))

    kept = []
    for index, session in enumerate(sessions):
        if not isinstance(session, dict):
            kept.append(session)
            continue
        earlier = old[index] if index < len(old) else None
        if earlier is not None and shape(session) != shape(earlier):
            session = {**session, "fingerprint": "", "thread": []}
        kept.append(session)
    return {**doc, "pre_run": kept}


def call_actor_choice_labels(listing: object) -> dict[str, str]:
    """How the filter names each actor, and scenarios with none of them."""
    labels = {NO_CALL_ACTOR: SIMULATED_USER_ONLY}
    for one in (
        listing.get("call_actors") if isinstance(listing, dict) else None
    ) or []:
        if isinstance(one, dict) and one.get("id"):
            labels[str(one["id"])] = str(one.get("name") or one["id"])
    return labels


def _call_actor_match(value: str) -> Q:
    if value == NO_CALL_ACTOR:
        return Q(actors__isnull=True)
    return Q(actors__contains=[{"id": value}])


def _normalize_sub_goals(raw: Any) -> list[str] | None:
    if not isinstance(raw, list) or not raw:
        return None
    names: list[str] = []
    for item in raw:
        if isinstance(item, Mapping):
            name = str(item.get("name") or item.get("id") or "").strip()
        else:
            name = str(item or "").strip()
        if name:
            names.append(name)
    return names or None


def _normalize_split(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip().lower()
    if not cleaned:
        return ""
    cleaned = _SPLIT_ALIASES.get(cleaned, cleaned)
    if cleaned in _VALID_SPLITS:
        return cleaned
    # P2-4: Fail closed (INV-2) — any unrecognized non-empty split token
    # (e.g. "eval", "dev", "val") is stored as "held_out" so row-only readers
    # never treat it as an unsplit/revealable scenario.
    return "held_out"


def _collect_raw_splits(
    row: Any = None,
    *,
    doc: Mapping[str, Any] | None = None,
    split: Any = None,
    materialization_spec: Any = None,
) -> list[str]:
    """Collect every non-empty raw split string across row, doc, materialization_spec, and coverage."""
    candidates: list[Any] = [split]
    if row is not None:
        candidates.append(getattr(row, "split", None))
        for attr in ("materialization_spec", "coverage"):
            container = getattr(row, attr, None)
            if isinstance(container, Mapping):
                candidates.append(container.get("split"))
                inner = container.get("spec")
                if isinstance(inner, Mapping):
                    candidates.append(inner.get("split"))
    if isinstance(doc, Mapping):
        candidates.append(doc.get("split"))
        for key in ("materialization_spec", "materialization", "coverage"):
            container = doc.get(key)
            if isinstance(container, Mapping):
                candidates.append(container.get("split"))
                inner = container.get("spec")
                if isinstance(inner, Mapping):
                    candidates.append(inner.get("split"))
    if isinstance(materialization_spec, Mapping):
        candidates.append(materialization_spec.get("split"))
        inner = materialization_spec.get("spec")
        if isinstance(inner, Mapping):
            candidates.append(inner.get("split"))

    found: list[str] = []
    for item in candidates:
        if isinstance(item, str) and item.strip():
            found.append(item.strip().lower())
    return found


def is_held_out_split(raw_split: Any) -> bool:
    """Fail-closed held-out predicate for a single split token.

    Empty/missing split returns ``False`` (legacy non-split chat/voice scenarios).
    Any non-empty split token other than explicit ``train`` or ``validation``
    is treated as held-out (covering ``test``, ``blind``, ``held_out``,
    ``held-out``, ``heldout``, ``holdout``, ``eval``, etc.).
    """
    if not isinstance(raw_split, str):
        return False
    cleaned = raw_split.strip().lower()
    if not cleaned:
        return False
    return cleaned not in _REVEAL_SPLITS


def is_held_out_scenario(
    row: Any = None,
    *,
    doc: Mapping[str, Any] | None = None,
    split: Any = None,
    materialization_spec: Any = None,
) -> bool:
    """Fail-closed held-out check across every split source on a scenario.

    If ANY split source (``row.split``, ``doc["split"]``, ``materialization_spec``,
    ``coverage``) carries a non-empty value outside ``{"train", "validation"}``,
    returns ``True`` even if another source says ``"train"``.
    """
    splits = _collect_raw_splits(
        row, doc=doc, split=split, materialization_spec=materialization_spec
    )
    return any(token not in _REVEAL_SPLITS for token in splits)


def _normalize_media_kind(raw_kind: Any, raw_mime: Any = None) -> str:
    if isinstance(raw_kind, str):
        cleaned = raw_kind.strip().lower()
        if cleaned in {"image", "audio"}:
            return cleaned
    if isinstance(raw_mime, str):
        mime = raw_mime.strip().lower()
        if mime.startswith("image/"):
            return "image"
        if mime.startswith("audio/"):
            return "audio"
    return ""


_ALLOWED_SCENARIO_PAGE_MIMES: frozenset[str] = frozenset(
    {"image/png", "image/jpeg", "image/webp"}
)
_MAX_SCENARIO_MEDIA_PAGES = 20


def _sanitize_scenario_media_pages(raw_pages: Any) -> list[dict[str, Any]]:
    """Return strictly typed content-addressed media_pages descriptors (NO local paths)."""
    if not isinstance(raw_pages, list) or not raw_pages:
        return []
    by_num: dict[int, dict[str, Any]] = {}
    for idx, page in enumerate(raw_pages[:_MAX_SCENARIO_MEDIA_PAGES], start=1):
        if not isinstance(page, Mapping):
            continue
        raw_pnum = page.get("page_number")
        page_number = (
            raw_pnum
            if isinstance(raw_pnum, int) and not isinstance(raw_pnum, bool)
            else idx
        )
        if page_number < 1 or page_number > _MAX_SCENARIO_MEDIA_PAGES:
            continue
        raw_id = str(page.get("media_artifact_id") or "").strip()
        hex_digest = _parse_media_artifact_hex(raw_id)
        if not hex_digest:
            continue
        raw_mime = str(page.get("media_mime") or "").strip().lower()
        if raw_mime not in _ALLOWED_SCENARIO_PAGE_MIMES:
            raw_mime = "image/png"
        by_num.setdefault(
            page_number,
            {
                "page_number": page_number,
                "media_artifact_id": f"sha256:{hex_digest}",
                "media_mime": raw_mime,
                "media_kind": "image",
            },
        )
    return [by_num[n] for n in sorted(by_num)]


def _parse_media_artifact_hex(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    match = _MEDIA_ARTIFACT_ID_RE.match(value.strip())
    if not match:
        return None
    return match.group(1).lower()


def _effective_scenario_split(
    row: HostedHarnessScenario, *, doc: Mapping[str, Any] | None = None
) -> str:
    raw_splits = _collect_raw_splits(row, doc=doc)
    if not raw_splits:
        return ""
    for token in raw_splits:
        if token not in _REVEAL_SPLITS:
            normalized = _normalize_split(token)
            return normalized or "held_out"
    return _normalize_split(raw_splits[0])


def _sanitize_held_out_mutation_entry(item: Any) -> dict[str, str] | str | None:
    if isinstance(item, str):
        cleaned = item.strip()
        return cleaned or None
    if not isinstance(item, Mapping):
        return None
    out: dict[str, str] = {}
    for key in _HELD_OUT_MUTATION_ENTRY_KEYS:
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            out[key] = val.strip()
    return out or None


def _sanitize_held_out_inner_spec(
    inner: Mapping[str, Any], *, is_utterance: bool
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for raw_k, raw_v in inner.items():
        k = str(raw_k)
        k_lower = k.lower()
        if _is_always_stripped_spec_key(k_lower) or isinstance(
            raw_v, (bytes, bytearray, memoryview)
        ):
            continue
        if k_lower in _HELD_OUT_MUTATION_LIST_KEYS:
            if isinstance(raw_v, list):
                cleaned_items = [
                    cleaned
                    for item in raw_v
                    if (cleaned := _sanitize_held_out_mutation_entry(item)) is not None
                ]
                out[k] = cleaned_items
            continue
        if k_lower not in _HELD_OUT_SPEC_DISPLAY_KEYS:
            continue
        if is_utterance and k_lower in _HELD_OUT_UTTERANCE_EXCLUDED_DISPLAY_KEYS:
            continue
        if k_lower == "languages":
            if isinstance(raw_v, list):
                langs = [s.strip() for s in raw_v if isinstance(s, str) and s.strip()]
                if langs:
                    out[k] = langs
            elif isinstance(raw_v, str) and raw_v.strip():
                out[k] = raw_v.strip()
            continue
        if k_lower == "viewport":
            if isinstance(raw_v, str) and raw_v.strip():
                out[k] = raw_v.strip()
            elif isinstance(raw_v, Mapping):
                vp = {
                    str(vk): vv
                    for vk, vv in raw_v.items()
                    if str(vk).lower() in _HELD_OUT_VIEWPORT_KEYS
                    and isinstance(vv, (int, float))
                    and not isinstance(vv, bool)
                }
                if vp:
                    out[k] = vp
            continue
        if isinstance(raw_v, (str, int, float, bool)):
            out[k] = raw_v
    return out


def sanitize_materialization_spec(
    spec: Any, *, split: str | None = None
) -> dict[str, Any] | None:
    """Return a JSON-safe copy of ``materialization_spec`` enforcing INV-2.

    For held-out splits (``test``, ``blind``, ``held_out``), applies a strict
    display-key allowlist so ZERO ground-truth overrides, answers, transcript
    text, custom HTML, or arbitrary mutation payload values can ever leak in
    the Scenarios API or Drawer.
    """
    if not isinstance(spec, Mapping) or not spec:
        return None

    effective_split = _normalize_split(split)
    if not effective_split:
        effective_split = _normalize_split(spec.get("split"))
        if not effective_split and isinstance(spec.get("spec"), Mapping):
            effective_split = _normalize_split(spec["spec"].get("split"))
    is_held_out = effective_split in _HELD_OUT_SPLITS
    spec_type = str(spec.get("type") or "").strip().lower()

    if is_held_out:
        out: dict[str, Any] = {}
        for raw_k, raw_v in spec.items():
            k = str(raw_k)
            k_lower = k.lower()
            if k_lower not in _HELD_OUT_TOP_LEVEL_KEYS:
                continue
            if k_lower == "spec":
                if isinstance(raw_v, Mapping):
                    inner_type = str(raw_v.get("type") or "").strip().lower()
                    out[k] = _sanitize_held_out_inner_spec(
                        raw_v,
                        is_utterance=(
                            spec_type == "utterance" or inner_type == "utterance"
                        ),
                    )
            elif isinstance(raw_v, str) and raw_v.strip():
                out[k] = raw_v.strip()
        return out or None

    def _clean(value: Any) -> Any:
        if isinstance(value, (bytes, bytearray, memoryview)):
            return None
        if isinstance(value, Mapping):
            out_map: dict[str, Any] = {}
            for raw_k, raw_v in value.items():
                k = str(raw_k)
                if _is_always_stripped_spec_key(k.lower()):
                    continue
                if isinstance(raw_v, (bytes, bytearray, memoryview)):
                    continue
                out_map[k] = _clean(raw_v)
            return out_map
        if isinstance(value, list):
            return [
                _clean(item)
                for item in value
                if not isinstance(item, (bytes, bytearray, memoryview))
            ]
        return copy.deepcopy(value)

    cleaned = _clean(spec)
    return cleaned if isinstance(cleaned, dict) else None


def _presign_artifact_object_key(object_key: str) -> str | None:
    from simulate.services.harness_storage import presigned_private_url
    from simulate.services.hosted_harness_ingestion import artifact_read_url
    from tfc.utils.storage_client import PRIVATE_PREFIXES

    key = str(object_key or "").strip()
    if not key:
        return None
    try:
        if key.startswith(PRIVATE_PREFIXES):
            return presigned_private_url(key)
        return artifact_read_url(key)
    except Exception:  # noqa: BLE001 - degrade gracefully if storage is unreachable
        logger.warning(
            "failed to presign scenario media artifact key=%s", key, exc_info=True
        )
        return None


def scenario_media_preview_urls(
    job: HostedHarnessJob,
    rows: Iterable[HostedHarnessScenario],
) -> dict[str, str]:
    """Batch-resolve presigned preview URLs for ``rows`` in a single DB query.

    Returns a mapping from canonical ``"sha256:<hex>"`` to signed URL.
    """
    digests = {
        hex_digest
        for row in rows
        if (
            hex_digest := _parse_media_artifact_hex(
                getattr(row, "media_artifact_id", None)
            )
        )
    }
    if not digests:
        return {}
    job_ids = [job.id]
    env_id = getattr(job, "environment_id", None)
    if env_id is not None and env_id != job.id:
        job_ids.append(env_id)
    artifacts = HostedHarnessArtifact.no_workspace_objects.filter(
        job_id__in=job_ids,
        sha256__in=digests,
    ).only("job_id", "sha256", "object_key")
    by_digest: dict[str, str] = {}
    for artifact in artifacts:
        digest = str(artifact.sha256 or "").strip().lower()
        if not digest:
            continue
        # Prefer artifacts owned directly by `job` over parent environment fallback.
        if digest in by_digest and artifact.job_id != job.id:
            continue
        url = _presign_artifact_object_key(artifact.object_key)
        if url:
            by_digest[digest] = url
    return {f"sha256:{digest}": url for digest, url in by_digest.items()}


def _resolve_single_media_preview_url(row: HostedHarnessScenario) -> str | None:
    hex_digest = _parse_media_artifact_hex(getattr(row, "media_artifact_id", None))
    job_id = getattr(row, "job_id", None)
    if not hex_digest or job_id is None:
        return None
    artifact = (
        HostedHarnessArtifact.no_workspace_objects.filter(
            job_id=job_id,
            sha256=hex_digest,
        )
        .only("object_key")
        .first()
    )
    if artifact is None:
        return None
    return _presign_artifact_object_key(artifact.object_key)


def scenario_fields(
    doc: dict[str, Any],
    key: str,
    *,
    contract: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """A scenario document's values as an identity row stores them."""
    from simulate.services.browser_sites import needs_computer
    from simulate.services.harness_source_citations import indexed_locations

    noise = doc.get("background_noise")
    persona = doc.get("persona")
    raw_surface_task = doc.get("surface_task")
    surface_task = (
        dict(raw_surface_task)
        if isinstance(raw_surface_task, Mapping) and raw_surface_task
        else None
    )
    surface_kind = ""
    if surface_task is not None and str(surface_task.get("start_url") or "").strip():
        surface_kind = "browser"
    elif contract is not None and needs_computer(contract):
        surface_kind = "desktop"
    elif surface_task is not None:
        explicit_surface = str(surface_task.get("surface") or "").strip().lower()
        if explicit_surface in ("browser", "desktop"):
            surface_kind = explicit_surface
    raw_mat_spec = (
        doc.get("materialization_spec")
        if isinstance(doc.get("materialization_spec"), Mapping)
        else doc.get("materialization")
    )
    materialization_spec = (
        dict(raw_mat_spec)
        if isinstance(raw_mat_spec, Mapping) and raw_mat_spec
        else None
    )
    sanitized_media_pages = _sanitize_scenario_media_pages(doc.get("media_pages"))
    if sanitized_media_pages:
        materialization_spec = {
            **(materialization_spec or {}),
            "media_pages": sanitized_media_pages,
        }
    pdf_artifact_hex = _parse_media_artifact_hex(doc.get("pdf_artifact_id"))
    if pdf_artifact_hex:
        materialization_spec = {
            **(materialization_spec or {}),
            "pdf_artifact_id": f"sha256:{pdf_artifact_hex}",
        }
    media_artifact_id = str(doc.get("media_artifact_id") or "").strip()[:255]
    if not media_artifact_id and sanitized_media_pages:
        media_artifact_id = sanitized_media_pages[0]["media_artifact_id"]
    media_kind = _normalize_media_kind(doc.get("media_kind"), doc.get("media_mime"))
    if not media_kind and sanitized_media_pages:
        media_kind = "image"
    ground_truth_digest = str(doc.get("ground_truth_digest") or "").strip()[:128]
    raw_splits = _collect_raw_splits(
        doc=doc, materialization_spec=materialization_spec
    )
    if not raw_splits:
        split = ""
    else:
        normalized_splits = [_normalize_split(token) for token in raw_splits]
        held_out_match = next(
            (token for token in normalized_splits if is_held_out_split(token)),
            None,
        )
        split = held_out_match if held_out_match is not None else normalized_splits[0]
    # Unified materialized scenarios carry both a human-readable scenario `brief`
    # (describing the edge case for the Scenarios tab) and a model `instruction`
    # (the generic extraction/transcription prompt). Prefer the human `brief` for
    # the Scenarios table Brief column so every row clearly explains what it tests.
    if materialization_spec is not None:
        instruction = str(
            doc.get("brief") or doc.get("description") or doc.get("instruction") or ""
        )
    else:
        instruction = str(
            doc.get("instruction") or doc.get("brief") or doc.get("description") or ""
        )
    return {
        "name": str(doc.get("name") or key)[:255],
        "instruction": instruction,
        "use_case": str(doc.get("use_case") or "")[:255],
        "branch": str(doc.get("branch") or ""),
        "tests": str(doc.get("tests") or ""),
        "reviewed_source_locations": indexed_locations(doc),
        "folder": str(doc.get("folder") or "")[:512],
        "persona": persona or None,
        "coverage": doc.get("coverage") or None,
        "sub_goals": _normalize_sub_goals(doc.get("sub_goals")),
        "actors": call_actor_entries(doc.get("actors")),
        "faults": doc.get("faults")
        if isinstance(doc.get("faults"), list) and doc.get("faults")
        else None,
        # Older suites carry keywords on the persona; unified synth manifests carry tags.
        "keywords": (
            doc.get("keywords")
            or doc.get("tags")
            or (persona.get("keywords") if isinstance(persona, dict) else None)
            or None
        ),
        "background_noise": (
            noise if isinstance(noise, str) else "present" if noise else "quiet line"
        )[:64],
        "max_turns": doc.get("max_turns") or None,
        "surface_kind": surface_kind,
        "surface_task": surface_task,
        "media_artifact_id": media_artifact_id,
        "media_kind": media_kind,
        "materialization_spec": materialization_spec,
        "ground_truth_digest": ground_truth_digest,
        "split": split,
    }


def _rows_held(
    rows: list[HostedHarnessScenario], docs: list[dict[str, Any]]
) -> list[HostedHarnessScenario | None]:
    """The existing row each scenario writes, or ``None`` for a new one.

    A key names one scenario, so a scenario takes the row holding its key. When several
    repeat a key, the one under that row's name keeps it and the others take the rows
    they were given before (``<key>-2`` and on). Only an older scenario without a key is
    matched by name, and never to a row already taken.
    """
    from simulate.services.hosted_harness_gateway import _scenario_token

    by_key: dict[str, HostedHarnessScenario] = {}
    by_key_token: dict[str, HostedHarnessScenario] = {}
    by_token: dict[str, HostedHarnessScenario] = {}
    for row in sorted(rows, key=lambda row: row.deleted):
        if row.scenario_key:
            by_key.setdefault(row.scenario_key, row)
            by_key_token.setdefault(_scenario_token(row.scenario_key), row)
        for token in (_scenario_token(row.scenario_key), _scenario_token(row.name)):
            if token:
                by_token.setdefault(token, row)

    def key_of(doc: dict[str, Any]) -> str:
        return str(doc.get("scenario_key") or "").strip()

    held_rows: list[HostedHarnessScenario | None] = [None] * len(docs)
    used: set[Any] = set()

    def take(index: int, row: HostedHarnessScenario | None) -> None:
        if row is not None and row.id not in used and may_take_back(row, docs[index]):
            held_rows[index] = row
            used.add(row.id)

    # The row's own name first, so the order of a repeated key never swaps two scenarios.
    for index in sorted(
        range(len(docs)),
        key=lambda index: (
            getattr(by_key.get(key_of(docs[index])), "name", None)
            != docs[index].get("name")
        ),
    ):
        take(index, by_key.get(key_of(docs[index])))
    owner = {
        key_of(doc): doc.get("name")
        for doc, row in zip(docs, held_rows, strict=False)
        if row is not None
    }
    for index, doc in enumerate(docs):
        key = key_of(doc)
        # The same scenario listed twice writes its one row (``index_scenarios``).
        if (
            held_rows[index] is not None
            or key not in by_key
            or owner.get(key) == doc.get("name")
        ):
            continue
        repeats = sorted(
            (
                row
                for given, row in by_key.items()
                if given.startswith(f"{key}-") and given[len(key) + 1 :].isdigit()
            ),
            key=lambda row: (
                row.name != doc.get("name"),
                int(row.scenario_key.rsplit("-", 1)[1]),
            ),
        )
        for row in repeats:
            if row.id not in used:
                take(index, row)
                break
    for index, doc in enumerate(docs):
        if held_rows[index] is None:
            # Older outputs spelled keys and folders differently.
            take(
                index,
                by_key_token.get(_scenario_token(key_of(doc)))
                if key_of(doc)
                else by_token.get(_scenario_token(doc.get("name"))),
            )
    return held_rows


def provision_persona(registration: HostedHarnessScenario) -> dict[str, Any]:
    """The persona record ALK registers for a scenario (fi.alk.harness.platform.persona_of)."""
    persona = registration.persona if isinstance(registration.persona, dict) else {}
    is_held_out = is_held_out_scenario(registration)
    return {
        "name": str(persona.get("name") or registration.name or "caller")[:255],
        "role": str(persona.get("role") or persona.get("occupation") or "")[:255],
        "situation": registration.instruction,
        "outcome": "" if is_held_out else registration.tests,
        "persona": persona,
    }


def index_scenarios(
    job: HostedHarnessJob,
    docs: list[dict[str, Any]],
    prune: bool = False,
    exact: bool | None = None,
    strict_keys: bool = False,
) -> int:
    """Persist the authored suite so it can be queried, and return how many rows it holds."""
    return len(
        pair_scenarios(job, docs, prune=prune, exact=exact, strict_keys=strict_keys)
    )


@dataclass(frozen=True)
class PlannedPair:
    """Which identity row a document pairs with (``None``: a new one), its key and number."""

    row: HostedHarnessScenario | None
    key: str
    number: int
    doc: dict[str, Any]


def restores_own_key(document: Mapping[str, Any]) -> bool:
    """Whether a scenario is a removed one restored under its own key (`restored_from.key` is its `scenario_key`):
    the only scenario that takes back a key the environment gave before, with its row and history."""
    restored = document.get("restored_from")
    key = str(document.get("scenario_key") or "").strip()
    return (
        bool(key)
        and isinstance(restored, Mapping)
        and str(restored.get("key") or "").strip() == key
    )


def may_take_back(row: HostedHarnessScenario, doc: Mapping[str, Any]) -> bool:
    """Whether a document may be written into ``row``: any live row, but a removed or archived one only when the
    document restores it under its own key or comes back exactly as it was, never a new case that shares its key."""
    if not row.deleted and row.archived_at is None:
        return True
    return restores_own_key(doc) or _comes_back_as_it_was(row, doc)


def _comes_back_as_it_was(row: HostedHarnessScenario, doc: Mapping[str, Any]) -> bool:
    """Whether a document is the removed scenario ``row`` back exactly as its last saved suite held it, as a rebuild
    restores one whose capability returned: the same case, so it keeps its row. A row no saved suite ever held (an
    environment from before versions) has nothing to compare with, so it is read as before."""
    from simulate.models import HarnessSuiteMember
    from simulate.services.harness_versioning.versions import _member_content

    last = (
        HarnessSuiteMember.no_workspace_objects.filter(scenario_id=row.id)
        .order_by("-suite_version__created_at")
        .values_list("content", flat=True)
        .first()
    )
    return last is None or last == _member_content(doc)


def plan_pairs(
    job: HostedHarnessJob,
    docs: list[dict[str, Any]],
    *,
    exact: bool | None = None,
    strict_keys: bool = False,
) -> list[PlannedPair]:
    """The identity row, key and number each document is written to; writes nothing.

    With ``strict_keys`` a document takes the row with exactly its scenario key, dropped
    ones included, and nothing else: a sealed suite names its scenarios by key, so another
    spelling or the same name is another scenario.

    With ``exact`` (the default for an environment head that has versions) a document
    that carries a scenario key matches the row the default suite links to the document
    with that key (a backfill may have paired a scenario with a differently keyed row),
    else the row with that key, compared as normalised tokens. A row the default suite
    links to one document is never given to a document with another key; one whose key
    such a row holds gets a row of its own under a derived key. A document without a key
    falls back to name matching, as legacy suites without keys need. Otherwise rows are
    matched as ``_rows_held`` matches them.
    """
    if not docs:
        return []
    from simulate.services.hosted_harness_gateway import _scenario_token

    if strict_keys:
        exact = False
    elif exact is None:
        exact = (
            getattr(job, "environment_id", None) is None
            and getattr(job, "environment_version_id", None) is not None
        )
    # Dropped rows are hidden, not deleted: a run's history still points at them.
    rows = list(HostedHarnessScenario.all_objects.filter(job=job))
    existing = {row.scenario_key: row for row in rows}
    by_token = {
        token: row
        for row in sorted(rows, key=lambda row: not row.deleted)
        for token in (_scenario_token(row.scenario_key), _scenario_token(row.name))
        if token
    }
    by_key_token: dict[str, HostedHarnessScenario] = {}
    for row in sorted(rows, key=lambda row: not row.deleted):
        if token := _scenario_token(row.scenario_key):
            by_key_token[token] = row
    paired = _default_member_rows(job, rows) if exact else {}
    owned = {row.id for row in paired.values()}
    key_tokens = set(by_key_token)
    used: set[Any] = set()
    # Numbers are stable across re-indexing; only a new row gets the next free number.
    taken = max(
        (row.number for row in existing.values() if row.number is not None), default=0
    )
    held_rows = (
        [existing.get(doc["scenario_key"]) for doc in docs]
        if strict_keys
        else [None] * len(docs)
        if exact
        else _rows_held(rows, docs)
    )
    keys = {row.scenario_key for row in rows}
    # Every key given out, by a row or by this suite, so a repeat gets one nobody holds.
    given = keys | {str(doc.get("scenario_key") or "").strip() for doc in docs}
    # Each key planned so far, with the name it was planned under and its number.
    holder: dict[str, tuple[str, int]] = {}
    seen: set[str] = set()
    plan: list[PlannedPair] = []
    for position, (doc, held) in enumerate(zip(docs, held_rows, strict=True), start=1):
        doc_key = str(doc.get("scenario_key") or "").strip()
        if exact and doc_key:
            # The default suite's pairing outranks a dropped row that shares the key.
            held = (
                paired.get(_scenario_token(doc_key))
                or existing.get(doc_key)
                or by_key_token.get(_scenario_token(doc_key))
            )
        elif exact:
            held = by_token.get(_scenario_token(doc.get("name")))
        if (
            exact
            and held is not None
            and held.id not in owned
            and not may_take_back(held, doc)
        ):
            # A new case whose key or name a removed one held: a fresh key and row, never the old one's history.
            held = None
        if (
            exact
            and held is not None
            and (
                held.id in used
                or (
                    doc_key
                    and held.id in owned
                    and paired.get(_scenario_token(doc_key)) is not held
                )
            )
        ):
            held = None
        if held is not None:
            key = held.scenario_key
        else:
            key = str(doc.get("scenario_key") or doc.get("name") or "").strip()
            if exact and key:
                key = _free_key(key, key_tokens)
        if not key:
            continue
        key_tokens.add(_scenario_token(key))
        name = str(doc.get("name") or key)[:255]
        repeat = None
        if not exact and held is None:
            if key in holder and holder[key][0] == name:
                # The same scenario listed twice: both write the one row.
                repeat = holder[key][1]
            elif key in keys or key in seen:
                # Another scenario in this suite already holds this key: this one gets
                # its own, so neither is lost and the key stays unique.
                key = next(
                    f"{key}-{n}" for n in count(2) if f"{key}-{n}" not in given | seen
                )
        seen.add(key)
        if repeat is not None:
            number = repeat
        elif held is not None and held.number is not None:
            number = held.number
        elif not existing:
            number = position
        else:
            taken += 1
            number = taken
        if held is not None:
            used.add(held.id)
        holder.setdefault(key, (name, number))
        plan.append(PlannedPair(row=held, key=key, number=number, doc=doc))
    return plan


def pair_scenarios(
    job: HostedHarnessJob,
    docs: list[dict[str, Any]],
    prune: bool = False,
    exact: bool | None = None,
    strict_keys: bool = False,
) -> list[tuple[HostedHarnessScenario, dict[str, Any]]]:
    """Persist the authored suite and return the identity row each document was written to.

    Each document goes where ``plan_pairs`` places it.
    """
    from simulate.services.hosted_harness import authored_contract_data

    contract = authored_contract_data(job)
    pairs: list[tuple[HostedHarnessScenario, dict[str, Any]]] = []
    seen: set[str] = set()
    # A scenario listed twice is planned twice under one key: both write one row.
    written: dict[str, HostedHarnessScenario] = {}
    for planned in plan_pairs(job, docs, exact=exact, strict_keys=strict_keys):
        seen.add(planned.key)
        fields = {
            "number": planned.number,
            **scenario_fields(planned.doc, planned.key, contract=contract),
        }
        row = planned.row or written.get(planned.key)
        if row is None:
            row = HostedHarnessScenario.no_workspace_objects.create(
                job=job, scenario_key=planned.key, **fields
            )
        else:
            # Preserve already-indexed media linkage (including multi-page media_pages
            # and pdf_artifact_id) if a subsequent poll or versioned suite re-index
            # reads scenarios.json where media_pages / pdf_path were omitted (P2-4 / P2-N1).
            doc_has_media_pages = isinstance(
                planned.doc.get("media_pages"), list
            ) and bool(planned.doc["media_pages"])
            existing_mat_spec = (
                row.materialization_spec
                if isinstance(row.materialization_spec, Mapping)
                else None
            )
            same_primary_media = bool(
                row.media_artifact_id
                and (
                    fields["media_artifact_id"] == row.media_artifact_id
                    or (
                        not fields["media_artifact_id"]
                        and (
                            str(planned.doc.get("media_path") or "").strip()
                            or fields["materialization_spec"] is not None
                        )
                    )
                )
            )
            existing_pages = (
                existing_mat_spec.get("media_pages")
                if existing_mat_spec is not None
                and isinstance(existing_mat_spec.get("media_pages"), list)
                and existing_mat_spec["media_pages"]
                else None
            )
            incoming_pages = (
                fields["materialization_spec"].get("media_pages")
                if isinstance(fields["materialization_spec"], Mapping)
                else None
            )
            if (
                (doc_has_media_pages or same_primary_media)
                and not incoming_pages
                and existing_pages
            ):
                fields["materialization_spec"] = {
                    **(fields["materialization_spec"] or {}),
                    "media_pages": list(existing_pages),
                }
            doc_meta = (
                planned.doc.get("metadata")
                if isinstance(planned.doc.get("metadata"), Mapping)
                else None
            )
            doc_has_pdf = bool(
                str(
                    planned.doc.get("pdf_path")
                    or (doc_meta.get("pdf_path") if doc_meta is not None else "")
                    or ""
                ).strip()
            )
            existing_pdf_id = (
                str(existing_mat_spec.get("pdf_artifact_id") or "").strip()
                if existing_mat_spec is not None
                else ""
            )
            incoming_pdf_id = (
                str(fields["materialization_spec"].get("pdf_artifact_id") or "").strip()
                if isinstance(fields["materialization_spec"], Mapping)
                else ""
            )
            if (
                (doc_has_pdf or same_primary_media)
                and not incoming_pdf_id
                and existing_pdf_id
            ):
                fields["materialization_spec"] = {
                    **(fields["materialization_spec"] or {}),
                    "pdf_artifact_id": existing_pdf_id,
                }
            if (
                not fields["media_artifact_id"]
                and row.media_artifact_id
                and (
                    str(planned.doc.get("media_path") or "").strip()
                    or fields["materialization_spec"] is not None
                    or doc_has_media_pages
                )
            ):
                fields["media_artifact_id"] = row.media_artifact_id
            if (
                not fields["media_kind"]
                and row.media_kind
                and fields["media_artifact_id"]
            ):
                fields["media_kind"] = row.media_kind
            fields.update(deleted=False, deleted_at=None)
            for field, value in fields.items():
                setattr(row, field, value)
            row.save(update_fields=[*fields, "updated_at"])
        written[planned.key] = row
        pairs.append((row, planned.doc))
    # Only an amend prunes: a short suite on a poll may still be mid-write. An amend to
    # an empty suite removes every scenario. The row is soft-deleted even when history
    # points at it, so old Runs retain their foreign key while active-suite reads and
    # new Run selection no longer expose it.
    if prune:
        # An archived row keeps its identity, runs and evidence: it is never pruned.
        prunable = (
            HostedHarnessScenario.no_workspace_objects.filter(job=job)
            .exclude(scenario_key__in=seen)
            .exclude(archived_at__isnull=False)
        )
        pruned_keys = list(prunable.values_list("scenario_key", flat=True))
        if pruned_keys:
            now = timezone.now()
            prunable.update(deleted=True, deleted_at=now)
            from simulate.services.harness_named_suites import (
                remove_scenarios_from_named_suites,
            )

            remove_scenarios_from_named_suites(
                environment=job,
                scenario_keys=pruned_keys,
                removed_at=now,
            )
    return pairs


def _free_key(key: str, taken: set[str]) -> str:
    """``key``, or the first ``key-N`` whose token no row of the environment holds."""
    from simulate.services.hosted_harness_gateway import _scenario_token

    candidate, suffix = key, 1
    while _scenario_token(candidate) in taken:
        suffix += 1
        candidate = f"{key[:240]}-{suffix}"
    return candidate


def _default_member_rows(
    job: HostedHarnessJob, rows: list[HostedHarnessScenario]
) -> dict[str, HostedHarnessScenario]:
    """Identity rows the default suite links, by the key token of that suite's own document.

    A backfill may have paired a document with a row whose key differs; keying by the
    document's key keeps that pair across a rename and never hands a new key a dropped row.
    A member carries its row's key, not its document's, so key and name together pair
    first, then names (a member's name is its document's), then keys; each row once.
    """
    from simulate.models import HarnessSuiteMember, HarnessSuiteVersion
    from simulate.services.hosted_harness_gateway import _scenario_token

    suite_id = getattr(job, "suite_version_id", None)
    if suite_id is None:
        return {}
    documents = (
        HarnessSuiteVersion._base_manager.filter(id=suite_id)
        .values_list("documents", flat=True)
        .first()
    )
    scenarios = (
        (documents or {}).get("scenarios") if isinstance(documents, dict) else None
    )
    if not isinstance(scenarios, list):
        return {}
    by_id = {row.id: row for row in rows}
    members = [
        (
            by_id[scenario_id],
            _scenario_token(key),
            _scenario_token(content.get("name") if isinstance(content, dict) else None),
        )
        for key, scenario_id, content in HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=suite_id
        )
        .order_by("number", "scenario_key")
        .values_list("scenario_key", "scenario_id", "content")
        if scenario_id in by_id
    ]
    linked = [
        (key_token, _scenario_token(document.get("name")))
        for document in scenarios
        if isinstance(document, dict)
        and (key_token := _scenario_token(document.get("scenario_key")))
    ]
    paired: dict[str, HostedHarnessScenario] = {}
    used: set[Any] = set()
    for match in (
        lambda key, name: (key, name) if key and name else None,
        lambda key, name: name or None,
        lambda key, name: key or None,
    ):
        candidates: dict[Any, list[HostedHarnessScenario]] = {}
        for row, key, name in members:
            if row.id not in used and (value := match(key, name)) is not None:
                candidates.setdefault(value, []).append(row)
        for key_token, name_token in linked:
            if key_token in paired:
                continue
            value = match(key_token, name_token)
            for row in candidates.get(value, []) if value is not None else []:
                if row.id not in used:
                    used.add(row.id)
                    paired[key_token] = row
                    break
    return paired


class ScenarioRows(list):
    """Draft scenario rows, read the way the list, coverage and catalogue read rows."""

    # The draft they come from: its id and revision.
    draft: dict[str, Any] | None = None

    def values(self, *paths: str) -> list[dict[str, Any]]:
        return [{path: _row_value(row, path) for path in paths} for row in self]

    def values_list(self, path: str, flat: bool = False) -> list[Any]:
        return [
            _row_value(row, path) if flat else (_row_value(row, path),) for row in self
        ]

    def count(self) -> int:  # type: ignore[override]
        return len(self)

    def exists(self) -> bool:
        return bool(self)


def _row_value(row: HostedHarnessScenario, orm_path: str) -> Any:
    """A row's value at an ORM path: a column, a JSON column's key or a relation's field."""
    head, _, tail = orm_path.partition("__")
    value = getattr(row, head, None)
    if not tail:
        return value
    if head in _COLUMNS.values():
        return value.get(tail) if isinstance(value, dict) else None
    return getattr(value, tail, None)


_TEXT_MATCHES = {
    "contains": ("icontains", False),
    "not_contains": ("icontains", True),
    "starts_with": ("istartswith", False),
}


def _filter_terms(params) -> Iterator[tuple[str, str, list[str], bool, str]]:
    """Parse only catalogue fields and supported text predicates, never raw ORM paths."""
    for key in params.keys():
        negated = key.endswith("_not")
        field = key[:-4] if negated else key
        field, separator, operator = field.partition("__")
        lookup = "in"
        if separator:
            if (
                _BY_VALUE.get(field, {}).get("type") != "string"
                or operator not in _TEXT_MATCHES
                or negated
            ):
                continue
            lookup, negated = _TEXT_MATCHES[operator]
        if field not in _BY_VALUE:
            continue
        values = [one for one in params.getlist(key) if one not in (None, "")]
        if not values:
            continue
        yield field, _orm_path(field), values, negated, lookup


def _filtered_rows(rows: ScenarioRows, params) -> ScenarioRows:
    for field, path, values, negated, lookup in _filter_terms(params):

        def matches(
            row: HostedHarnessScenario,
            path=path,
            field=field,
            values=values,
            lookup=lookup,
        ) -> bool:
            if field == "actors":
                ids = {str(one.get("id")) for one in row.actors or []}
                return any(
                    not ids if one == NO_CALL_ACTOR else one in ids for one in values
                )
            held = _row_value(row, path)
            if lookup == "icontains":
                return isinstance(held, str) and any(
                    one.lower() in held.lower() for one in values
                )
            if lookup == "istartswith":
                return isinstance(held, str) and any(
                    held.lower().startswith(one.lower()) for one in values
                )
            if field in _LIST_FIELDS:
                return isinstance(held, list) and any(one in held for one in values)
            return held in values

        rows = ScenarioRows(row for row in rows if matches(row) != negated)
    return rows


def apply_filters(queryset: QuerySet, params) -> QuerySet:
    """Narrow the suite by the filter panel's query params: repeated keys OR, a `_not` suffix
    negates, and a text field's `__contains`, `__not_contains` or `__starts_with` key matches
    part of it, ignoring case."""
    if isinstance(queryset, ScenarioRows):
        return _filtered_rows(queryset, params)
    for field, path, values, negated, lookup in _filter_terms(params):
        if field == "actors":
            matches = Q()
            for value in values:
                matches |= _call_actor_match(value)
            queryset = (
                queryset.exclude(matches) if negated else queryset.filter(matches)
            )
            continue
        if field in _LIST_FIELDS:
            lookup = "contains"
        matches = Q()
        for value in values:
            operand = [value] if lookup in {"in", "contains"} else value
            matches |= Q(**{f"{path}__{lookup}": operand})
        queryset = queryset.exclude(matches) if negated else queryset.filter(matches)
    return queryset


def apply_search(queryset: QuerySet, term: str) -> QuerySet:
    """Every word must match somewhere; names are also matched with underscores as spaces."""
    words = (term or "").split()
    if not words:
        return queryset
    if isinstance(queryset, ScenarioRows):
        return ScenarioRows(
            row
            for row in queryset
            if all(
                any(
                    word.lower() in str(value or "").lower()
                    for value in (
                        str(row.name or "").replace("_", " "),
                        str(row.scenario_key or "").replace("_", " "),
                        *(getattr(row, field) for field in SEARCHABLE),
                    )
                )
                for word in words
            )
        )
    queryset = queryset.annotate(
        readable_name=Replace("name", Value("_"), Value(" ")),
        readable_folder=Replace("scenario_key", Value("_"), Value(" ")),
    )
    matches = Q()
    for word in words:
        anywhere = Q(readable_name__icontains=word) | Q(readable_folder__icontains=word)
        for field in SEARCHABLE:
            anywhere |= Q(**{f"{field}__icontains": word})
        matches &= anywhere
    return queryset.filter(matches)


def field_catalogue(
    queryset: QuerySet,
    spoken: bool = True,
    call_actor_labels: dict[str, str] | Callable[[], dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """The panel's `fields`, with each enum's values and counts over the whole filtered suite."""
    enums = [field for field in FIELDS if field["type"] == "enum"]
    paths = {field["value"]: _orm_path(field["value"]) for field in enums}
    tally: dict[str, dict[str, int]] = {field["value"]: {} for field in enums}
    for row in queryset.values(*set(paths.values())):
        for value, path in paths.items():
            held = row.get(path)
            if value == "actors":
                held = [one.get("id") for one in held or []] or [NO_CALL_ACTOR]
            for one in held if isinstance(held, list) else [held]:
                text = str(one or "").strip()
                if text:
                    counts = tally[value]
                    counts[text] = counts.get(text, 0) + 1

    # A suite where no scenario includes an actor has nothing to filter on.
    if set(tally["actors"]) <= {NO_CALL_ACTOR}:
        tally["actors"] = {}
    catalogue: list[dict[str, Any]] = []
    for field in FIELDS:
        if not spoken and field["value"] in VOICE_ONLY_FIELDS:
            continue
        entry = dict(field)
        if field["type"] != "enum":
            catalogue.append(entry)
            continue
        counts = tally[field["value"]]
        if not counts:
            continue
        entry["choices"] = [
            name
            for name, _ in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
        ]
        entry["counts"] = counts
        if field["value"] == "actors":
            # Reached only when the suite has actors: naming them reads the environment's files.
            labels = (
                call_actor_labels()
                if callable(call_actor_labels)
                else call_actor_labels
            )
            entry["choice_labels"] = labels or call_actor_choice_labels(None)
        catalogue.append(entry)
    return catalogue


def coverage_grid(
    queryset: QuerySet, row_axis: str, col_axis: str, spoken: bool = True
) -> dict[str, Any]:
    """One cross-tab of the suite. Empty cells are the point, so they are returned as zero."""
    rows: dict[str, int] = {}
    cols: dict[str, int] = {}
    cells: dict[str, int] = {}
    levels: dict[str, dict[str, int]] = {axis: {} for axis in AXES}
    for coverage in queryset.values_list("coverage", flat=True):
        held = coverage or {}
        for axis in AXES:
            level = str(held.get(axis) or "").strip()
            if level:
                levels[axis][level] = levels[axis].get(level, 0) + 1
        down = str(held.get(row_axis) or "").strip()
        across = str(held.get(col_axis) or "").strip()
        if down:
            rows[down] = rows.get(down, 0) + 1
        if across:
            cols[across] = cols.get(across, 0) + 1
        if down and across:
            key = f"{down}␟{across}"
            cells[key] = cells.get(key, 0) + 1
    return {
        "per_axis": [
            {
                "axis": axis,
                "label": axis_label(axis, spoken),
                "levels": len(held),
                "scenarios": sum(held.values()),
                "counts": dict(
                    sorted(held.items(), key=lambda pair: (-pair[1], pair[0]))
                ),
            }
            for axis, held in levels.items()
            if held
        ],
        "row_axis": row_axis,
        "row_axis_label": axis_label(row_axis, spoken),
        "col_axis": col_axis,
        "col_axis_label": axis_label(col_axis, spoken),
        "rows": sorted(rows),
        "columns": sorted(cols),
        "cells": [
            {
                "row": down,
                "column": across,
                "count": cells.get(f"{down}␟{across}", 0),
            }
            for down in sorted(rows)
            for across in sorted(cols)
        ],
        "axes": list(AXES),
        "axis_labels": {axis: axis_label(axis, spoken) for axis in AXES},
        "level_labels": {
            level: level_label(level) for axis in levels for level in levels[axis]
        },
    }


def level_labels_for(
    rows: list[dict[str, Any]], fields: list[dict[str, Any]] | None = None
) -> dict[str, str]:
    """The reader-facing name for every coverage level, sub-goal and noise bed a page can show."""
    levels: set[str] = set()
    beds: set[str] = set()
    for field in fields or []:
        if field.get("value") == "background_noise":
            beds.update(str(one) for one in field.get("choices") or [])
        elif (
            str(field.get("value") or "").startswith("coverage.")
            or field.get("value") == "sub_goals"
        ):
            levels.update(str(one) for one in field.get("choices") or [])
    for row in rows or []:
        levels.update(
            str(one) for one in row.get("sub_goals") or [] if str(one).strip()
        )
        for value in (row.get("coverage") or {}).values():
            said = str(value or "").strip()
            if said:
                levels.add(said)
        bed = row.get("background_noise")
        if isinstance(bed, str) and bed.strip():
            beds.add(bed.strip())
    labels = {bed: NOISE_LABELS.get(bed) or level_label(bed) for bed in sorted(beds)}
    labels.update({level: level_label(level) for level in sorted(levels)})
    return labels


def scenario_row(
    row: HostedHarnessScenario,
    *,
    targets: list[FaultTarget] | None,
    fault_targets: list[FaultTarget],
    actor_cast: list[ActorRecord],
    label: HarnessScenarioLabel | None = None,
    media_preview_urls: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """One list row, with the suite and tags of its ``label``. Safe on a scenario indexed before any call was made. Its actors are resolved against the
    environment's cast, its faults against ``fault_targets`` as the harness applies them, and a scenario that cannot
    work on this agent as set says why (``targets`` is ``door_targets``)."""
    # Imported here: harness_tool_reach loads hosted_harness, whose import chain reaches back to this module.
    from simulate.services.harness_actor_labels import resolved_scenario_actors
    from simulate.services.harness_tool_reach import door_problem
    from simulate.services.scenario_faults import resolved_faults

    persona = row.persona or {}
    actors = call_actor_entries(row.actors) or []
    effective_split = _effective_scenario_split(row)
    is_held_out = is_held_out_scenario(row)
    media_artifact_id = str(getattr(row, "media_artifact_id", "") or "").strip()
    preview_url: str | None = None
    if media_artifact_id:
        hex_digest = _parse_media_artifact_hex(media_artifact_id)
        canonical_id = f"sha256:{hex_digest}" if hex_digest else media_artifact_id
        if media_preview_urls is not None:
            preview_url = media_preview_urls.get(canonical_id) or (
                media_preview_urls.get(hex_digest) if hex_digest else None
            )
        else:
            preview_url = _resolve_single_media_preview_url(row)
    return {
        "id": str(row.id),
        "scenario_id": str(row.scenario_id) if row.scenario_id else None,
        "scenario_key": row.scenario_key,
        "number": row.number,
        "name": row.name or row.scenario_key,
        "use_case": row.use_case,
        "instruction": row.instruction,
        "brief": row.instruction,
        "branch": row.branch,
        "tests": "" if is_held_out else row.tests,
        "persona": persona,
        "coverage": row.coverage or {},
        "sub_goals": _normalize_sub_goals(row.sub_goals) or [],
        "actors": [
            {**entry, **resolved}
            for entry, resolved in zip(
                actors, resolved_scenario_actors(actors, actor_cast), strict=True
            )
        ],
        "faults": resolved_faults(row.faults, fault_targets),
        "door_problem": door_problem(faults=row.faults, actors=actors, targets=targets),
        "keywords": row.keywords or [],
        "background_noise": row.background_noise,
        "max_turns": row.max_turns,
        "surface_kind": row.surface_kind,
        "surface_task": row.surface_task,
        "media_preview_url": preview_url,
        "media_kind": str(getattr(row, "media_kind", "") or ""),
        "materialization_spec": sanitize_materialization_spec(
            getattr(row, "materialization_spec", None),
            split=effective_split,
        ),
        "ground_truth_digest": str(getattr(row, "ground_truth_digest", "") or ""),
        "split": effective_split,
        "status": scenario_status(row),
        "call_execution_id": (
            str(row.call_execution_id) if row.call_execution_id else None
        ),
        "suite": label.suite if label else "",
        "tags": list(label.tags or []) if label else [],
    }


def scenario_labels(environment: HostedHarnessJob) -> dict[str, HarnessScenarioLabel]:
    """The suite and tags people gave the environment's scenarios when adding them,
    by scenario key: one query, for the page's rows and the group totals."""
    return {
        label.scenario_key: label
        for label in HarnessScenarioLabel.no_workspace_objects.filter(
            environment=environment
        )
    }


def scenario_status(row: HostedHarnessScenario) -> str:
    """Where this scenario got to; `authored` before any call ran."""
    execution = getattr(row, "call_execution", None)
    if execution is None:
        return "authored"
    return str(getattr(execution, "status", "") or "authored").lower()


def apply_ordering(queryset: QuerySet, ordering: str) -> QuerySet:
    """Sort by a column the client named, defaulting to the suite's own order."""
    allowed = {"number", "-number", "name", "-name", "use_case", "-use_case"}
    ordering = ordering if ordering in allowed else "number"
    if isinstance(queryset, ScenarioRows):
        field = ordering.lstrip("-")
        return ScenarioRows(
            sorted(
                queryset,
                key=lambda row: getattr(row, field) or (0 if field == "number" else ""),
                reverse=ordering.startswith("-"),
            )
        )
    return queryset.order_by(ordering)


def _batch_sort_key(row: Mapping[str, Any]) -> tuple[int, float, str, int]:
    batch = row.get("batch")
    number = int(row.get("number") or 0)
    if not isinstance(batch, Mapping) or not batch.get("id"):
        return (1, 0.0, "", number)
    raw_added_at = batch.get("added_at")
    timestamp = 0.0
    if isinstance(raw_added_at, datetime):
        timestamp = raw_added_at.timestamp()
    elif isinstance(raw_added_at, str) and raw_added_at:
        try:
            timestamp = datetime.fromisoformat(
                raw_added_at.replace("Z", "+00:00")
            ).timestamp()
        except ValueError:
            timestamp = 0.0
    return (0, -timestamp, str(batch.get("id") or ""), number)


def grouped(rows: list[dict[str, Any]], group_by: str) -> list[dict[str, Any]]:
    """Tag each row with its group and order the page by it."""
    if group_by == "batch":
        from simulate.selectors.harness_scenario_batches import batch_display_label

        batch_tagged = [
            {**row, "group": batch_display_label(row.get("batch"))} for row in rows
        ]
        batch_tagged.sort(key=_batch_sort_key)
        return batch_tagged
    if group_by == "suite":
        # A scenario sits under each named suite it's in; the old suite label is the fallback.
        by_suite = [
            {**row, "group": name or "Ungrouped"}
            for row in rows
            for name in (
                [suite["name"] for suite in row.get("named_suites") or []]
                or [row.get("suite")]
            )
        ]
        by_suite.sort(
            key=lambda row: (
                row["group"] == "Ungrouped",
                row["group"].lower(),
                row["group"],
                row.get("number") or 0,
            )
        )
        return by_suite
    field = (
        GROUP_BY.get(group_by)
        or SCENARIO_LIST_GROUP_BY.get(group_by)
        or LABEL_GROUP_BY.get(group_by)
        or PROVENANCE_GROUP_BY.get(group_by)
    )
    if not field:
        return rows
    head, _, tail = field.partition(".")
    tagged: list[dict[str, Any]] = []
    for row in rows:
        held = (row.get(head) or {}).get(tail) if tail else row.get(head)
        # A list field places the scenario in the section of each of its values.
        for value in (held or [None]) if isinstance(held, list) else [held]:
            tagged.append({**row, "group": value or "Ungrouped"})
    tagged.sort(key=lambda row: (str(row.get("group") or ""), row.get("number") or 0))
    return tagged


def group_counts(
    rows: list[dict[str, Any]],
    queryset: QuerySet | None = None,
    group_by: str = "",
    labels: Mapping[str, HarnessScenarioLabel] | None = None,
    tags: Mapping[str, list[str]] | None = None,
    provenance: Mapping[str, Mapping[str, Any]] | None = None,
    batch_groups: Mapping[str, tuple[str, str]] | None = None,
    suites: Mapping[str, list[str]] | None = None,
) -> list[dict[str, Any]]:
    """The sections on this page: `count` on the page, `total` in the whole filtered suite.
    A label grouping counts through ``labels`` (``scenario_labels``); the suite grouping
    through ``suites`` (named-suite names by scenario key) when the environment has any."""
    if group_by == "batch":
        from simulate.models.harness_scenario_batches import UNBATCHED_GROUP_KEY

        batch_sections: list[tuple[str, dict[str, Any]]] = []
        for row in rows:
            name = row.get("group")
            if name is None:
                continue
            batch_info = row.get("batch")
            section_key = (
                str(batch_info["id"])
                if isinstance(batch_info, Mapping) and batch_info.get("id")
                else UNBATCHED_GROUP_KEY
            )
            if batch_sections and batch_sections[-1][0] == section_key:
                batch_sections[-1][1]["count"] += 1
            else:
                batch_sections.append(
                    (section_key, {"key": section_key, "name": name, "count": 1})
                )
        if queryset is not None and batch_sections and batch_groups is not None:
            totals_by_key: dict[str, int] = {}
            for key in queryset.values_list("scenario_key", flat=True):
                group_key, _label = batch_groups.get(key) or (UNBATCHED_GROUP_KEY, "")
                totals_by_key[group_key] = totals_by_key.get(group_key, 0) + 1
            for section_key, section in batch_sections:
                section["total"] = max(
                    totals_by_key.get(section_key, 0), section["count"]
                )
        return [section for _, section in batch_sections]

    sections: list[dict[str, Any]] = []
    for row in rows:
        name = row.get("group")
        if name is None:
            continue
        if sections and sections[-1]["name"] == name:
            sections[-1]["count"] += 1
        else:
            sections.append({"name": name, "count": 1})
    if queryset is None or not sections:
        return sections

    field = GROUP_BY.get(group_by) or SCENARIO_LIST_GROUP_BY.get(group_by)
    if group_by == "tag" and tags is not None:
        values: Iterable[Any] = (
            tags.get(key) for key in queryset.values_list("scenario_key", flat=True)
        )
    elif group_by == "suite" and suites:
        found = labels or {}
        values = (
            suites.get(key) or getattr(found.get(key), "suite", None)
            for key in queryset.values_list("scenario_key", flat=True)
        )
    elif group_by in LABEL_GROUP_BY:
        found = labels or {}
        values = (
            getattr(found.get(key), LABEL_GROUP_BY[group_by], None)
            for key in queryset.values_list("scenario_key", flat=True)
        )
    elif group_by in PROVENANCE_GROUP_BY and provenance is not None:
        head, _, tail = PROVENANCE_GROUP_BY[group_by].partition(".")
        values = (
            ((provenance.get(key) or {}).get(head) or {}).get(tail)
            if tail
            else (provenance.get(key) or {}).get(head)
            for key in queryset.values_list("scenario_key", flat=True)
        )
    elif field:
        values = queryset.values_list(_orm_path(field), flat=True)
    else:
        return sections
    totals: dict[str, int] = {}
    for held in values:
        for value in (held if isinstance(held, list) else [held]) or [None]:
            name = value or "Ungrouped"
            totals[name] = totals.get(name, 0) + 1
    for section in sections:
        section["total"] = totals.get(section["name"], section["count"])
    return sections
