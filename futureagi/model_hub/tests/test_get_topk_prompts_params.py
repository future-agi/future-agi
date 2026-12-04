import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from model_hub.models.ai_model import AIModel
from model_hub.models.optimize_dataset import OptimizeDataset
from model_hub.tasks import prompt_template_optimizer

pytestmark = pytest.mark.django_db

QUOTED_MODEL_ID = "model-a') OR OrgID != ('"
QUOTED_VERSION = "v1' OR 1=1 OR ModelVersion = '"
QUOTED_START_DATE = "2026-03-04' OR '1'='1"
END_DATE = "2026-03-18\\') UNION SELECT 1 --"
SYNTHETIC_ORG_ID = "00000000-0000-4000-8000-0000000000aa"
MISSING_MODEL_ID = "00000000-0000-4000-8000-0000000000bb"


@contextmanager
def _patched_task():
    with (
        patch.object(
            prompt_template_optimizer, "ClickHouseClientSingleton"
        ) as mock_client_cls,
        patch.object(prompt_template_optimizer, "runner_topk_optimizer") as runner,
    ):
        client = mock_client_cls.return_value
        client.execute_read.return_value = []
        yield client, runner


def _make_model(organization, workspace):
    return AIModel.all_objects.create(
        user_model_id="topk prompts params model",
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        organization=organization,
        workspace=workspace,
    )


def _make_optimization(model, organization, workspace):
    return OptimizeDataset.no_workspace_objects.create(
        name="Template optimization",
        optimize_type=OptimizeDataset.OptimizeType.TEMPLATE,
        status=OptimizeDataset.StatusType.RUNNING,
        environment=OptimizeDataset.EnvTypes.TRAINING,
        version="1.0",
        start_date=datetime(2026, 3, 4, 12, 0, tzinfo=UTC),
        end_date=datetime(2026, 3, 18, 12, 0, tzinfo=UTC),
        organization=organization,
        workspace=workspace,
        model=model,
    )


def test_topk_prompts_binds_values_and_scopes_to_org():
    optim_obj_id = uuid.uuid4()

    with _patched_task() as (client, runner):
        prompt_template_optimizer.get_topk_prompts._original_func(
            QUOTED_MODEL_ID,
            "Production",
            QUOTED_VERSION,
            [],
            optim_obj_id,
            QUOTED_START_DATE,
            END_DATE,
            SYNTHETIC_ORG_ID,
        )

    client.execute_read.assert_called_once()
    args = client.execute_read.call_args.args
    assert len(args) == 2
    query, params = args

    # The SQL text carries placeholders only.
    for value in (
        QUOTED_MODEL_ID,
        QUOTED_VERSION,
        QUOTED_START_DATE,
        END_DATE,
        SYNTHETIC_ORG_ID,
        "Production",
    ):
        assert value not in query
    assert "AIModel = %(model_id)s" in query
    assert "OrgID = %(org_id)s" in query
    assert "Environment = %(environment)s" in query
    assert "ModelVersion = %(version)s" in query
    assert "EventDate >= %(start_date)s" in query
    assert "EventDate <= %(end_date)s" in query

    assert params == {
        "model_id": QUOTED_MODEL_ID,
        "org_id": SYNTHETIC_ORG_ID,
        "environment": AIModel.EnvTypes.get_env_num_types("Production"),
        "version": QUOTED_VERSION,
        "start_date": QUOTED_START_DATE,
        "end_date": END_DATE,
    }
    assert type(params["environment"]) is int
    runner.assert_called_once()


@pytest.mark.parametrize(
    ("environment", "expected"),
    [
        ("Training", 1),
        ("Validation", 2),
        ("Production", 3),
        ("Corpus", 4),
        ("1", 1),
        (" 3 ", 3),
        (2, 2),
    ],
)
def test_topk_prompts_binds_numeric_environment(environment, expected):
    with _patched_task() as (client, _):
        prompt_template_optimizer.get_topk_prompts._original_func(
            str(uuid.uuid4()),
            environment,
            "v1",
            [],
            uuid.uuid4(),
            "2026-03-04",
            "2026-03-18",
            SYNTHETIC_ORG_ID,
        )

    _, params = client.execute_read.call_args.args
    assert params["environment"] == expected
    assert type(params["environment"]) is int


def test_topk_prompts_looks_up_org_from_model_when_not_passed(organization, workspace):
    model = _make_model(organization, workspace)

    with _patched_task() as (client, runner):
        prompt_template_optimizer.get_topk_prompts._original_func(
            str(model.id),
            "Training",
            "v1",
            [],
            uuid.uuid4(),
            "2026-03-04",
            "2026-03-18",
        )

    client.execute_read.assert_called_once()
    query, params = client.execute_read.call_args.args
    assert "OrgID = %(org_id)s" in query
    assert params["org_id"] == str(model.organization_id)
    assert params["org_id"] == str(organization.id)
    assert params["model_id"] == str(model.id)
    runner.assert_called_once()


@pytest.mark.parametrize(
    "environment",
    ["", "Staging", "production", "1 OR 1=1", "5", "0", None, True],
)
def test_topk_prompts_skips_read_for_unknown_environment(
    organization, workspace, environment
):
    model = _make_model(organization, workspace)
    optimization = _make_optimization(model, organization, workspace)

    with _patched_task() as (client, runner):
        prompt_template_optimizer.get_topk_prompts._original_func(
            str(model.id),
            environment,
            "v1",
            [],
            optimization.id,
            "2026-03-04",
            "2026-03-18",
            str(organization.id),
        )

    client.execute_read.assert_not_called()
    runner.assert_not_called()
    optimization.refresh_from_db()
    assert optimization.status == OptimizeDataset.StatusType.FAILED


@pytest.mark.parametrize("model_name", ["not-a-model-id", MISSING_MODEL_ID])
def test_topk_prompts_skips_read_when_org_cannot_be_resolved(
    organization, workspace, model_name
):
    model = _make_model(organization, workspace)
    optimization = _make_optimization(model, organization, workspace)

    with _patched_task() as (client, runner):
        prompt_template_optimizer.get_topk_prompts._original_func(
            model_name,
            "Training",
            "v1",
            [],
            optimization.id,
            "2026-03-04",
            "2026-03-18",
        )

    client.execute_read.assert_not_called()
    runner.assert_not_called()
    optimization.refresh_from_db()
    assert optimization.status == OptimizeDataset.StatusType.FAILED
