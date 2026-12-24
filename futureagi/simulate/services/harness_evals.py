"""Platform evals a hosted harness run selects for itself.

The guest returns eval names only; the mapping tables below are the sole mappings this path can
produce, so a model cannot bind a variable to a source that resolves empty. The harness's own
deterministic checkpoints do not come through here.
"""

from __future__ import annotations

import copy
import uuid
from collections.abc import Mapping
from typing import Any

import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import Q, QuerySet

from common.utils.data_injection import effective_data_injection
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from simulate.constants.harness_environment import SYNTHETIC_MODALITIES
from simulate.models import (
    HarnessSuiteRelease,
    HostedHarnessJob,
    HostedHarnessScenario,
    RunTest,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.utils.recording_sources import RECORDING_KEYS, RECORDING_URL_FIELDS

logger = structlog.get_logger(__name__)

# Stable id so a retried provision cannot double the configs.
_SELECTED_EVAL_NAMESPACE = uuid.UUID("2b0f2f19-2c65-4b1e-9c9a-2f1a3b4c5d6e")

# Each selected eval is one judge call per call in the suite.
MOST_SELECTED_EVALS = 8


# A module-level sentinel populated on success only, rather than
# `@lru_cache(maxsize=1)`: clearing the cache from inside the function's own
# `except` block cannot stop `lru_cache`'s wrapper from writing that call's
# return value into the cache right after the function returns, so a
# transient read failure would still get memoised forever.
_offerable_eval_names_cache: frozenset[str] | None = None


def offerable_eval_names() -> frozenset[str]:
    """The built-in eval names whose YAML sets ``offered_in_environments``.

    That flag is the only thing that makes a built-in eval offerable. The
    names are read from the seeder's own loader once per process and cached
    here, so the offer and the seeded templates always come from the same
    files.

    Only a non-empty read is cached: an empty one returns an uncached
    `frozenset()` so the very next call retries instead of replaying one
    transient failure for the life of the worker.
    """
    global _offerable_eval_names_cache
    if _offerable_eval_names_cache is not None:
        return _offerable_eval_names_cache

    from model_hub.management.commands.seed_system_evals import load_yaml_evals

    try:
        names = frozenset(
            str(data["name"])
            for data in load_yaml_evals()
            if isinstance(data, dict)
            and data.get("name")
            and data.get("offered_in_environments") is True
        )
    except Exception:
        # Unreadable definitions offer nothing rather than taking a launch down.
        logger.exception("harness_eval_offer_unreadable")
        return frozenset()
    if not names:
        logger.warning("harness_eval_offer_empty")
        return frozenset()
    _offerable_eval_names_cache = names
    return _offerable_eval_names_cache


# Equal by definition to harness_environment.AGENT_TYPE_VOICE /
# AGENT_TYPE_CHAT; restated here rather than imported so this module keeps no
# dependency on the read model above it. A test asserts the two pairs match.
AGENT_KIND_VOICE = "voice"
AGENT_KIND_CHAT = "chat"
_SYNTHETIC_MODALITIES = frozenset(SYNTHETIC_MODALITIES)
_FALSY_FLAG_STRINGS = frozenset({"", "0", "false", "f", "no", "n", "off", "none", "null"})
_SYNTHETIC_SIGNAL_FLAGS = (
    "materialized_suite",
    "materialized",
    "has_private_ground_truth",
    "private_ground_truth",
    "synthetic_modality",
    "is_synthetic_modality",
    "is_synthetic",
    "corpus",
)
_SYNTHETIC_NESTED_KEYS = (
    "design",
    "release",
    "suite",
    "adaptation",
    "release_composition",
    "run_manifest",
    "code_agent",
    "metadata",
)


def _is_truthy_flag(value: Any) -> bool:
    """Strict boolean/signal coercion that treats ``'false'``, ``'0'``, ``'no'``, ``'off'`` as False."""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() not in _FALSY_FLAG_STRINGS
    if isinstance(value, (Mapping, list, tuple, set, frozenset)):
        return bool(value)
    return bool(value)


def is_synthetic_modality(value: Any) -> bool:
    """Whether ``value`` names a synthetic-modality environment (OCR, ASR, VQA, procedural)."""
    return isinstance(value, str) and value.strip().lower() in _SYNTHETIC_MODALITIES


def _mapping_signals_synthetic(
    scope: Any, *, _seen: set[int] | None = None
) -> bool:
    if not isinstance(scope, Mapping):
        return False
    seen = _seen if _seen is not None else set()
    obj_id = id(scope)
    if obj_id in seen:
        return False
    seen.add(obj_id)

    for flag_key in _SYNTHETIC_SIGNAL_FLAGS:
        if _is_truthy_flag(scope.get(flag_key)):
            return True
    if str(scope.get("source") or "").strip().lower() == "public_benchmark":
        return True
    for key in ("input_modality", "detected_input_modality", "modality", "channel"):
        if is_synthetic_modality(scope.get(key)):
            return True
    suites = scope.get("suites")
    if isinstance(suites, list):
        for item in suites:
            if isinstance(item, Mapping) and _mapping_signals_synthetic(
                item, _seen=seen
            ):
                return True
    for nested_key in _SYNTHETIC_NESTED_KEYS:
        nested = scope.get(nested_key)
        if isinstance(nested, Mapping) and _mapping_signals_synthetic(
            nested, _seen=seen
        ):
            return True
    return False


def is_synthetic_modality_job(
    job: Any,
    *,
    payload: Mapping[str, Any] | None = None,
    modality: str | None = None,
    fail_closed_on_db_error: bool = False,
) -> bool:
    """Single source of truth for whether ``job`` is a synthetic-modality, materialized,
    or private-ground-truth environment job.

    Shared by:
    - Eval offer & selection gating (synthetic jobs are graded by deterministic ALK
      verifiers rather than conversational chat-transcript LLM judges).
    - Strict OS-level process isolation gating (with ``fail_closed_on_db_error=True``).
    """
    if is_synthetic_modality(modality):
        return True
    if isinstance(payload, Mapping):
        if (
            is_synthetic_modality(payload.get("modality"))
            or is_synthetic_modality(payload.get("input_modality"))
            or _mapping_signals_synthetic(payload.get("metadata"))
        ):
            return True
        personas = payload.get("personas")
        if isinstance(personas, list):
            for persona in personas:
                if not isinstance(persona, Mapping):
                    continue
                if (
                    (
                        isinstance(persona.get("materialization_spec"), Mapping)
                        and bool(persona.get("materialization_spec"))
                    )
                    or (
                        isinstance(persona.get("materialization"), Mapping)
                        and bool(persona.get("materialization"))
                    )
                    or bool(str(persona.get("media_artifact_id") or "").strip())
                    or bool(str(persona.get("media_path") or "").strip())
                    or bool(str(persona.get("ground_truth_digest") or "").strip())
                ):
                    return True

    if job is None:
        return False

    stage_outputs = getattr(job, "stage_outputs", None)
    if isinstance(stage_outputs, list):
        for output in stage_outputs:
            if not isinstance(output, Mapping):
                continue
            kind = output.get("kind")
            data = output.get("data")
            if kind == "contract" and isinstance(data, Mapping):
                if is_synthetic_modality(data.get("modality")) or is_synthetic_modality(
                    data.get("input_modality")
                ):
                    return True
            elif kind == "scenarios" and isinstance(data, list):
                for scenario in data:
                    if not isinstance(scenario, Mapping):
                        continue
                    if (
                        isinstance(scenario.get("materialization_spec"), Mapping)
                        and bool(scenario.get("materialization_spec"))
                    ) or (
                        isinstance(scenario.get("materialization"), Mapping)
                        and bool(scenario.get("materialization"))
                    ):
                        return True

    job_payload = getattr(job, "payload", None)
    if not isinstance(job_payload, Mapping):
        job_payload = job if isinstance(job, Mapping) else {}
    metadata = job_payload.get("metadata")
    if not isinstance(metadata, Mapping):
        metadata = {}
    if _mapping_signals_synthetic(metadata):
        return True
    agent = job_payload.get("agent")
    if isinstance(agent, Mapping) and _mapping_signals_synthetic(agent.get("config")):
        return True

    env_job = (
        getattr(job, "environment", None)
        if (not isinstance(job, HostedHarnessJob) or getattr(job, "environment_id", None))
        else None
    )
    if env_job is not None:
        env_payload = getattr(env_job, "payload", None)
        if isinstance(env_payload, Mapping) and _mapping_signals_synthetic(
            env_payload.get("metadata")
        ):
            return True

    suite_digests: set[str] = set()
    for container_key in ("release_composition", "run_manifest", "adaptation"):
        block = metadata.get(container_key)
        if isinstance(block, Mapping):
            suite_ref = block.get("suite")
            if isinstance(suite_ref, Mapping):
                digest = str(suite_ref.get("digest") or "").strip()
                if digest:
                    suite_digests.add(digest)

    if suite_digests:
        try:
            suite_rows = (
                HarnessSuiteRelease.no_workspace_objects.filter(
                    digest__in=suite_digests
                )
                .select_related("environment")
                .only("splits", "manifest", "environment__manifest")
            )
            for suite_row in suite_rows:
                if isinstance(suite_row.splits, Mapping) and suite_row.splits:
                    return True
                if isinstance(
                    suite_row.manifest, Mapping
                ) and _mapping_signals_synthetic(suite_row.manifest):
                    return True
                env_rel = getattr(suite_row, "environment", None)
                env_manifest = getattr(env_rel, "manifest", None)
                if isinstance(
                    env_manifest, Mapping
                ) and _mapping_signals_synthetic(env_manifest):
                    return True
        except Exception:  # noqa: BLE001 - optional fail-closed for isolation gate
            if fail_closed_on_db_error:
                logger.warning(
                    "synthetic_job_suite_lookup_failed job=%s",
                    getattr(job, "pk", None),
                    exc_info=True,
                )
                return True
            raise

    if isinstance(job, HostedHarnessJob) and getattr(job, "pk", None):
        job_ids = [job.pk]
        if getattr(job, "environment_id", None):
            job_ids.append(job.environment_id)
        try:
            if (
                HostedHarnessScenario.no_workspace_objects.filter(
                    job_id__in=job_ids,
                    deleted=False,
                )
                .filter(
                    Q(materialization_spec__isnull=False)
                    | Q(ground_truth_digest__gt="")
                    | Q(media_kind__gt="")
                )
                .exists()
            ):
                return True
        except Exception:  # noqa: BLE001 - optional fail-closed for isolation gate
            if fail_closed_on_db_error:
                logger.warning(
                    "synthetic_job_scenario_lookup_failed job=%s",
                    getattr(job, "pk", None),
                    exc_info=True,
                )
                return True
            raise

    return False

# A template is relevant to a kind of agent when it carries one of these
# tags, matched case-insensitively on trimmed strings, the way the product's
# own eval list matches them. `Agents` is in both sets on purpose.
_RELEVANT_TAGS_VOICE = ("Conversation", "Voice", "Audio", "Agents")
_RELEVANT_TAGS_CHAT = ("Conversation", "Chatbot behaviors", "Agents")
_RELEVANT_TAGS = {
    AGENT_KIND_VOICE: frozenset(tag.lower() for tag in _RELEVANT_TAGS_VOICE),
    AGENT_KIND_CHAT: frozenset(tag.lower() for tag in _RELEVANT_TAGS_CHAT),
}

# A bound row stores the name in a 255-character column
# (SimulateEvalConfig.name) while a template name may be 2000, so a longer
# name is never offered.
_MOST_NAME_CHARACTERS = 255


# Which stored piece of a call fills each required key, per agent kind.
# These are the only keys that can be filled; an eval asking for anything
# else is not offered rather than offered and then refused.
_SOURCE_BY_KEY_VOICE = {
    # The combined recording; a per-channel mapping resolves empty on
    # combined-only providers.
    "conversation": "voice_recording",
    # Audio-analysing evals ask for the recording itself, not a transcript of it.
    "input_audio": "voice_recording",
    "audio": "voice_recording",
    # Changed from today, where voice `output` was the recording: a
    # single-output eval judges what was said, and the judge reads text. No
    # offered eval asks for `output` on voice, so no stored mapping migrates.
    "output": "transcript",
    "text": "transcript",
    # An eval that reads speech from `conversation` and the text record from
    # `transcript` (action_confirmation_gating) gets both on a voice run.
    "transcript": "transcript",
    "agent_prompt": "agent_prompt",
    "system_prompt": "agent_prompt",
    # A simulated call has no retrieval context, so the agent's own
    # instructions are what it can be judged against. This is what brings
    # `conversation_hallucination` into the offer.
    "context": "agent_prompt",
    "input": "scenario_columns.situation.value",
}
_SOURCE_BY_KEY_TEXT = {
    # A chat run has no recording, so the conversation is its transcript text.
    "conversation": "transcript",
    "output": "transcript",
    "text": "transcript",
    "transcript": "transcript",
    "agent_prompt": "agent_prompt",
    "system_prompt": "agent_prompt",
    "context": "agent_prompt",
    "input": "scenario_columns.situation.value",
    # `input_audio` and `audio` are deliberately absent: a chat run leaves no
    # recording behind, so an eval asking for one is not offered to it.
}

# The only text a picker shows for a source. The frontend never computes
# this, so every source in the tables above must have an entry here.
_LABEL_BY_SOURCE = {
    "voice_recording": "Call recording",
    "assistant_recording": "Agent recording",
    "transcript": "Transcript",
    "agent_prompt": "Agent instructions",
    "scenario_columns.situation.value": "Scenario situation",
}


def _sources_for(modality: str) -> dict[str, str]:
    return _SOURCE_BY_KEY_VOICE if modality == "voice" else _SOURCE_BY_KEY_TEXT


def source_for_key(key: str, modality: str) -> str | None:
    """The stored piece of a call that fills ``key`` on a run of this modality,
    or None where nothing does. The reader's kinds are built on this table."""
    return _sources_for(modality).get(key)


# Every source the grader fills from a call recording or its URL, from the
# grader's own constants. An eval whose mapping reads one has nothing to grade
# on an environment that keeps no recordings.
_RECORDING_SOURCES = RECORDING_KEYS | frozenset(RECORDING_URL_FIELDS)


def recordings_kept(artifact_level: str | None) -> bool:
    """Whether an environment at this artifact level keeps call recordings.

    Read from the ingestion tables so the two can never disagree about which
    levels admit a recording. ``None`` (a run no harness environment owns)
    and ``""`` (legacy jobs from before artifact levels existed) count as
    kept; any other unrecognised level fails closed and returns ``False``.
    """
    if artifact_level is None or artifact_level == "":
        return True
    # Imported here: the ingestion module is above this one in the import graph.
    from simulate.services.hosted_harness_ingestion import (
        _ALLOWED_ARTIFACTS,
        _RECORDING_ARTIFACT_KINDS,
    )

    allowed = _ALLOWED_ARTIFACTS.get(artifact_level)
    if allowed is None:
        return False
    return not set(allowed).isdisjoint(_RECORDING_ARTIFACT_KINDS)


def reads_recording(mapping: Any) -> bool:
    """Whether any input in this mapping is filled from a call recording.

    The grader also accepts ``call.``-prefixed spellings of these, so the
    prefix is ignored.
    """
    if not isinstance(mapping, dict):
        return False
    return any(
        str(source or "").removeprefix("call.") in _RECORDING_SOURCES
        for source in mapping.values()
    )


def _required_keys(template: EvalTemplate) -> list[str]:
    config = template.config or {}
    keys = config.get("required_keys")
    return [str(key) for key in keys] if isinstance(keys, list) else []


# What the harness hands its built-in suite evals, by the template's own key:
# the spoken transcript and the agent's instructions. A finished run's calls
# still hold both, so the platform can grade these again by itself.
_SUITE_EVAL_REGRADE_SOURCES = {
    "conversation": "transcript",
    "agent_prompt": "agent_prompt",
}


def effective_simulation_mapping(
    template: EvalTemplate, mapping: dict[str, Any]
) -> dict[str, Any]:
    """Resolve legacy combined-audio mappings for the single-speaker system eval."""
    mapping = dict(mapping)
    if (
        template.owner == OwnerChoices.SYSTEM.value
        and template.name == "audio_signal_metrics"
        and mapping.get("input_audio") in ("voice_recording", "call.voice_recording")
    ):
        mapping["input_audio"] = "assistant_recording"
    return mapping


def regrade_mapping(config: SimulateEvalConfig) -> dict[str, str] | None:
    """The mapping a finished run's calls are graded again with, or None when the platform can't.

    A config with a mapping of its own uses it. A config with none is a
    result column the harness filled; of those, only a built-in suite eval
    asks for nothing but the transcript and the agent's instructions, so only
    it gets a mapping here. A per-scenario claim is judged on a record only
    the harness has, so it stays None, as does anything else.
    """
    mapping = config.mapping if isinstance(config.mapping, dict) else {}
    if mapping:
        return effective_simulation_mapping(config.eval_template, mapping)
    template = config.eval_template
    if template.owner != OwnerChoices.SYSTEM.value:
        return None
    keys = _required_keys(template)
    if not keys or any(key not in _SUITE_EVAL_REGRADE_SOURCES for key in keys):
        return None
    return {key: _SUITE_EVAL_REGRADE_SOURCES[key] for key in keys}


def _run_test_owners() -> QuerySet[HostedHarnessJob]:
    """Every harness job that can own a run test, deleted ones included.

    The run test and its runs outlive their environment: deleting an
    environment hides its job, not the run test, which stays on the run-test
    page. For the artifact level a run test's recordings are read at, it is a
    harness run test, at its job's level, for as long as it exists, so deleting
    the environment never makes its recordings readable. ``_base_manager`` is
    the plain manager: no soft-delete filter and, like ``no_workspace_objects``,
    no workspace filter.
    """
    return HostedHarnessJob._base_manager.all()


def is_harness_run_test(run_test_id) -> bool:
    """Whether a harness environment owns this run test.

    Only then can one of its configs be a result column the harness fills
    itself; on any other run test the platform grades every config, as it
    always has. Registering an environment's scenarios links its run test to
    the job, and each run of that environment shares the link.
    """
    return HostedHarnessJob.no_workspace_objects.filter(
        run_test_id=run_test_id
    ).exists()


def harness_artifact_level(run_test_id) -> str | None:
    """The artifact level a recording eval of this run test is checked against.

    For the run-test page's routes, which know the run test but not the
    environment. Every harness job on it is asked, deleted ones included
    (``_run_test_owners``), and a level that keeps no recordings wins, so a
    recording eval is refused if any of them would have nothing to grade.
    ``None`` only when no harness job ever owned the run test, which
    ``recordings_kept`` reads as kept. A missing id is ``None`` without a
    query, which would otherwise match every job that has no run test yet.
    """
    if not run_test_id:
        return None
    levels = list(
        _run_test_owners()
        .filter(run_test_id=run_test_id)
        .order_by("artifact_level")
        .values_list("artifact_level", flat=True)
        .distinct()
    )
    return _strictest_level(levels)


def _strictest_level(levels: list[str]) -> str | None:
    """The level ``harness_artifact_level`` answers from a run test's job levels.

    ``levels`` are sorted. The first that keeps no recordings wins, else the
    first; ``None`` when there are none.
    """
    for level in levels:
        if not recordings_kept(level):
            return level
    return levels[0] if levels else None


def harness_artifact_levels(run_test_ids) -> dict:
    """``harness_artifact_level`` for each of ``run_test_ids``, in one query.

    For a list page whose rows belong to several run tests. Every id asked
    for is in the result; one no harness job owns maps to ``None``, as
    ``harness_artifact_level`` answers it. A missing id is left out.
    """
    ids = {run_test_id for run_test_id in run_test_ids if run_test_id}
    if not ids:
        return {}
    by_run_test: dict = {}
    for run_test_id, level in (
        _run_test_owners()
        .filter(run_test_id__in=ids)
        .order_by("run_test_id", "artifact_level")
        .values_list("run_test_id", "artifact_level")
        .distinct()
    ):
        by_run_test.setdefault(run_test_id, []).append(level)
    # Keys as asked for, so a string id and a UUID id both find their level.
    return {
        run_test_id: _strictest_level(
            by_run_test.get(run_test_id) or by_run_test.get(_as_uuid(run_test_id)) or []
        )
        for run_test_id in ids
    }


def _as_uuid(value):
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def harness_run_test_ids(run_test_ids) -> set:
    """The run tests among ``run_test_ids`` a harness environment owns, in one query.

    The same test as ``is_harness_run_test``, for a list page that would
    otherwise ask once per run test.
    """
    ids = list(run_test_ids)
    if not ids:
        return set()
    return set(
        HostedHarnessJob.no_workspace_objects.filter(run_test_id__in=ids)
        .order_by()
        .values_list("run_test_id", flat=True)
    )


def is_regrading_a_finished_harness_run(test_execution) -> bool:
    """Whether a harness run's evals are being graded again after its calls finished.

    A harness run in EVALUATING is being graded again after its calls
    finished; cancelling would leave the graders that have not started
    skipping their evals, so those results would stay pending. "Harness run"
    is asked of the run test, as re-grading asks it, so the two never disagree
    about a run whose execution has no job of its own.
    """
    if test_execution.status != TestExecution.ExecutionStatus.EVALUATING:
        return False
    return is_harness_run_test(test_execution.run_test_id)


def _visible_templates(organization, workspace):
    """Templates this organization may select: its own plus system-owned, never another tenant's.

    Drafts are excluded here rather than at the offer gate, so no path can
    bind one: `visible_ui` false is what the create/edit form sets while an
    eval is still being written.

    No explicit ``deleted=False`` here: `no_workspace_objects`
    (`NoWorkspaceFilterManager`) already filters `deleted=False` in its own
    `get_queryset`, so this function only needs to exclude what the manager
    does not (workspace/organization scope, drafts).
    """
    visible_scope = Q(organization=organization) | Q(organization__isnull=True)
    workspace_scope = Q(workspace=workspace) | Q(workspace__isnull=True)
    return EvalTemplate.no_workspace_objects.filter(
        visible_scope, workspace_scope, visible_ui=True
    )


def resolve_eval_mapping(
    template: EvalTemplate, modality: str
) -> dict[str, str] | None:
    """The mapping for one template, or None to refuse it when a required key has no source."""
    sources = _sources_for(modality)
    keys = _required_keys(template)
    if not keys:
        return None
    mapping: dict[str, str] = {}
    for key in keys:
        source = sources.get(key)
        if source is None:
            return None
        mapping[key] = source
    return effective_simulation_mapping(template, mapping)


def agent_kind(modality: str) -> str:
    """The agent kind behind a modality.

    The code has said `voice` / `text` since the first harness run; elsewhere
    this is called `voice` / `chat`. This is the one place the two
    vocabularies meet.
    """
    return AGENT_KIND_VOICE if modality == "voice" else AGENT_KIND_CHAT


def _has_relevant_tag(template: EvalTemplate, modality: str) -> bool:
    """Whether the stored tags say this eval is meant for this kind of agent."""
    wanted = _RELEVANT_TAGS[agent_kind(modality)]
    return any(
        str(tag or "").strip().lower() in wanted for tag in (template.eval_tags or [])
    )


def _is_listed_or_owned(
    template: EvalTemplate, organization: Any, offerable: frozenset[str]
) -> bool:
    """A built-in is offerable when its YAML offers it; a custom one when it is ours.

    Built-in means ``owner == "system"``; for those ``offered_in_environments``
    is the only switch, whatever the template's tags. For a custom eval the gate
    is tenancy: this organisation's own row, never another tenant's and never
    an ownerless one.

    ``organization`` must be an ``Organization`` instance or ``None``: a bare
    id has no ``.id`` attribute, so it now raises ``TypeError`` at the call
    site rather than silently emptying the custom half of the offer. The
    check runs before the system-owner branch so it applies unconditionally.
    """
    if organization is not None and not hasattr(organization, "id"):
        raise TypeError(
            "_is_listed_or_owned expects an Organization instance or None, "
            f"got {type(organization)!r}"
        )
    if str(template.owner or "") == OwnerChoices.SYSTEM.value:
        return str(template.name or "") in offerable
    organization_id = getattr(organization, "id", None)
    return (
        organization_id is not None
        and template.organization_id is not None
        and str(template.organization_id) == str(organization_id)
    )


def _pick_winner(templates: list[EvalTemplate]) -> EvalTemplate | None:
    """Of several templates that would resolve to the same name, the one that wins.

    `EvalTemplate.name` carries no uniqueness constraint, so a tenant's
    custom eval can reuse a catalog eval's name. The tenant's own row wins
    over a same-named system row — the more specific match. Between two
    equally specific candidates, the newest `created_at` wins rather than
    depending on the candidate list's own order. `offered_templates`,
    `add_selected_eval` and `create_selected_eval_configs` all resolve a
    shared name through here, so they cannot disagree about which row it
    means.
    """
    winner: EvalTemplate | None = None
    for template in templates:
        if winner is None:
            winner = template
            continue
        winner_is_system = str(winner.owner or "") == OwnerChoices.SYSTEM.value
        template_is_system = str(template.owner or "") == OwnerChoices.SYSTEM.value
        if winner_is_system and not template_is_system:
            winner = template
        elif winner_is_system == template_is_system and (
            template.created_at > winner.created_at
        ):
            winner = template
    return winner


def _resolve_named_template(
    organization, workspace, name: str, offerable: frozenset[str]
) -> EvalTemplate | None:
    """The one template ``name`` resolves to for this tenant, or ``None``.

    Applies the same listed-or-owned gate `offered_templates` applies before
    grouping its candidates by name, then hands every visible, eligible
    candidate to `_pick_winner`. Used by `add_selected_eval` so that adding a
    name by hand binds the same row `offered_templates` listed it under.
    """
    candidates = [
        template
        for template in _visible_templates(organization, workspace).filter(name=name)
        if _is_listed_or_owned(template, organization, offerable)
    ]
    return _pick_winner(candidates)


def offered_templates(
    organization, workspace, modality: str, *, artifact_level: str | None = None
) -> list[tuple[EvalTemplate, dict[str, str]]]:
    """Every eval this environment may be graded by, with its resolved inputs.

    The gates, in the order the code runs them: the name fits the
    255-character column a bound row stores it in; listed in the catalog
    (built-in) or this organisation's own (custom); carries a relevant tag
    for the agent kind; is not a draft and not deleted (both in the
    queryset); every input it asks for can be filled for this kind; and, when
    ``artifact_level`` keeps no recordings, none of those inputs is a recording.

    A name shared by more than one visible template — a tenant's own custom
    eval reusing a catalog eval's name, which nothing prevents — is listed
    exactly once, carrying the one row `_pick_winner` resolves it to.
    Templates are grouped by name before the tag and mapping gates run, so
    those gates run only for the winning row.

    Sorted by name here rather than left to the database's collation, so the
    order is a property of this function.
    """
    if is_synthetic_modality(modality):
        return []
    offerable = offerable_eval_names()
    keeps_recordings = recordings_kept(artifact_level)
    candidates_by_name: dict[str, list[EvalTemplate]] = {}
    for template in _visible_templates(organization, workspace):
        name = str(template.name or "")
        if len(name) > _MOST_NAME_CHARACTERS:
            continue
        if not _is_listed_or_owned(template, organization, offerable):
            continue
        candidates_by_name.setdefault(name, []).append(template)

    pairs: list[tuple[EvalTemplate, dict[str, str]]] = []
    for name, candidates in candidates_by_name.items():
        template = _pick_winner(candidates)
        if template is None:
            continue
        if not _has_relevant_tag(template, modality):
            continue
        mapping = resolve_eval_mapping(template, modality)
        if mapping is None:
            logger.warning(
                "harness_eval_not_offerable",
                template=name,
                required_keys=_required_keys(template),
                modality=modality,
            )
            continue
        if not keeps_recordings and reads_recording(mapping):
            logger.info(
                "harness_eval_needs_recording",
                template=name,
                modality=modality,
                artifact_level=artifact_level,
            )
            continue
        pairs.append((template, mapping))
    # Sorted here rather than trusting the query's own order: grouping by
    # name above no longer asks for a particular query order, so the sort
    # must be this function's own rather than an accident of collation.
    pairs.sort(key=lambda pair: pair[0].name)
    return pairs


def offered_names(
    organization, workspace, modality: str, *, artifact_level: str | None = None
) -> set[str]:
    """Just the names offered for one kind, for gating a name someone sends back."""
    return {
        str(template.name or "")
        for template, _mapping in offered_templates(
            organization, workspace, modality, artifact_level=artifact_level
        )
    }


def briefed_eval_names(organization, workspace) -> set[str]:
    """Every name the launch briefing carried: the union of both kinds.

    The sandbox picks from that briefing, so a pick is "unknown" (400
    `eval_selection_unknown`) only when it was not in the union. A pick the
    briefing did carry but which this run cannot fill is dropped with a
    warning instead.
    """
    return offered_names(organization, workspace, "voice") | offered_names(
        organization, workspace, "text"
    )


# The flat cost of one eval run, whatever the eval. Nothing is free: every
# run costs this, and a judged eval — `eval_type` `llm` or `agent` —
# additionally charges the judge's tokens on top of it; `charges_judge_tokens`
# on the entry says which is which.
EVAL_RUN_CREDITS = 0.5


def eval_entry(
    template: EvalTemplate,
    mapping: dict[str, str],
    modality: str,
    labels: dict[str, str] | None = None,
) -> dict[str, Any]:
    """One eval in the one list format the harness, the picker and the detail share.

    `required_keys` is the template's stored order; `inputs` is sorted by key.
    The two are deliberately not aligned — pair them by `key`, never by
    position. `credits_per_run` is always `EVAL_RUN_CREDITS`: nothing is free.
    `charges_judge_tokens` is derived, not stored: a code eval is judged by
    code the platform runs and asks no model; an `llm` or `agent` eval sends
    the transcript to a judge and is billed for its tokens on top of the flat
    run cost.

    `label` falls back to the source name for a mapping stored before this
    change: the detail builds entries from what is bound, and a row bound
    under the old voice table can carry a source this table no longer
    produces. `labels` names sources the table does not know — a person's
    mapping can point at a scenario column by id; the detail passes the
    column names it resolved.
    """
    mapping = effective_simulation_mapping(template, mapping)
    return {
        "name": str(template.name or ""),
        "description": str(template.description or "")[:500],
        "source": (
            "system"
            if str(template.owner or "") == OwnerChoices.SYSTEM.value
            else "custom"
        ),
        "tags": [str(tag) for tag in (template.eval_tags or [])],
        "required_keys": _required_keys(template),
        "agent_type": agent_kind(modality),
        "modality": modality,
        "credits_per_run": EVAL_RUN_CREDITS,
        "charges_judge_tokens": str(template.eval_type or "") in ("llm", "agent"),
        "inputs": [
            {
                "key": key,
                "source": mapping[key],
                "label": (labels or {}).get(mapping[key])
                or _LABEL_BY_SOURCE.get(mapping[key], mapping[key]),
            }
            for key in sorted(mapping)
        ],
    }


def offered_evals(
    organization, workspace, modality: str, *, artifact_level: str | None = None
) -> list[dict[str, Any]]:
    """The catalogue for one agent kind, as entries, sorted by name."""
    return [
        eval_entry(template, mapping, modality)
        for template, mapping in offered_templates(
            organization, workspace, modality, artifact_level=artifact_level
        )
    ]


# The fields the sandbox reads, and nothing else. `name`, `description`,
# `required_keys` and `modality` are the unchanged four its validator and its
# authoring prompt read; `source`, `tags`, `credits_per_run` and
# `charges_judge_tokens` are new and informational.
_BRIEFING_FIELDS = (
    "name",
    "description",
    "required_keys",
    "modality",
    "source",
    "tags",
    "credits_per_run",
    "charges_judge_tokens",
)


def _briefing_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """One entry as the sandbox sees it: no agent kind, no resolved inputs.

    The sandbox never resolves inputs and never sends a mapping; the platform
    owns it.
    """
    return {field: entry[field] for field in _BRIEFING_FIELDS}


def briefing_evals(
    organization,
    workspace,
    modality: str = "",
    *,
    artifact_level: str | None = None,
) -> list[dict[str, Any]]:
    """What goes into the job's briefing under ``metadata.available_evals``.

    ``artifact_level`` leaves out the evals that need a recording when the
    environment keeps none.

    Before a contract exists the agent kind is unknown, so the union of both
    lists travels and a name both lists offer is marked ``modality: "any"``,
    which the sandbox's validator accepts for either kind. A name appears
    exactly once — offering it twice, once per modality, made a guest reject
    its own correct choices.
    """
    if is_synthetic_modality(modality):
        return []
    if modality in ("voice", "text"):
        return [
            _briefing_entry(entry)
            for entry in offered_evals(
                organization, workspace, modality, artifact_level=artifact_level
            )
        ]
    by_name: dict[str, dict[str, Any]] = {}
    for kind_modality in ("voice", "text"):
        for entry in offered_evals(
            organization, workspace, kind_modality, artifact_level=artifact_level
        ):
            name = str(entry["name"])
            if name in by_name:
                by_name[name] = {**by_name[name], "modality": "any"}
                continue
            by_name[name] = _briefing_entry(entry)
    return [by_name[name] for name in sorted(by_name)]


class UnknownEvalSelection(Exception):
    """A chosen name is not a template this organization can see."""

    def __init__(self, names: list[str]) -> None:
        self.names = names
        super().__init__(", ".join(names))


class EvalSelectionRefused(Exception):
    """One name this run cannot bind, carrying the reason to report.

    Separate from :class:`UnknownEvalSelection`, which the guest raises over a
    whole batch it authored. A person adding a single eval needs to know which
    of the ways it was refused, since two of them are fixable by choosing a
    different eval and one is not.
    """

    def __init__(self, name: str, reason: str) -> None:
        self.name = name
        self.reason = reason
        super().__init__(f"{name}: {reason}")


class EvalSelectionFull(EvalSelectionRefused):
    """The run already binds as many evals as it is allowed to."""


def require_recording_if_mapped(
    name: str, mapping: Any, artifact_level: str | None
) -> None:
    if reads_recording(mapping) and not recordings_kept(artifact_level):
        raise EvalSelectionRefused(
            name,
            "needs the call recording, which this environment's artifact "
            f"level ({artifact_level}) does not keep",
        )


# Agent templates name no model and the default cannot read audio. Overridable per deployment.
FALLBACK_EVAL_MODEL = "turing_large"
_AUDIO_UNSUPPORTED_TURING_MODELS = frozenset({"turing_flash", "turing_small"})


def resolve_simulation_eval_model(model: str | None, mapping: Any) -> str | None:
    """Promote audio-unsupported Turing models to ``turing_large`` when an eval reads audio."""
    if (
        isinstance(model, str)
        and model.strip().lower() in _AUDIO_UNSUPPORTED_TURING_MODELS
        and reads_recording(mapping)
    ):
        return FALLBACK_EVAL_MODEL
    return model


def _with_call_context(
    config: dict[str, Any] | None, template_config: dict[str, Any] | None
) -> dict[str, Any]:
    """A copy of ``config`` with call context on in ``run_config.data_injection``, where the judge and the hosted
    gate both read it, on top of the data injection the eval would otherwise run with."""
    bound = copy.deepcopy(dict(config or {}))
    run_config = bound.get("run_config")
    run_config = dict(run_config) if isinstance(run_config, dict) else {}
    run_config["data_injection"] = {
        **effective_data_injection(template_config, bound),
        "call_context": True,
    }
    bound["run_config"] = run_config
    return bound


def _chose_data_injection(config: dict[str, Any]) -> bool:
    run_config = config.get("run_config")
    return config.get("data_injection") is not None or (
        isinstance(run_config, dict) and run_config.get("data_injection") is not None
    )


def _without_call_context(config: dict[str, Any]) -> dict[str, Any]:
    """``config`` with no ``call_context`` flag in either place a binding can carry one."""
    stripped = dict(config)
    if isinstance(stripped.get("data_injection"), dict):
        stripped["data_injection"] = {
            k: v
            for k, v in stripped["data_injection"].items()
            if k not in ("call_context", "callContext")
        }
    run_config = stripped.get("run_config")
    if isinstance(run_config, dict) and isinstance(
        run_config.get("data_injection"), dict
    ):
        stripped["run_config"] = {
            **run_config,
            "data_injection": {
                k: v
                for k, v in run_config["data_injection"].items()
                if k not in ("call_context", "callContext")
            },
        }
    return stripped


def with_hosted_call_context(
    run_test_id: uuid.UUID | str,
    config: dict[str, Any] | None,
    template: EvalTemplate,
    model: str | None = None,
) -> dict[str, Any] | None:
    """A new binding's config on a harness run: call context on by default for an eval that reads it, unless the
    request chose its data injection itself. An eval on a decision model never keeps a call_context flag (it
    cannot run with one); any other eval keeps what the request sent. Other run tests are left as they were."""
    from simulate.services.harness_call_context import (
        runs_on_decision_model,
        takes_call_context,
    )

    if not isinstance(config, dict) or not is_harness_run_test(run_test_id):
        return config
    if not takes_call_context(template, config, model):
        if getattr(template, "eval_type", None) == "agent" and runs_on_decision_model(
            template, config, model
        ):
            return _without_call_context(config)
        return config
    if _chose_data_injection(config):
        return config
    return _with_call_context(config, template.config)


def _bound_model(template: EvalTemplate) -> str | None:
    return template.model or getattr(
        settings, "HARNESS_EVAL_MODEL", FALLBACK_EVAL_MODEL
    )


def bind_eval_config(
    run_test: RunTest, template: EvalTemplate, mapping: dict[str, str]
) -> SimulateEvalConfig:
    """Bind one template to one run, reviving a binding that was removed before.

    The id is derived from the run and the template, so a name chosen again
    after being removed lands on the row that already exists. That row is soft
    deleted and therefore invisible to the default manager, which would create
    rather than find it and collide on the primary key.
    """
    config_id = uuid.uuid5(_SELECTED_EVAL_NAMESPACE, f"{run_test.id}:{template.id}")
    existing = SimulateEvalConfig.all_objects.filter(id=config_id).first()
    # Both callers bind evals that grade hosted calls, so each call's scenario context is on.
    from simulate.services.harness_call_context import takes_call_context

    bound_config = (
        _with_call_context(template.config, template.config)
        if takes_call_context(template, template.config, _bound_model(template))
        else template.config or {}
    )
    if existing is None:
        return SimulateEvalConfig.objects.create(
            id=config_id,
            eval_template=template,
            name=str(template.name),
            config=bound_config,
            mapping=mapping,
            run_test=run_test,
            filters={},
            error_localizer=True,
            model=_bound_model(template),
        )
    if existing.deleted:
        existing.deleted = False
        existing.deleted_at = None
        # A revived binding restates its mapping rather than trusting the one
        # the first binding stored: the run's modality decides the sources, and
        # a contract authored since then can have changed it.
        existing.mapping = mapping
        existing.config = bound_config
        existing.error_localizer = True
        existing.save(
            update_fields=["deleted", "deleted_at", "mapping", "config", "updated_at"]
        )
    # A live binding is left alone: it may be a person's own eval, saved with the data injection they chose.
    return existing


def _tenant_known_names(organization, workspace, names: set[str]) -> set[str]:
    """Of ``names``, the ones this tenant could ever have recognised — in any state.

    Used to classify a name the *current* offer no longer carries: is it
    something real for this tenant now or in the past — a catalog key, or one
    of its own custom templates, whatever its current draft/deleted/tag state
    — or was it never anything this tenant could have been offered at all?
    The dispatched launch briefing is never persisted back onto the job, so
    what was actually sent cannot be read back here. A name that is not a
    catalog key and never had a template of this tenant's own is genuinely
    unknown (a 400); a name that is a catalog key or was once one of this
    tenant's own templates, but has since been drafted, untagged or deleted,
    is stale and is dropped with a warning instead of failing the whole
    provision.

    A system-owned template that is not a catalog key was never real, so only
    custom (non-system) template rows are searched here; the catalog-key half
    of "known" is `offerable_eval_names()` itself, checked separately below.

    Uses ``EvalTemplate.all_objects`` rather than the ``no_workspace_objects``
    manager every other function in this module uses: this lookup must still
    see a soft-deleted row, and there is no manager that both skips the
    soft-delete filter and skips workspace-context filtering. That makes this
    query sensitive to a non-default workspace context, which would hide a
    tenant's own template stored with ``workspace=NULL``. Inert today, since
    the provisioning endpoint sets no workspace context — but this function
    must never be called from anything that runs under one.
    """
    if not names:
        return set()
    known = set(names) & offerable_eval_names()
    visible_scope = Q(organization=organization) | Q(organization__isnull=True)
    workspace_scope = Q(workspace=workspace) | Q(workspace__isnull=True)
    known |= set(
        EvalTemplate.all_objects.filter(visible_scope, workspace_scope, name__in=names)
        .exclude(owner=OwnerChoices.SYSTEM.value)
        # An organisation-less non-system row is not "this tenant's own" —
        # `_is_listed_or_owned` only ever admits a custom template when
        # `template.organization_id is not None`. Without this exclusion a
        # stray ownerless custom template would count as "known" for every
        # tenant.
        .exclude(organization__isnull=True)
        .values_list("name", flat=True)
    )
    return known


def eligible_selections(
    run_test: RunTest,
    chosen: list[str],
    modality: str,
    *,
    artifact_level: str | None = None,
) -> list[tuple[str, EvalTemplate, dict[str, str]]]:
    """The guest's chosen eval names this run can bind, each with its template and mapping.

    A pick that reads a recording is dropped with a warning when
    ``artifact_level`` keeps none; the briefing union above stays ungated so
    that drop is logged as what it is rather than as a stale name.

    Raises only on a name this tenant never could have been offered. A name
    that was offered at launch but has since gone stale — a template
    drafted, untagged or deleted between the briefing and this provision —
    is dropped with a warning instead, because the offer the provision gate
    checks against is necessarily recomputed, not the literal briefing that
    was sent (see `_tenant_known_names`).
    """
    wanted = [str(name).strip() for name in (chosen or []) if str(name).strip()]
    if not wanted or is_synthetic_modality(modality):
        return []
    seen: set[str] = set()
    ordered = [name for name in wanted if not (name in seen or seen.add(name))]

    # The briefing gates this path too. The gate is the union of both kinds,
    # because that is exactly what the sandbox was shown: a name it did not
    # receive is unknown and fails the provision, while a name it did
    # receive but this run cannot fill, or is tagged for the other kind, is
    # dropped with a warning below.
    briefed = briefed_eval_names(run_test.organization, run_test.workspace)
    offerable = offerable_eval_names()
    candidates_by_name: dict[str, list[EvalTemplate]] = {}
    for template in _visible_templates(
        run_test.organization, run_test.workspace
    ).filter(name__in=ordered):
        name = str(template.name or "")
        if name not in briefed:
            continue
        if not _is_listed_or_owned(template, run_test.organization, offerable):
            continue
        candidates_by_name.setdefault(name, []).append(template)
    # `_pick_winner` resolves a name shared by more than one visible template
    # to the same row `offered_templates` and `add_selected_eval` resolve it
    # to, rather than whichever row the queryset's default ordering happens
    # to return.
    found = {
        name: _pick_winner(candidates)
        for name, candidates in candidates_by_name.items()
    }
    # A name the current offer does not carry is not necessarily one that
    # was never offered: it may have been offered at launch and gone stale
    # since. Since the sent briefing cannot be read back (see
    # `_tenant_known_names`), staleness is judged against whether this
    # tenant could ever have recognised the name at all.
    not_currently_offered = [name for name in ordered if name not in found]
    stale = _tenant_known_names(
        run_test.organization, run_test.workspace, set(not_currently_offered)
    )
    missing = [name for name in not_currently_offered if name not in stale]
    if missing:
        raise UnknownEvalSelection(missing)
    for name in not_currently_offered:
        if name in stale:
            logger.warning(
                "harness_eval_selection_stale",
                run_test_id=str(run_test.id),
                template=name,
            )

    # A pick tagged for the other kind — e.g. `toxicity` on a voice run — or
    # one this run cannot fill — e.g. `audio_quality` on a text run — is
    # dropped with a warning and never bound. Both drops happen here, before
    # the `[:MOST_SELECTED_EVALS]` slice, so a dropped pick never takes one
    # of the eight binding places.
    survivors: list[tuple[str, EvalTemplate, dict[str, str]]] = []
    for name in ordered:
        template = found.get(name)
        if template is None:
            # Dropped above, as stale; `harness_eval_selection_stale` already
            # logged it and `missing` (raised above) would have caught it
            # otherwise, so there is nothing further to do for this name.
            continue
        if not _has_relevant_tag(template, modality):
            logger.warning(
                "harness_eval_selection_wrong_kind",
                run_test_id=str(run_test.id),
                template=name,
                modality=modality,
            )
            continue
        mapping = resolve_eval_mapping(template, modality)
        if mapping is None:
            logger.warning(
                "harness_eval_selection_unmappable",
                run_test_id=str(run_test.id),
                template=name,
                required_keys=_required_keys(template),
                modality=modality,
            )
            continue
        if not recordings_kept(artifact_level) and reads_recording(mapping):
            logger.warning(
                "harness_eval_selection_needs_recording",
                run_test_id=str(run_test.id),
                template=name,
                artifact_level=artifact_level,
            )
            continue
        survivors.append((name, template, mapping))
    return survivors


def create_selected_eval_configs(
    run_test: RunTest,
    chosen: list[str],
    modality: str,
    *,
    artifact_level: str | None = None,
) -> list[SimulateEvalConfig]:
    """Bind the guest's chosen eval names to this run, at most ``MOST_SELECTED_EVALS``."""
    if is_synthetic_modality(modality):
        return []
    survivors = eligible_selections(
        run_test, chosen, modality, artifact_level=artifact_level
    )
    kept = survivors[:MOST_SELECTED_EVALS]
    dropped = survivors[MOST_SELECTED_EVALS:]
    if dropped:
        logger.warning(
            "harness_eval_selection_capped",
            run_test_id=str(run_test.id),
            kept=MOST_SELECTED_EVALS,
            dropped=[name for name, _template, _mapping in dropped],
        )
    return [
        bind_eval_config(run_test, template, mapping)
        for _name, template, mapping in kept
    ]


def selected_eval_configs(
    run_test: RunTest, *, mapping_only: bool = False
) -> list[SimulateEvalConfig]:
    """The evals bound to this run right now, oldest binding first.

    ``mapping_only`` narrows it to the rows a person or the sandbox chose. A
    row with an empty mapping is one ingestion made for one of the harness's
    own result columns: it is bound to the run, but it is not a selected eval,
    it is not listed in the detail, and it does not count toward the cap of 8.
    """
    configs = list(
        SimulateEvalConfig.objects.filter(run_test=run_test, deleted=False)
        .select_related("eval_template")
        .order_by("created_at")
    )
    if not mapping_only:
        return configs
    from simulate.services.eval_config_edit import has_own_mapping, is_harness_managed

    return [
        config
        for config in configs
        if not is_harness_managed(config) and has_own_mapping(config)
    ]


def bound_eval_names(run_test: RunTest) -> set[str]:
    """Every name already bound to this run, under both names a row can carry.

    A row ingestion creates for one of the harness's own result columns is
    named after that result column, which is not always the template's name —
    the runner can name the template explicitly through `platform_template`.
    Matching on only one of the two would offer such an eval a second time
    under a second id.
    """
    names: set[str] = set()
    for config in selected_eval_configs(run_test):
        names.add(str(config.name or ""))
        names.add(str(getattr(config.eval_template, "name", "") or ""))
    names.discard("")
    return names


def addable_evals(
    run_test: RunTest, modality: str, *, artifact_level: str | None = None
) -> list[dict[str, Any]]:
    """The catalogue a person may still add to this run.

    The same offer the sandbox was given, minus **every** eval already bound —
    including the empty-mapping rows ingestion creates — so an eval the harness
    already reports natively is never offered a second time under a second id,
    and no row the picker shows can be refused as a duplicate.
    """
    bound = bound_eval_names(run_test)
    return [
        entry
        for entry in offered_evals(
            run_test.organization,
            run_test.workspace,
            modality,
            artifact_level=artifact_level,
        )
        if str(entry["name"]) not in bound
    ]


def add_selected_eval(
    run_test: RunTest,
    name: str,
    modality: str,
    *,
    artifact_level: str | None = None,
) -> SimulateEvalConfig:
    """Bind one more eval to a run, refusing with the reason it cannot be bound.

    The gates are the offer rule's own: the name fits the 255-character column
    a bound row stores it in, listed in the catalog or owned by this
    organisation, tagged for this kind of agent, not a draft, and a source for
    every key the template requires. Adding by hand may not reach an eval the
    authored selection could not.

    The name-length gate is this function's own rather than borrowed from
    `HarnessEnvironmentAddEvaluationSerializer.name`'s `max_length=255`: that
    serializer happens to cap the HTTP body at the same number today, but this
    function is called directly by nothing that guarantees that.

    A name is resolved to exactly one template through
    `_resolve_named_template`, the same helper `create_selected_eval_configs`
    resolves a shared name through, rather than a plain
    `.filter(name=wanted).first()` that would depend on the queryset's
    default ordering.

    The 255-character gate raises its own reason rather than falling through
    to the generic "not an eval this environment can be graded by" refusal
    below, which also covers "another tenant's" and "wrong tag" — a direct
    service caller cannot tell a length problem from an eligibility one
    without a distinct reason.
    """
    wanted = str(name or "").strip()
    if wanted and len(wanted) > _MOST_NAME_CHARACTERS:
        raise EvalSelectionRefused(wanted, "name is longer than 255 characters")
    template = (
        _resolve_named_template(
            run_test.organization, run_test.workspace, wanted, offerable_eval_names()
        )
        if wanted
        else None
    )
    # `_resolve_named_template` already applies the listed-or-owned gate, so
    # there is nothing left to re-check here but the tag.
    if template is None or not _has_relevant_tag(template, modality):
        raise EvalSelectionRefused(
            wanted, "not an eval this environment can be graded by"
        )
    mapping = resolve_eval_mapping(template, modality)
    if mapping is None:
        needed = ", ".join(_required_keys(template)) or "inputs"
        raise EvalSelectionRefused(
            wanted, f"needs {needed}, which a {modality} run does not produce"
        )
    require_recording_if_mapped(wanted, mapping, artifact_level)
    # The cap is read and then written, so two clicks arriving together would
    # both see room and both bind. The run row is the thing they contend for,
    # so it is the thing to hold.
    with transaction.atomic():
        type(run_test).objects.select_for_update(of=("self",)).filter(
            pk=run_test.pk
        ).first()
        current = selected_eval_configs(run_test)
        for config in current:
            if wanted in {
                str(config.name or ""),
                str(getattr(config.eval_template, "name", "") or ""),
            }:
                # Idempotent rather than an error: a second click on one row
                # should leave the environment listing the eval once, not
                # report a failure. The template name is matched too, for
                # the same reason `available` subtracts on both.
                return config
        from simulate.services.eval_config_edit import (
            has_own_mapping,
            is_harness_managed,
        )

        if (
            len(
                [
                    config
                    for config in current
                    if not is_harness_managed(config) and has_own_mapping(config)
                ]
            )
            >= MOST_SELECTED_EVALS
        ):
            raise EvalSelectionFull(
                wanted,
                f"an environment runs at most {MOST_SELECTED_EVALS} evals; "
                "remove one before adding another",
            )
        return bind_eval_config(run_test, template, mapping)


def runnable_eval_configs(run_test_id) -> QuerySet[SimulateEvalConfig]:
    """Configs the evaluator can run, so the platform bills: user-owned configs
    with an explicit input mapping (excludes harness-managed columns and
    unmapped configs)."""
    return SimulateEvalConfig.objects.filter(
        run_test_id=run_test_id, deleted=False, harness_managed=False
    ).exclude(Q(mapping__isnull=True) | Q(mapping={}))


def runnable_eval_config_ids(run_test_id) -> list[str]:
    """Ids of ``runnable_eval_configs``."""
    return [
        str(config_id)
        for config_id in runnable_eval_configs(run_test_id).values_list("id", flat=True)
    ]


def live_eval_config_ids(run_test_id) -> list[str]:
    """Every config still on the run test, with a mapping of its own or not.

    The scoring clock counts a placeholder or a dispatch stamp for any of
    them: a config with no mapping can still be graded again on a finished
    run, and its lost job must time out like any other.
    """
    return [
        str(config_id)
        for config_id in SimulateEvalConfig.objects.filter(
            run_test_id=run_test_id, deleted=False
        ).values_list("id", flat=True)
    ]


def _tool_evaluation_on(run_test_id) -> bool:
    """Whether ``run_test_id``'s tool-call judge switch is on.

    Callers OR this in with their own catalogue-eval check so the switch
    alone can still trigger dispatch when zero evals are selected.

    Read through the manager that does not scope by workspace. Every caller
    is on an ingestion path, where the thread carries whatever workspace it
    was last left with -- often none at all -- while the environment detail
    reads the same column straight off the run test it already holds. The
    default manager would therefore let the detail report the switch on while
    this read reports it off, and the run would quietly skip the judge the
    user just turned on. Soft-deleted rows stay excluded either way.
    """
    if not run_test_id:
        return False
    return bool(
        RunTest.no_workspace_objects.filter(id=run_test_id)
        .values_list("enable_tool_evaluation", flat=True)
        .first()
    )
