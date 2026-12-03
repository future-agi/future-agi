"""Checking and launching an ask about one run's calls.

``check_run_ask`` freezes the selection, counts what each question would read, and
runs Instant Eval's gate; it writes nothing and calls no model. ``launch_run_ask``
launches only what the person accepted: a selection whose number of calls changed
since the check is refused, and the ask engine refuses a changed cost.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from django.db import IntegrityError
from django.db.models import QuerySet

from model_hub.models.evals_metric import EvalTemplate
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
) -> EvalTemplate:
    """The template a request's ``configured_eval`` names, among the templates the run
    offer shows this workspace and no others. A run's own eval config id must belong to
    this run's run test, and name the same eval as the name sent."""
    not_found = LaunchRefused("not_found", "This eval can't be found.")
    from simulate.services import harness_evals

    offered = ask_engine._offered_templates(organization.id, workspace_id)
    name = str(reference["name"])
    config_id = reference.get("eval_config_id")
    template: EvalTemplate | None
    if config_id is not None:
        template_id = (
            SimulateEvalConfig.objects.filter(
                id=config_id, run_test_id=execution.run_test_id, deleted=False
            )
            .values_list("eval_template_id", flat=True)
            .first()
        )
        template = (
            None if template_id is None else offered.filter(id=template_id).first()
        )
        if template is not None and template.name != name:
            template = None
    else:
        # A name is not unique: the tenant's own eval wins over a system one.
        template = harness_evals._pick_winner(list(offered.filter(name=name)))
    if template is None:
        raise not_found
    return template


def _one_definition(
    key: str,
    one: Mapping[str, Any],
    *,
    execution: TestExecution,
    organization: Any,
    workspace_id: Any,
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
    template = _offered_template(
        reference,
        execution=execution,
        organization=organization,
        workspace_id=workspace_id,
    )
    config_id = reference.get("eval_config_id")
    return ask_engine.configured_eval(
        key,
        template,
        modality=run_modality(execution),
        mapping=one["mapping"],
        eval_config_id=None if config_id is None else str(config_id),
    )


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
    return {**shown, "refusal": refusal}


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
    definitions: Sequence[ask_engine.Definition],
    selection: dict,
) -> SimulateAsk | None:
    """The ask this run already launched under ``launch_key``, or None.

    ``asks`` is this run's asks as the person may read them. A key that launched
    other calls or other questions is refused: it was not this launch."""
    ask = asks.filter(launch_key=launch_key).first()
    if ask is None:
        return None
    launched = ask.selection or {}
    same_calls = launched.get("kind") == selection["kind"] and (
        selection["kind"] != "calls"
        or sorted(launched.get("call_ids") or ())
        == sorted(str(one) for one in selection.get("call_ids") or ())
    )
    # Each stored question is its definition plus what the launch filled in: a
    # typed question's saved template, its version. The rest must be the same.
    stored = ask.questions or []
    wanted = [_as_sent(definition) for definition in definitions]
    same_questions = len(stored) == len(wanted) and all(
        {key: question.get(key) for key in one} == one
        for question, one in zip(stored, wanted, strict=True)
    )
    if not (same_calls and same_questions):
        raise launch_key_reused()
    return ask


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
        )
    except IntegrityError as error:
        if "uniq_simulate_ask_org_launch_key" not in str(error):
            raise
        raise LaunchKeyTaken from error
