"""Remote scorers on the runs and rows customers have, called over real HTTPS.

The scorer is a small HTTPS server on 127.0.0.1. Only the two address lookups of the
scorer service are replaced for it; the pinned transport, the signature and the
certificate check are the product's own.
"""

import hashlib
import hmac
import http.server
import json
import ssl
import threading
import time
import uuid
from unittest.mock import patch

import certifi
import pytest
from cryptography.fernet import Fernet

from accounts.tests.test_rbac_regressions import _viewer_client
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.eval_groups import EvalGroup
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.experiments import ExperimentRun, ExperimentsTable
from model_hub.services.dataset_snapshot import create_dataset_snapshot
from model_hub.services.experiment_run_creation import create_experiment_run
from model_hub.services.experiment_run_ingestion import (
    ExternalRunResultInput,
    ingest_external_run_results,
)
from model_hub.services.external_metrics import (
    ExternalMetricDefinition,
    create_or_reuse_external_metric,
)
from model_hub.services.remote_eval import call_scorer
from model_hub.tests.test_remote_eval import (
    CREATE,
    TEST,
    create,
    definition,
    detail,
    job_url,
    run_job,
)
from model_hub.tests.test_results_launch_reads import read, result
from tfc.utils.ssrf_guard import IPClass
from webhooks.tests.test_transport_tls import _ca, _leaf, _pem

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]
SERVICE = "model_hub.services.remote_eval"
HOST = "scorer.example.com"


@pytest.fixture(autouse=True)
def encryption(settings):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.calls.append((self.path, dict(self.headers), body))
        answers = self.server.answers
        status, headers, answer, wait = answers.pop(0) if answers[1:] else answers[0]
        time.sleep(wait)
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)

    def log_message(self, *_args):
        pass


def says(answer, status=200, wait=0, **headers):
    body = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
    return status, {key.replace("_", "-"): v for key, v in headers.items()}, body, wait


GOOD = says({"score": 0.8, "reason": "matched"})


@pytest.fixture
def scorer(tmp_path, monkeypatch):
    """A customer's scorer; ``answers`` are given in turn and the last one stays."""
    root_key, root = _ca("remote scorer test root")
    key, cert = _leaf(root_key, root, HOST)
    files = {"root": _pem(root), "key": _pem(key, key=True), "cert": _pem(cert)}
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    server.calls, server.answers = [], [GOOD]
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(tmp_path / "cert"), str(tmp_path / "key"))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    server.url = f"https://{HOST}:{server.server_address[1]}/score?kind=refund"
    monkeypatch.setattr(certifi, "where", lambda: str(tmp_path / "root"))
    monkeypatch.setattr(f"{SERVICE}.resolve_all", lambda *_: ["127.0.0.1"])
    with patch(f"{SERVICE}.classify_ip", return_value=IPClass.PUBLIC) as classify:
        server.classify = classify
        yield server
    server.shutdown()
    server.server_close()


def signatures(call, *secrets):
    """Which of ``secrets`` signed the raw body of ``call``, as a customer checks it."""
    _, headers, body = call
    sent = headers["X-FutureAGI-Signature"].split(",")
    return [
        "sha256=" + hmac.new(key.encode(), body, hashlib.sha256).hexdigest() in sent
        for key in secrets
    ]


def test_a_customer_can_check_the_signature_before_and_after_a_new_secret(
    auth_client, scorer
):
    created = auth_client.post(
        CREATE,
        {
            "name": "signed_check",
            "remote": definition(url=scorer.url, auth={"kind": "hmac"}),
        },
        format="json",
    )
    assert created.status_code == 200, created.content
    scorer_id = created.json()["result"]["id"]
    first = created.json()["result"]["signing_secret"]
    body = {"template_id": scorer_id, "inputs": {"question": "why?"}, "output": "yes"}

    tested = auth_client.post(TEST, body, format="json").json()["result"]
    assert tested["verdict"] == {"value": 0.8, "passed": True, "reason": "matched"}
    path, _, sent = scorer.calls[-1]
    assert path == "/score?kind=refund"
    assert json.loads(sent) == {"inputs": {"question": "why?"}, "output": "yes"}
    assert signatures(scorer.calls[-1], first, "another-secret") == [True, False]

    rotated = auth_client.patch(
        detail(scorer_id), {"rotate_secret": True}, format="json"
    )
    second = rotated.json()["result"]["signing_secret"]
    auth_client.post(TEST, body, format="json")
    assert signatures(scorer.calls[-1], first, second) == [True, True]


@pytest.mark.parametrize(
    "answers,changes,calls,verdict",
    [
        (
            [says(b"", 429, Retry_After="0"), says(b"", 503, Retry_After="0"), GOOD],
            {"retries": 2, "retry_on": ["429", "5xx"]},
            3,
            {"value": 0.8, "passed": True, "reason": "matched"},
        ),
        (
            [says(b"", 503), GOOD],
            {"retries": 2, "retry_on": ["429"]},
            1,
            {"error": "Remote scorer returned HTTP 503"},
        ),
        (
            [says({"score": 1}, wait=1)],
            {"timeout_ms": 300},
            1,
            {"error": "Remote scorer timed out"},
        ),
        (
            [says({"score": 7})],
            {},
            1,
            {"error": "score error: invalid JSON answer or output value"},
        ),
        (
            [says(b"<html>")],
            {},
            1,
            {"error": "score error: invalid JSON answer or output value"},
        ),
        (
            [says(b"", 302, Location="https://127.0.0.1/admin"), GOOD],
            {"retries": 2, "retry_on": ["429", "5xx", "timeout"]},
            1,
            {"error": "Remote scorer returned HTTP 302"},
        ),
    ],
)
def test_what_a_run_makes_of_an_answer(scorer, answers, changes, calls, verdict):
    scorer.answers = list(answers)
    remote = definition(url=scorer.url, **changes)
    view = call_scorer(remote, {}, {"question": "why?"}, "yes", retry=True)
    assert view["verdict"] == verdict
    assert len(scorer.calls) == len(view["tries"]) == calls


def test_a_name_that_turns_private_after_it_was_saved_is_not_called(
    auth_client, scorer
):
    scorer_id = create(auth_client, definition(url=scorer.url))
    scorer.classify.return_value = IPClass.PRIVATE
    tested = auth_client.post(TEST, {"template_id": scorer_id}, format="json")
    assert tested.status_code == 400, tested.content
    view = call_scorer(definition(url=scorer.url), {}, {}, "")
    assert "error" in view["verdict"]
    assert scorer.calls == []


@pytest.fixture
def table(organization, workspace, user):
    """A dataset of two rows; the second has no tone, so no cell for it."""
    dataset = Dataset.no_workspace_objects.create(
        name="Support answers",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    columns = {
        name: Column.objects.create(
            dataset=dataset, name=name, data_type="text", source="OTHERS"
        )
        for name in ("Question asked", "tone")
    }
    for order, texts in enumerate((("first", "calm"), ("second",))):
        row = Row.objects.create(dataset=dataset, order=order)
        for column, text in zip(columns.values(), texts, strict=False):
            Cell.objects.create(dataset=dataset, row=row, column=column, value=text)
    return dataset, columns


def save_version(client, dataset, columns):
    """The version the dataset's own Save makes: cells stored by column id."""
    column = columns["Question asked"]
    row = Row.objects.get(dataset=dataset, order=0)
    saved = client.post(
        f"/model-hub/datasets/{dataset.id}/versions/",
        {
            "base_version_id": None,
            "description": "saved",
            "operations": [
                {
                    "op": "update_cell",
                    "row_id": str(row.id),
                    "column_id": str(column.id),
                    "value": "first, edited",
                }
            ],
        },
        format="json",
    )
    assert saved.status_code == 201, saved.content
    return saved.json()["result"]["version"]["id"]


def upload_version(client, dataset, _columns):
    """The version an SDK upload makes: each row as the caller wrote it."""
    rows = (
        {"Question asked": "first, edited", "tone": "calm"},
        {"Question asked": "second", "tone": ""},
    )
    saved = client.post(
        f"/model-hub/datasets/{dataset.id}/versions/",
        {"items": [{"input": row} for row in rows]},
        format="json",
    )
    assert saved.status_code == 201, saved.content
    return saved.json()["result"]["id"]


def capture_version(_client, dataset, columns):
    """The version a platform experiment makes: its columns are in table_schema."""
    Cell.objects.filter(row__order=0, column=columns["Question asked"]).update(
        value="first, edited"
    )
    experiment = ExperimentsTable.objects.create(
        dataset=dataset, name="Platform experiment", user=dataset.user
    )
    create_dataset_snapshot(dataset, experiment, native_identity=True)
    version = DatasetVersion.no_workspace_objects.get(dataset=dataset)
    assert isinstance(version.metadata["columns"], dict)
    return version.id


def sdk_run(version, user):
    """A finished run as the SDK records one, with a score of its own."""
    binding = create_or_reuse_external_metric(
        dataset=version.dataset,
        user=user,
        definition=ExternalMetricDefinition(
            name="own_check",
            output_type="pass_fail",
            source_hash="a" * 64,
            higher_is_better=True,
        ),
    )
    examples = list(version.items.order_by("example_id"))
    run = create_experiment_run(
        run_id=uuid.uuid4(),
        dataset_version=version,
        created_by=user,
        task_kind="external",
        evaluator_metrics=[binding.metric],
        expected_items=[(example.example_id, 1) for example in examples],
    )
    own_score = {
        "metric_id": str(binding.metric.id),
        "evaluator_version_id": str(binding.version.id),
        "status": "assessed",
        "value": 1,
    }
    dataset = version.dataset
    done = ingest_external_run_results(
        run_id=run.id,
        organization_id=dataset.organization_id,
        workspace_id=dataset.workspace_id,
        results=[
            ExternalRunResultInput(
                example_id=example.example_id,
                trial_number=1,
                receipt_key=f"upload-{number}",
                status="completed",
                output="an answer",
                score_refs=[own_score],
            )
            for number, example in enumerate(examples)
        ],
    )
    assert done.run.status == "completed"
    return done.run


def score_run(client, scorer_id, run):
    with patch("model_hub.tasks.remote_eval.score_remote_run.delay"):
        queued = client.post(
            detail(scorer_id, "score-run/"), {"run_id": str(run.id)}, format="json"
        )
    assert queued.status_code == 202, queued.content
    job_id = queued.json()["result"]["job_id"]
    run_job(job_id)
    return client.get(job_url(job_id)).json()["result"]


@pytest.mark.parametrize(
    "make_version", [save_version, upload_version, capture_version]
)
@pytest.mark.parametrize(
    "mapping", [{"question": "Question asked", "mood": "tone"}, {}]
)
def test_a_run_is_sent_by_column_name_and_both_runs_stay_readable(
    auth_client, scorer, table, user, make_version, mapping
):
    dataset, columns = table
    version = DatasetVersion.no_workspace_objects.get(
        id=make_version(auth_client, dataset, columns)
    )
    run = sdk_run(version, user)
    scorer_id = create(auth_client, definition(url=scorer.url, mapping=mapping))

    job = score_run(auth_client, scorer_id, run)
    assert (job["status"], job["result"]["scored"], job["failed"]) == ("done", 2, 0)
    names = ("question", "mood") if mapping else ("Question asked", "tone")
    sent = [json.loads(body)["inputs"] for _, _, body in scorer.calls]
    assert sorted(sent, key=lambda inputs: inputs[names[0]]) == [
        dict(zip(names, ("first, edited", "calm"), strict=True)),
        dict(zip(names, ("second", ""), strict=True)),
    ]

    child_id = job["result"]["child_run_id"]
    listed = result(read(auth_client, dataset, route="dataset-results-runs"))
    assert {item["run_id"] for item in listed["results"]} == {str(run.id), child_id}
    # Each on its own: runs with other evaluators are never compared.
    for run_id, scored in ((str(run.id), False), (child_id, True)):
        grid = result(read(auth_client, dataset, runs=run_id, baseline="none"))
        assert len(grid["rows"]) == 2
        assert ("remote_check" in json.dumps(grid)) is scored
    child = ExperimentRun.no_workspace_objects.get(id=child_id)
    for item in child.items.all():
        assert [ref["value"] for ref in item.score_refs] == [1, 0.8]
    for item in run.items.all():
        assert [ref["value"] for ref in item.score_refs] == [1]


def test_a_mapping_may_name_a_saved_column_by_its_id(auth_client, scorer, table, user):
    dataset, columns = table
    version = DatasetVersion.no_workspace_objects.get(
        id=save_version(auth_client, dataset, columns)
    )
    mapping = {"mood": str(columns["tone"].id)}
    scorer_id = create(auth_client, definition(url=scorer.url, mapping=mapping))
    assert score_run(auth_client, scorer_id, sdk_run(version, user))["failed"] == 0
    sent = [json.loads(body)["inputs"] for _, _, body in scorer.calls]
    assert sorted(inputs["mood"] for inputs in sent) == ["", "calm"]


@pytest.mark.parametrize("named_by", ["name", "id", None])
def test_a_test_on_one_row_sends_the_row_as_a_run_does(
    auth_client, scorer, table, user, named_by
):
    dataset, columns = table
    row = Row.objects.get(dataset=dataset, order=1)
    verdict = Column.objects.create(
        dataset=dataset, name="own check", data_type="text", source="evaluation"
    )
    Cell.objects.create(dataset=dataset, row=row, column=verdict, value="1")
    version = DatasetVersion.no_workspace_objects.get(
        id=save_version(auth_client, dataset, columns)
    )
    tone = columns["tone"]
    mapping = {"mood": str(getattr(tone, named_by))} if named_by else {}
    scorer_id = create(auth_client, definition(url=scorer.url, mapping=mapping))
    assert score_run(auth_client, scorer_id, sdk_run(version, user))["failed"] == 0
    by_run = [json.loads(body)["inputs"] for _, _, body in scorer.calls]
    scorer.calls.clear()

    tested = auth_client.post(
        TEST,
        {
            "template_id": scorer_id,
            "dataset_id": str(dataset.id),
            "row_id": str(row.id),
        },
        format="json",
    )
    assert tested.status_code == 200, tested.content
    ((_, _, body),) = scorer.calls
    sent = json.loads(body)["inputs"]
    assert sent == (
        {"mood": ""} if named_by else {"Question asked": "second", "tone": ""}
    )
    assert sent in by_run


@pytest.mark.parametrize(
    "metadata",
    [
        {"columns": ["a"]},
        {"snapshot_format": "dataset-rows-v1", "columns": ["a"]},
        {"table_schema": {"columns": [{"id": 1}]}},
    ],
)
def test_an_upload_that_uses_the_same_names_is_sent_as_it_was_stored(
    auth_client, scorer, table, user, metadata
):
    dataset, _ = table
    row = {"values": {"a": "first"}}
    saved = auth_client.post(
        f"/model-hub/datasets/{dataset.id}/versions/",
        {"items": [{"input": row}], "metadata": metadata},
        format="json",
    )
    assert saved.status_code == 201, saved.content
    version = DatasetVersion.no_workspace_objects.get(id=saved.json()["result"]["id"])
    scorer_id = create(auth_client, definition(url=scorer.url, mapping={}))
    assert score_run(auth_client, scorer_id, sdk_run(version, user))["failed"] == 0
    assert [json.loads(body)["inputs"] for _, _, body in scorer.calls] == [row]


def test_a_deleted_scorer_calls_nobody_and_leaves_the_runs_readable(
    auth_client, scorer, table, user
):
    dataset, columns = table
    version = DatasetVersion.no_workspace_objects.get(
        id=save_version(auth_client, dataset, columns)
    )
    run = sdk_run(version, user)
    scorer_id = create(auth_client, definition(url=scorer.url, mapping={}))
    assert score_run(auth_client, scorer_id, run)["status"] == "done"
    with patch("model_hub.tasks.remote_eval.score_remote_run.delay"):
        waiting = auth_client.post(
            detail(scorer_id, "score-run/"), {"run_id": str(run.id)}, format="json"
        )
    scorer.calls.clear()

    deleted = auth_client.post(
        "/model-hub/eval-templates/bulk-delete/",
        {"template_ids": [scorer_id]},
        format="json",
    )
    assert deleted.status_code == 200, deleted.content
    run_job(waiting.json()["result"]["job_id"])
    assert scorer.calls == []
    assert auth_client.get(detail(scorer_id)).status_code == 404
    listed = result(read(auth_client, dataset, route="dataset-results-runs"))
    assert len(listed["results"]) == 2


def test_a_viewer_reads_a_scorer_and_can_change_or_call_nothing(
    auth_client, scorer, table, user, organization, workspace
):
    dataset, columns = table
    version = DatasetVersion.no_workspace_objects.get(
        id=save_version(auth_client, dataset, columns)
    )
    run = sdk_run(version, user)
    remote = definition(url=scorer.url, mapping={})
    scorer_id = create(auth_client, remote)
    viewer = _viewer_client(organization, workspace)

    shown = viewer.get(detail(scorer_id))
    assert shown.status_code == 200, shown.content
    assert "kind=refund" not in shown.content.decode()
    refused = (
        viewer.post(CREATE, {"name": "mine", "remote": remote}, format="json"),
        viewer.patch(detail(scorer_id), {"rotate_secret": True}, format="json"),
        viewer.post(TEST, {"template_id": scorer_id}, format="json"),
        viewer.post(
            detail(scorer_id, "score-run/"), {"run_id": str(run.id)}, format="json"
        ),
    )
    for response in refused:
        assert response.status_code == 403, response.content
    assert scorer.calls == []


def test_nothing_that_cannot_run_a_remote_scorer_takes_one(auth_client, scorer, table):
    """Datasets, tasks, groups, composites and trees have no evaluator for it."""
    dataset, _ = table
    scorer_id = create(auth_client, definition(url=scorer.url))
    template = EvalTemplate.no_workspace_objects.get(id=scorer_id)

    for params in ({}, {"eval_type": "user"}, {"eval_type": "previously_configured"}):
        listed = auth_client.get(
            f"/model-hub/develops/{dataset.id}/get_evals_list/", params
        )
        assert listed.status_code == 200, listed.content
        assert scorer_id not in listed.content.decode(), params

    body = {
        "name": "remote_on_rows",
        "template_id": scorer_id,
        "config": {
            "mapping": {"output": "tone", "question": "Question asked"},
            "config": {},
        },
    }
    add = f"/model-hub/develops/{dataset.id}/add_user_eval/"
    for path, extra in (
        (add, {"run": False}),
        (add, {"run": False, "save_as_template": True}),
        ("/model-hub/eval-user-template/create/", {"dataset_id": str(dataset.id)}),
    ):
        added = auth_client.post(path, {**body, **extra}, format="json")
        assert added.status_code == 400, added.content
        assert "Remote scorers cannot be added" in added.content.decode()
    assert not UserEvalMetric.no_workspace_objects.filter(dataset=dataset).exists()
    assert not EvalTemplate.no_workspace_objects.filter(name="remote_on_rows").exists()

    group = auth_client.post(
        "/model-hub/eval-groups/",
        {"name": "with-remote", "eval_template_ids": [scorer_id]},
        format="json",
    )
    assert group.status_code == 400, group.content
    assert "Remote scorers cannot join an eval group." in group.content.decode()
    assert not EvalGroup.objects.filter(name="with-remote").exists()

    composite = auth_client.post(
        "/model-hub/eval-templates/create-composite/",
        {
            "name": "with_remote",
            "child_template_ids": [scorer_id],
            "composite_child_axis": template.output_type_normalized,
        },
        format="json",
    )
    assert composite.status_code == 400, composite.content
    assert "Remote scorers cannot be used" in composite.content.decode()

    copied = auth_client.post(
        "/model-hub/duplicate-eval-template/",
        {"eval_template_id": scorer_id, "name": "remote_copy"},
        format="json",
    )
    assert copied.status_code == 400, copied.content
    assert "Remote scorers cannot be duplicated" in copied.content.decode()
    names = EvalTemplate.no_workspace_objects.filter(eval_type="remote")
    assert list(names.values_list("name", flat=True)) == ["remote_check"]


def test_a_tree_cannot_ask_a_remote_scorer(
    auth_client, scorer, organization, workspace
):
    from model_hub.services.dag_eval_runs import askable_eval

    scorer_id = create(auth_client, definition(url=scorer.url))
    assert askable_eval(scorer_id, organization, workspace) is None
