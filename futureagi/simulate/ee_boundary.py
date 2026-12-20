"""The one place the ask engine reaches into ``ee``.

Open code (``simulate.services.ask_engine``, ``simulate.services.ask_selection``)
imports from HERE, never from ``ee.*``. Each function gives the open build's
answer when the ``ee`` code it needs is absent, and says what that answer is.
The question asked here is whether the code is present (the evaluator, the
decision model's client, billing), not whether this install is licensed. What
may be asked is decided by the graders' own rules, asked through this module at
the check and again at the launch (``ask_selection.launch_gate``).

``_ee`` is the only import of ``ee`` in this module; every function goes
through it.
"""

from __future__ import annotations

import importlib
import json
from collections.abc import Mapping
from types import ModuleType
from typing import Any


def _ee(module: str) -> ModuleType | None:
    """``module`` imported, or None where the ``ee`` code is absent. Only the module
    itself (or one of its parents) being missing counts as absent: a dependency that
    a present module imports and cannot find is a packaging fault and is raised."""
    try:
        return importlib.import_module(module)
    except ModuleNotFoundError as exc:
        if not exc.name or not (
            module == exc.name or module.startswith(f"{exc.name}.")
        ):
            raise
        return None


# --- billing ------------------------------------------------------------------------


def eval_usage_check(organization_id: Any, api_call_type: str) -> Any:
    """Billing's usage check for an evaluator's call type, or None where billing is
    absent. Errors from billing itself are the caller's to handle."""
    metering = _ee("ee.usage.services.metering")
    if metering is None:
        return None
    return metering.check_usage(str(organization_id), api_call_type)


def is_usage_limit(denied: Exception) -> bool:
    """Whether an evaluation was denied because the organisation ran out of usage.
    False where billing is absent: nothing is metered there."""
    exceptions = _ee("ee.usage.exceptions")
    if exceptions is None:
        return False
    return isinstance(denied, exceptions.UsageLimitExceeded)


# --- the agent evaluator ----------------------------------------------------------------


def agent_evaluator_present() -> bool:
    """Whether a configured eval can be graded in this build. Grading takes
    ``AgentEvaluator`` from the evaluators' package
    (``agentic_eval.core_evals.fi_evals``), which falls back to a stub on any
    import error of that module or of the one beside it: this reads the same name,
    so the two cannot disagree, and it never raises."""
    from agentic_eval.core_evals import fi_evals

    return isinstance(fi_evals.AgentEvaluator, type)


def agent_message_too_large(
    criteria: str, values: Mapping[str, str], template_format: str
) -> bool:
    """Whether the agent evaluator would not grade this message as it is: a value
    over its context limit is windowed, and rendered criteria the evaluator's
    first-message fit refuses are never sent. Rendered and fitted with the
    evaluator's own functions, so this check and the grading cannot disagree.
    An ask carries no examples, so none are passed. False where the evaluator
    is absent: agent evals don't run there."""
    first_message = _ee("ee.evals.llm.agent_evaluator.context.first_message")
    evaluator = _ee("ee.evals.llm.agent_evaluator.evaluator")
    if first_message is None or evaluator is None:
        return False
    if any(len(value) > evaluator._MAX_CONTEXT_CHARS for value in values.values()):
        return True
    renderer = evaluator.AgentEvaluator(
        rule_prompt=criteria, template_format=template_format
    )
    rendered = renderer._render_prompt(list(values), dict(values), [])
    return bool(first_message.fit_first_message(prompt=rendered).refused)


def agent_run_deadline_seconds() -> float | None:
    """The agent evaluator's own wall-clock deadline for one run, read from it, or
    None where the evaluator is absent (nothing configured runs there)."""
    evaluator = _ee("ee.evals.llm.agent_evaluator.evaluator")
    if evaluator is None:
        return None
    return float(evaluator.AGENT_RUN_TIMEOUT_SECONDS)


def agent_criteria_read_context(criteria: str, data_injection: Any) -> bool:
    """Whether the agent evaluator would fill part of these criteria from context its
    caller passes: a {{call.x}}, {{row}}, {{span.x}}, {{trace.x}} or {{session.x}}
    reference, or a data-injection flag that asks for one. True where the evaluator
    is absent, so nothing is offered on a guess."""
    from common.utils.data_injection import normalize

    evaluator = _ee("ee.evals.llm.agent_evaluator.evaluator")
    if evaluator is None:
        return True
    if evaluator._detect_auto_context_roots(criteria or ""):
        return True
    flags = normalize(data_injection)
    return any(on for flag, on in flags.items() if flag != "variables_only")


# --- the graders' own rules ---------------------------------------------------------


def decision_model_refusal(model: str, organization_id: Any) -> tuple[str, str] | None:
    """Why the engine would refuse to grade with this decision model, as a code and
    a message, or None. It asks what the engine asks at grading
    (``evaluations.engine.instance``): the build must hold Jev's code, then, for a
    model billed as Jev, the organisation must be allowed Jev models. Both are
    answered by those rules as they stand, not decided here. Not a decision model:
    None (the caller refuses an unknown model itself)."""
    from evaluations.decision_models import is_decision_model, uses_jev_billing
    from evaluations.engine import instance
    from tfc.capabilities import service as capability_service
    from tfc.capabilities.errors import CapabilityDenied

    if not is_decision_model(model):
        return None
    try:
        instance.reject_jev_without_code()
    except CapabilityDenied as denied:
        return "JEV_UNAVAILABLE", str(denied.detail)
    if uses_jev_billing(model):
        try:
            capability_service.check_or_raise("jev_models", org_id=str(organization_id))
        except CapabilityDenied as denied:
            return "JEV_MODELS_DENIED", str(denied.detail)
    return None


# --- the decision model -----------------------------------------------------------------


def decision_input_too_large(
    model: str, template: Any, values: Mapping[str, str]
) -> bool:
    """Whether the decision model would refuse this input as too large, built with
    the decision model's own mapping, renderer and limits, so nothing here copies a
    number. False where the decision model's code is absent: it is not called there."""
    from evaluations.decision_models import get_decision_model, is_decision_model
    from tfc.ee_gates import is_jev_model

    rendering = _ee("ee.evals.llm.custom_prompt_evaluator.rendering")
    mapping_module = _ee("ee.jev.mapping")
    if rendering is None or mapping_module is None:
        return False
    if not is_decision_model(model):
        return False
    from jinja2 import StrictUndefined
    from jinja2.sandbox import SandboxedEnvironment

    config = {**(template.config or {}), "model": model}
    mapping = mapping_module.validate_jev_mapping(
        None,
        output=config.get("output"),
        choice_scores=template.choice_scores,
        multi_choice=False,
        config=config,
    )
    environment = SandboxedEnvironment(undefined=StrictUndefined)
    rendered = [
        rendering.render_prompt(
            config["rule_prompt"],
            dict(values),
            config.get("template_format", "mustache"),
            environment,
        )[0],
        "The state contains the input variables: " + ", ".join(values) + ".",
    ]
    question_id, question = mapping_module.build_question(mapping, rendered)
    state = mapping_module.build_state(dict(values))
    try:
        mapping_module.check_input_size(
            {"model": model, "state": state, "questions": {question_id: question}}
        )
    except mapping_module.JevMappingError:
        return True
    spec = get_decision_model(model)
    if spec is not None and not is_jev_model(model):
        state_text = (
            state
            if isinstance(state, str)
            else json.dumps(state, ensure_ascii=False, allow_nan=False)
        )
        return len(state_text.encode("utf-8")) > spec.max_state_bytes
    return False
