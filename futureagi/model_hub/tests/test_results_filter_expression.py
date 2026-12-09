"""The strict ``filter=`` expression on the dataset results read.

Real persisted runs through the real route: the expression narrows the rows
before paging and the reported total counts the same rows.
"""

import uuid

import pytest
from django.urls import reverse

from accounts.models.organization import Organization
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.services.experiment_run_creation import create_experiment_run
from model_hub.services.external_metrics import (
    ExternalMetricDefinition,
    create_or_reuse_external_metric,
)
from tracer.services.public_query.expression import (
    MAX_COMPARISONS,
    MAX_DEPTH,
    MAX_EXPRESSION_CHARS,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]

# Per example (in example-id order): baseline score, candidate score. The
# candidate's last example failed before it was scored.
BASELINE = [0.0, 1.0, 0.5, 0.5]
CANDIDATE = [1.0, 0.0, 0.5, None]


@pytest.fixture
def seeded(organization, workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name="Filtered results",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    examples = [
        DatasetVersionItem.no_workspace_objects.create(
            dataset_version=version, input={"case": n}
        )
        for n in range(4)
    ]
    examples.sort(key=lambda e: str(e.example_id))
    external = create_or_reuse_external_metric(
        dataset=dataset,
        user=user,
        definition=ExternalMetricDefinition(
            name="quality",
            output_type="numeric",
            source_hash="b" * 64,
            higher_is_better=True,
            pass_threshold=0.5,
        ),
    )
    runs = []
    for values in (BASELINE, CANDIDATE):
        run = create_experiment_run(
            run_id=uuid.uuid4(),
            dataset_version=version,
            created_by=user,
            task_kind="external",
            evaluator_metrics=[external.metric],
            expected_items=[(e.example_id, 1) for e in examples],
        )
        ExperimentRun.no_workspace_objects.filter(pk=run.id).update(status="completed")
        run.refresh_from_db()
        binding = run.evaluator_versions[0]
        for example, value in zip(examples, values, strict=True):
            if value is None:
                ExperimentRunItem.no_workspace_objects.create(
                    run=run,
                    example_id=example.example_id,
                    trial_number=1,
                    status="failed",
                    error={"kind": "task_error"},
                )
                continue
            ExperimentRunItem.no_workspace_objects.create(
                run=run,
                example_id=example.example_id,
                trial_number=1,
                status="completed",
                score_refs=[
                    {
                        "metric_id": binding["metric_id"],
                        "evaluator_version_id": binding["evaluator_version_id"],
                        "status": "assessed",
                        "value": value,
                    }
                ],
            )
        runs.append(run)
    metric = runs[0].evaluator_versions[0]["metric_id"]
    return {
        "dataset": dataset,
        "baseline": runs[0],
        "candidate": runs[1],
        "ids": [str(e.example_id) for e in examples],
        "metric": metric,
    }


def read(client, seeded, expression=None, **params):
    query = {
        "runs": f"{seeded['baseline'].id},{seeded['candidate'].id}",
        "baseline": str(seeded["baseline"].id),
        **params,
    }
    if expression is not None:
        query["filter"] = expression
    url = reverse("dataset-results", kwargs={"dataset_id": seeded["dataset"].id})
    return client.get(url, query)


def matched(client, seeded, expression, **params):
    response = read(client, seeded, expression, ids_only=True, **params)
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    return result["example_ids"], result["total"]


def at(seeded, *positions):
    return [seeded["ids"][i] for i in positions]


def test_no_expression_keeps_every_row(auth_client, seeded):
    assert matched(auth_client, seeded, None) == (seeded["ids"], 4)
    assert matched(auth_client, seeded, "") == (seeded["ids"], 4)


@pytest.mark.parametrize(
    "template,positions",
    [
        ("eq(eval.{m}, 0.5)", (2, 3)),
        ("neq(eval.{m}, 0.5)", (0, 1)),
        ("gt(eval.{m}, 0.5)", (0, 1)),
        ("gte(eval.{m}, 1)", (0, 1)),
        ("lt(eval.{m}, 0.5)", (0, 1)),
        ("lte(eval.{m}, 0.5)", (0, 1, 2, 3)),
    ],
)
def test_score_operators_read_either_run(auth_client, seeded, template, positions):
    expression = template.format(m=seeded["metric"])
    ids, total = matched(auth_client, seeded, expression)
    assert ids == at(seeded, *positions)
    assert total == len(positions)


def test_score_condition_in_one_run_reads_that_run(auth_client, seeded):
    both = (
        f'and(eq(run_id, "{seeded["candidate"].id}"), gte(eval.{seeded["metric"]}, 1))'
    )
    assert matched(auth_client, seeded, both)[0] == at(seeded, 0)
    listed = (
        f'and(in(run_id, ["{seeded["baseline"].id}"]), lte(eval.{seeded["metric"]}, 0))'
    )
    assert matched(auth_client, seeded, listed)[0] == at(seeded, 0)


def test_one_run_must_satisfy_every_condition(auth_client, seeded):
    metric = seeded["metric"]
    # Row 0 scores 0.0 in the baseline and 1.0 in the candidate: no single run
    # scores both below 0.5 and above 0.5.
    expression = f"and(lt(eval.{metric}, 0.5), gt(eval.{metric}, 0.5))"
    assert matched(auth_client, seeded, expression) == ([], 0)


def test_passed_is_the_cells_verdict(auth_client, seeded):
    metric = seeded["metric"]
    candidate = seeded["candidate"].id
    failing = f'and(eq(run_id, "{candidate}"), eq(eval.{metric}.passed, false))'
    assert matched(auth_client, seeded, failing)[0] == at(seeded, 1)
    passing = f'and(eq(run_id, "{candidate}"), eq(eval.{metric}.passed, true))'
    assert matched(auth_client, seeded, passing)[0] == at(seeded, 0, 2)


def test_status_reads_the_cell_or_its_run(auth_client, seeded):
    candidate = seeded["candidate"].id
    errored = f'and(eq(run_id, "{candidate}"), eq(status, "error"))'
    assert matched(auth_client, seeded, errored)[0] == at(seeded, 3)
    listed = f'and(eq(run_id, "{candidate}"), in(status, ["error", "not_reached"]))'
    assert matched(auth_client, seeded, listed)[0] == at(seeded, 3)
    assert matched(auth_client, seeded, 'eq(status, "completed")')[0] == seeded["ids"]


def test_run_id_alone_keeps_every_row_of_a_selected_run(auth_client, seeded):
    expression = f'eq(run_id, "{seeded["candidate"].id}")'
    assert matched(auth_client, seeded, expression) == (seeded["ids"], 4)


def test_run_id_outside_the_selection_is_not_found(auth_client, seeded):
    response = read(auth_client, seeded, f'eq(run_id, "{uuid.uuid4()}")')
    assert response.status_code == 404


@pytest.mark.parametrize(
    "states,positions",
    [
        ('eq(vs_baseline.{m}, "worse")', (1,)),
        ('eq(vs_baseline.{m}, "better")', (0,)),
        ('eq(vs_baseline.{m}, "unchanged")', (2,)),
        ('in(vs_baseline.{m}, ["worse", "better"])', (0, 1)),
    ],
)
def test_vs_baseline_compares_with_the_pinned_baseline(
    auth_client, seeded, states, positions
):
    ids, total = matched(auth_client, seeded, states.format(m=seeded["metric"]))
    assert ids == at(seeded, *positions)
    assert total == len(positions)


def test_vs_baseline_total_matches_the_summary_counts(auth_client, seeded):
    expression = f'eq(vs_baseline.{seeded["metric"]}, "better")'
    result = read(auth_client, seeded, expression).json()["result"]
    assert result["total"] == 1
    counts = result["vs_baseline"][seeded["metric"]][str(seeded["candidate"].id)]
    assert counts["improved"] == 1 and counts["regressed"] == 0


def test_vs_baseline_without_a_baseline_is_a_conflict(auth_client, seeded):
    response = read(
        auth_client,
        seeded,
        f'eq(vs_baseline.{seeded["metric"]}, "worse")',
        baseline="none",
    )
    assert response.status_code == 409
    assert "No baseline run is pinned" in response.content.decode()


def test_filter_applies_before_paging_and_the_total_counts_it(auth_client, seeded):
    expression = f"neq(eval.{seeded['metric']}, 0.5)"
    first = read(auth_client, seeded, expression, page_size=1)
    assert first.status_code == 200, first.content
    result = first.json()["result"]
    # Rows 0 and 1 match; four rows are in the selection.
    assert result["total"] == 2
    assert result["summary"]["examples_total"] == 4
    assert [row["example_id"] for row in result["rows"]] == at(seeded, 0)
    assert result["pagination"] == {
        "page": 0,
        "page_size": 1,
        "total": 2,
        "has_more": True,
        "next": 1,
    }
    assert result["scope"]["population"] == 2
    second = read(auth_client, seeded, expression, page_size=1, page=1)
    result = second.json()["result"]
    assert [row["example_id"] for row in result["rows"]] == at(seeded, 1)
    assert result["pagination"]["has_more"] is False


def test_filter_combines_with_the_other_filters(auth_client, seeded):
    expression = f"neq(eval.{seeded['metric']}, 0.5)"
    shown = read(auth_client, seeded, expression, search="case")
    assert shown.json()["result"]["total"] == 2
    none = read(auth_client, seeded, expression, search="absent")
    assert none.json()["result"]["total"] == 0


@pytest.mark.parametrize(
    "expression,needle",
    [
        ("or()", "at least one"),
        ('not(eq(status, "a"), eq(status, "b"))', "exactly one"),
        ('or(eq(status, "a"), "b")', "or(...)"),
        ('eq(status, "completed"', "position"),
        ("eq(status)", "exactly two"),
        ("status", "Expected"),
        ('contains(status, "x")', "status"),
        ('eq(nonsense, "x")', "nonsense"),
        ("eq(eval.not-a-metric, 1)", "eval.not-a-metric"),
        ("gt(status, 1)", "status"),
        ('eq(eval.{m}.passed, "yes")', ".passed"),
        ('gt(eval.{m}, "high")', "number"),
        ('eq(vs_baseline.{m}, "sideways")', "sideways"),
        ('lt(vs_baseline.{m}, "worse")', "vs_baseline"),
        ("eq(eval.{u}, 1)", "evaluator"),
        ("in(run_id, [1])", "text"),
        # Too large for a float: still a plain 400, never a server error.
        ("gt(eval.{m}, 1" + "0" * 400 + ")", "finite number"),
    ],
)
def test_invalid_expressions_are_a_clear_400(auth_client, seeded, expression, needle):
    expression = expression.format(m=seeded["metric"], u=uuid.uuid4())
    response = read(auth_client, seeded, expression)
    assert response.status_code == 400, response.content
    assert needle in response.content.decode()


def test_expression_caps_are_refused(auth_client, seeded):
    long_text = 'eq(status, "' + "x" * MAX_EXPRESSION_CHARS + '")'
    assert read(auth_client, seeded, long_text).status_code == 400
    many = "and(" + ",".join(['eq(status, "completed")'] * (MAX_COMPARISONS + 1)) + ")"
    assert read(auth_client, seeded, many).status_code == 400
    deep = "and(" * (MAX_DEPTH + 1) + 'eq(status, "completed")' + ")" * (MAX_DEPTH + 1)
    assert read(auth_client, seeded, deep).status_code == 400


def test_repeated_filter_parameter_is_refused(auth_client, seeded):
    url = reverse("dataset-results", kwargs={"dataset_id": seeded["dataset"].id})
    response = auth_client.get(
        url,
        {
            "runs": str(seeded["baseline"].id),
            "filter": ['eq(status, "a")', 'eq(status, "b")'],
        },
    )
    assert response.status_code == 400


def test_foreign_dataset_is_not_found(auth_client, seeded, user):
    other = Organization.objects.create(name="Another organization")
    foreign = Dataset.no_workspace_objects.create(
        name="Foreign",
        organization=other,
        workspace=None,
        user=user,
        column_order=[],
        column_config={},
    )
    url = reverse("dataset-results", kwargs={"dataset_id": foreign.id})
    response = auth_client.get(
        url,
        {"runs": str(seeded["baseline"].id), "filter": 'eq(status, "completed")'},
    )
    assert response.status_code == 404


def test_public_observe_expression_parser_is_the_shared_one():
    from model_hub.services import results_filter_expression as shared
    from tracer.services.public_query import expression

    assert shared.parse_filter_expression is expression.parse_filter_expression


# Text and metadata fields. Per example (in example-id order): the input
# question, the dataset row's metadata, and each run's output.
QUESTIONS = [
    "What is the capital of France?",
    "Translate école into English",
    "Summarise the quarterly report",
    "What is the boiling point of water?",
]
METADATA = [
    {"topic": "geography", "tier": 1, "reviewed": True},
    {"topic": "language", "tier": 2, "reviewed": False},
    {"topic": "finance", "tier": 1},
    {"topic": "science", "tier": "1", "reviewed": None},
]
BASELINE_OUTPUTS = ["Paris", "School", {"summary": "Revenue grew"}, "100 C"]
CANDIDATE_OUTPUTS = ["paris, France", "SCHOOL", {"summary": "Costs fell"}, None]


@pytest.fixture
def described(seeded):
    for position, eid in enumerate(seeded["ids"]):
        DatasetVersionItem.no_workspace_objects.filter(example_id=eid).update(
            input={"question": QUESTIONS[position]}, metadata=METADATA[position]
        )
        for run, outputs in (
            (seeded["baseline"], BASELINE_OUTPUTS),
            (seeded["candidate"], CANDIDATE_OUTPUTS),
        ):
            ExperimentRunItem.no_workspace_objects.filter(
                run=run, example_id=eid
            ).update(output=outputs[position])
    return seeded


@pytest.mark.parametrize(
    "expression,positions",
    [
        ('has_substring(input, "what is")', (0, 3)),
        ('has_substring(input, "WHAT IS THE CAPITAL")', (0,)),
        ('has_substring(input, "ÉCOLE")', (1,)),
        ('has_substring(input, "nowhere in any question")', ()),
    ],
)
def test_input_substring_is_case_insensitive(
    auth_client, described, expression, positions
):
    ids, total = matched(auth_client, described, expression)
    assert ids == at(described, *positions)
    assert total == len(positions)


def test_output_substring_reads_either_run(auth_client, described):
    assert matched(auth_client, described, 'has_substring(output, "paris")')[0] == at(
        described, 0
    )
    assert matched(auth_client, described, 'has_substring(output, "school")')[0] == at(
        described, 1
    )
    # A structured output is read as its JSON text.
    assert matched(auth_client, described, 'has_substring(output, "revenue")')[0] == at(
        described, 2
    )


def test_output_substring_in_one_run_reads_that_run(auth_client, described):
    baseline = described["baseline"].id
    candidate = described["candidate"].id
    in_candidate = f'and(eq(run_id, "{candidate}"), has_substring(output, "france"))'
    assert matched(auth_client, described, in_candidate)[0] == at(described, 0)
    in_baseline = f'and(eq(run_id, "{baseline}"), has_substring(output, "france"))'
    assert matched(auth_client, described, in_baseline) == ([], 0)
    # The candidate failed the last example before writing an output.
    failed = f'and(eq(run_id, "{candidate}"), has_substring(output, "100"))'
    assert matched(auth_client, described, failed) == ([], 0)


def test_one_run_must_hold_the_output_and_the_score(auth_client, described):
    metric = described["metric"]
    # Only the baseline says "Paris" with a capital P, but substrings ignore
    # case, so both runs hold the text; only the candidate scores 1.0 there.
    expression = f'and(has_substring(output, "paris"), gte(eval.{metric}, 1))'
    assert matched(auth_client, described, expression)[0] == at(described, 0)
    # Example 1: the baseline scores 1.0 and the candidate 0.0, both say school.
    expression = f'and(has_substring(output, "school"), lte(eval.{metric}, 0))'
    assert matched(auth_client, described, expression)[0] == at(described, 1)
    expression = f'and(has_substring(output, "revenue"), eq(run_id, "{described["candidate"].id}"))'
    assert matched(auth_client, described, expression) == ([], 0)


def test_input_and_output_combine(auth_client, described):
    expression = 'and(has_substring(input, "capital"), has_substring(output, "paris"))'
    assert matched(auth_client, described, expression)[0] == at(described, 0)
    expression = 'and(has_substring(input, "capital"), has_substring(output, "school"))'
    assert matched(auth_client, described, expression) == ([], 0)


@pytest.mark.parametrize(
    "expression,positions",
    [
        ('eq(metadata.topic, "finance")', (2,)),
        ('neq(metadata.topic, "finance")', (0, 1, 3)),
        ('in(metadata.topic, ["geography", "science"])', (0, 3)),
        # Numbers, text and booleans are distinct values.
        ("eq(metadata.tier, 1)", (0, 2)),
        ('eq(metadata.tier, "1")', (3,)),
        ("in(metadata.tier, [1, 2])", (0, 1, 2)),
        ("eq(metadata.reviewed, true)", (0,)),
        ("eq(metadata.reviewed, false)", (1,)),
        # A missing key reads as null.
        ("eq(metadata.reviewed, null)", (2, 3)),
        ("neq(metadata.reviewed, null)", (0, 1)),
        ('neq(metadata.missing_key, "x")', (0, 1, 2, 3)),
        ('eq(metadata.missing_key, "x")', ()),
    ],
)
def test_metadata_compares_the_dataset_rows_metadata(
    auth_client, described, expression, positions
):
    ids, total = matched(auth_client, described, expression)
    assert ids == at(described, *positions)
    assert total == len(positions)


def test_metadata_holds_whichever_run_is_named(auth_client, described):
    expression = f'and(eq(run_id, "{described["candidate"].id}"), eq(metadata.tier, 1))'
    assert matched(auth_client, described, expression)[0] == at(described, 0, 2)


def test_text_filter_applies_before_paging(auth_client, described):
    expression = 'has_substring(input, "what is")'
    first = read(auth_client, described, expression, page_size=1)
    assert first.status_code == 200, first.content
    result = first.json()["result"]
    assert result["total"] == 2
    assert [row["example_id"] for row in result["rows"]] == at(described, 0)
    assert result["pagination"]["has_more"] is True
    second = read(auth_client, described, expression, page_size=1, page=1)
    assert [row["example_id"] for row in second.json()["result"]["rows"]] == at(
        described, 3
    )


def test_substring_needle_at_the_cap_is_accepted(auth_client, described):
    from model_hub.services.results_filter_expression import MAX_SUBSTRING_CHARS

    needle = "x" * MAX_SUBSTRING_CHARS
    response = read(auth_client, described, f'has_substring(input, "{needle}")')
    assert response.status_code == 200, response.content
    assert response.json()["result"]["total"] == 0


@pytest.mark.parametrize(
    "expression,needle",
    [
        ('eq(input, "x")', "input"),
        ('contains(output, "x")', "output"),
        ("has_substring(input, 1)", "text"),
        ('has_substring(output, ["a"])', "has_substring"),
        ('has_substring(input, "")', "input"),
        ('has_substring(status, "x")', "status"),
        ('has_substring(eval.{m}, "x")', "eval."),
        ('has_substring(metadata.topic, "x")', "metadata.topic"),
        ("gt(metadata.tier, 1)", "metadata.tier"),
        ('eq(metadata, "x")', "metadata"),
        ('eq(inputs, "x")', "inputs"),
        ('starts_with(input, "x")', "starts_with"),
    ],
)
def test_invalid_text_and_metadata_filters_are_a_clear_400(
    auth_client, described, expression, needle
):
    expression = expression.format(m=described["metric"])
    response = read(auth_client, described, expression)
    assert response.status_code == 400, response.content
    assert needle in response.content.decode()


def test_substring_needle_over_the_cap_is_refused(auth_client, described):
    from model_hub.services.results_filter_expression import MAX_SUBSTRING_CHARS

    needle = "x" * (MAX_SUBSTRING_CHARS + 1)
    response = read(auth_client, described, f'has_substring(output, "{needle}")')
    assert response.status_code == 400
    assert "output" in response.content.decode()
    assert str(MAX_SUBSTRING_CHARS) in response.content.decode()


def test_text_filter_on_a_foreign_dataset_is_not_found(auth_client, described, user):
    other = Organization.objects.create(name="A third organization")
    foreign = Dataset.no_workspace_objects.create(
        name="Foreign text",
        organization=other,
        workspace=None,
        user=user,
        column_order=[],
        column_config={},
    )
    url = reverse("dataset-results", kwargs={"dataset_id": foreign.id})
    response = auth_client.get(
        url,
        {
            "runs": str(described["baseline"].id),
            "filter": 'and(has_substring(input, "what"), eq(metadata.tier, 1))',
        },
    )
    assert response.status_code == 404


def test_public_observe_parser_still_refuses_has_substring():
    from tracer.services.public_query.expression import (
        PublicQueryError,
        parse_filter_expression,
    )

    with pytest.raises(PublicQueryError):
        parse_filter_expression('has_substring(name, "x")')


# or(...) and not(...) on the results read only.


def test_or_keeps_rows_either_condition_holds(auth_client, seeded):
    m = seeded["metric"]
    ids, total = matched(
        auth_client, seeded, f"or(lt(eval.{m}, 0.1), gt(eval.{m}, 0.9))"
    )
    assert ids == at(seeded, 0, 1)
    assert total == 2


def test_not_inverts_a_condition(auth_client, seeded):
    m = seeded["metric"]
    # The last example's candidate was never scored, so it is not 0.5 either.
    ids, total = matched(auth_client, seeded, f"not(eq(eval.{m}, 0.5))")
    assert ids == at(seeded, 0, 1, 3)
    assert total == 3


def test_or_and_not_nest_under_and(auth_client, seeded):
    m = seeded["metric"]
    expression = (
        f"and(or(lt(eval.{m}, 0.1), gt(eval.{m}, 0.9)), "
        f'not(eq(run_id, "{seeded["baseline"].id}")))'
    )
    ids, _ = matched(auth_client, seeded, expression)
    assert ids == at(seeded, 0, 1)


def test_not_of_run_id_reads_the_other_run(auth_client, seeded):
    m = seeded["metric"]
    expression = (
        f'and(not(eq(run_id, "{seeded["baseline"].id}")), gt(eval.{m}, 0.9))'
    )
    ids, _ = matched(auth_client, seeded, expression)
    assert ids == at(seeded, 0)


def test_or_with_an_unknown_run_is_not_found(auth_client, seeded):
    expression = f'or(eq(status, "nope"), eq(run_id, "{uuid.uuid4()}"))'
    assert read(auth_client, seeded, expression).status_code == 404


def test_or_conditions_count_against_the_cap(auth_client, seeded):
    many = "or(" + ",".join(['eq(status, "completed")'] * (MAX_COMPARISONS + 1)) + ")"
    assert read(auth_client, seeded, many).status_code == 400


def test_public_observe_parser_still_refuses_or_and_not():
    from tracer.services.public_query.expression import (
        PublicQueryError,
        parse_filter_expression,
    )

    for text in ('or(eq(name, "a"), eq(name, "b"))', 'not(eq(name, "a"))'):
        with pytest.raises(PublicQueryError):
            parse_filter_expression(text)
