"""What the experiment results page reads by name: frozen snapshots, run details,
tokens and the Traces tab, from a native run bound and recorded as the app does it."""

import uuid

import pytest
from django.test import override_settings

from model_hub.models.evals_metric import UserEvalMetric
from model_hub.models.experiments import ExperimentRun
from model_hub.serializers.experiment_run_traces import (
    ExperimentRunTracesResultSerializer,
)
from model_hub.services.experiment_frozen_results import (
    FROZEN_SNAPSHOTS_KEY,
    _snapshot_digest_payload,
    compute_snapshot_digest,
    verify_snapshot_integrity,
)
from model_hub.services.experiment_run_traces import list_run_traces
from model_hub.services.native_run_binding import native_output_sources
from model_hub.services.native_run_recording import finish_native_run, mark_native_run
from model_hub.services.results_root_causes import pinned_pass_rule
from model_hub.tests import test_native_run_binding as binding
from model_hub.tests import test_native_run_recording as recording
from model_hub.tests.eval_version_rewrite import allow_content_rewrites
from model_hub.tests.test_results_launch_reads import read, result

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]

native_world = binding.native_world


def evaluator(world, name, config):
    metric, _ = binding.add_native_eval(world)
    UserEvalMetric.no_workspace_objects.filter(pk=metric.pk).update(
        name=name, config=config
    )
    metric.refresh_from_db()
    return metric


def recorded_run(world, scores=(), **evidence):
    """One run of the world's two rows; `scores` holds {metric id: value} per row."""
    run = binding.bind(world, execution_id=uuid.uuid4())
    mark_native_run(dataset=world["dataset"], run_id=run.id, status="queued")
    versions = {
        pin["metric_id"]: pin["evaluator_version_id"] for pin in run.evaluator_versions
    }
    for number, link in enumerate(recording.rows(world)):
        recording.start(world, run, link)
        recording.record(
            world,
            run,
            link,
            output="ok",
            score_refs=[
                {
                    "metric_id": metric_id,
                    "evaluator_version_id": versions[metric_id],
                    "status": "assessed",
                    "value": value,
                }
                for metric_id, value in (scores[number] if scores else {}).items()
            ],
            **evidence,
        )
    run.refresh_from_db()
    return run


@pytest.fixture
def frozen(native_world, auth_client):
    """A run frozen through the API, and a later one that got worse on Toxicity."""
    keys = {
        name: str(evaluator(native_world, name, config).id)
        for name, config in (
            ("Quality", {"higher_is_better": True}),
            ("Toxicity", {"run_config": {"higher_is_better": False}}),
            ("Tone", {}),
        )
    }

    def row(quality, toxicity, tone):
        return {
            keys["Quality"]: quality,
            keys["Toxicity"]: toxicity,
            keys["Tone"]: tone,
        }

    base = recorded_run(native_world, [row(0.5, 0.2, 0.3), row(0.5, 0.6, 0.3)])
    later = recorded_run(native_world, [row(0.7, 0.8, 0.3), row(0.7, 0.4, 0.9)])
    url = f"/model-hub/experiments/v2/{native_world['experiment'].id}/frozen-results/"
    created = auth_client.post(url, {"run_id": str(base.id)}, format="json")
    assert created.status_code == 201, created.content
    return {
        "url": url,
        "keys": keys,
        "base": base,
        "later": later,
        "experiment": native_world["experiment"],
        "created": created.json()["result"],
    }


def names_and_directions(snapshot):
    return {
        metric["label"]: metric["direction"] for metric in snapshot["metrics"].values()
    }


NAMED = {"Quality": "higher", "Toxicity": "lower", "Tone": None}


def compared(auth_client, frozen):
    answer = result(
        auth_client.get(
            f"{frozen['url']}{frozen['created']['snapshot_id']}/",
            {"compare_run_id": str(frozen["later"].id)},
        )
    )
    assert names_and_directions(answer["snapshot"]) == NAMED
    return answer["diff"]


def assert_reads_right(diff, keys):
    assert {m["label"]: m["status"] for m in diff["metric_deltas"]} == {
        "Quality": "improved",
        # Lower is better: 0.4 to 0.6 got worse.
        "Toxicity": "regressed",
        # It moved, and its evaluator never said which way is better.
        "Tone": "changed",
    }
    toxicity = [r["metric_statuses"][keys["Toxicity"]] for r in diff["row_diffs"]]
    assert sorted(toxicity) == ["improved", "regressed"]
    worse = [r for r in diff["row_diffs"] if r["regression_status"] == "regressed"]
    assert len(worse) == diff["summary"]["regressed_count"] == 1
    assert worse[0]["score_deltas"][keys["Toxicity"]] == 0.6


def test_a_snapshot_names_its_evaluators_and_keeps_their_direction(auth_client, frozen):
    assert names_and_directions(frozen["created"]) == NAMED
    assert_reads_right(compared(auth_client, frozen), frozen["keys"])


def test_a_snapshot_frozen_before_names_were_stored_reads_the_same(auth_client, frozen):
    experiment = frozen["experiment"]
    experiment.refresh_from_db()
    [stored] = experiment.run_metadata[FROZEN_SNAPSHOTS_KEY]
    for key, metric in stored["metrics"].items():
        metric.update(label=key, direction="higher")
    stored["digest_sha256"] = compute_snapshot_digest(_snapshot_digest_payload(stored))
    experiment.save(update_fields=["run_metadata"])

    assert_reads_right(compared(auth_client, frozen), frozen["keys"])

    # Its run and an evaluator were deleted since: the snapshot still names them.
    ExperimentRun.no_workspace_objects.filter(pk=frozen["base"].pk).update(deleted=True)
    UserEvalMetric.no_workspace_objects.filter(pk=frozen["keys"]["Toxicity"]).update(
        deleted=True
    )
    [listed] = result(auth_client.get(frozen["url"]))["snapshots"]
    assert names_and_directions(listed) == NAMED

    # Reading never rewrites what was frozen.
    experiment.refresh_from_db()
    [kept] = experiment.run_metadata[FROZEN_SNAPSHOTS_KEY]
    assert kept == stored
    assert verify_snapshot_integrity(kept)


@pytest.mark.parametrize("kind", ["prompt", "graph"])
def test_the_results_name_what_a_run_ran(auth_client, native_world, kind):
    w = native_world
    if kind == "graph":
        w = binding.graph_variant(w, w["dataset"].workspace)
    run = recorded_run(w)
    grid = result(read(auth_client, w["dataset"], runs=str(run.id), baseline="none"))
    [shown] = grid["summary"]["runs"]
    config = w["config"]
    if kind == "graph":
        expected = {
            "target_type": "agent",
            "target": {
                "graph_id": str(config.graph_id),
                "graph_name": "Native graph",
                "version_id": str(config.graph_version_id),
                "version_name": "v1",
            },
        }
    else:
        version = config.prompt_version
        expected = {
            "target_type": "prompt",
            "target": {
                "prompt_id": str(version.original_template_id),
                "prompt_name": version.original_template.name,
                "prompt_version_id": str(version.id),
                "prompt_version_name": version.template_version,
                "model": "model-a",
                "model_params": {"temperature": 0.2},
            },
        }
    assert shown["recorded_target"] == expected
    # Every other read of runs keys its runs without a target; so does this one.
    assert "target" not in shown and "target_type" not in shown


def test_a_rescored_run_never_names_a_prompt_that_did_not_write_its_answers(
    auth_client, native_world
):
    w = native_world
    key = str(evaluator(w, "Quality", {"higher_is_better": True}).id)
    first = recorded_run(w, [{key: 0.5}, {key: 0.5}])
    finish_native_run(dataset=w["dataset"], run_id=first.id)
    links = recording.rows(w)
    parents = {str(link.snapshot_row_id): str(first.id) for link in links}

    def rescored():
        run = binding.bind(
            w,
            execution_id=uuid.uuid4(),
            eval_only=True,
            parent_sources=native_output_sources(
                links[0].snapshot,
                w["variant"],
                w["output_column"],
                links,
                parent_runs=parents,
            ),
        )
        mark_native_run(dataset=w["dataset"], run_id=run.id, status="queued")
        return run

    def target(run):
        query = {"runs": str(run.id), "baseline": "none"}
        grid = result(read(auth_client, w["dataset"], **query))
        [shown] = grid["summary"]["runs"]
        return shown["recorded_target"]

    made_with = target(first)
    assert made_with["target"]["model"] == "model-a"
    # The prompt has not changed: the scoring run still names it.
    assert target(rescored()) == made_with

    # An edit changes the variant in place, so a new scoring run carries the new
    # version and model although it scored the old answers.
    config = binding.configure_prompt(w, {}, model="model-b")
    again = rescored()
    assert again.prompt_version_id == config.prompt_version_id
    assert again.prompt_version_id != first.prompt_version_id
    assert target(again) is None
    assert target(first) == made_with


def test_an_evaluator_without_a_direction_is_sent_its_threshold_but_no_direction(
    auth_client, native_world
):
    """Run details print no pass rule for it: the server gives it none."""
    w = native_world
    metric = evaluator(w, "Tone", {})
    with allow_content_rewrites():
        # The version of a template that keeps the default threshold.
        metric.pinned_version.pass_threshold = 0.5
        metric.pinned_version.save(update_fields=["pass_threshold"])
    run = recorded_run(w, [{str(metric.id): 0.9}, {str(metric.id): 0.2}])
    grid = result(read(auth_client, w["dataset"], runs=str(run.id), baseline="none"))
    [tone] = grid["summary"]["metrics"]
    assert (tone["name"], tone["pass_threshold"]) == ("Tone", 0.5)
    assert tone["higher_is_better"] is None
    # The names of its versions, beside their ids in `versions`.
    assert tone["version_labels"] == {str(run.id): "v1"}
    assert tone["latest_version"] == "v1"
    assert "version" not in tone
    [pin] = run.evaluator_versions
    assert not pinned_pass_rule(pin)


@pytest.mark.parametrize(
    ("usage", "tokens"),
    [
        ({"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}, 20),
        # A run recorded without a total.
        ({"prompt_tokens": 12, "completion_tokens": 8}, 20),
        (None, None),
    ],
)
def test_the_grid_the_row_panel_and_the_traces_carry_the_tokens(
    auth_client, native_world, usage, tokens
):
    w = native_world
    with override_settings(OTEL_ENABLED=False):
        run = recorded_run(
            w,
            token_usage=usage,
            latency_ms=1250.0,
            cost=0.012,
            trace_id=uuid.uuid4().hex,
        )
    query = {"runs": str(run.id), "baseline": "none"}
    grid = result(read(auth_client, w["dataset"], **query))
    assert [r["results"][str(run.id)]["tokens"] for r in grid["rows"]] == [tokens] * 2
    [row] = result(
        read(
            auth_client,
            w["dataset"],
            full=True,
            example_id=grid["rows"][0]["example_id"],
            **query,
        )
    )["rows"]
    assert row["results"][str(run.id)]["trials_detail"][0]["tokens"] == tokens

    page = list_run_traces(run, project_ids=[])
    served = ExperimentRunTracesResultSerializer(
        {
            "run_id": run.id,
            "traces": page.traces,
            "not_joined": page.not_joined,
            "items_with_trace": page.items_with_trace,
            "limit": page.limit,
            "offset": page.offset,
            "has_more": page.has_more,
        }
    ).data
    assert len(served["traces"]) == 2
    for trace in served["traces"]:
        assert trace["latency_ms"] == 1250.0
        assert trace["tokens"] == tokens
        assert trace["cost_usd"] == 0.012


def test_catalog_and_experiment_detail_expose_recorded_target_and_variant_id(
    auth_client, native_world
):
    from model_hub.serializers.results_runs import (
        CanonicalRunSerializer,
        ResultsRunsQuerySerializer,
    )

    assert ResultsRunsQuerySerializer(data={"include": "target"}).is_valid()
    w = native_world
    run = recorded_run(w)
    catalog = result(
        read(
            auth_client,
            w["dataset"],
            "dataset-results-runs",
            include="metrics,config,lineage",
        )
    )
    [shown] = catalog["results"]
    version = w["config"].prompt_version
    assert shown["run_id"] == str(run.id)
    assert shown["native_variant_id"] == str(w["variant"].id)
    assert shown["recorded_target"] == {
        "target_type": "prompt",
        "target": {
            "prompt_id": str(version.original_template_id),
            "prompt_name": version.original_template.name,
            "prompt_version_id": str(version.id),
            "prompt_version_name": version.template_version,
            "model": "model-a",
            "model_params": {"temperature": 0.2},
        },
    }
    assert "target" not in shown and "target_type" not in shown

    serialized = CanonicalRunSerializer(shown).data
    assert serialized["native_variant_id"] == str(w["variant"].id)
    assert serialized["recorded_target"] == shown["recorded_target"]

    detail = auth_client.get(f"/model-hub/experiments/v2/{w['experiment'].id}/")
    assert detail.status_code == 200, detail.data
    [detail_run] = detail.data["result"]["runs"]
    assert detail_run["run_id"] == str(run.id)
    assert detail_run["native_variant_id"] == str(w["variant"].id)
    assert detail_run["recorded_target"] == shown["recorded_target"]


def test_leaderboard_name_includes_prompt_when_run_name_is_model():
    from model_hub.services.leaderboards import _leaderboard_run_name

    prompt_run = {
        "label": "#29",
        "name": "stub-support",
        "recorded_target": {
            "target_type": "prompt",
            "target": {
                "prompt_name": "Friendly steps",
                "prompt_version_name": "v1",
                "model": "stub-support",
            },
        },
    }
    assert _leaderboard_run_name(prompt_run) == "stub-support · Friendly steps v1"
    custom = {**prompt_run, "name": "Reply A"}
    assert _leaderboard_run_name(custom) == "Reply A"
