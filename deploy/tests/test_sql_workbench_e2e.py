"""SQL Workbench deployment contracts; no Docker daemon or database needed."""

import re
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


# helm template cannot read a generated FI_API_SECRET_PEPPER back, so the
# chart refuses to render without one ("API key pepper" in the chart README).
RENDER_ONLY_PEPPER = ["--set-string", "secrets.apiSecretPepper=render-only-test-pepper-never-applied-00"]


def test_sql_scan_worker_is_always_on_and_bounded():
    services = yaml.safe_load((ROOT / "docker-compose.distributed.yml").read_text())[
        "services"
    ]
    sql = services["worker-sql-workbench"]
    assert sql["profiles"] == []
    assert sql["environment"]["TEMPORAL_TASK_QUEUE"] == "sql_workbench"
    assert sql["environment"]["TEMPORAL_MAX_CONCURRENT_ACTIVITIES"] == 2
    assert sql["env_file"] == services["worker-exact-aggregation"]["env_file"]
    assert (
        services["worker-exact-aggregation"]["environment"][
            "TEMPORAL_MAX_CONCURRENT_ACTIVITIES"
        ]
        == 1
    )


def test_all_runtime_sql_settings_are_in_inventory_and_examples():
    backend = ROOT / "futureagi"
    names = set()
    for path in (backend / "tracer/sql_workbench").glob("*.py"):
        names.update(re.findall(r"SQL_WORKBENCH_[A-Z_0-9]+", path.read_text()))
    data = tomllib.loads((ROOT / "deploy/env-reference.toml").read_text())
    inventory = {
        key
        for part in data["part"]
        for section in part.get("section", [])
        for row in section.get("row", [])
        for key in row.get("keys", [])
    }
    assert names and names <= inventory
    for path in [ROOT / ".env.example", backend / ".env.example"]:
        if not path.exists():
            continue
        values = dict(
            re.findall(r"^(SQL_WORKBENCH_[A-Z_0-9]+)=(.*)$", path.read_text(), re.M)
        )
        assert names <= values.keys(), path


@pytest.mark.parametrize("exact", ["true", "false"])
def test_helm_sql_worker_is_independent_of_exact_refresh(exact):
    import shutil
    import subprocess

    if not shutil.which("helm"):
        pytest.skip("helm is required for chart rendering")
    chart = ROOT / "deploy/helm/futureagi"
    render = subprocess.run(
        [
            "helm",
            "template",
            "sql-test",
            str(chart),
            "-f",
            str(chart / "examples/bundled.yaml"),
            *RENDER_ONLY_PEPPER,
            "--set",
            f"worker.exactAggregation.enabled={exact}",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    deployments = [
        item
        for item in yaml.safe_load_all(render.stdout)
        if item and item.get("kind") == "Deployment"
    ]
    sql = next(
        item
        for item in deployments
        if item["metadata"]["name"].endswith("worker-sql-workbench")
    )
    env = {
        item["name"]: item.get("value")
        for item in sql["spec"]["template"]["spec"]["containers"][0]["env"]
    }
    assert env["TEMPORAL_TASK_QUEUE"] == "sql_workbench"
    assert env["TEMPORAL_MAX_CONCURRENT_ACTIVITIES"] == "2"
    assert sql["spec"]["replicas"] == 1
