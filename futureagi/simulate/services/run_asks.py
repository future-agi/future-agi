"""Checking and launching an ask about one run's calls.

``check_run_ask`` freezes the selection, counts what each question would read, and
runs Instant Eval's gate; it writes nothing and calls no model. ``launch_run_ask``
launches only what the person accepted: a selection whose number of calls changed
since the check is refused, and the ask engine refuses a changed cost.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import structlog
from django.db import IntegrityError
from django.db.models import QuerySet

from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from simulate.models.agent_definition import AgentDefinition
from simulate.models.ask import SimulateAsk
from simulate.models.eval_config import SimulateEvalConfig
from simulate.models.test_execution import TestExecution
from simulate.services import ask_engine
from simulate.services.ask_selection import (
    FrozenSelection,
    LaunchRefused,
    SelectionKind,
    SelectionRefused,
    check_before_launch,
    freeze_selection,
    launch_gate,
)
from simulate.services.call_evidence import ASK_ONLY_KEYS, Kind

logger = structlog.get_logger(__name__)


def run_modality(execution: TestExecution) -> str:
    """``voice`` or ``text``: which sources of a call a configured eval's keys can read
    on this run, as the run's own eval offer decides it."""
    job = getattr(execution, "hosted_harness_job", None)
    if job is not None:
        from simulate.services.harness_environment import eval_modality

        return eval_modality(job)
    agent = execution.agent_definition
    voice = (
        agent is not None and agent.agent_type == AgentDefinition.AgentTypeChoices.VOICE
    )
    return "voice" if voice else "text"


def _offered_template(
    reference: Mapping[str, Any],
    *,
    execution: TestExecution,
    organization: Any,
    workspace_id: Any,
) -> tuple[EvalTemplate, SimulateEvalConfig | None]:
    """The template a request's ``configured_eval`` names, among the templates the run
    offer shows this workspace and no others. A run's own eval config id must belong to
    this run's run test, and name the same eval as the name sent."""
    not_found = LaunchRefused("not_found", "This eval can't be found.")
    from simulate.services import harness_evals

    offered = ask_engine._offered_templates(organization.id, workspace_id)
    name = str(reference["name"])
    config_id = reference.get("eval_config_id")
    template: EvalTemplate | None
    eval_config: SimulateEvalConfig | None = None
    if config_id is not None:
        eval_config = ask_engine.scoped_eval_config(
            config_id, run_test_id=execution.run_test_id
        )
        template = (
            None
            if eval_config is None
            else offered.select_related("organization", "workspace")
            .filter(id=eval_config.eval_template_id)
            .first()
        )
        if template is not None and template.name != name:
            template = None
    else:
        # A name is not unique: the tenant's own eval wins over a system one.
        template = harness_evals._pick_winner(list(offered.filter(name=name)))
    if template is None:
        raise not_found
    return template, eval_config


def _one_definition(
    key: str,
    one: Mapping[str, Any],
    *,
    execution: TestExecution,
    organization: Any,
    workspace_id: Any,
    workspace_loader: Callable[[], Any],
) -> ask_engine.Definition:
    if one.get("configured_eval") is None:
        return ask_engine.typed_question(
            key,
            one["question"],
            kinds=one["kinds"],
            answer_type=one["answer_type"],
            labels=one.get("labels") or (),
            descriptions=one.get("descriptions") or None,
        )
    if one.get("kinds") is not None:
        # The mapping's values are the eval's kinds: a second list would be a
        # second source of them.
        raise LaunchRefused(
            "mapping_kinds_sent",
            "An eval's kinds come from its mapping. Send the mapping alone.",
        )
    reference = one["configured_eval"]
    template, eval_config = _offered_template(
        reference,
        execution=execution,
        organization=organization,
        workspace_id=workspace_id,
    )
    workspace = None if eval_config is None else workspace_loader()
    return ask_engine.configured_eval(
        key,
        template,
        modality=run_modality(execution),
        mapping=one["mapping"],
        eval_config=eval_config,
        organization=organization,
        workspace=workspace,
    )


def _kind_value(kind: Kind | None) -> str | None:
    """A kind as the listing sends it: its value, or null."""
    return None if kind is None else kind.value


def _input_label(key: str, modality: str) -> str:
    """What a key is called on the page: the run offer's own name for what fills it
    (the eval table's source), or the ask reader's name for a kind only an ask fills,
    or the key itself where the server has no name for it."""
    from simulate.services import harness_evals

    if key in ASK_ONLY_KEYS:
        return ask_engine.KIND_LABELS[ASK_ONLY_KEYS[key]]
    source = harness_evals.source_for_key(key, modality)
    return harness_evals._LABEL_BY_SOURCE.get(source, key) if source else key


def _listed_templates(
    offered: QuerySet[EvalTemplate], applied: Mapping[Any, Any]
) -> list[list[EvalTemplate]]:
    """For each name the check could resolve, the templates to try in order: the
    template applied to the run, which is the one its name stands for (the check takes
    it by its config id), then the winner of the name as the check resolves a name
    sent alone. The winner stands in when the applied one is refused, so a name the
    check accepts is not dropped."""
    from simulate.services import harness_evals

    rank = {template_id: index for index, template_id in enumerate(applied)}
    by_name: dict[str, list[EvalTemplate]] = {}
    for template in offered:
        by_name.setdefault(str(template.name or ""), []).append(template)
    chosen = []
    for candidates in by_name.values():
        on_run = [one for one in candidates if one.id in applied]
        winner = harness_evals._pick_winner(candidates)
        tries = []
        if on_run:
            # Applied configs are read oldest first, so the first of them stands.
            tries.append(min(on_run, key=lambda one: rank[one.id]))
        if winner is not None and winner not in tries:
            tries.append(winner)
        if tries:
            chosen.append(tries)
    return chosen


def _listing_entry(
    template: EvalTemplate,
    applied: Mapping[Any, Any],
    versions: Mapping[Any, Any],
    modality: str,
) -> dict[str, Any] | None:
    """One template as the listing shows it, or None when the check would not take it
    (or when reading it fails: one template's fault must not fail every listing)."""
    from simulate.services import harness_evals

    try:
        current = versions.get(template.id)
        # As the evaluator would build it: when it builds from the saved version,
        # an unsaved edit on the row neither hides the eval nor changes its inputs.
        template = ask_engine._effective_template(template, current)
        keys = harness_evals._required_keys(template)
        suggested = {key: ask_engine.suggested_kind(key, modality) for key in keys}
        ask_engine.configured_eval(
            "q1",
            template,
            modality=modality,
            # Whether an eval is accepted does not depend on what its inputs
            # read, so each is given a kind the step can send.
            mapping={key: kind or Kind.TRANSCRIPT for key, kind in suggested.items()},
            current_version=current,
        )
    except LaunchRefused:
        return None
    except Exception:
        # Only the id is logged: nothing a person wrote.
        logger.exception(
            "simulate_ask_listing_template_failed", template_id=str(template.id)
        )
        return None
    return {
        "name": str(template.name or ""),
        "description": str(template.description or ""),
        "eval_config_id": applied.get(template.id),
        "inputs": [
            {
                "key": key,
                "label": _input_label(key, modality),
                "kind": _kind_value(suggested[key]),
            }
            for key in keys
        ],
    }


def list_run_evaluations(
    execution: TestExecution, *, organization: Any, workspace_id: Any
) -> dict[str, Any]:
    """The evaluations an ask over this run can use, as the check accepts them.

    An evaluation is listed when ``ask_engine.configured_eval`` accepts it for some
    mapping: the one function the check and the launch build a configured question
    with, so no second rule decides it. Each is given every input it declares, in
    the order it declares them, with the kind that input starts on (or none). The
    ones applied to this run's environment come first and carry their config id,
    then the rest by name. Without the agent evaluator's code nothing can be asked:
    the list is empty and says why, with the check's own refusal.

    One request reads the offered templates, the run's configs and every current
    version in a fixed number of queries, whatever the number of evaluations."""
    try:
        ask_engine.refuse_without_agent_evaluator()
    except LaunchRefused as refused:
        return {
            "evaluations": [],
            "unavailable": {"code": refused.code, "message": refused.message},
        }
    modality = run_modality(execution)
    offered = ask_engine._offered_templates(organization.id, workspace_id)
    applied: dict[Any, Any] = {}
    from simulate.services import harness_evals

    # The rows the run grades with: a row with no mapping is a column the
    # harness's own ingestion made, not an evaluation the person applied.
    configs = (
        harness_evals.runnable_eval_configs(
            execution.run_test_id, exclude_no_recordings=False
        )
        .order_by("created_at", "id")
        .values_list("id", "eval_template_id")
    )
    for config_id, template_id in configs:
        applied.setdefault(template_id, config_id)
    tries = _listed_templates(offered, applied)
    from evaluations.engine.version_switch import build_from_version_enabled

    # Only an agent evaluator reaches the criteria the version holds; the rest are
    # refused before it. When evaluators build from the saved version, the version
    # says which kind of evaluator a template is, so every one is read.
    versions = EvalTemplateVersion.objects.get_defaults(
        [one for each in tries for one in each]
        if build_from_version_enabled()
        else [
            one
            for each in tries
            for one in each
            if (one.config or {}).get("eval_type_id") == ask_engine.AGENT_EVALUATOR
        ]
    )
    listed = []
    for each in tries:
        for template in each:
            entry = _listing_entry(template, applied, versions, modality)
            if entry is not None:
                listed.append(entry)
                break
    listed.sort(key=lambda one: (one["eval_config_id"] is None, one["name"]))
    return {"evaluations": listed, "unavailable": None}


def question_definitions(
    questions: Sequence[Mapping[str, Any]],
    *,
    execution: TestExecution,
    organization: Any,
    workspace_id: Any,
) -> list[ask_engine.Definition]:
    """The questions, keyed q1..q5 in the order they were asked: a typed question as
    typed, a configured eval as its template read through the person's mapping."""
    definitions: list[ask_engine.Definition] = []
    workspace_cache: list[Any] = []

    def load_workspace() -> Any:
        if not workspace_cache:
            workspace_cache.append(ask_engine._workspace(workspace_id))
        return workspace_cache[0]

    for index, one in enumerate(questions, start=1):
        key = f"q{index}"
        try:
            definitions.append(
                _one_definition(
                    key,
                    one,
                    execution=execution,
                    organization=organization,
                    workspace_id=workspace_id,
                    workspace_loader=load_workspace,
                )
            )
        except SelectionRefused as refused:
            # Whichever question is refused is named, so the page can show it
            # beside that question. The one place the key is added.
            refused.details.setdefault("question", key)
            raise
    return definitions


def freeze_run_selection(
    execution: TestExecution,
    selection: dict,
    *,
    organization_id: Any,
    workspace_id: Any,
    asked_by_id: Any,
) -> FrozenSelection:
    """The whole run, or the ticked calls, which must be this run's."""
    return freeze_selection(
        kind=SelectionKind(selection["kind"]),
        organization_id=organization_id,
        workspace_id=workspace_id,
        run_ids=[str(execution.id)],
        note=selection.get("note") or "",
        call_ids=[str(one) for one in selection.get("call_ids") or ()],
        asked_by_id=asked_by_id,
    )


def check_run_ask(
    selection: FrozenSelection,
    definitions: Sequence[ask_engine.Definition],
    *,
    organization: Any,
) -> dict[str, Any]:
    """The check's counts and cost, with ``refusal`` saying why the launch would
    be refused now (or None). A refusal about the selection itself is raised."""
    # The same questions and gate as the launch (ask_engine.launch_ask), so the
    # check never says yes to what the launch would refuse.
    questions = [definition.as_question() for definition in definitions]
    shown = check_before_launch(
        selection,
        questions,
        organization=organization,
        workspace_id=selection.workspace_id,
    )
    try:
        launch_gate(
            organization=organization,
            workspace_id=selection.workspace_id,
            questions=questions,
            answers=shown["answers"],
            priced_answers=sum(
                one["ready"]
                for question, one in zip(questions, shown["questions"], strict=True)
                if not question.priced_by_use
            ),
        )
        refusal = None
    except LaunchRefused as refused:
        refusal = {"code": refused.code, "message": refused.message}
    checked_questions = [
        {**one, "fingerprint": definition.launch_fingerprint()}
        for definition, one in zip(definitions, shown["questions"], strict=True)
    ]
    return {**shown, "questions": checked_questions, "refusal": refusal}


def launch_key_reused() -> LaunchRefused:
    return LaunchRefused(
        "launch_key_reused",
        "This launch was already used for a different question. Check it again.",
    )


class LaunchKeyTaken(Exception):
    """Another launch under the same key saved first."""


def earlier_launch(
    asks: QuerySet[SimulateAsk],
    launch_key: uuid.UUID,
    sent: Sequence[Mapping[str, Any]],
    selection: dict,
    config_templates: Mapping[str, str | None] | None = None,
) -> SimulateAsk | None:
    """The ask this run already launched under ``launch_key``, or None.

    ``asks`` is this run's asks as the person may read them; ``sent`` is the
    request's questions as ``sent_questions`` reads them, without reading any
    eval again; ``config_templates`` is the eval each sent config id picks, by
    question key (``sent_config_templates``). A key that launched other calls or
    other questions, or an eval of the same name other than the one a config id
    picks, is refused: it was not this launch."""
    ask = asks.filter(launch_key=launch_key).first()
    if ask is None:
        return None
    launched = ask.selection or {}
    same_calls = launched.get("kind") == selection["kind"] and (
        selection["kind"] != "calls"
        or sorted(launched.get("call_ids") or ())
        == sorted(str(one) for one in selection.get("call_ids") or ())
    )
    stored = ask.questions or []
    same_questions = len(stored) == len(sent) and all(
        same_question(question, one) for question, one in zip(stored, sent, strict=True)
    )
    picked = config_templates or {}
    same_evals = same_questions and all(
        str(question.get("eval_template_id")) == picked[one["key"]]
        for question, one in zip(stored, sent, strict=True)
        if one["key"] in picked
    )
    if not (same_calls and same_evals):
        raise launch_key_reused()
    return ask


def sent_config_templates(
    execution: TestExecution, questions: Sequence[Mapping[str, Any]]
) -> dict[str, str | None]:
    """The eval each config id sent picks, by question key, read from this run's
    config rows and not from the eval (removed rows included, so a config removed
    since the launch still names its eval). An id that is not this run's picks
    nothing, which no launched question matches."""
    wanted = {
        f"q{index}": str(one["configured_eval"]["eval_config_id"])
        for index, one in enumerate(questions, start=1)
        if (one.get("configured_eval") or {}).get("eval_config_id") is not None
    }
    if not wanted:
        return {}
    rows = dict(
        SimulateEvalConfig.all_objects.filter(
            id__in=wanted.values(), run_test_id=execution.run_test_id
        ).values_list("id", "eval_template_id")
    )
    found = {str(config): str(template) for config, template in rows.items()}
    return {key: found.get(config) for key, config in wanted.items()}


def _stored_value(stored: Mapping[str, Any], key: str) -> Any:
    """``stored[key]``, or what a question stored before the key existed holds
    for it. Such a question is a configured eval exactly when it was read for a
    run's modality, which a typed question never is."""
    if key in stored:
        return stored[key]
    if key == "configured":
        return stored.get("modality") is not None
    return None


def same_question(stored: Mapping[str, Any], sent: Mapping[str, Any]) -> bool:
    """Whether a stored question is the one sent: every field the request
    carries is the same (inputs in any order); a key the stored question lacks
    reads as it did before the key was stored."""
    for key, value in sent.items():
        have = _stored_value(stored, key)
        if key == "inputs":
            have = sorted(list(pair) for pair in have or ())
            value = sorted(list(pair) for pair in value)
        if have != value:
            return False
    return True


def sent_questions(questions: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The request's questions as a repeat is matched to its launch, reading no
    eval: a typed question as its definition (made from the request alone), a
    configured eval as its name and its mapping. So an eval edited or deleted
    since the launch doesn't stop a repeat finding its ask."""
    sent: list[dict[str, Any]] = []
    for index, one in enumerate(questions, start=1):
        key = f"q{index}"
        reference = one.get("configured_eval")
        if reference is None:
            try:
                typed = ask_engine.typed_question(
                    key,
                    one["question"],
                    kinds=one["kinds"],
                    answer_type=one["answer_type"],
                    labels=one.get("labels") or (),
                    descriptions=one.get("descriptions") or None,
                )
            except SelectionRefused as refused:
                # Named as question_definitions names it.
                refused.details.setdefault("question", key)
                raise
            sent.append(_as_sent(typed))
            continue
        config_id = reference.get("eval_config_id")
        sent.append(
            {
                "key": key,
                "name": str(reference["name"]),
                "configured": True,
                "eval_config_id": None if config_id is None else str(config_id),
                "inputs": [
                    [str(name), str(kind)]
                    for name, kind in (one.get("mapping") or {}).items()
                ],
            }
        )
    return sent


def _as_sent(definition: ask_engine.Definition) -> dict[str, Any]:
    """The definition's fields as the person sent them; a typed question has no
    template until the launch saves one, so its template id is not compared."""
    fields = definition.as_json()
    if fields.get("eval_template_id") is None:
        fields.pop("eval_template_id", None)
    return fields


def launch_run_ask(
    selection: FrozenSelection,
    definitions: Sequence[ask_engine.Definition],
    *,
    accepted: dict,
    organization: Any,
    asked_by: Any,
    launch_key: uuid.UUID | None = None,
    definitions_built: bool = False,
) -> SimulateAsk:
    """Launches what the person accepted (``requested``, ``credits_estimate``, and
    ``answers``, which is required when a question is priced by use).

    Raises ``LaunchKeyTaken`` when a launch under the same key saved first;
    nothing of this one was saved or queued."""
    if len(selection.call_ids) != accepted["requested"]:
        raise LaunchRefused(
            "selection_changed",
            "The calls in this selection changed since it was checked. Check it again.",
            requested=len(selection.call_ids),
        )
    fingerprints = accepted.get("fingerprints")
    if fingerprints is None:
        if any(definition.eval_config_id is not None for definition in definitions):
            raise LaunchRefused(
                "fingerprints_required",
                "Confirm what the check showed for this evaluation before launching.",
            )
    else:
        if len(fingerprints) != len(definitions) or any(
            definition.eval_config_id is not None and fp is None
            for definition, fp in zip(definitions, fingerprints, strict=True)
        ):
            raise LaunchRefused(
                "fingerprints_required",
                "Confirm what the check showed for this evaluation before launching.",
            )
        for definition, expected_fp in zip(definitions, fingerprints, strict=True):
            if (
                expected_fp is not None
                and expected_fp != definition.launch_fingerprint()
            ):
                raise LaunchRefused(
                    "question_changed",
                    "This eval was changed. Choose it again.",
                )
    try:
        return ask_engine.launch_ask(
            selection,
            definitions,
            organization=organization,
            workspace_id=selection.workspace_id,
            asked_by=asked_by,
            accepted_credits=accepted["credits_estimate"],
            # A question priced by use has no estimate to hold the launch to, so the
            # number of answers it would make is held instead.
            accepted_answers=accepted.get("answers"),
            answers_required=any(
                definition.priced_by_use for definition in definitions
            ),
            launch_key=launch_key,
            rebuild=not definitions_built,
        )
    except IntegrityError as error:
        if "uniq_simulate_ask_org_launch_key" not in str(error):
            raise
        raise LaunchKeyTaken from error
