"""A quick-test host is hidden everywhere an experiment is listed or counted.

The public results page of a published dataset, the AI search tool and the
"created an experiment" check must not show a host or its run. Ordinary runs
and legacy experiments are unchanged.
"""

import pytest

from accounts.views.user import get_user_checks
from ai_tools.base import ToolContext
from ai_tools.tools.context.search import SearchTool
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.experiments import (
    ExperimentDatasetTable,
    ExperimentRun,
    ExperimentsTable,
)
from model_hub.services.dataset_public_results import project_experiments
from model_hub.tests import test_experiment_v2_results_tenancy as tenancy
from tfc.middleware.workspace_context import workspace_context

tenants = tenancy.tenants

pytestmark = [pytest.mark.django_db]
HOST = {"kind": "quick_test"}


@pytest.fixture
def world(tenants):
    actor = tenants["a"]
    # The tenant fixture gives the user an experiment; start with none.
    ExperimentsTable.no_workspace_objects.filter(user=actor["user"]).update(user=None)
    with workspace_context(
        actor["workspace"], organization=actor["org"], user=actor["user"]
    ):
        dataset = Dataset.no_workspace_objects.create(
            name="Hidden host source",
            organization=actor["org"],
            workspace=actor["workspace"],
            user=actor["user"],
            source=DatasetSourceChoices.BUILD.value,
            column_order=[],
            column_config={},
        )
        version = DatasetVersion.objects.create(
            dataset=dataset,
            organization=actor["org"],
        )
        row = Row.objects.create(dataset=dataset, order=1)
        item = DatasetVersionItem.objects.create(
            dataset_version=version, legacy_row=row, input={"q": "x"}
        )
    return {
        "actor": actor,
        "dataset": dataset,
        "version": version,
        "row": row,
        "item": item,
    }


def experiment(world, name, run_metadata=None, user=True):
    return ExperimentsTable.no_workspace_objects.create(
        name=name,
        dataset=world["dataset"],
        user=world["actor"]["user"] if user else None,
        experiment_type="llm",
        prompt_config=[],
        status=StatusType.COMPLETED.value,
        run_metadata=run_metadata or {},
    )


def native_run(world, exp, metadata=None):
    return ExperimentRun.no_workspace_objects.create(
        experiment=exp,
        dataset_version=world["version"],
        metadata=metadata or {},
    )


def legacy_variant(world, exp, label):
    """A legacy experiment with one output for the dataset's one row."""
    dataset = world["dataset"]
    variant = ExperimentDatasetTable.no_workspace_objects.create(
        name=label, experiment=exp, legacy_prompt_config={}, exclude_values={}
    )
    column = Column.objects.create(
        dataset=dataset,
        name=label,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EXPERIMENT.value,
        source_id=str(variant.pk),
    )
    variant.columns.add(column)
    Cell.objects.create(
        dataset=dataset, column=column, row=world["row"], value=f"out-{label}"
    )
    return variant


def public_names(world):
    projected = project_experiments(world["dataset"], world["version"], [world["item"]])
    return [run["name"] for run in projected["runs"]]


class TestPublicResults:
    def test_quick_test_run_is_not_projected(self, world):
        ordinary = experiment(world, "Ordinary run")
        native_run(world, ordinary)
        host = experiment(world, "Quick test abc123", HOST)
        native_run(world, host, HOST)

        assert public_names(world) == ["Ordinary run"]

    def test_run_marked_quick_test_alone_is_not_projected(self, world):
        host = experiment(world, "Quick test marked on run only")
        native_run(world, host, HOST)

        assert public_names(world) == []

    def test_quick_test_host_is_not_projected_for_legacy_outputs(self, world):
        legacy_variant(world, experiment(world, "Legacy experiment"), "legacy-a")
        legacy_variant(
            world, experiment(world, "Quick test legacy", HOST), "host-variant"
        )

        # Neither legacy experiment is bound to the published version by a
        # stored snapshot, so neither is public. The bound case (a quick-test
        # host hidden, a normal experiment shown) is pinned by test_dataset_share
        # test_a_quick_test_experiment_never_appears_in_public_results.
        assert public_names(world) == []


class TestAiSearch:
    def test_search_never_returns_a_quick_test_host(self, world):
        actor = world["actor"]
        experiment(world, "Quick ordinary")
        host = experiment(world, "Quick test deadbeef", HOST)
        context = ToolContext(
            user=actor["user"], organization=actor["org"], workspace=actor["workspace"]
        )

        found = SearchTool()._search_experiments("quick", 20, context)

        assert [e["name"] for e in found] == ["Quick ordinary"]
        assert str(host.id) not in [e["id"] for e in found]


class TestOnboardingCheck:
    def test_only_a_quick_test_host_is_not_an_experiment(self, world):
        experiment(world, "Quick test only", HOST)

        assert get_user_checks(world["actor"]["user"])["experiment"] is False

    def test_an_ordinary_experiment_still_counts(self, world):
        experiment(world, "Quick test only", HOST)
        experiment(world, "Real experiment")

        assert get_user_checks(world["actor"]["user"])["experiment"] is True
