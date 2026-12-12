import pytest
from django.utils import timezone

from model_hub.models.evals_metric import EvalTemplateVersion
from simulate.services.ask_engine import save_question_template, typed_question
from simulate.services.call_evidence import Kind

# The grading runs the real decision-model evaluator, which ships in ee/.
pytest.importorskip("ee.jev.client")

pytestmark = pytest.mark.django_db


def test_p9_a_typed_questions_save_leaves_exactly_one_default(
    organization, workspace, user
):
    question = typed_question(
        "q1",
        "Do the agent's instructions forbid refunds over 100?",
        kinds=(Kind.AGENT_INSTRUCTIONS, Kind.SCENARIO, Kind.TOOL_CALLS),
    )
    template, version_number = save_question_template(
        question,
        organization=organization,
        workspace_id=workspace.id,
        user=user,
        at=timezone.now(),
    )

    live_versions = EvalTemplateVersion.objects.filter(
        eval_template=template, deleted=False
    )
    assert live_versions.count() == 1
    flagged = EvalTemplateVersion.objects.filter(
        eval_template=template, is_default=True, deleted=False
    )
    assert flagged.count() == 1
    assert flagged.get().version_number == version_number
