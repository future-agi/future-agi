import pytest
from django.utils import timezone

from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.services.eval_template_as_of import differing_graded_fields
from simulate.services.ask_engine import save_question_template, typed_question
from simulate.services.call_evidence import Kind

# The grading runs the real decision-model evaluator, which ships in ee/.
pytest.importorskip("ee.jev.client")

pytestmark = pytest.mark.django_db


def test_p9_a_typed_questions_save_gives_the_row_back(organization, workspace, user):
    before_count = 0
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
        eval_template_id=template.id, deleted=False
    )
    assert live_versions.count() == before_count + 1
    new_version = live_versions.order_by("-version_number").first()
    assert new_version is not None
    assert new_version.version_number == version_number

    fresh_row = EvalTemplate.all_objects.get(id=template.id)
    assert differing_graded_fields(fresh_row, new_version) == []
