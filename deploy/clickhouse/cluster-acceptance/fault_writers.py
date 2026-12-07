"""Exercise the production backend and collector storage paths on the fault fixture."""

import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CHART = ROOT / "deploy/helm/futureagi"


def rendered_policies():
    """Use the actual bundled/default and explicitly strict release settings."""
    import yaml

    policies = {}
    for user, quorum, overrides in (("fault_bundled", "1", []), ("fault_strict", "2", ["--set", "clickhouse.cluster.insertQuorum=2"])):
        rendered = subprocess.run(
            ["helm", "template", "fault", str(CHART), "-f", str(CHART / "examples/bundled.yaml"),
             "-f", str(CHART / "examples/clickhouse-cluster.yaml"), *overrides],
            capture_output=True, text=True, check=True,
        )
        objects = [obj for obj in yaml.safe_load_all(rendered.stdout) if obj]
        policy = {}
        for component, keys in (("fi-collector", ("FI_CH_DISTRIBUTED", "FI_CH_INSERT_QUORUM")),
                                ("backend", ("CH_CLUSTER_ENABLED", "CH_CLUSTER_INSERT_QUORUM"))):
            pod, = [obj for obj in objects if obj["kind"] == "Deployment" and obj["metadata"]["name"].endswith("-" + component)]
            env = {item['name']: item.get('value') for item in pod['spec']['template']['spec']['containers'][0]['env']}
            policy.update({key: env[key] for key in keys})
            assert [env[key] for key in keys] == ["true", quorum], component
        profile, = [obj['data']['users.xml'] for obj in objects if 'cluster.xml' in obj.get('data', {})]
        assert ET.fromstring(profile).findtext('profiles/default/insert_quorum') == quorum
        policies[user] = policy
    return policies


def _storage_result(command, payload, env, marker, timeout):
    result = subprocess.run(command, input=json.dumps(payload), text=True, env=env,
                            capture_output=True, timeout=timeout)
    # A successful process exit alone (e.g. no Go test matched) is not a receipt.
    if result.returncode or marker not in result.stdout.splitlines():
        raise AssertionError(f"storage proof failed or did not execute: {marker}")


def _request(fixture, user, policy, row, columns):
    port = fixture["port"] + 2
    env = {
        "FI_CH_URL": f"http://127.0.0.1:{port}", "FI_CH_DATABASE": "acceptance_v1",
        "FI_CH_USERNAME": user, "FI_CH_PASSWORD": fixture["password"],
        "FIXTURE_COLLECTOR_CONFIG": str(ROOT / "fi-collector/config/collector.yaml"), **policy,
    }
    data = dict(zip(columns, row, strict=True))
    payload = {k: v.strftime("%Y-%m-%d %H:%M:%S.%f") if isinstance(v, datetime) else v for k, v in data.items()}
    return payload, env, str(user == "fault_bundled").lower()


def write_collector(probe, fixture, user, policy, row, columns):
    payload, env, ack = _request(fixture, user, policy, row, columns)
    _storage_result([str(probe), "-test.run=^TestClusterFaultStorageConfirmation$", "-test.v"],
                    payload, env, f"STORAGE {user} {payload['id']} {ack}", 115)


def write_backend(fixture, user, policy, row, columns):
    from fixture_connections import environment

    payload, env, ack = _request(fixture, user, policy, row, columns)
    # Resolve actual Django settings from the isolated fixture's environment
    # before application imports. No patching clients, settings or statements.
    backend = {**os.environ, **environment(fixture), **env,
               "CH25_HTTP_PORT": str(fixture["port"] + 2), "CH25_USER": user}
    _storage_result([sys.executable, str(Path(__file__).resolve())], payload, backend,
                    f"TRACE {user} {payload['trace_id']} {ack}", 90)


def backend_storage_probe():
    from runtime_paths import enter_backend_root

    enter_backend_root()
    import django
    from tracer.services.clickhouse.v2 import get_v2_config

    cfg = get_v2_config()
    user = cfg["user"]
    if (cfg["host"] != "127.0.0.1" or cfg["database"] != "acceptance_v1"
            or user not in {"fault_bundled", "fault_strict"}):
        raise ValueError("requires an isolated acceptance writer")
    django.setup()
    from tracer.models.trace import Trace
    from tracer.services.clickhouse.v2 import trace_writer

    data = json.load(sys.stdin)
    stamp = datetime.fromisoformat(data["created_at"]).replace(tzinfo=UTC)
    trace = Trace(id=data["trace_id"], project_id=data["project_id"], session_id=data["trace_session_id"],
                  created_at=stamp, updated_at=stamp)
    ack = user == "fault_bundled"
    try:
        installed = trace_writer._get_client().query(
            "SELECT hostName(), currentUser(), toUInt64(getSetting('insert_quorum')), "
            "getSetting('distributed_foreground_insert'), getSetting('async_insert')"
        ).first_row
        assert tuple(installed) == ("ch21", user, 1 if ack else 2, 1, 0), installed
        try:
            trace_writer.insert_trace_rows([trace_writer._trace_to_row(trace)])
        except Exception as exc:
            message = str(exc)
            if ack or not ("TOO_FEW_LIVE_REPLICAS" in message or
                           ("UNKNOWN_STATUS_OF_INSERT" in message and "quorum" in message.lower())):
                raise
        else:
            assert ack, "strict backend writer unexpectedly acknowledged"
    finally:
        trace_writer._reset_client()
    print(f"TRACE {user} {data['trace_id']} {str(ack).lower()}")


if __name__ == "__main__":
    backend_storage_probe()
