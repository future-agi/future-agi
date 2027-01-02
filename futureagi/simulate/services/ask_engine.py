"""The engine step of an ask: one grading for each call and question.

A person who has seen the check before launch (``ask_selection``) launches the
ask. The launch:
- reuses an identical saved eval template for each typed question, or saves one
  the way Instant Eval saves one (its tag, its model, its shape), so they appear
  in the organisation's eval library as Instant Eval's do;
- writes the ask and one pending result row per call and question;
- queues one job.

The job grades each row once, through the shared evaluator's entry
(``run_eval_func``), which checks usage, writes its own log row and bills. At
most ``MAX_GRADING_AT_ONCE_PER_ORG`` gradings run at once for one organisation.

Rules:
- It writes only its result rows: nothing on the call or the run, and it queues
  no summary.
- Every input is named in the criteria as sent, so the evaluator passes each
  value whole. An input the model would not get whole is ``unmeasured``
  (``too_large``) and never sent.
- At most once: a task claims its row, committed, before it calls the
  evaluator. A second delivery finds it claimed and does nothing. A row whose
  worker died becomes ``infrastructure_error`` and is not run again.
- Errors are never fails: the evaluator failing is ``grading_error``, the queue
  refusing is ``infrastructure_error``, and a denial or credits running out
  stops the ask, its gradings not yet run ``cancelled``.
- A person's stop (``stop_ask``) cancels the rows nobody claimed; claimed rows
  land. The ask keeps its first stop cause: ``person`` reads Stopped, any other
  (credits, a denial, the queue, the job's time or the job's end) Interrupted.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import threading
import time
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

import structlog
from django.db import DatabaseError, connection, transaction
from django.db.models import Case, Count, Q, Value, When
from django.utils import timezone

from evaluations.engine.refusals import input_too_large_refusal
from model_hub.views.utils.evals import build_eval_instance, run_eval_func
from simulate.ee_boundary import (
    agent_criteria_read_context,
    agent_judge_is_v2,
    agent_message_too_large,
    decision_input_too_large,
    is_usage_limit,
)
from simulate.models import CallExecution, SimulateAsk, SimulateEvalResult
from simulate.services.ask_selection import (
    AI_PROVIDERS_SETTINGS_PATH,
    MAX_GRADINGS,
    TYPED_GRADING_DEADLINE_SECONDS,
    FrozenSelection,
    LaunchRefused,
    Question,
    check_before_launch,
    grading_deadline_seconds,
    launch_gate,
    refuse_without_agent_evaluator,
)
from simulate.services.call_evidence import (
    READER_VERSION,
    CallDeleted,
    CallNotInWorkspace,
    Kind,
    State,
    kind_for_key,
    read_call_evidence,
    storable_note,
)
from simulate.services.harness_agent_versions import advisory_xact_lock
from tfc.ee_gates import describe_jev_error
from tfc.temporal.drop_in import temporal_activity
from tfc.utils.evaluation_denials import EvaluationDenied, EvaluationRateLimited

logger = structlog.get_logger(__name__)

# Instant Eval's own model and tag (frontend InstantEval/instantEvalPayloads.js:
# INSTANT_EVAL_MODEL, INSTANT_EVAL_TAG). A typed question is saved as it saves one.
TYPED_QUESTION_MODEL = "jev-latest"
TEMPLATE_TAG = "instant-eval"
# Bound on candidate templates examined per typed question when looking for an
# identical saved template (oldest first within the same org, workspace, tag,
# eval type, model and criteria). Past this cap, launch saves a new template so
# reuse never scans unbounded rows.
MAX_REUSE_CANDIDATES = 50
# Instant Eval's limits on a question (the same file), with categories held to 8
# on the run page.
MAX_QUESTION_LENGTH = 2000
MAX_CATEGORIES = 8
MAX_LABEL_LENGTH = 200
MAX_DEFINITION_LENGTH = 2000
YES_NO_LABELS = ("Yes", "No")
TEMPLATE_MARKS = ("{{", "}}", "{%", "%}", "{#", "#}")
# Gradings at once for one organisation (a guessed limit), so an ask cannot
# crowd that organisation's own Instant Eval runs or use up its key's limits.
MAX_GRADING_AT_ONCE_PER_ORG = 4
# Threads one ask's job grades with. It never exceeds the limit above.
GRADING_THREADS = MAX_GRADING_AT_ONCE_PER_ORG
# Asks one organisation can have running at once (a guessed limit). A launch past
# it is refused: the organisation's asks share its grading places, and each running
# ask's job takes a place on the shared queue.
MAX_RUNNING_ASKS_PER_ORG = 3
# The job's time is worked out from a typed question's grading deadline. A question
# with a longer deadline (a configured eval) does not stretch it: ``ask_selection``
# refuses an ask whose gradings, each at its own question's deadline, would not fit.
GRADING_DEADLINE_SECONDS = TYPED_GRADING_DEADLINE_SECONDS
# Kept back at the end of the job to close what it leaves and settle the ask.
JOB_CLOSE_SECONDS = 300
# The job's time limit, worked out from the limits: one ask alone, in one delivery,
# grades MAX_GRADINGS rows in waves of MAX_GRADING_AT_ONCE_PER_ORG, each wave within
# one deadline, then closes. Today: ceil(1,000 / 4) = 250 waves x 90 s = 22,500 s,
# plus 300 s = 22,800 s (6 h 20 min). It is not a promise: a second ask of the
# organisation shares the places, and the job can be delivered again (max_retries
# below) while the settle counts from the job's first start. Both end Interrupted,
# with the answers so far.
RUN_TIME_LIMIT_SECONDS = (
    math.ceil(MAX_GRADINGS / MAX_GRADING_AT_ONCE_PER_ORG) * GRADING_DEADLINE_SECONDS
    + JOB_CLOSE_SECONDS
)
# A claimed row with no answer after this is taken to have lost its worker (a
# guess, far above one grading's deadline).
GRADING_GIVE_UP = timedelta(minutes=30)
# How long a job whose organisation is at its limit waits before it is queued
# again. It gives its place on the queue back meanwhile, instead of waiting in it.
BUSY_WAIT_SECONDS = 15
# Kept on the ask (beside what the check showed: it has no column for them), so a
# job queued again is queued as at launch, with the ask's id only: the job's
# deadline in wall-clock seconds, set at its first start, and the wait before it is
# queued again next.
JOB_DEADLINE_KEY = "job_deadline_at"
BUSY_WAIT_KEY = "busy_wait_seconds"
# The id of the one delivery that may run the job next, kept before it is queued
# again: a retry of an earlier delivery finds another id and does nothing, so the
# job never runs twice side by side. A job queued without one runs as it is.
NEXT_RUN_KEY = "next_run_task_id"
# The wait doubles while the organisation stays at its limit, up to this.
MAX_BUSY_WAIT_SECONDS = 30
# After this long since the job first started, no delivery of it can still be
# grading: the job's time limit, then the give-up time for its last claims. Today
# 22,800 s + 1,800 s = 24,600 s (6 h 50 min). Until the job starts it counts from
# the launch. The later settle is queued this plus the margin after the launch, and
# again after the start when the job started later than the margin.
SETTLE_AFTER = timedelta(seconds=RUN_TIME_LIMIT_SECONDS) + GRADING_GIVE_UP
SETTLE_MARGIN = timedelta(minutes=5)
# Where the ask keeps when its job first started, so the settle counts a queued
# job's time from its start. The ask has no column for it; it is kept beside what
# the check showed.
JOB_STARTED_KEY = "job_started_at"
# The source the evaluator's log row and usage name.
EVAL_SOURCE = "simulate_ask"
ROW_ID_KEY = "simulate_ask_result_id"

# How a kind is named above its value in a typed question's criteria.
KIND_LABELS = {
    Kind.TRANSCRIPT: "Transcript",
    Kind.AGENT_INSTRUCTIONS: "Agent instructions",
    Kind.SCENARIO: "Scenario",
    Kind.TOOL_CALLS: "Tool calls",
    Kind.WORLD_CHANGES: "World changes",
    Kind.WORLD_STATE_END: "World state at the end",
    Kind.WORLD_STATE_START: "World state at the start",
    Kind.CHECK_RESULTS: "Check results",
    Kind.AUDIO: "Audio",
    Kind.AGENT_TRACES: "Agent traces",
}

RESULT = SimulateEvalResult.State
COUNTED_STATES = (
    RESULT.ANSWERED,
    RESULT.UNMEASURED,
    RESULT.NOT_APPLICABLE,
    RESULT.GRADING_ERROR,
    RESULT.INFRASTRUCTURE_ERROR,
    RESULT.CANCELLED,
)


class AnswerType(StrEnum):
    YES_NO = "yes_no"
    CATEGORY = "category"


# --- the definition ---------------------------------------------------------------


@dataclass(frozen=True)
class Definition:
    """What one question asks: the criteria as sent, the model, the answer's shape
    and the inputs, each a key and the kind it reads. ``ask_selection`` takes it as
    a question (its ``name``, ``kinds`` and ``decision_model``)."""

    key: str
    name: str
    criteria: str
    model: str | None
    answer_type: AnswerType
    labels: tuple[str, ...]
    inputs: tuple[tuple[str, Kind], ...]
    descriptions: Mapping[str, str] = field(default_factory=dict)
    # A configured eval: the template it runs on, and its own criteria before any
    # block was added. A typed question has neither; its template is reused or
    # saved at launch.
    eval_template_id: str | None = None
    own_criteria: str | None = None
    # The run's modality a configured eval's keys were read for, so the launch can
    # offer it again on what the library holds then.
    modality: str | None = None
    # Run eval config binding inputs and applied summary settings (None when chosen by name).
    eval_config_id: str | None = None
    run_test_id: str | None = None
    config_model: str | None = None
    runtime_config: Mapping[str, Any] = field(default_factory=dict)
    kb_id: str | None = None
    kb_arg: str | None = None
    applied_settings: Mapping[str, Any] | None = None
    # Template and current-version inputs pinned at check/launch for the launch gate.
    template_model: str | None = None
    template_digest: str | None = None
    template_version: int | None = None
    version_model: str | None = None

    @property
    def kinds(self) -> tuple[Kind, ...]:
        return tuple(dict.fromkeys(kind for _, kind in self.inputs))

    @property
    def decision_model(self) -> str:
        return self.model or ""

    @property
    def priced_by_use(self) -> bool:
        # A configured eval runs on a platform model, billed on what it uses.
        return self.eval_template_id is not None

    @property
    def configured(self) -> bool:
        """A configured eval, not a typed question (the launch reuses or saves a
        template for a typed one, so a stored question's template id does not tell
        them apart)."""
        return self.eval_template_id is not None

    def as_question(self) -> Question:
        return Question(
            self.name, self.kinds, self.model or "", priced_by_use=self.priced_by_use
        )

    def launch_inputs(self) -> dict[str, Any]:
        """Inputs compared between check and launch: equal inputs give the same model."""
        return {
            "key": self.key,
            "name": self.name,
            "criteria": self.criteria,
            "own_criteria": (
                self.criteria if self.own_criteria is None else self.own_criteria
            ),
            "answer_type": self.answer_type.value,
            "labels": list(self.labels),
            "descriptions": dict(self.descriptions),
            "inputs": [[key, kind.value] for key, kind in self.inputs],
            "modality": self.modality,
            "eval_template_id": self.eval_template_id,
            "eval_config_id": self.eval_config_id,
            "config_model": self.config_model,
            "runtime_config": copy.deepcopy(dict(self.runtime_config)),
            "kb_id": self.kb_id,
            "kb_arg": self.kb_arg,
            "template_model": self.template_model,
            "template_digest": self.template_digest,
            "template_version": self.template_version,
            "version_model": self.version_model,
        }

    def launch_fingerprint(self) -> str:
        """Digest of ``launch_inputs`` returned at check and verified at launch."""
        encoded = json.dumps(
            self.launch_inputs(), sort_keys=True, separators=(",", ":")
        )
        return hashlib.sha256(encoded.encode()).hexdigest()

    def as_json(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "key": self.key,
            "name": self.name,
            "criteria": self.criteria,
            "model": self.model,
            "answer_type": self.answer_type.value,
            "labels": list(self.labels),
            "descriptions": dict(self.descriptions),
            "inputs": [[key, kind.value] for key, kind in self.inputs],
            "eval_template_id": self.eval_template_id,
            "own_criteria": (
                self.criteria if self.own_criteria is None else self.own_criteria
            ),
            "modality": self.modality,
            "configured": self.configured,
        }
        if self.configured:
            data["eval_config_id"] = self.eval_config_id
            data["template_model"] = self.template_model
            data["applied_settings"] = (
                None
                if self.applied_settings is None
                else copy.deepcopy(dict(self.applied_settings))
            )
            if self.eval_config_id is not None:
                data["config_model"] = self.config_model
                data["runtime_config"] = copy.deepcopy(dict(self.runtime_config))
                data["kb_id"] = self.kb_id
                data["kb_arg"] = self.kb_arg
                data["version_model"] = self.version_model
        return data


def typed_question(
    key: str,
    question: str,
    *,
    kinds: Sequence[Kind],
    answer_type: AnswerType | str = AnswerType.YES_NO,
    labels: Sequence[str] = (),
    descriptions: Mapping[str, str] | None = None,
) -> Definition:
    """A question a person typed, read the way Instant Eval reads one: Yes/No or
    categories, on its model, with each kind named in the criteria."""
    text = (question or "").strip()
    if not text or len(text) > MAX_QUESTION_LENGTH:
        raise LaunchRefused(
            "question_invalid",
            f"Write the question in 1 to {MAX_QUESTION_LENGTH} characters.",
        )
    if any(mark in text for mark in TEMPLATE_MARKS):
        # The question is the start of the template's instructions, so its own
        # braces would be read as variables or template code.
        raise LaunchRefused(
            "question_invalid",
            "A question can't contain {{ }}, {% %} or {# #}.",
        )
    answer_type = AnswerType(answer_type)
    if answer_type == AnswerType.YES_NO:
        labels = YES_NO_LABELS
    else:
        labels = _clean_labels(labels)
        if not 2 <= len(labels) <= MAX_CATEGORIES:
            raise LaunchRefused(
                "question_invalid", f"Use 2 to {MAX_CATEGORIES} categories."
            )
        if any(
            label.startswith("__") or len(label) > MAX_LABEL_LENGTH for label in labels
        ):
            raise LaunchRefused(
                "question_invalid",
                "Category names can't start with two underscores, and each is "
                f"at most {MAX_LABEL_LENGTH} characters.",
            )
    descriptions = {
        label: str(descriptions[label]).strip()[:MAX_DEFINITION_LENGTH]
        for label in labels
        if descriptions and str(descriptions.get(label) or "").strip()
    }
    kinds = tuple(dict.fromkeys(Kind(kind) for kind in kinds))
    if not kinds:
        raise LaunchRefused("question_invalid", "A question reads at least one kind.")
    if Kind.AUDIO in kinds:
        # The decision model takes text and JSON only (ee/jev, mapping and
        # evaluator), so a question that reads audio is refused, not sent.
        raise LaunchRefused(
            "audio_unsupported",
            "A question on the decision model can't read the call's audio.",
        )
    sections = "\n\n".join(
        f"{KIND_LABELS[kind]}:\n{{{{{kind.value}}}}}" for kind in kinds
    )
    return Definition(
        key=key,
        name=text,
        criteria=f"{text}\n\n{sections}",
        model=TYPED_QUESTION_MODEL,
        answer_type=answer_type,
        labels=tuple(labels),
        inputs=tuple((kind.value, kind) for kind in kinds),
        descriptions=descriptions,
    )


# --- a configured eval ----------------------------------------------------------------

AGENT_EVALUATOR = "AgentEvaluator"
# Stands for "not read yet": None is a template that has no current version.
_READ_VERSION: Any = object()
# The head of the one block added after a configured eval's own criteria, naming each
# input they don't name, so the evaluator passes it whole.
CONFIGURED_BLOCK_HEAD = "The inputs to judge, each given in full:"
_NOT_OFFERED = "This eval can't be asked over saved calls yet."


# What an input of a configured eval may read: every kind the step can send, which is
# every kind but the recording (it sends text only). The same rule a typed question
# has, kept here once for the mapping's one validator.
SENDABLE_KINDS: tuple[Kind, ...] = tuple(kind for kind in Kind if kind != Kind.AUDIO)


def _required_keys(template) -> list[str]:
    """The eval's own inputs, sorted: a save in the library rebuilds required_keys
    from a set, so the same keys can come back in another order, and that is the
    same question."""
    keys = (template.config or {}).get("required_keys")
    return sorted(str(k) for k in keys) if isinstance(keys, list) else []


def suggested_kind(key: str, modality: str) -> Kind | None:
    """The kind an eval's key starts on, on a run of this modality: the one table's
    answer, never the recording (the step sends text only). None where no kind is a
    sure suggestion, and the person chooses what the key reads."""
    kind = kind_for_key(key, modality)
    return None if kind is None or kind == Kind.AUDIO else kind


def proposed_mapping(template, modality: str) -> dict[str, Kind]:
    """The mapping the check proposes: each of the eval's own keys read as the kind
    the one table gives it on a run of this modality. A key no kind fills, or that
    only the recording fills, is left out: the person chooses what it reads."""
    proposed: dict[str, Kind] = {}
    for key in _required_keys(template):
        kind = suggested_kind(key, modality)
        if kind is not None:
            proposed[key] = kind
    return proposed


def validate_mapping(
    keys: Sequence[str], mapping: Mapping[str, Any]
) -> tuple[tuple[str, Kind], ...]:
    """The inputs a mapping gives an eval whose own inputs are ``keys``: one kind for
    each, in the eval's own order. The one validator, used by the check and by the
    launch. The mapping's keys are exactly the eval's own: an unknown key and a
    missing key are each refused with a code of their own, and each value must be a
    kind the step can send. Only the eval's own keys are ever returned, so nothing a
    request names reaches the criteria."""
    own = set(keys)
    if unknown := sum(1 for sent in mapping if sent not in own):
        raise LaunchRefused(
            "mapping_unknown_key",
            "The mapping names an input this eval does not have.",
            unknown=unknown,
        )
    if missing := [key for key in keys if key not in mapping]:
        raise LaunchRefused(
            "mapping_missing_key",
            f"Choose what each input reads. Missing: {', '.join(missing)}.",
            missing=len(missing),
        )
    read: list[tuple[str, Kind]] = []
    for key in keys:
        value = mapping[key]
        kind = _sendable_kind(value)
        if kind is None:
            raise LaunchRefused(
                "mapping_kind_invalid",
                f"An input can read one of: {', '.join(k.value for k in SENDABLE_KINDS)}.",
                input=key,
            )
        read.append((key, kind))
    return tuple(read)


def _sendable_kind(value: Any) -> Kind | None:
    if not isinstance(value, str):
        return None
    try:
        kind = Kind(value)
    except ValueError:
        return None
    return kind if kind in SENDABLE_KINDS else None


# Every runtime setting the agent evaluator reads (evaluations.engine.instance._RUNTIME_ALLOWED_KEYS["AgentEvaluator"]),
# plus the three binding-level inputs (eval_config.model, top-level config["model"], eval_config.kb_id).
CARRIED_RUN_CONFIG_KEYS: tuple[str, ...] = (
    "model",
    "agent_mode",
    "check_internet",
    "tools",
    "knowledge_base_id",
    "knowledge_bases",
    "summary",
    "model_params",
    "reasoning_effort",
)
# Carried keys where an explicit None in run_config is meaningful (e.g.
# reasoning_effort: None selects Auto and clears a template-level effort).
CARRIED_NULLABLE_RUN_CONFIG_KEYS: frozenset[str] = frozenset({"reasoning_effort"})
REFUSED_DIFF_RUN_CONFIG_CODES: Mapping[str, str] = {
    "output_type": "eval_setting_output_type_unsupported",
    "choices": "eval_setting_choices_unsupported",
    "choice_scores": "eval_setting_choice_scores_unsupported",
    "multi_choice": "eval_setting_multi_choice_unsupported",
    "reverse_output": "eval_setting_reverse_output_unsupported",
    "pass_threshold": "eval_setting_pass_threshold_unsupported",
}
REFUSED_ENABLED_RUN_CONFIG_CODES: Mapping[str, str] = {
    "data_injection": "eval_setting_data_injection_unsupported",
}
# Nested config["config"] keys: AgentEvaluator only falls back to template.config
# for rule_prompt and template_format, never for system_prompt or messages.
REFUSED_PRESENT_NESTED_CONFIG_CODES: Mapping[str, str] = {
    "system_prompt": "eval_setting_system_prompt_unsupported",
    "messages": "eval_setting_messages_unsupported",
}
REFUSED_DIFF_NESTED_CONFIG_CODES: Mapping[str, str] = {
    "rule_prompt": "eval_setting_rule_prompt_unsupported",
    "template_format": "eval_setting_template_format_unsupported",
}
# Nested config["config"] keys unconditionally overwritten by prepare_eval_config
# for AgentEvaluator, or never carried by an ask (mapping and examples).
ENGINE_OVERWRITTEN_NESTED_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "model",
        "output_type",
        "choices",
        "choice_scores",
        "pass_threshold",
        "reverse_output",
        "check_internet",
        "knowledge_base_id",
        "agent_mode",
        "tools",
        "knowledge_bases",
        "data_injection",
        "summary",
        "multi_choice",
        "organization_id",
        "workspace_id",
    }
)
NEVER_CARRIED_NESTED_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "mapping",
        "few_shot_examples",
        "ground_truth_examples",
        "ground_truth_few_shot",
    }
)
# Legacy evaluator-written keys ignored by AgentEvaluator during grading.
LEGACY_IGNORED_NESTED_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "custom_eval",
        "required_keys",
        "param_modalities",
        "provider",
        "api_key",
        "model_type",
    }
)
REFUSAL_NESTED_CONFIG_UNSUPPORTED = "eval_setting_nested_config_unsupported"
CARRIED_CONFIG_INPUTS: tuple[str, ...] = (
    "eval_config.model",
    "config.model",
    "eval_config.kb_id",
)
AGENT_SETTING_PLACEMENTS: Mapping[str, tuple[str, str]] = {
    "model": ("carried", "Passed in run_config to match the run."),
    "agent_mode": ("carried", "Passed in run_config to match the run."),
    "check_internet": ("carried", "Passed in run_config to match the run."),
    "tools": ("carried", "Passed in run_config to match the run."),
    "knowledge_base_id": ("carried", "Passed in run_config to match the run."),
    "knowledge_bases": ("carried", "Passed in run_config to match the run."),
    "summary": ("carried", "Passed in run_config to match the run."),
    "model_params": ("carried", "Passed in run_config to match the run."),
    "reasoning_effort": ("carried", "Passed in run_config to match the run."),
    "output_type": (
        "refused_when_different",
        "Ask answers use the template's labels and scores.",
    ),
    "choices": (
        "refused_when_different",
        "Ask answers use the template's labels and scores.",
    ),
    "choice_scores": (
        "refused_when_different",
        "Ask answers use the template's labels and scores.",
    ),
    "multi_choice": (
        "refused_when_different",
        "Ask answers use single-choice labels from the template.",
    ),
    "reverse_output": (
        "refused_when_different",
        "Ask answers use the template's scoring direction.",
    ),
    "pass_threshold": (
        "refused_when_different",
        "Ask answers use the template's pass threshold.",
    ),
    "data_injection": (
        "refused_when_enabled",
        "An ask sends only its mapped inputs; binding call_context is not carried "
        "(like examples), while row, span, trace, and session injection are refused.",
    ),
}

REFUSAL_UNKNOWN_DECISION_MODEL = "eval_unknown_decision_model"
REFUSAL_ENTITLEMENT_DENIED = "eval_entitlement_denied"
REFUSAL_MAPPING_ERROR = "eval_mapping_error"
REFUSAL_MISSING_KEY = "eval_missing_key"
REFUSAL_DECISION_MODEL_UNSUPPORTED = "eval_decision_model_unsupported"
REFUSAL_EVAL_BUILD_FAILED = "eval_build_failed"


def scoped_eval_config(config_id: Any, *, run_test_id: Any):
    """The run's own eval config, belonging to this run test and not deleted."""
    from simulate.models.eval_config import SimulateEvalConfig

    if config_id is None or run_test_id is None:
        return None
    return (
        SimulateEvalConfig.objects.select_related("kb_id")
        .filter(id=config_id, run_test_id=run_test_id, deleted=False)
        .first()
    )


def _template_output_type(template) -> Any:
    raw_output = (template.config or {}).get("output")
    if template.choice_scores and raw_output != "Pass/Fail":
        return "choices"
    return raw_output


def _template_choices(template) -> list[Any]:
    return list(
        template.choices
        or (list(template.choice_scores.keys()) if template.choice_scores else [])
    )


def _data_injection_enabled(value: Any) -> bool:
    if not value:
        return False
    if not isinstance(value, Mapping):
        return True
    from common.utils.data_injection import normalize

    # Hosted run bindings default call_context on; an ask sends only its mapped
    # inputs (like with_examples=False), while templates reading {{call.*}} or
    # enabling data_injection are already refused by agent_criteria_read_context.
    return any(
        on
        for flag, on in normalize(value).items()
        if flag not in ("variables_only", "call_context")
    )


def _extract_eval_config_settings(
    template, eval_config
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate named settings on a run's SimulateEvalConfig and extract carried inputs.

    Returns ``(runtime_config, applied_carried)`` where ``runtime_config`` holds only the
    named carried ``run_config`` keys plus top-level ``model`` when set (never a copy of
    whole ``eval_config.config``).
    """
    raw_config: Mapping[str, Any] = (
        eval_config.config if isinstance(eval_config.config, Mapping) else {}
    )
    maybe_run_config = raw_config.get("run_config")
    raw_run_config: Mapping[str, Any] = (
        maybe_run_config if isinstance(maybe_run_config, Mapping) else {}
    )

    if raw_run_config.get("output_type") is not None and raw_run_config[
        "output_type"
    ] != _template_output_type(template):
        raise LaunchRefused(
            REFUSED_DIFF_RUN_CONFIG_CODES["output_type"],
            "This run's evaluation changes output_type from the template, which an ask can't carry.",
        )

    if raw_run_config.get("choices") is not None:
        override_choices = raw_run_config["choices"]
        if not isinstance(
            override_choices, list
        ) or override_choices != _template_choices(template):
            raise LaunchRefused(
                REFUSED_DIFF_RUN_CONFIG_CODES["choices"],
                "This run's evaluation changes choices from the template, which an ask can't carry.",
            )

    if (
        raw_run_config.get("choice_scores") is not None
        and raw_run_config["choice_scores"] != template.choice_scores
    ):
        raise LaunchRefused(
            REFUSED_DIFF_RUN_CONFIG_CODES["choice_scores"],
            "This run's evaluation changes choice_scores from the template, which an ask can't carry.",
        )

    if raw_run_config.get("multi_choice") is not None and bool(
        raw_run_config["multi_choice"]
    ) != bool(getattr(template, "multi_choice", False)):
        raise LaunchRefused(
            REFUSED_DIFF_RUN_CONFIG_CODES["multi_choice"],
            "This run's evaluation changes multi_choice from the template, which an ask can't carry.",
        )

    if raw_run_config.get("reverse_output") is not None and bool(
        raw_run_config["reverse_output"]
    ) != bool((template.config or {}).get("reverse_output", False)):
        raise LaunchRefused(
            REFUSED_DIFF_RUN_CONFIG_CODES["reverse_output"],
            "This run's evaluation changes reverse_output from the template, which an ask can't carry.",
        )

    raw_pass_threshold = raw_run_config.get("pass_threshold")
    if raw_pass_threshold is None:
        raw_pass_threshold = raw_config.get("pass_threshold")
    if raw_pass_threshold is not None:
        template_threshold = (
            float(template.pass_threshold)
            if template.pass_threshold is not None
            else 0.5
        )
        try:
            differs = float(raw_pass_threshold) != template_threshold
        except (TypeError, ValueError):
            differs = True
        if differs:
            raise LaunchRefused(
                REFUSED_DIFF_RUN_CONFIG_CODES["pass_threshold"],
                "This run's evaluation changes pass_threshold from the template, which an ask can't carry.",
            )

    di_cfg = (
        raw_run_config.get("data_injection") or raw_config.get("data_injection") or {}
    )
    if _data_injection_enabled(di_cfg):
        raise LaunchRefused(
            REFUSED_ENABLED_RUN_CONFIG_CODES["data_injection"],
            "This run's evaluation enables data injection, which an ask can't supply.",
        )

    maybe_nested = raw_config.get("config")
    raw_nested: Mapping[str, Any] = (
        maybe_nested if isinstance(maybe_nested, Mapping) else {}
    )
    for nested_key, refusal_code in REFUSED_PRESENT_NESTED_CONFIG_CODES.items():
        if nested_key in raw_nested:
            raise LaunchRefused(
                refusal_code,
                f"This run's evaluation sets {nested_key}, which an ask can't carry.",
            )
    template_config = template.config or {}
    for nested_key, refusal_code in REFUSED_DIFF_NESTED_CONFIG_CODES.items():
        if nested_key not in raw_nested:
            continue
        template_val = (
            template_config.get("template_format", "mustache")
            if nested_key == "template_format"
            else template_config.get(nested_key)
        )
        if raw_nested[nested_key] != template_val:
            raise LaunchRefused(
                refusal_code,
                f"This run's evaluation changes {nested_key} from the template, which an ask can't carry.",
            )
    for nested_key in raw_nested:
        if (
            nested_key not in REFUSED_DIFF_NESTED_CONFIG_CODES
            and nested_key not in ENGINE_OVERWRITTEN_NESTED_CONFIG_KEYS
            and nested_key not in NEVER_CARRIED_NESTED_CONFIG_KEYS
            and nested_key not in LEGACY_IGNORED_NESTED_CONFIG_KEYS
        ):
            raise LaunchRefused(
                REFUSAL_NESTED_CONFIG_UNSUPPORTED,
                "This run's evaluation has nested settings that an ask can't carry.",
            )

    carried_run_config = {
        key: copy.deepcopy(raw_run_config[key])
        for key in CARRIED_RUN_CONFIG_KEYS
        if key in raw_run_config
        and (raw_run_config[key] is not None or key in CARRIED_NULLABLE_RUN_CONFIG_KEYS)
    }
    runtime_config: dict[str, Any] = {}
    if "model" in raw_config and raw_config["model"] is not None:
        runtime_config["model"] = raw_config["model"]
    if carried_run_config:
        runtime_config["run_config"] = carried_run_config

    applied_carried: dict[str, Any] = {
        key: copy.deepcopy(value)
        for key, value in carried_run_config.items()
        if key != "model"
    }
    if eval_config.kb_id_id is not None:
        applied_carried["kb_id"] = str(eval_config.kb_id_id)
    return runtime_config, applied_carried


def _translate_build_error(exc: Exception) -> LaunchRefused | None:
    """Translate an engine evaluator-build refusal into an ask refusal without leaking keys."""
    from agentic_eval.core_evals.run_prompt.litellm_models import (
        InvalidCustomModelKeyError,
        MissingProviderKeyError,
    )
    from tfc.capabilities.errors import CapabilityDenied
    from tfc.licensing.types import DenialReason

    if isinstance(exc, CapabilityDenied):
        if exc.reason_code == DenialReason.EE_CODE_UNAVAILABLE.value:
            return LaunchRefused(
                "JEV_UNAVAILABLE",
                "This evaluation's model isn't available in this build.",
            )
        return LaunchRefused(
            REFUSAL_ENTITLEMENT_DENIED,
            "This evaluation's model isn't enabled for your organization's plan.",
        )
    if isinstance(exc, PermissionError):
        return LaunchRefused(
            REFUSAL_ENTITLEMENT_DENIED,
            "This evaluation's model isn't enabled for your organization's plan.",
        )
    if isinstance(exc, (MissingProviderKeyError, InvalidCustomModelKeyError)):
        return LaunchRefused(
            REFUSAL_MISSING_KEY,
            "Add the provider API key for this evaluation's model before asking.",
            settings_path=AI_PROVIDERS_SETTINGS_PATH,
        )
    described = describe_jev_error(exc)
    if described is not None:
        code = described.get("code") or ""
        if code in ("JEV_MODEL_UNKNOWN", "DECISION_MODEL_UNKNOWN"):
            return LaunchRefused(
                REFUSAL_UNKNOWN_DECISION_MODEL,
                "This evaluation uses an unsupported decision model.",
            )
        if code in ("JEV_KEY_MISSING", "DECISION_KEY_MISSING"):
            return LaunchRefused(
                REFUSAL_MISSING_KEY,
                "Add the provider API key for this evaluation's model before asking.",
                settings_path=AI_PROVIDERS_SETTINGS_PATH,
            )
        if code == "JEV_CREDITS_EXHAUSTED":
            return LaunchRefused(
                "JEV_CREDITS_EXHAUSTED",
                described.get("message") or "Not enough Future AGI credits to run Jev.",
            )
        if code == "JEV_MANAGED_DENIED":
            return LaunchRefused(
                "JEV_MANAGED_DENIED",
                described.get("message")
                or "Future AGI credits cannot run this Jev model.",
            )
        return LaunchRefused(
            REFUSAL_MAPPING_ERROR,
            "This evaluation's mapping isn't valid for its model.",
        )
    if isinstance(exc, ValueError) and "No API key found" in str(exc):
        return LaunchRefused(
            REFUSAL_MISSING_KEY,
            "Add the provider API key for this evaluation's model before asking.",
            settings_path=AI_PROVIDERS_SETTINGS_PATH,
        )
    return None


def _resolve_eval_model(
    template,
    *,
    runtime_config: Mapping[str, Any],
    model_arg: Any,
    kb_id: Any,
    organization: Any,
    workspace: Any,
    resolved_version: Any = None,
) -> str | None:
    """Build the evaluator the way grading does, read ``_model`` back, and drop it.
    ``resolved_version`` is the version the caller read, so the build does not read
    the current version again."""
    from tfc.middleware.workspace_context import (
        get_current_workspace,
        set_workspace_context,
    )

    org = organization if organization is not None else template.organization
    scope = get_current_workspace()
    set_workspace_context(workspace=None)
    eval_instance = None
    try:
        eval_instance = build_eval_instance(
            copy.deepcopy(dict(runtime_config)),
            template,
            org,
            model=model_arg,
            workspace=workspace,
            kb_id=kb_id,
            source=EVAL_SOURCE,
            with_examples=False,
            **(
                {"resolved_version": resolved_version}
                if resolved_version is not None
                else {}
            ),
        )
        resolved = getattr(eval_instance, "_model", None)
    except Exception as exc:  # noqa: BLE001 - refuse cleanly without leaking secrets
        refused = _translate_build_error(exc)
        if refused is not None:
            raise refused from None
        logger.warning(
            "ask_eval_build_failed",
            exception_type=type(exc).__name__,
        )
        raise LaunchRefused(
            REFUSAL_EVAL_BUILD_FAILED,
            "This evaluation couldn't be prepared for asking.",
        ) from None
    finally:
        # Drop the built evaluator at once; never log it or any key it read.
        eval_instance = None
        set_workspace_context(workspace=scope)

    if _is_decision_model_or_prefix(resolved):
        raise LaunchRefused(
            REFUSAL_DECISION_MODEL_UNSUPPORTED,
            "An ask over a run's evaluation can't run on a decision model.",
        )
    return None if resolved is None else str(resolved)


def configured_eval(
    key: str,
    template,
    *,
    modality: str,
    mapping: Mapping[str, Any] | None = None,
    current_version: Any = _READ_VERSION,
    eval_config=None,
    organization: Any = None,
    workspace: Any = None,
    _resolve_model: bool = True,
) -> Definition:
    """A configured eval as a definition: its own keys, each read as the one kind the
    ``mapping`` gives it; its own criteria, with one block after them naming any input
    they don't name; its resolved model, labels and carried run settings. Only an agent
    evaluator with a choice answer is offered here, whose limits the step checks before
    sending. The template is not changed.

    There is one path and it takes a mapping. With none, the mapping the check
    proposes is used, and an eval it cannot map every key of is not offered.

    ``current_version`` is the template's current version when the caller has read
    it already (a caller of many templates reads them all at once); left out, it is
    read here.

    When evaluators build from their saved version, every field is read from the
    template as of its current version: an unsaved edit on the row is not what the
    evaluator would build, so it neither changes nor refuses the question."""
    from model_hub.models.evals_metric import EvalTemplateVersion

    # The code first: without it every check below that asks the evaluator answers
    # "not offered", which would hide why.
    refuse_without_agent_evaluator()
    from evaluations.engine.version_switch import build_from_version_enabled

    build_from_version = build_from_version_enabled()
    if build_from_version:
        if current_version is _READ_VERSION:
            current_version = EvalTemplateVersion.objects.get_default(template)
        template = _effective_template(
            template, current_version, build_from_version=True
        )
    config = template.config or {}
    labels = _labels_of(template)
    if (
        config.get("eval_type_id") != AGENT_EVALUATOR
        or config.get("output") == "Pass/Fail"
        or getattr(template, "multi_choice", False)
        or not labels
        or any(label not in (template.choice_scores or {}) for label in labels)
        or (eval_config is None and _is_decision_model(template.model))
    ):
        # A decision model is billed per answer and keyed per organisation, which
        # the gate checks only for a typed question.
        raise LaunchRefused("eval_not_offered", _NOT_OFFERED)
    keys = _required_keys(template)
    if not keys:
        raise LaunchRefused("eval_not_offered", _NOT_OFFERED)
    # Read once, after the checks that need no version: the criteria, the version
    # number and the version's model below are the same one.
    current = (
        EvalTemplateVersion.objects.get_default(template)
        if current_version is _READ_VERSION
        else current_version
    )
    own, held_by_version = _own_criteria(template, current)
    if not own or not own.strip():
        raise LaunchRefused("eval_not_offered", _NOT_OFFERED)
    if agent_criteria_read_context(own, config.get("data_injection")):
        # The evaluator fills these from context its caller passes; an ask passes
        # none, so they would be graded with that context missing.
        raise LaunchRefused("eval_not_offered", _NOT_OFFERED)
    if mapping is None:
        mapping = proposed_mapping(template, modality)
        if set(mapping) != set(keys):
            # A key no kind fills: with no mapping from a person, it is not offered.
            raise LaunchRefused("eval_not_offered", _NOT_OFFERED)
    inputs = validate_mapping(keys, mapping)
    unnamed = [(k, kind) for k, kind in inputs if not _names(own, k)]
    if unnamed and held_by_version:
        # The version's own text replaces what the step sends, so a block added
        # after it would never reach the model.
        raise LaunchRefused("eval_not_offered", _NOT_OFFERED)
    criteria = own
    if unnamed:
        named = "\n\n".join(
            f"{KIND_LABELS[kind]} ({k}):\n{{{{{k}}}}}" for k, kind in unnamed
        )
        criteria = f"{own}\n\n{CONFIGURED_BLOCK_HEAD}\n\n{named}"

    version_number = None if current is None else current.version_number
    current_version_model = (
        None if (eval_config is None or current is None) else current.model
    )
    digest = template_digest(template)

    if eval_config is not None:
        from simulate.models.eval_config import resolve_eval_config_kb_id

        runtime_config, applied_carried = _extract_eval_config_settings(
            template, eval_config
        )
        config_model = eval_config.model
        kb_id_uuid = resolve_eval_config_kb_id(eval_config)
        kb_arg = kb_id_uuid
        if _resolve_model:
            resolved_workspace = (
                workspace
                if workspace is not None
                else getattr(template, "workspace", None)
            )
            resolved_model = _resolve_eval_model(
                template,
                runtime_config=runtime_config,
                model_arg=config_model,
                kb_id=eval_config.kb_id,
                organization=organization,
                workspace=resolved_workspace,
                resolved_version=current if build_from_version else None,
            )
        else:
            resolved_model = None
        applied_settings: dict[str, Any] | None = {
            "model": resolved_model,
            **applied_carried,
        }
        eval_config_id = str(eval_config.id)
        run_test_id = str(eval_config.run_test_id)
    else:
        runtime_config = {}
        config_model = None
        kb_id_uuid = None
        kb_arg = None
        applied_settings = None
        eval_config_id = None
        run_test_id = None
        resolved_model = template.model

    return Definition(
        key=key,
        name=template.name,
        criteria=criteria,
        model=resolved_model,
        answer_type=(
            AnswerType.YES_NO if labels == YES_NO_LABELS else AnswerType.CATEGORY
        ),
        labels=labels,
        inputs=inputs,
        eval_template_id=str(template.id),
        own_criteria=own,
        modality=modality,
        eval_config_id=eval_config_id,
        run_test_id=run_test_id,
        config_model=config_model,
        runtime_config=runtime_config,
        kb_id=kb_id_uuid,
        kb_arg=kb_arg,
        applied_settings=applied_settings,
        template_model=template.model,
        template_digest=digest,
        template_version=version_number,
        version_model=current_version_model,
    )


def _is_decision_model(model: Any) -> bool:
    from evaluations.decision_models import get_decision_model
    from tfc.ee_gates import is_jev_model

    return bool(is_jev_model(model)) or get_decision_model(model) is not None


def _is_decision_model_or_prefix(model: Any) -> bool:
    from evaluations.decision_models import has_decision_prefix

    return _is_decision_model(model) or has_decision_prefix(model)


def _names(criteria: str, key: str) -> bool:
    return re.search(r"\{\{\s*" + re.escape(key) + r"\s*\}\}", criteria) is not None


def _labels_of(template) -> tuple[str, ...]:
    return tuple(template.choices or list((template.choice_scores or {}).keys()))


def _effective_template(
    template, current_version: Any, *, build_from_version: bool | None = None
):
    """The template as the shared evaluator entry builds it: as of its current
    version (an unsaveable copy) when evaluators build from it, else the row itself.
    ``build_from_version`` is the switch when the caller has read it already."""
    from model_hub.services.eval_template_as_of import (
        is_template_version_copy,
        template_as_of_version,
    )

    if build_from_version is None:
        from evaluations.engine.version_switch import build_from_version_enabled

        build_from_version = build_from_version_enabled()
    if not build_from_version or is_template_version_copy(template):
        return template
    return template_as_of_version(template, current_version)


def _own_criteria(template, current: Any = _READ_VERSION) -> tuple[str | None, bool]:
    """The criteria the evaluator reads for this template, and whether its current
    version holds them (that text then replaces whatever is sent). ``current`` is the
    version when the caller has it; otherwise it is read."""
    from model_hub.models.evals_metric import EvalTemplateVersion
    from model_hub.utils.prompt_migration import prompt_messages_to_flat_config

    if current is _READ_VERSION:
        current = EvalTemplateVersion.objects.get_default(template)
    if current is not None:
        held = prompt_messages_to_flat_config(current.prompt_messages or [])
        if held.get("rule_prompt") is not None:
            return held["rule_prompt"], True
    return (template.config or {}).get("rule_prompt"), False


def _clean_labels(labels: Sequence[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    cleaned = []
    for label in labels:
        text = label.strip() if isinstance(label, str) else ""
        if text and text.lower() not in seen:
            seen.add(text.lower())
            cleaned.append(text)
    return tuple(cleaned)


def question_version(
    definition: Definition, template_id: str, version: int | None
) -> str:
    """A hash of what decides the answer: the template and its version, the model,
    the criteria as sent, the labels, the kinds it reads and the reader's version."""
    decided: dict[str, Any] = {
        "template_id": template_id,
        "template_version": version,
        "model": definition.model,
        "criteria": definition.criteria,
        "answer_type": definition.answer_type.value,
        "labels": list(definition.labels),
        "descriptions": dict(definition.descriptions),
        "inputs": [[key, kind.value] for key, kind in definition.inputs],
        "reader_version": READER_VERSION,
    }
    if definition.eval_config_id is not None:
        decided["eval_config_id"] = definition.eval_config_id
        decided["config_model"] = definition.config_model
        decided["runtime_config"] = dict(definition.runtime_config)
        decided["kb_id"] = definition.kb_id
    encoded = json.dumps(decided, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


# Every template field the library's update view can change in place, without a new
# version, that decides how a row is graded. Name, description and tags do not.
_GRADED_TEMPLATE_FIELDS = (
    "config",
    "model",
    "choices",
    "choice_scores",
    "multi_choice",
    "eval_type",
    "pass_threshold",
    "output_type_normalized",
    "criteria",
)


def _normalize_config_required_keys(config: Any) -> Any:
    """Sort ``required_keys`` when present as a list, leaving every other key
    untouched. The update view rebuilds inputs from a set in an order that
    differs between processes: the same keys in another order are the same
    question while the criteria text stays unchanged."""
    if isinstance(config, dict) and isinstance(config.get("required_keys"), list):
        return {
            **config,
            "required_keys": sorted(config["required_keys"], key=str),
        }
    return config


def template_digest(template) -> str:
    """A hash of what the template grades with, as it is stored now."""
    graded = {name: getattr(template, name) for name in _GRADED_TEMPLATE_FIELDS}
    graded["config"] = _normalize_config_required_keys(graded["config"])
    encoded = json.dumps(graded, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode()).hexdigest()


# Every EvalTemplateVersion concrete field is either compared column by column
# against what a fresh save's version 1 holds, or listed below with the reason
# it is not compared. A test checks both against EvalTemplateVersion._meta.
_VERSION_FIELDS_COMPARED: tuple[str, ...] = (
    "prompt_messages",
    "config_snapshot",
    "criteria",
    "model",
    "choice_scores",
    "choices",
    "multi_choice",
    "pass_threshold",
    "output_type_normalized",
    "error_localizer_enabled",
)

_VERSION_FIELDS_NOT_COMPARED: dict[str, str] = {
    "id": "Row primary key; unique per saved version.",
    "eval_template": "Foreign key to the candidate template already under inspection.",
    "version_number": "Checked by _as_launched against a fresh save's version 1.",
    "is_default": "Default-version flag; get_default resolves the active version.",
    "created_by": "Version author; typed-question templates are shared across the workspace.",
    "organization": "Tenant scope; enforced by the candidate template prefilter.",
    "workspace": "Workspace scope; enforced by the candidate template prefilter.",
    "eval_tags": "Tags do not affect grading; the live template's instant-eval tag is prefiltered.",
    "created_at": "Creation timestamp; oldest candidate template is chosen by created_at and id.",
    "updated_at": "Update timestamp; does not affect grading.",
    "deleted": "Soft-delete flag; get_default returns only non-deleted versions.",
    "deleted_at": "Soft-delete timestamp; get_default returns only non-deleted versions.",
    "created_source": (
        "Marks a version an automated pass saved; does not affect grading. The pass "
        "only adds a version after an existing one, never version 1."
    ),
    "previous_default_version_id": (
        "The default an automated pass replaced; does not affect grading. The pass "
        "only adds a version after an existing one, never version 1."
    ),
    "test_mapping": (
        "Test panel inputs saved with the version; display state only, never read when grading."
    ),
}


def _strict_equal(left: Any, right: Any) -> bool:
    """Type-strict structural equality for JSON/scalar version snapshot values.

    Rejects bool/int conflation (True == 1), NaN, and unsupported types so
    anything the matcher cannot compare with certainty is treated as no match.
    """
    if left is None or right is None:
        return left is right
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left is right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        if math.isnan(left) or math.isnan(right):
            return False
        return left == right
    if isinstance(left, str) and isinstance(right, str):
        return left == right
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _strict_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, dict) and isinstance(right, dict):
        if left.keys() != right.keys():
            return False
        return all(_strict_equal(left[k], right[k]) for k in left)
    return False


def _version_matches_built(version, built) -> bool:
    """Whether ``version`` matches, column for column, what a fresh save's
    version 1 holds for ``built``."""
    expected = {
        "prompt_messages": [],
        "config_snapshot": _normalize_config_required_keys(built.config),
        "criteria": built.criteria,
        "model": built.model,
        "choice_scores": built.choice_scores,
        "choices": built.choices,
        "multi_choice": built.multi_choice,
        "pass_threshold": built.pass_threshold,
        "output_type_normalized": built.output_type_normalized,
        "error_localizer_enabled": built.error_localizer_enabled,
    }
    for field_name in _VERSION_FIELDS_COMPARED:
        if field_name not in expected:
            return False
        actual = getattr(version, field_name, None)
        if field_name == "config_snapshot":
            if not isinstance(actual, dict):
                return False
            actual = _normalize_config_required_keys(actual)
        if not _strict_equal(actual, expected[field_name]):
            return False
    return True


def _template_lock_name(organization_id, workspace_id, content_digest: str) -> str:
    workspace_part = "none" if workspace_id is None else str(workspace_id)
    return f"simulate-ask-template:{organization_id}:{workspace_part}:{content_digest}"


# --- the template, saved as Instant Eval saves one --------------------------------------


def _choice_scores(definition: Definition) -> dict[str, int]:
    # Yes scores 1, so the saved evaluator's pass rate is the share of yes;
    # categories carry no pass or fail, so each scores 1 (Instant Eval's rule).
    return {
        label: 1
        if definition.answer_type == AnswerType.CATEGORY or label == "Yes"
        else 0
        for label in definition.labels
    }


def _template_name(question: str, at) -> str:
    """Instant Eval's ``evaluatorName``: the question's first eight words as a
    slug, then the time, so repeated questions stay distinct."""
    import unicodedata

    folded = unicodedata.normalize("NFKD", question.lower())
    words = re.sub(r"[^a-z0-9]+", " ", folded).split()[:8]
    stamp = re.sub(r"\D", "", at.isoformat())[4:14]
    return f"{'-'.join(words) or 'instant-eval'}-{stamp}"[:255]


def _build_question_template(definition: Definition, *, organization, workspace_id):
    """Build the unsaved EvalTemplate and validated config for a typed question,
    writing nothing to the database."""
    from model_hub.models.choices import OwnerChoices
    from model_hub.models.evals_metric import EvalTemplate
    from model_hub.utils.jev_templates import validate_jev_template_save

    choice_scores = _choice_scores(definition)
    labels = list(definition.labels)
    config = {
        "output": "choices",
        "eval_type_id": "CustomPromptEvaluator",
        "required_keys": [key for key, _ in definition.inputs],
        "rule_prompt": definition.criteria,
        "system_prompt": None,
        "custom_eval": True,
        "check_internet": False,
        "few_shot_examples": [],
        "choices": labels,
        "choices_map": {
            label: "pass" if score >= 0.7 else ("neutral" if score >= 0.3 else "fail")
            for label, score in choice_scores.items()
        },
        "multi_choice": False,
        "template_format": "mustache",
        "pass_threshold": 0.5,
        "choice_scores": choice_scores,
        "error_localizer_enabled": False,
        "jev_mapping": {
            "revision": "jev-map-v1",
            "question_type": "choice",
            "pass": None,
            "choice": {
                "labels": labels,
                "descriptions": {
                    label: definition.descriptions.get(label, "") for label in labels
                },
            },
            "score": None,
            "include_messages": False,
        },
    }
    refused = validate_jev_template_save(
        config,
        model=definition.model,
        mapping_provided=True,
        choice_scores=choice_scores,
        multi_choice=False,
    )
    if refused is not None:
        raise LaunchRefused(
            "question_invalid", "This question can't be saved for the decision model."
        )
    template = EvalTemplate(
        name="",
        organization=organization,
        workspace_id=workspace_id,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        eval_tags=[TEMPLATE_TAG],
        config=config,
        choices=labels,
        description=definition.name,
        criteria=definition.criteria,
        multi_choice=False,
        proxy_agi=True,
        visible_ui=True,
        model=definition.model,
        output_type_normalized="deterministic",
        pass_threshold=0.5,
        choice_scores=choice_scores,
        error_localizer_enabled=False,
    )
    return template, config


def _find_question_template(
    built,
    definition: Definition,
    *,
    organization,
    workspace_id,
):
    """Find the oldest saved workspace template carrying ``TEMPLATE_TAG`` that
    passes ``_as_launched`` and whose default version matches ``built`` column
    for column. Returns ``(template, version_number)`` or ``None``."""
    from model_hub.models.choices import OwnerChoices
    from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion

    expected_question = {
        **definition.as_json(),
        "template_version": 1,
        "template_digest": template_digest(built),
    }
    candidates = EvalTemplate.no_workspace_objects.filter(
        organization=organization,
        workspace_id=workspace_id,
        owner=OwnerChoices.USER.value,
        visible_ui=True,
        deleted=False,
        eval_tags__contains=[TEMPLATE_TAG],
        eval_type=built.eval_type,
        model=built.model,
        criteria=built.criteria,
    ).order_by("created_at", "id")[:MAX_REUSE_CANDIDATES]
    for candidate in candidates:
        if not _as_launched(
            candidate, expected_question, organization.id, workspace_id
        ):
            continue
        default_version = EvalTemplateVersion.objects.get_default(candidate)
        if (
            default_version is None
            or default_version.version_number != 1
            or not _version_matches_built(default_version, built)
        ):
            continue
        return candidate, default_version.version_number
    return None


def _persist_question_template(
    built, definition: Definition, *, organization, workspace_id, user, at
):
    """Persist a built typed-question template with a unique name and its first
    version. Returns ``(template, version_number)``."""
    from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion

    name = _template_name(definition.name, at)
    step = 0
    while _name_taken(EvalTemplate, name, organization):
        step += 1
        name = _template_name(definition.name, at + timedelta(seconds=step))
    built.name = name
    built.organization = organization
    built.workspace_id = workspace_id
    built.save(force_insert=True)
    version = EvalTemplateVersion.objects.create_version(
        eval_template=built,
        prompt_messages=[],
        config_snapshot=built.config,
        criteria=built.criteria,
        model=built.model,
        user=user,
        organization=organization,
        workspace=_workspace(workspace_id),
        make_default=True,
    )
    return built, version.version_number


def _find_or_persist_question_template(
    built,
    definition: Definition,
    *,
    expected_digest: str,
    organization,
    workspace_id,
    user,
    at,
):
    """Find an identical saved template or persist ``built``, returning
    ``(template, version_number, stored_digest)``. Must run under the
    content's advisory lock."""
    found = _find_question_template(
        built,
        definition,
        organization=organization,
        workspace_id=workspace_id,
    )
    if found is not None:
        template, version = found
        # Store what the match compared so an edit committed after the match
        # cannot slip in as "as launched".
        return template, version, expected_digest
    template, version = _persist_question_template(
        built,
        definition,
        organization=organization,
        workspace_id=workspace_id,
        user=user,
        at=at,
    )
    # Read back as stored, so a grading compares like with like.
    template.refresh_from_db()
    return template, version, template_digest(template)


def save_question_template(
    definition: Definition, *, organization, workspace_id, user, at
):
    """Find an identical saved eval template for a typed question or save a new
    one with its first version: the shape Instant Eval's create call saves (an
    LLM judge on its model, a choice answer, mustache variables, a Jev mapping).
    Returns (template, version number)."""
    built, _ = _build_question_template(
        definition, organization=organization, workspace_id=workspace_id
    )
    digest = template_digest(built)
    with transaction.atomic():
        advisory_xact_lock(_template_lock_name(organization.id, workspace_id, digest))
        template, version, _ = _find_or_persist_question_template(
            built,
            definition,
            expected_digest=digest,
            organization=organization,
            workspace_id=workspace_id,
            user=user,
            at=at,
        )
        return template, version


def _name_taken(model, name, organization) -> bool:
    """The create-v2 view's uniqueness: the organisation's own templates and the
    system's."""
    from model_hub.models.choices import OwnerChoices

    return bool(
        model.no_workspace_objects.filter(
            name=name, organization=organization, deleted=False
        ).exists()
        or model.no_workspace_objects.filter(
            name=name, owner=OwnerChoices.SYSTEM.value, deleted=False
        ).exists()
    )


def _workspace(workspace_id):
    if workspace_id is None:
        return None
    from accounts.models.workspace import Workspace

    return Workspace.objects.filter(id=workspace_id).first()


# --- launching -----------------------------------------------------------------------


def launch_ask(
    selection: FrozenSelection,
    definitions: Sequence[Definition],
    *,
    organization,
    workspace_id,
    asked_by,
    accepted_credits: float | None,
    accepted_answers: int | None = None,
    answers_required: bool = False,
    launch_key: uuid.UUID | None = None,
    rebuild: bool = True,
) -> SimulateAsk:
    """Launch an ask the person has seen and accepted. The check before launch and
    its gate run again here; a cost that changed since it was shown is refused, and
    so is a number of answers that is not the one shown (``accepted_answers``, which
    ``answers_required`` makes mandatory: a question priced by use has no cost to hold
    the launch to). Nothing is written or spent on a refusal. ``launch_key`` is kept on the ask,
    unique in the organisation, so a second launch under it fails to save
    (IntegrityError) before anything is queued."""
    definitions = list(definitions)
    if len({definition.key for definition in definitions}) != len(definitions):
        raise LaunchRefused("questions", "Each question needs its own key.")
    longest = (
        getattr(SimulateEvalResult._meta.get_field("question_key"), "max_length", None)
        or 255
    )
    if any(len(definition.key) > longest for definition in definitions):
        raise LaunchRefused(
            "questions", f"A question's key is at most {longest} characters."
        )
    checked = [definition.as_question() for definition in definitions]
    shown = check_before_launch(
        selection, checked, organization=organization, workspace_id=workspace_id
    )
    launch_gate(
        organization=organization,
        workspace_id=workspace_id,
        questions=checked,
        answers=shown["answers"],
        priced_answers=sum(
            one["ready"]
            for question, one in zip(checked, shown["questions"], strict=True)
            if not question.priced_by_use
        ),
    )
    if accepted_answers is None:
        if answers_required:
            raise LaunchRefused(
                "answers_required",
                "Say how many answers you accepted: check this ask again.",
                answers=shown["answers"],
            )
    elif shown["answers"] != accepted_answers:
        raise LaunchRefused(
            "answers_changed",
            "The number of answers this ask would make changed since it was shown. "
            "Check it again.",
            answers=shown["answers"],
        )
    if shown["credits_estimate"] != accepted_credits:
        raise LaunchRefused(
            "cost_changed",
            "The cost of this ask changed since it was shown. Check it again.",
            credits_estimate=shown["credits_estimate"],
        )
    at = timezone.now()
    # Validate every typed question before taking advisory locks or writing rows.
    typed_built: dict[int, tuple[Any, str, str]] = {}
    for index, definition in enumerate(definitions):
        if definition.eval_template_id is None:
            built, _ = _build_question_template(
                definition, organization=organization, workspace_id=workspace_id
            )
            digest = template_digest(built)
            lock_name = _template_lock_name(organization.id, workspace_id, digest)
            typed_built[index] = (built, digest, lock_name)
    with transaction.atomic():
        _refuse_over_running_limit(organization, launch_key)
        for lock_name in sorted({entry[2] for entry in typed_built.values()}):
            advisory_xact_lock(lock_name)
        questions = []
        for index, definition in enumerate(definitions):
            if definition.eval_template_id is not None:
                template, version = _configured_template(
                    definition, organization, workspace_id, rebuild=rebuild
                )
                # Read back as stored, so a grading compares like with like.
                template.refresh_from_db()
                stored_template = template
                from evaluations.engine.version_switch import (
                    build_from_version_enabled,
                )

                from_version = build_from_version_enabled()
                if from_version:
                    from model_hub.models.evals_metric import EvalTemplateVersion

                    # The version number and the digest from one read, so the
                    # grading checks one version, the one the evaluator builds.
                    stored_version = EvalTemplateVersion.objects.get_default(template)
                    version = (
                        None
                        if stored_version is None
                        else stored_version.version_number
                    )
                    stored_template = _effective_template(
                        template, stored_version, build_from_version=True
                    )
                stored_digest = template_digest(stored_template)
                if from_version and (
                    version != definition.template_version
                    or stored_digest != definition.template_digest
                ):
                    # The check above ran on another version than the one read
                    # back here: a version saved between the two. Nothing stored
                    # has been checked, so refuse rather than bill it.
                    raise LaunchRefused(
                        "question_changed", "This eval was changed. Choose it again."
                    )
            else:
                built, expected_digest, _ = typed_built[index]
                template, version, stored_digest = _find_or_persist_question_template(
                    built,
                    definition,
                    expected_digest=expected_digest,
                    organization=organization,
                    workspace_id=workspace_id,
                    user=asked_by,
                    at=at + timedelta(seconds=index),
                )
            stored_question: dict[str, Any] = {
                **definition.as_json(),
                "eval_template_id": str(template.id),
                "template_version": version,
                "template_digest": stored_digest,
                "version": question_version(definition, str(template.id), version),
            }
            if definition.configured:
                stored_question["template_model"] = stored_template.model
            questions.append(stored_question)
        ask = SimulateAsk.objects.create(
            organization=organization,
            workspace_id=workspace_id,
            selection=selection.as_json(),
            questions=questions,
            shown=shown,
            credits_estimate=shown["credits_estimate"],
            asked_by=asked_by,
            launch_key=launch_key,
        )
        SimulateEvalResult.objects.bulk_create(
            [
                SimulateEvalResult(
                    organization=organization,
                    workspace_id=workspace_id,
                    origin=SimulateEvalResult.Origin.ASK,
                    ask=ask,
                    call_execution_id=call_id,
                    question_key=question["key"],
                    question_definition=question,
                    state=RESULT.PENDING,
                )
                for call_id in selection.call_ids
                for question in questions
            ]
        )
        transaction.on_commit(lambda: _queue(ask.id))
    return ask


def _refuse_over_running_limit(organization, launch_key) -> None:
    """Refuse the launch while the organisation already has
    ``MAX_RUNNING_ASKS_PER_ORG`` asks running. Counted under a lock held until the
    launch commits, so two launches at once can't both pass the count."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))",
            [f"simulate-ask-launch:{organization.id}"],
        )
    # Deleted asks don't count, and neither does one still marked running past its
    # settle window (its settle never ran), so a lost job can't hold the place. The
    # window counts from the job's first start when it started later than the
    # launch: a job that waited in the queue is still grading until its own time is
    # over, and the settle leaves it to grade.
    cutoff = timezone.now() - (SETTLE_AFTER + SETTLE_MARGIN)
    running = _asks().filter(
        organization_id=organization.id,
        status=SimulateAsk.Status.RUNNING,
        deleted=False,
    )
    if launch_key is not None:
        # A repeat of this same launch fails to save on its key and gets the first
        # ask back; it is not refused here.
        running = running.exclude(launch_key=launch_key)
    count = running.filter(created_at__gte=cutoff).count()
    if count < MAX_RUNNING_ASKS_PER_ORG:
        # Launched before the window: counted only when the job started within it.
        # Read here, not compared in the query: the start is kept as ISO text.
        launched_before = running.filter(created_at__lt=cutoff)
        for shown in launched_before.values_list("shown", flat=True):
            stamp = shown.get(JOB_STARTED_KEY) if isinstance(shown, dict) else None
            started = _parse_started(stamp)
            if started is not None and started >= cutoff:
                count += 1
    if count >= MAX_RUNNING_ASKS_PER_ORG:
        raise LaunchRefused(
            "too_many_running",
            f"Your organization already has {MAX_RUNNING_ASKS_PER_ORG} asks running, "
            "so this one wasn't started. Wait for one to finish or stop one, then "
            "try again.",
        )


def _configured_template(
    definition: Definition, organization, workspace_id, *, rebuild: bool = True
):
    """A configured eval's own template and its current version number, as the
    definition read them. One the run offer doesn't show is refused as gone; one
    that would not be offered as it was chosen is refused as changed."""
    from model_hub.models.evals_metric import EvalTemplateVersion

    template = (
        _offered_templates(organization.id, workspace_id)
        .select_related("organization", "workspace")
        .filter(id=definition.eval_template_id)
        .first()
        if definition.eval_template_id
        else None
    )
    if template is None:
        raise LaunchRefused("not_found", "This eval can't be found.")
    changed = LaunchRefused(
        "question_changed", "This eval was changed. Choose it again."
    )
    # Read once: the check below and the version number given back are the same one.
    current = EvalTemplateVersion.objects.get_default(template)
    eval_config = None
    if definition.eval_config_id is not None:
        eval_config = scoped_eval_config(
            definition.eval_config_id, run_test_id=definition.run_test_id
        )
        if eval_config is None:
            raise LaunchRefused("not_found", "This eval can't be found.")
        if str(eval_config.eval_template_id) != str(template.id):
            raise changed
    try:
        # Rebuilt from the mapping and run config the question holds, by the same
        # function the check used, so a mapping that is not the table's proposal is
        # not "changed".
        offered = configured_eval(
            definition.key,
            template,
            modality=definition.modality or "",
            mapping=dict(definition.inputs),
            current_version=current,
            eval_config=eval_config,
            organization=organization,
            workspace=(
                _workspace(workspace_id)
                if eval_config is not None and rebuild
                else None
            ),
            _resolve_model=rebuild,
        )
    except LaunchRefused:
        raise changed from None
    if offered.launch_inputs() != definition.launch_inputs():
        raise changed
    if rebuild and offered.model != definition.model:
        raise changed
    return template, offered.template_version


def _offered_templates(organization_id, workspace_id):
    """The templates the run offer shows this workspace."""
    from simulate.services.harness_evals import _visible_templates

    return _visible_templates(organization_id, workspace_id)


def _queue(ask_id) -> None:
    _queue_settle(ask_id)
    try:
        started = run_ask.apply_async(
            args=(str(ask_id),), task_id=f"simulate-ask-{ask_id}"
        )
    except Exception:
        logger.exception("simulate_ask_queue_refused", ask_id=str(ask_id))
        # A start whose response was lost may still have started the job: a row it
        # claimed is left to it, and the later settle closes what it leaves.
        _close_unrun(ask_id, "queue_refused")
        _finish(ask_id)
        return
    _asks().filter(id=ask_id).update(engine_run_id=str(getattr(started, "id", "")))


def _queue_settle(
    ask_id, *, follow_up: bool = False, delay: timedelta | None = None
) -> None:
    """Settle the ask once no delivery of its job can still be working: after the
    job's time limit and the give-up time for its last claims. A follow-up settles
    claims that were still live when the job or a settle ended, once they are past
    the give-up time, or, with ``delay``, a job that started late, once its own
    time is over."""
    if follow_up:
        task_id = f"simulate-ask-settle-{ask_id}-{uuid.uuid4().hex[:12]}"
        delay = GRADING_GIVE_UP + SETTLE_MARGIN if delay is None else delay
    else:
        task_id = f"simulate-ask-settle-{ask_id}"
        delay = SETTLE_AFTER + SETTLE_MARGIN
    try:
        settle_ask_later.apply_async(
            args=(str(ask_id),), task_id=task_id, start_delay=delay
        )
    except Exception:
        # A reader settles the ask too; nothing is lost but the timing.
        logger.exception("simulate_ask_settle_queue_refused", ask_id=str(ask_id))


# --- the job ------------------------------------------------------------------------


@temporal_activity(
    time_limit=RUN_TIME_LIMIT_SECONDS,
    # A worker restart (a deploy) delivers the job again: the claim makes that
    # safe, and the new delivery grades only the rows nobody took.
    max_retries=2,
    queue="tasks_l",
)
def run_ask(ask_id: str) -> None:
    """Grade every row of one ask nobody has taken, then close the ask. A row whose
    worker died is closed as an infrastructure error and not run again."""
    if not _expected_run(ask_id):
        # A retry of a delivery that already queued the job again: the delivery
        # it queued runs the job, so this one does nothing.
        logger.info("simulate_ask_run_superseded", ask_id=str(ask_id))
        return
    _job_started(ask_id)
    pending = list(
        _results()
        .filter(ask_id=ask_id, state=RESULT.PENDING, claimed_at__isnull=True)
        .order_by("created_at", "id")
        .values_list("id", flat=True)
    )
    # Kept on the ask at the job's first start, so a delivery queued again keeps it.
    deadline = time.monotonic() + (_job_deadline(ask_id) - time.time())
    # Set once the organisation is at its limit: the rows left are not tried in
    # this delivery, and the job is queued again instead of waiting in its worker.
    busy = threading.Event()

    def one(row_id) -> str:
        if busy.is_set():
            return "busy"
        outcome = _grade_one(str(row_id), deadline)
        if outcome == "busy":
            busy.set()
        return outcome

    if GRADING_THREADS <= 1:
        for row_id in pending:
            one(row_id)
    else:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=GRADING_THREADS) as pool:
            list(pool.map(lambda row_id: _in_thread(one, row_id), pending))
    if busy.is_set() and time.monotonic() < deadline and _queue_again(ask_id):
        return
    # Reached only when every row was graded, the job's time ran out or the queue
    # refused to take the job again. An error inside the job, or a worker stopped
    # under it, leaves the rows for the job's next delivery; the settle queued at
    # launch closes what is still left then.
    # Rows still waiting for a free place when the time ran out are not run by
    # anyone; claimed rows of another delivery are left to it.
    _close_unrun(ask_id, "not_run")
    settle_ask(ask_id, follow_up=True)


def settle_ask(ask_id, *, follow_up: bool = False) -> None:
    """Close what no worker will finish, then the ask. A claim older than
    ``GRADING_GIVE_UP`` lost its worker; once the job's own time limit has passed
    since the job first started (since the launch, while it has not started), a
    row nobody claimed will not be run either. The job calls this when it ends; a
    reader calls it first, for an ask whose job died.

    With ``follow_up`` (the job and the later settle, never a reader), a claim
    still too young to call dead gets one more settle after the give-up time.
    Claims are only taken on unclaimed rows, which the settle after the job's time
    limit closes, so these follow-ups end."""
    _close_dead(ask_id)
    cutoff = timezone.now() - SETTLE_AFTER
    started = _job_started_at(ask_id)
    if started is None or started < cutoff:
        # A job that waited in the queue keeps its whole time from its start.
        _close_unrun(ask_id, "job_ended", created_before=cutoff)
    _finish(ask_id)
    if (
        follow_up
        and _results()
        .filter(ask_id=ask_id, state=RESULT.PENDING, claimed_at__isnull=False)
        .exists()
    ):
        _queue_settle(ask_id, follow_up=True)


@temporal_activity(time_limit=600, max_retries=3, queue="tasks_s")
def settle_ask_later(ask_id: str) -> None:
    """``settle_ask``, queued at launch to run after every delivery of the job is
    over, so an ask whose job died is closed without waiting for a reader."""
    settle_ask(ask_id, follow_up=True)


def _job_started(ask_id) -> None:
    """Keep when the ask's job first started; a later delivery keeps the first. A
    job that started later than the launch's own settle allows for queues one more
    settle, timed from its start."""
    now = timezone.now()
    with transaction.atomic():
        ask = _lock_ask(ask_id)
        if ask is None or not isinstance(ask.shown, dict):
            return
        if JOB_STARTED_KEY in ask.shown:
            return
        _asks().filter(id=ask_id).update(
            shown={**ask.shown, JOB_STARTED_KEY: now.isoformat()}
        )
    if now - ask.created_at > SETTLE_MARGIN:
        _queue_settle(ask_id, follow_up=True, delay=SETTLE_AFTER + SETTLE_MARGIN)


def _job_started_at(ask_id) -> datetime | None:
    """When the ask's job first started, or None while it has not."""
    shown = _asks().filter(id=ask_id).values_list("shown", flat=True).first()
    stamp = shown.get(JOB_STARTED_KEY) if isinstance(shown, dict) else None
    return _parse_started(stamp)


def _parse_started(stamp: Any) -> datetime | None:
    """A kept start as a time, or None when it is missing or not one: written as
    ISO text with its zone, so a time without a zone is not one either."""
    if not isinstance(stamp, str):
        return None
    try:
        started = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return started if started.tzinfo is not None else None


def _in_thread(work, *args):
    from django.db import close_old_connections, connections

    close_old_connections()
    try:
        return work(*args)
    finally:
        # The pool's threads end with the job: release their connections now.
        connections.close_all()


def _grade_one(row_id: str, deadline: float) -> str:
    """One row, isolated: a failure here is logged and leaves the others running;
    the job's close and settle still run."""
    try:
        return _grade_when_free(
            row_id, deadline, longest=_longest_grading_seconds(row_id)
        )
    except Exception:  # noqa: BLE001 - logged; one row must not end the job
        logger.exception("simulate_ask_row_failed", row_id=row_id)
        return "failed"


def _longest_grading_seconds(row_id: str) -> float:
    """The longest this row's grading can take, from its question: read where the
    gate reads it (``grading_deadline_seconds``), never copied."""
    question = (
        _results()
        .filter(id=row_id)
        .values_list("question_definition", flat=True)
        .first()
    )
    configured = isinstance(question, Mapping) and bool(question.get("configured"))
    return grading_deadline_seconds(
        Question(name="", kinds=(), decision_model="", priced_by_use=configured)
    )


def _grade_when_free(
    row_id: str, deadline: float, longest: float = GRADING_DEADLINE_SECONDS
) -> str:
    latest_start = deadline + (GRADING_DEADLINE_SECONDS - longest)
    if time.monotonic() >= latest_start:
        # Too late for this row to end in the job's time: nothing more is
        # graded or charged.
        return "not_run"
    # "busy" when the organisation is at its limit: the job is queued again
    # rather than waiting here, in its worker.
    return grade_row(row_id)


def _job_deadline(ask_id) -> float:
    """The job's deadline in wall-clock seconds, kept on the ask at its first start
    so every delivery keeps it. A job queued without one (by code from before it
    was kept) gets it here, at its first start."""
    with transaction.atomic():
        ask = _lock_ask(ask_id)
        shown = ask.shown if ask is not None and isinstance(ask.shown, dict) else None
        stored = None if shown is None else shown.get(JOB_DEADLINE_KEY)
        if isinstance(stored, int | float):
            return float(stored)
        deadline_at = time.time() + RUN_TIME_LIMIT_SECONDS - JOB_CLOSE_SECONDS
        if shown is not None:
            _asks().filter(id=ask_id).update(
                shown={**shown, JOB_DEADLINE_KEY: deadline_at}
            )
    return deadline_at


def _queue_again(ask_id) -> bool:
    """Queue the job again after a wait, as it was queued at launch (the ask's id
    only), so a job whose organisation is at its limit gives its place on the
    shared queue back instead of waiting in it. Its deadline stays on the ask; the
    wait, kept there too, doubles each time up to ``MAX_BUSY_WAIT_SECONDS``. When
    the queue refuses, the rows nobody claimed are closed and this returns False.
    The new delivery's id is kept on the ask before it is queued (``NEXT_RUN_KEY``),
    so only that delivery runs the job from here."""
    # Its own id: this delivery's workflow still holds the job's first one.
    task_id = f"simulate-ask-{ask_id}-{uuid.uuid4().hex[:12]}"
    with transaction.atomic():
        ask = _lock_ask(ask_id)
        shown = ask.shown if ask is not None and isinstance(ask.shown, dict) else None
        stored = None if shown is None else shown.get(BUSY_WAIT_KEY)
        delay = stored if isinstance(stored, int | float) else BUSY_WAIT_SECONDS
        if shown is not None:
            _asks().filter(id=ask_id).update(
                shown={
                    **shown,
                    BUSY_WAIT_KEY: min(delay * 2, MAX_BUSY_WAIT_SECONDS),
                    NEXT_RUN_KEY: task_id,
                }
            )
    try:
        started = run_ask.apply_async(
            args=(str(ask_id),),
            task_id=task_id,
            start_delay=timedelta(seconds=delay),
        )
    except Exception:
        logger.exception("simulate_ask_requeue_refused", ask_id=str(ask_id))
        _close_unrun(ask_id, "queue_refused")
        return False
    try:
        _asks().filter(id=ask_id).update(engine_run_id=str(getattr(started, "id", "")))
    except Exception:
        # The job is queued; only the id shown for it is lost. A raise here would
        # fail this delivery, and its retry would only find another id kept.
        logger.exception("simulate_ask_run_id_not_kept", ask_id=str(ask_id))
    return True


def _current_task_id() -> str | None:
    """The id this delivery was queued under (``task_id`` of ``apply_async``), or
    None outside a queued run. The queue names its workflow ``task-`` and that id,
    and runs the job in it as an activity."""
    try:
        from temporalio import activity

        if not activity.in_activity():
            return None
        workflow_id = activity.info().workflow_id
    except (ImportError, RuntimeError, AttributeError):
        # Unknown: the delivery runs as it did before the id was kept.
        return None
    return workflow_id.removeprefix("task-") if workflow_id else None


def _expected_run(ask_id) -> bool:
    """Whether this delivery may run the job: no delivery was named when the job
    was last queued again, this delivery's id is unknown, or it is the one named."""
    shown = _asks().filter(id=ask_id).values_list("shown", flat=True).first()
    expected = shown.get(NEXT_RUN_KEY) if isinstance(shown, dict) else None
    if not isinstance(expected, str) or not expected:
        return True
    current = _current_task_id()
    return current is None or current == expected


def _close_dead(ask_id) -> None:
    """A claim older than the give-up time lost its worker. Its row is closed, and
    names the evaluator's log row when the evaluator had been called."""
    dead = _results().filter(
        ask_id=ask_id,
        state=RESULT.PENDING,
        claimed_at__lt=timezone.now() - GRADING_GIVE_UP,
    )
    for row_id, organization_id, claimed, question in dead.values_list(
        "id", "organization_id", "claimed_at", "question_definition"
    ):
        _results().filter(id=row_id, state=RESULT.PENDING, claimed_at=claimed).update(
            state=RESULT.INFRASTRUCTURE_ERROR,
            cause="worker_died",
            evaluator_log_id=_logged_call(
                row_id, organization_id, _template_id(question)
            ),
            finished_at=timezone.now(),
        )


def _template_id(question) -> str | None:
    if isinstance(question, Mapping) and question.get("eval_template_id"):
        return str(question["eval_template_id"])
    return None


def _logged_call(row_id, organization_id, template_id):
    """The evaluator's log row for this grading, if the evaluator was called: the
    grading passes the row's id in the config the log row keeps. The log row names
    the template as its source, which keeps the lookup on the org's own index; a
    row kept without its question is looked up without it."""
    from django.apps import apps

    try:
        log_model = apps.get_model("usage", "APICallLog")
    except LookupError:
        return None
    logs = log_model.objects.filter(organization_id=organization_id)
    if template_id:
        logs = logs.filter(source_id=template_id)
    # The log row keeps its config as JSON text; the row id is a UUID.
    return (
        logs.filter(source=EVAL_SOURCE, config__icontains=str(row_id))
        .values_list("log_id", flat=True)
        .first()
    )


def _finish(ask_id) -> None:
    if not _results().filter(ask_id=ask_id, state=RESULT.PENDING).exists():
        asks = _asks().filter(id=ask_id, status=SimulateAsk.Status.RUNNING)
        updated = asks.update(status=SimulateAsk.Status.FINISHED)
        if updated:
            _notify_ask_status(ask_id, SimulateAsk.Status.FINISHED)


def _notify_ask_status(ask_id, status_value: str) -> None:
    row = (
        _asks()
        .filter(id=ask_id)
        .values("organization_id", "workspace_id", "selection")
        .first()
    )
    if row is None:
        return
    selection = row["selection"] if isinstance(row["selection"], dict) else {}
    run_ids = (selection.get("description") or {}).get("run_ids") or []
    from simulate.utils.websocket_notifications import (
        EnvironmentUpdateResource,
        schedule_environment_update,
    )

    schedule_environment_update(
        organization_id=row["organization_id"],
        workspace_id=row["workspace_id"],
        resource=EnvironmentUpdateResource.RUN_ASK,
        ask_id=ask_id,
        test_execution_id=run_ids[0] if run_ids else None,
        state=status_value,
    )


# --- stopping ---------------------------------------------------------------------------

# The stop cause of an ask a person stopped. Every other cause is the system's, and
# the page reads it as Interrupted.
STOPPED_BY_PERSON = "person"


class AskAlreadyFinished(Exception):
    """A stop on an ask with nothing left to grade."""


def _lock_ask(ask_id) -> SimulateAsk | None:
    """The ask's row, locked until the transaction ends: every stop and every close
    of rows nobody will run takes it first, so they happen one after the other."""
    ask: SimulateAsk | None = _asks().select_for_update().filter(id=ask_id).first()
    return ask


def _stop_ask(ask_id, cause: str) -> str:
    """Stop a running ask with ``cause``, and return the cause it now stands on.
    Only a running ask changes: a stopped ask keeps its first cause, and a finished
    ask stays finished."""
    asks = _asks().filter(id=ask_id, status=SimulateAsk.Status.RUNNING)
    updated = asks.update(status=SimulateAsk.Status.STOPPED, stop_cause=cause)
    if updated:
        _notify_ask_status(ask_id, SimulateAsk.Status.STOPPED)
    return _asks().filter(id=ask_id).values_list("stop_cause", flat=True).first() or ""


def _close_unrun(ask_id, cause: str, *, created_before: datetime | None = None) -> int:
    """Close the rows no worker claimed and none will run, as an infrastructure
    error with ``cause``, and when any closed, stop the ask on that cause (a system
    cause: it reads Interrupted). Claimed rows are left to land. Returns how many
    closed."""
    rows = _results().filter(
        ask_id=ask_id, state=RESULT.PENDING, claimed_at__isnull=True
    )
    if created_before is not None:
        rows = rows.filter(created_at__lt=created_before)
    if not rows.exists():
        return 0
    with transaction.atomic():
        _lock_ask(ask_id)
        closed: int = rows.update(
            state=RESULT.INFRASTRUCTURE_ERROR, cause=cause, finished_at=timezone.now()
        )
        if closed:
            _stop_ask(ask_id, cause)
    return closed


def stop_ask(ask_id) -> bool:
    """A person's stop. The rows nobody claimed are cancelled, never graded and never
    charged; rows already claimed finish and land. Returns True when this stop
    stopped the ask, False when it was already stopped (its first cause stands and
    nothing changes). Raises ``AskAlreadyFinished`` when nothing is left to grade.

    The ask reads stopped at once while claimed rows are still landing: a reader
    keeps reading until no row is pending, not until the status leaves running."""
    with transaction.atomic():
        ask = _lock_ask(ask_id)
        if ask is None or ask.status == SimulateAsk.Status.FINISHED:
            raise AskAlreadyFinished
        if ask.status == SimulateAsk.Status.STOPPED:
            return False
        # Nothing left to grade: the ask is closed as finished, committed, and
        # the stop is refused after the transaction (a raise inside it would
        # undo the close).
        emptied = not _results().filter(ask_id=ask_id, state=RESULT.PENDING).exists()
        if emptied:
            _finish(ask_id)
        else:
            _stop_ask(ask_id, STOPPED_BY_PERSON)
            _results().filter(
                ask_id=ask_id, state=RESULT.PENDING, claimed_at__isnull=True
            ).update(
                state=RESULT.CANCELLED,
                cause=STOPPED_BY_PERSON,
                finished_at=timezone.now(),
            )
    if emptied:
        raise AskAlreadyFinished
    return True


# --- one grading ---------------------------------------------------------------------


def grade_row(row_id: str) -> str:
    """Grade one row at most once. Returns "taken" when another delivery has it or
    it is done, "busy" when the organisation is at its limit, else "done"."""
    row = _results().select_related("ask").filter(id=row_id).first()
    if row is None or row.state != RESULT.PENDING or row.claimed_at is not None:
        return "taken"
    if row.ask.status == SimulateAsk.Status.STOPPED:
        _results().filter(id=row.id, state=RESULT.PENDING, claimed_at=None).update(
            state=RESULT.CANCELLED,
            cause=row.ask.stop_cause,
            finished_at=timezone.now(),
        )
        return "done"
    claimed = _claim(row)
    if isinstance(claimed, str):
        return claimed
    try:
        fields = _grade(row)
    except EvaluationRateLimited:
        # A rolling window that resets by itself. Nothing was charged, and the
        # other rows may well go through: only this grading is closed.
        fields = {
            "state": RESULT.GRADING_ERROR,
            "cause": "rate_limited",
            "reason": _RATE_LIMITED,
        }
    except EvaluationDenied as denied:
        _stop(row, claimed, "credits" if is_usage_limit(denied) else "denied")
        return "done"
    except _CreditsRefused:
        _stop(row, claimed, "credits")
        return "done"
    except Exception as failed:  # noqa: BLE001 - logged; the row must close
        # Anything else after the claim still closes the row, so no claim is
        # left holding one of the organisation's places.
        logger.warning("simulate_ask_step_failed", error_type=type(failed).__name__)
        fields = {
            "state": RESULT.GRADING_ERROR,
            "cause": "step_failed",
            "reason": _GRADING_FAILED,
        }
    _write(row, claimed, **fields)
    return "done"


class _CreditsRefused(Exception):
    """The evaluator's usage log refused the call for credits or a resource limit."""


def _refused_for_credits(failed: Exception) -> bool:
    # run_eval_func raises ValueError("API call not allowed : ", status) when its
    # usage log row is not created as processing.
    from tfc.constants.api_calls import APICallStatusChoices

    args: tuple[Any, ...] = getattr(failed, "args", ())
    return (
        isinstance(failed, ValueError)
        and len(args) == 2
        and isinstance(args[0], str)
        and args[0].startswith("API call not allowed")
        and args[1]
        in (
            APICallStatusChoices.INSUFFICIENT_CREDITS.value,
            APICallStatusChoices.RESOURCE_LIMIT.value,
        )
    )


def _claim(row) -> datetime | str:
    """Take the row, committed, before anything is called: the organisation's
    gradings in flight are counted under a lock, so the limit holds across asks."""
    now = timezone.now()
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                [f"simulate-ask-org:{row.organization_id}"],
            )
        in_flight = (
            _results()
            .filter(
                organization_id=row.organization_id,
                origin=SimulateEvalResult.Origin.ASK,
                state=RESULT.PENDING,
                claimed_at__gt=now - GRADING_GIVE_UP,
            )
            .count()
        )
        if in_flight >= MAX_GRADING_AT_ONCE_PER_ORG:
            return "busy"
        taken = (
            _results()
            .filter(id=row.id, state=RESULT.PENDING, claimed_at__isnull=True)
            .update(claimed_at=now)
        )
    return now if taken else "taken"


def _grade(row) -> dict[str, Any]:
    """The fields of the graded row. Reads the call's evidence again now, and
    stores what it read."""
    question = row.question_definition
    inputs = [(key, Kind(kind)) for key, kind in question["inputs"]]
    call = (
        CallExecution._base_manager.select_related("test_execution__run_test")
        .filter(id=row.call_execution_id)
        .first()
    )
    if call is None:
        return {"state": RESULT.UNMEASURED, "cause": "calls_gone"}
    try:
        read = read_call_evidence(
            call,
            [kind for _, kind in inputs],
            organization_id=row.organization_id,
            workspace_id=row.workspace_id,
        )
    except CallNotInWorkspace:
        return {"state": RESULT.UNMEASURED, "cause": "not_found"}
    except CallDeleted:
        return {"state": RESULT.UNMEASURED, "cause": "calls_gone"}
    evidence = {
        kind.value: {
            "state": item.state.value,
            "cause": item.cause.value if item.cause else None,
            "source": item.source,
            "digest": item.digest,
            "cut": item.cut,
            "marks": list(item.marks),
            "note": storable_note(item.note),
        }
        for kind, item in read.items()
    }
    for item in read.values():
        if item.state == State.NOT_CAPTURED:
            return {
                "state": RESULT.UNMEASURED,
                "cause": item.cause.value if item.cause else "not_captured",
                "evidence": evidence,
            }
    for kind, item in read.items():
        if item.state == State.NOT_APPLICABLE:
            return {
                "state": RESULT.NOT_APPLICABLE,
                "cause": kind.value,
                "evidence": evidence,
            }
    values = {key: _as_text(read[kind].content) for key, kind in inputs}
    from evaluations.engine.version_switch import build_from_version_enabled
    from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion

    template = EvalTemplate.no_workspace_objects.filter(
        id=question["eval_template_id"], deleted=False
    ).first()
    # The current version is read once: the check below, the size check and the
    # evaluator all read the same one, so a new version in between cannot slip in.
    build_from_version = build_from_version_enabled()
    current = (
        None if template is None else EvalTemplateVersion.objects.get_default(template)
    )
    effective = (
        None
        if template is None
        else _effective_template(
            template, current, build_from_version=build_from_version
        )
    )
    if (
        template is None
        or effective is None
        or not _as_launched(
            template,
            question,
            row.organization_id,
            row.workspace_id,
            current_version=current,
            effective_template=effective,
        )
    ):
        # The template is in the org's library, so it can be edited or deleted
        # while the ask runs. The question is graded only as it was launched.
        return {
            "state": RESULT.GRADING_ERROR,
            "cause": "question_changed",
            "reason": "This question's evaluator was changed or deleted after the "
            "ask started, so it wasn't graded.",
            "evidence": evidence,
        }
    if _too_large(
        question["model"] or "",
        effective,
        values,
        question["criteria"],
        row.organization_id,
        (question.get("runtime_config") or {}).get("run_config"),
    ):
        return {"state": RESULT.UNMEASURED, "cause": "too_large", "evidence": evidence}
    organization = row.ask.organization
    # The row's id travels into the evaluator's log row, so a row closed as a dead
    # worker's can still name the call that was charged.
    # Branch on runtime_config so pre-stopgap rows carrying eval_config_id alone still
    # grade with question["model"].
    if "runtime_config" in question:
        run_config: dict[str, Any] = copy.deepcopy(question.get("runtime_config") or {})
        run_config[ROW_ID_KEY] = str(row.id)
        passed_model = question.get("config_model")
        passed_kb_id = question.get("kb_arg")
    else:
        run_config = {
            "run_config": {"model": question["model"]},
            ROW_ID_KEY: str(row.id),
        }
        passed_model = question["model"]
        passed_kb_id = None
    if question["criteria"] != question.get("own_criteria", question["criteria"]):
        # A configured eval's block: sent with this grading, not saved on the
        # template. The evaluator reads a rule prompt it is given over the
        # template's own, and its version holds none (checked when defined).
        run_config["config"] = {"rule_prompt": question["criteria"]}
    # The version checked above, handed on so the evaluator builds from it and does
    # not read the current version again.
    pinned = {"resolved_version": current} if build_from_version else {}
    try:
        result = run_eval_func(
            run_config,
            dict(values),
            effective,
            organization,
            model=passed_model,
            kb_id=passed_kb_id,
            workspace=row.ask.workspace,
            source=EVAL_SOURCE,
            input_data_types=dict.fromkeys(values, "text"),
            # Ground-truth and feedback examples would join the measured message
            # past the size check, so an ask's grading carries none: what was
            # measured is what is sent. An eval with examples can then answer
            # differently here than in a run.
            with_examples=False,
            # An ask's inputs are read as text, for either kind of question.
            read_inputs_as_text=True,
            **pinned,
        )
    except EvaluationDenied:
        raise
    except Exception as failed:  # noqa: BLE001 - every failure is a grading_error
        if _refused_for_credits(failed):
            raise _CreditsRefused() from None
        return {**_failure(failed), "evidence": evidence}
    if not isinstance(result, dict):
        # A string answer is a refusal of the call itself (usage, rate).
        return {
            "state": RESULT.GRADING_ERROR,
            "cause": "evaluator_refused",
            "reason": "The evaluator refused this grading.",
            "evidence": evidence,
        }
    # The shared formatter's choice answer: {"score": ..., "choice": ...}.
    output = result.get("output")
    output = output if isinstance(output, dict) else {}
    label = output.get("choice")
    score = output.get("score")
    if not isinstance(label, str) or label not in (effective.choice_scores or {}):
        return {
            "state": RESULT.GRADING_ERROR,
            "cause": "answer_unreadable",
            "reason": _GRADING_FAILED,
            "evaluator_log_id": result.get("log_id"),
            "evidence": evidence,
        }
    return {
        "state": RESULT.ANSWERED,
        "label": label,
        "score": float(score) if isinstance(score, (int, float)) else None,
        "reason": format_ask_reason(
            result.get("reason"),
            label=label,
            metadata=result.get("metadata"),
        ),
        "confidence": _confidence(result.get("metadata")),
        "evaluator_log_id": result.get("log_id"),
        "evidence": evidence,
    }


def _as_launched(
    template,
    question: Mapping[str, Any],
    organization_id,
    workspace_id,
    *,
    current_version: Any = _READ_VERSION,
    effective_template: Any = None,
) -> bool:
    """Whether the template still grades what the launch saved: every field the
    library can change in place, and its current version and version model. When
    evaluators build from their saved version, the fields are read as of that
    version, so an unsaved edit on the row is not a change, and a new version or an
    edit to it is. ``current_version`` and ``effective_template`` are what the caller
    read already."""
    from model_hub.models.evals_metric import EvalTemplateVersion

    current = (
        EvalTemplateVersion.objects.get_default(template)
        if current_version is _READ_VERSION
        else current_version
    )
    effective = (
        effective_template
        if effective_template is not None
        else _effective_template(template, current)
    )
    expected_template_model = question.get("template_model", question["model"])
    version_model_matches = (
        question.get("eval_config_id") is None
        or "version_model" not in question
        or (None if current is None else current.model) == question["version_model"]
    )
    return (
        # Still one the run offer shows this workspace: the organisation's own or a
        # system template, in this workspace or none, and not a draft.
        _offered_templates(organization_id, workspace_id)
        .filter(id=template.id)
        .exists()
        # The criteria may be held by the current version, outside the digest.
        and _own_criteria(effective, current)[0]
        == question.get("own_criteria", question["criteria"])
        and effective.model == expected_template_model
        and list(_labels_of(effective)) == list(question["labels"])
        and template_digest(effective) == question.get("template_digest")
        and (None if current is None else current.version_number)
        == question["template_version"]
        and version_model_matches
    )


def _as_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return json.dumps(content, ensure_ascii=False, default=str)


_RAW_CHOICE_REASON_RE = re.compile(
    r'^(?P<model>.+?) chose "(?P<label>.+)" '
    r"\(probability (?P<prob>\d+(?:\.\d+)?)\)$"
)
_RAW_NOUL_REASON_RE = re.compile(
    r"^(?P<model>.+?) probability (?P<prob>\d+(?:\.\d+)?) vs threshold "
    r"(?P<threshold>\d+(?:\.\d+)?) → (?P<verdict>Pass|Fail)(?P<rev> \(reversed\))?$"
)
_RAW_SCORE_REASON_RE = re.compile(
    r"^(?P<model>.+?) scored level (?P<level>.+) "
    r"\(normalized (?P<norm>\d+(?:\.\d+)?)\)$"
)
_BORDERLINE_CONFIDENCE_THRESHOLD = 0.70


def _confidence_band(probability: float) -> str:
    if probability >= 0.90:
        return "high confidence"
    if probability >= _BORDERLINE_CONFIDENCE_THRESHOLD:
        return "moderate confidence"
    return "borderline confidence"


def _parse_metadata_dict(metadata: Any) -> dict[str, Any] | None:
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            return None
    return metadata if isinstance(metadata, dict) else None


def _decision_distribution(metadata: Any) -> dict[str, float] | None:
    parsed = _parse_metadata_dict(metadata)
    if parsed is None:
        return None
    for key in ("jev", "decision"):
        block = parsed.get(key)
        if not isinstance(block, dict):
            continue
        dist = block.get("distribution")
        if isinstance(dist, dict) and dist:
            cleaned = {
                str(k): float(v) for k, v in dist.items() if isinstance(v, (int, float))
            }
            if cleaned:
                return cleaned
    return None


def format_ask_reason(
    reason: str | None,
    *,
    label: str | None = None,
    metadata: Any = None,
) -> str | None:
    """Format raw typed-evaluator summary strings into human-readable Ask "Why" copy.

    Free-text rationales from LLM judges are returned unchanged. Raw machine strings
    such as ``Jev chose "Yes" (probability 0.54)`` are rewritten to avoid the
    unintroduced internal model name, express confidence as a percentage with a clear
    confidence band, and include the option breakdown when available.
    """
    if not isinstance(reason, str):
        return reason
    stripped = reason.strip()
    if not stripped:
        return reason

    choice_match = _RAW_CHOICE_REASON_RE.match(stripped)
    if choice_match:
        chosen = label or choice_match.group("label")
        prob = float(choice_match.group("prob"))
        pct = f"{prob * 100:.0f}%"
        band = _confidence_band(prob)
        dist = _decision_distribution(metadata)
        if dist and len(dist) > 1:
            ordered = sorted(dist.items(), key=lambda item: (-item[1], item[0]))
            breakdown = ", ".join(f"{opt} {p * 100:.0f}%" for opt, p in ordered)
            return (
                f'The evaluator selected "{chosen}" ({pct}, {band}: {breakdown}). '
                "No text rationale is returned for typed questions."
            )
        return (
            f'The evaluator selected "{chosen}" ({pct}, {band}). '
            "No text rationale is returned for typed questions."
        )

    noul_match = _RAW_NOUL_REASON_RE.match(stripped)
    if noul_match:
        prob = float(noul_match.group("prob"))
        threshold = float(noul_match.group("threshold"))
        verdict = noul_match.group("verdict")
        rev = " (reversed)" if noul_match.group("rev") else ""
        band = _confidence_band(max(prob, 1.0 - prob))
        return (
            f"The evaluator scored {prob * 100:.0f}% ({band}) "
            f"against the {threshold * 100:.0f}% threshold → {verdict}{rev}."
        )

    score_match = _RAW_SCORE_REASON_RE.match(stripped)
    if score_match:
        level = score_match.group("level")
        norm = float(score_match.group("norm"))
        return f"The evaluator scored level {level} ({norm * 100:.0f}% normalized)."

    return reason


def _confidence(metadata: Any) -> float | None:
    parsed = _parse_metadata_dict(metadata)
    if parsed is None:
        return None
    for key in ("jev", "decision"):
        value = (parsed.get(key) or {}).get("confidence")
        if isinstance(value, (int, float)):
            return float(value)
    return None


def _too_large(
    model: str,
    template,
    values: Mapping[str, str],
    criteria: str,
    organization_id: Any = None,
    run_config: Mapping[str, Any] | None = None,
) -> bool:
    """Whether the request the evaluator would build is over its limits. Built with
    that evaluator's own functions and limits, so nothing here copies a number; over
    the limit, it is never sent."""
    config = template.config or {}
    if config.get("eval_type_id") == AGENT_EVALUATOR:
        # The template's own format, as the shared entry hands it to the evaluator.
        template_format = config.get("template_format", "mustache")
        if not agent_judge_is_v2(organization_id):
            return agent_message_too_large(criteria, values, template_format)
        return agent_message_too_large(
            criteria,
            values,
            template_format,
            organization_id=organization_id,
            model=model or config.get("model"),
            agent_mode=(run_config or {}).get("agent_mode") or config.get("agent_mode"),
        )
    return decision_input_too_large(model, template, values)


# An evaluator failure, by its code. Only the code and the evaluator's own
# user-facing words are kept, never an exception's text.
_UNMEASURED_CODES = {
    "JEV_INPUT_TOO_LARGE": "too_large",
    "DECISION_INPUT_TOO_LARGE": "too_large",
    "JEV_MISSING_VARIABLE": "input_missing",
}
_GRADING_FAILED = "The evaluator couldn't finish this grading."
_RATE_LIMITED = "The evaluator's rate limit was reached. Ask again in a little while."


def _failure(failed: Exception) -> dict[str, Any]:
    if input_too_large_refusal(failed) is not None:
        # The agent evaluator refused the input before any model call, as the
        # ask's own size check would have: too large to grade, not a failure.
        return {"state": RESULT.UNMEASURED, "cause": "too_large"}
    described = describe_jev_error(failed)
    if not described:
        logger.warning("simulate_ask_grading_failed", error_type=type(failed).__name__)
        return {
            "state": RESULT.GRADING_ERROR,
            "cause": "evaluator_failed",
            "reason": _GRADING_FAILED,
        }
    code = described.get("code") or "evaluator_failed"
    if code in _UNMEASURED_CODES:
        return {"state": RESULT.UNMEASURED, "cause": _UNMEASURED_CODES[code]}
    return {
        "state": RESULT.GRADING_ERROR,
        "cause": code,
        "reason": described.get("message") or _GRADING_FAILED,
    }


def _update_claimed(row, claimed, fields) -> int:
    updated: int = (
        _results()
        .filter(id=row.id, state=RESULT.PENDING, claimed_at=claimed)
        .update(**fields, finished_at=timezone.now())
    )
    return updated


def _write(row, claimed, **fields) -> None:
    try:
        written = _update_claimed(row, claimed, fields)
    except DatabaseError:
        # The grading was charged: its answer is written once more, on a fresh
        # connection if the first was lost. The update names the row's claim and
        # only a pending row, so a second try can never overwrite a closed one.
        logger.warning("simulate_ask_result_write_retried", row_id=str(row.id))
        if not connection.in_atomic_block:
            connection.close_if_unusable_or_obsolete()
        written = _update_claimed(row, claimed, fields)
    if not written:
        # Closed as a dead worker's row meanwhile; that row stands, but it names
        # the evaluator's log row, since this grading was charged.
        logger.warning("simulate_ask_result_already_closed", row_id=str(row.id))
        # A failed grading carries no log id, though the evaluator may have logged
        # (and charged) the call before it failed: look it up.
        log_id = fields.get("evaluator_log_id") or _logged_call(
            row.id, row.organization_id, _template_id(row.question_definition)
        )
        if log_id:
            _results().filter(id=row.id, evaluator_log_id__isnull=True).update(
                evaluator_log_id=log_id
            )


def _stop(row, claimed, cause: str) -> None:
    """A denial or credits that ran out stop the ask: this grading and every one
    not yet run are cancelled. Nothing was charged for them. An ask already
    stopped keeps its first cause; this grading still says its own."""
    now = timezone.now()
    with transaction.atomic():
        _lock_ask(row.ask_id)
        standing = _stop_ask(row.ask_id, cause)
        _results().filter(id=row.id, state=RESULT.PENDING, claimed_at=claimed).update(
            state=RESULT.CANCELLED, cause=cause, finished_at=now
        )
        _results().filter(
            ask_id=row.ask_id, state=RESULT.PENDING, claimed_at__isnull=True
        ).update(state=RESULT.CANCELLED, cause=standing or cause, finished_at=now)


# --- reading -----------------------------------------------------------------------


def result_counts(ask: SimulateAsk) -> dict[str, dict[str, Any]]:
    """For each question: requested, the six counts, pending, the calls gone since
    (a call, run or run test deleted: its rows are left out), and the rate with its
    denominator (answers only; errors and unmeasured are never in it)."""
    return results_counts([ask])[ask.id]


def results_counts(asks: Sequence[SimulateAsk]) -> dict[Any, dict[str, dict[str, Any]]]:
    """``result_counts`` for each of ``asks``, by ask id, in one grouped query."""
    deleted = (
        Q(call_execution__deleted=True)
        | Q(call_execution__test_execution__deleted=True)
        | Q(call_execution__test_execution__run_test__deleted=True)
    )
    grouped = (
        _results()
        .filter(ask_id__in=[ask.id for ask in asks])
        .annotate(gone=Case(When(deleted, then=Value(True)), default=Value(False)))
        .values("ask_id", "question_key", "state", "label", "gone")
        .annotate(rows=Count("id"))
        .order_by()
    )
    by_question: dict[tuple[Any, str], Counter] = {}
    labels: dict[tuple[Any, str], Counter] = {}
    gone: Counter = Counter()
    for row in grouped:
        key = (row["ask_id"], row["question_key"])
        if row["gone"]:
            gone[key] += row["rows"]
            continue
        by_question.setdefault(key, Counter())[row["state"]] += row["rows"]
        if row["state"] == RESULT.ANSWERED and row["label"] is not None:
            labels.setdefault(key, Counter())[row["label"]] += row["rows"]
    every: dict[Any, dict[str, dict[str, Any]]] = {}
    for ask in asks:
        requested = len(ask.selection.get("call_ids") or [])
        counts = {}
        for question in ask.questions:
            key = (ask.id, question["key"])
            seen = by_question.get(key, Counter())
            counts[question["key"]] = {
                "requested": requested,
                **{state.value: seen.get(state.value, 0) for state in COUNTED_STATES},
                "pending": seen.get(RESULT.PENDING.value, 0),
                "calls_gone": gone.get(key, 0),
                "rate": {
                    "answered": seen.get(RESULT.ANSWERED.value, 0),
                    "labels": dict(labels.get(key, Counter())),
                },
            }
        every[ask.id] = counts
    return every


def _results():
    return SimulateEvalResult._base_manager.all()


def _asks():
    return SimulateAsk._base_manager.all()
