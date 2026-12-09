"""Run the generated Agent Harness against the live Django Model Hub API.

Only the agent executable and trace exporter are replaced. The runner uses
real HTTP, API-key authentication, and the real dataset and run routes.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
import requests

from accounts.models.user import OrgApiKey
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.experiments import ExperimentRun, ExperimentsTable
from model_hub.services.dataset_version_service import (
    DatasetVersionItemInput,
    create_dataset_version,
)
from model_hub.services.experiment_recording import recording_state

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]

FIXTURE = Path(__file__).parent / "fixtures" / "your_code_runner_harness.py"
DATASET_PLACEHOLDER = "d0000000-0000-4000-8000-000000000001"
EXPERIMENT_PLACEHOLDER = "e0000000-0000-4000-8000-000000000002"
RUN_PLACEHOLDER = "a0000000-0000-4000-8000-000000000003"
QUESTIONS = ("What is 2+2?", "Capital of France?")
TRIALS = (1, 2)

# Trace locally and observe the record acknowledgement without replacing it.
RUN_WITH_LOCAL_TRACE = """
import json
import runpy
import sys
import types
from pathlib import Path
from urllib.parse import urlsplit

from opentelemetry.sdk.trace import TracerProvider
from requests import Session

record_reply = Path(sys.argv.pop(1))
send = Session.send


def observe_record(self, request, **kwargs):
    response = send(self, request, **kwargs)
    if request.method == 'POST' and urlsplit(request.url).path.endswith('/record/'):
        result = response.json().get('result', {}) if response.status_code == 200 else {}
        record_reply.write_text(json.dumps({
            'status_code': response.status_code,
            'run_id': result.get('run_id'),
            'recorded': result.get('recorded') is True,
        }), encoding='utf-8')
    return response


Session.send = observe_record

sdk = types.ModuleType('fi_instrumentation')
sdk.register = lambda **kwargs: TracerProvider()
sdk.fi_types = types.ModuleType('fi_instrumentation.fi_types')
sdk.fi_types.ProjectType = types.SimpleNamespace(EXPERIMENT='experiment')
sys.modules[sdk.__name__] = sdk
sys.modules[sdk.fi_types.__name__] = sdk.fi_types
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name='__main__')
"""


@pytest.fixture
def harness_dataset(organization, workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name="your-code-harness",
        organization=organization,
        workspace=workspace,
        user=user,
    )
    column = Column.no_workspace_objects.create(
        dataset=dataset, name="question", data_type="text", source="OTHERS"
    )
    dataset.column_order = [str(column.id)]
    dataset.save(update_fields=["column_order"])
    rows = [
        Row.no_workspace_objects.create(dataset=dataset, order=i)
        for i in range(len(QUESTIONS))
    ]
    for row, question in zip(rows, QUESTIONS, strict=True):
        Cell.no_workspace_objects.create(
            dataset=dataset, row=row, column=column, value=question
        )
    version = create_dataset_version(
        dataset=dataset,
        items=[
            DatasetVersionItemInput(input={"question": question}, legacy_row_id=row.id)
            for row, question in zip(rows, QUESTIONS, strict=True)
        ],
        created_by=user,
        description="Saved before the harness starts",
        metadata={"capture": "external-runner-v1", "column_order": [column.name]},
    )
    experiment = ExperimentsTable.no_workspace_objects.create(
        name="your-code-harness",
        dataset=dataset,
        user=user,
        run_policy={"record": False},
    )
    key = OrgApiKey.no_workspace_objects.create(
        name="your-code-harness",
        organization=organization,
        workspace=workspace,
        user=user,
        type="user",
    )
    examples_by_row = {
        item.legacy_row_id: str(item.example_id)
        for item in version.items.filter(deleted=False)
    }
    assert set(examples_by_row) == {row.id for row in rows}
    assert set(examples_by_row.values()).isdisjoint(str(row.id) for row in rows)
    return (
        dataset,
        version,
        experiment,
        key,
        {
            examples_by_row[row.id]: question
            for row, question in zip(rows, QUESTIONS, strict=True)
        },
    )


def run_harness(tmp_path, base_url, key, dataset_id, experiment_id, run_id):
    script = FIXTURE.read_text(encoding="utf-8")
    for placeholder, actual in (
        (DATASET_PLACEHOLDER, dataset_id),
        (EXPERIMENT_PLACEHOLDER, experiment_id),
        (RUN_PLACEHOLDER, run_id),
    ):
        assert placeholder in script
        script = script.replace(placeholder, str(actual))
    runner = tmp_path / "run_harness_and_upload.py"
    runner.write_text(script, encoding="utf-8")
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    cli = tmp_path / "claude"
    cli.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "print(json.dumps({'type': 'result', 'subtype': 'success', "
        "'result': 'stub saw: ' + sys.argv[sys.argv.index('-p') + 1]}))\n",
        encoding="utf-8",
    )
    cli.chmod(0o700)
    receipt = tmp_path / "receipt"
    record_reply = tmp_path / "record_reply.json"
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            RUN_WITH_LOCAL_TRACE,
            str(record_reply),
            str(runner),
            "--workdir",
            str(workdir),
            "--permissions",
            "read_only",
            "--timeout-s",
            "10",
        ],
        cwd=tmp_path,
        env={
            "PATH": f"{tmp_path}{os.pathsep}{os.defpath}",
            "HOME": str(tmp_path),
            "FI_BASE_URL": base_url,
            "FI_API_KEY": key.api_key,
            "FI_SECRET_KEY": key.secret_key,
            "FI_UPLOADED_RUN_FILE": str(receipt),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    diagnostic = f"{result.stdout}\n{result.stderr}"
    for value in (key.api_key, key.secret_key):
        diagnostic = diagnostic.replace(value, "[redacted]")
    assert result.returncode == 0, diagnostic
    return receipt, record_reply


def test_generated_harness_records_every_planned_try(
    live_server, harness_dataset, tmp_path
):
    dataset, version, experiment, key, questions_by_example = harness_dataset
    base_url = live_server.url
    # Never pass a key to a non-loopback server, even if pytest was configured
    # with an override for its live server.
    assert urlsplit(base_url).hostname in {"localhost", "127.0.0.1"}
    run_id = str(uuid4())
    plan = [
        {"example_id": example, "trial_number": trial}
        for example in questions_by_example
        for trial in TRIALS
    ]

    with requests.Session() as api:
        api.trust_env = False
        api.headers.update({"X-Api-Key": key.api_key, "X-Secret-Key": key.secret_key})
        created = api.post(
            f"{base_url}/model-hub/experiment-runs/",
            json={
                "run_id": run_id,
                "dataset_version_id": str(version.id),
                "experiment_id": str(experiment.id),
                "expected_items": plan,
            },
            allow_redirects=False,
            timeout=10,
        )
        assert created.status_code == 200
        assert created.json()["result"]["id"] == run_id
        run = ExperimentRun.no_workspace_objects.get(pk=run_id)
        assert recording_state(run)["recorded"] is False

        receipt, record_reply = run_harness(
            tmp_path, base_url, key, dataset.id, experiment.id, run_id
        )
        assert json.loads(record_reply.read_text(encoding="utf-8")) == {
            "status_code": 200,
            "run_id": run_id,
            "recorded": True,
        }

        run_url = f"{base_url}/model-hub/experiment-runs/{run_id}/"
        response = api.get(run_url, allow_redirects=False, timeout=10)
        assert response.status_code == 200
        detail = response.json()["result"]
        assert detail["experiment_id"] == str(experiment.id)
        assert detail["dataset_version_id"] == str(version.id)
        assert detail["plan_size"] == len(plan) == 4
        assert detail["status"] == "completed"
        counts = dict.fromkeys(
            ("pending", "running", "failed", "skipped", "not_started"), 0
        )
        counts["completed"] = len(plan)
        assert detail["item_counts"] == counts

        response = api.get(f"{run_url}items/", allow_redirects=False, timeout=10)
        assert response.status_code == 200
        page = response.json()["result"]
        assert page["has_more"] is False
        items = page["items"]
        assert len(items) == len(plan)
        assert {
            (item["example_id"], item["trial_number"]): item["output"] for item in items
        } == {
            (example, trial): f"stub saw: {question}"
            for example, question in questions_by_example.items()
            for trial in TRIALS
        }

        run.refresh_from_db()
        assert recording_state(run)["recorded"] is True
        response = api.get(
            f"{base_url}/model-hub/datasets/{dataset.id}/runs/",
            params={"experiment_id": str(experiment.id)},
            allow_redirects=False,
            timeout=10,
        )
        assert response.status_code == 200
        listed = {
            entry["run_id"]: entry for entry in response.json()["result"]["results"]
        }
        assert listed[run_id]["listed"] is True
        assert listed[run_id]["counts"] == counts
    assert receipt.read_text(encoding="utf-8") == f"{run_id}\n"
