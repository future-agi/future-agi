"""Build ephemeral ``drain-config.json`` for ``load/scale_check/scale_check.py drain``.

Reads ``load/scale_check/finished_sets.json`` directly so every required infra
reader is always wired for each journey. Never puts credentials in argv.
"""

from __future__ import annotations

import json
import pathlib
import re
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from load.locustfiles.common import JOURNEYS, is_safe_target_host, validate_target_url

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
FINISHED_SETS_PATH = REPO_ROOT / "load" / "scale_check" / "finished_sets.json"

_FORBIDDEN_ARGV_PATTERNS = (
    re.compile(r"(?i)^--?pass(?:word)?(?:=|$)"),
    re.compile(r"(?i)^PGPASSWORD="),
    re.compile(r"(?i)^(?:POSTGRES|CH|REDIS|MINIO)_PASSWORD="),
    re.compile(r"[a-z][a-z0-9+.-]*://[^/\s:@]+:[^@\s/]+@"),
)


def load_finished_sets(path: pathlib.Path | None = None) -> dict[str, Any]:
    target = path or FINISHED_SETS_PATH
    return json.loads(target.read_text(encoding="utf-8"))


def required_infra_for_journey(
    journey: str, sets: Mapping[str, Any] | None = None
) -> list[str]:
    if journey not in JOURNEYS:
        raise ValueError(f"unknown journey: {journey!r}")
    loaded = dict(sets) if sets is not None else load_finished_sets()
    return [
        name
        for name, journeys in loaded.get("infra", {}).items()
        if journey in journeys
    ]


def _temporal_open_prefix_script(temporal_address: str, prefix: str) -> str:
    return (
        "import asyncio, json\n"
        "from temporalio.client import Client\n"
        "async def main():\n"
        f"    client = await Client.connect({temporal_address!r})\n"
        "    count = 0\n"
        "    async for wf in client.list_workflows(\"ExecutionStatus = 'Running'\"):\n"
        f"        if str(wf.id).startswith({prefix!r}):\n"
        "            count += 1\n"
        "    print(count)\n"
        "asyncio.run(main())\n"
    )


def _temporal_open_type_script(temporal_address: str, workflow_type: str) -> str:
    return (
        "import asyncio\n"
        "from temporalio.client import Client\n"
        "async def main():\n"
        f"    client = await Client.connect({temporal_address!r})\n"
        "    count = 0\n"
        "    async for wf in client.list_workflows(\"ExecutionStatus = 'Running'\"):\n"
        f"        if str(wf.workflow_type) == {workflow_type!r}:\n"
        "            count += 1\n"
        "    print(count)\n"
        "asyncio.run(main())\n"
    )


def _temporal_dispatcher_slots_script(temporal_address: str) -> str:
    return (
        "import asyncio\n"
        "from temporalio.client import Client\n"
        "from temporalio.service import RPCError, RPCStatusCode\n"
        "async def main():\n"
        f"    client = await Client.connect({temporal_address!r})\n"
        "    total = 0\n"
        "    for wf_id in ('call-dispatcher-singleton', 'phone-number-dispatcher-singleton'):\n"
        "        try:\n"
        "            status = await client.get_workflow_handle(wf_id).query('get_status')\n"
        "            if isinstance(status, dict):\n"
        "                total += int(status.get('active_count', 0)) + int(status.get('pending_count', 0))\n"
        "        except RPCError as exc:\n"
        "            if exc.status != RPCStatusCode.NOT_FOUND:\n"
        "                raise\n"
        "    print(max(0, total))\n"
        "asyncio.run(main())\n"
    )


def _alk_runner_processes_script(proc_root: str = "/proc") -> str:
    return (
        "import os, pathlib\n"
        "self_pid = os.getpid()\n"
        "needles = ('alk-' + 'runner-', 'fi.simulate.hosted.' + 'child_entrypoint')\n"
        "count = 0\n"
        f"for entry in pathlib.Path({proc_root!r}).iterdir():\n"
        "    if not entry.name.isdigit() or int(entry.name) == self_pid:\n"
        "        continue\n"
        "    try:\n"
        "        cmd = (entry / 'cmdline').read_bytes().decode('utf-8', errors='ignore')\n"
        "    except OSError:\n"
        "        continue\n"
        "    if any(n in cmd for n in needles):\n"
        "        count += 1\n"
        "print(count)\n"
    )


_SAFE_OPENER_SNIPPET = (
    "class _NoRedir(urllib.request.HTTPRedirectHandler):\n"
    "    def redirect_request(self, req, fp, code, msg, headers, newurl):\n"
    "        raise SystemExit(f'unexpected redirect {code}')\n"
    "_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedir())\n"
)


def _mock_daytona_sandboxes_script(daytona_url: str) -> str:
    endpoint = f"{daytona_url.rstrip('/')}/_debug/sandboxes"
    return (
        "import json, urllib.request\n"
        + _SAFE_OPENER_SNIPPET
        + f"with _opener.open({endpoint!r}, timeout=10) as resp:\n"
        + "    body = json.loads(resp.read(1048576).decode('utf-8'))\n"
        + "if isinstance(body, list):\n"
        + "    print(len(body))\n"
        + "elif isinstance(body, dict) and isinstance(body.get('count'), int) "
        + "and not isinstance(body.get('count'), bool) and body['count'] >= 0:\n"
        + "    print(body['count'])\n"
        + "else:\n"
        + "    raise SystemExit('unexpected sandbox response')\n"
    )


def _fi_collector_lag_script(collector_admin_url: str) -> str:
    endpoint = f"{collector_admin_url.rstrip('/')}/metrics"
    return (
        "import os, urllib.request\n"
        + _SAFE_OPENER_SNIPPET
        + "token = os.environ.get('FI_COLLECTOR_ADMIN_TOKEN', '').strip()\n"
        + "if not token:\n"
        + "    raise SystemExit('missing FI_COLLECTOR_ADMIN_TOKEN')\n"
        + f"req = urllib.request.Request({endpoint!r}, headers={{'Authorization': f'Bearer {{token}}'}})\n"
        + "with _opener.open(req, timeout=10) as resp:\n"
        + "    text = resp.read(1048576).decode('utf-8', errors='replace')\n"
        + "vals = {}\n"
        + "for line in text.splitlines():\n"
        + "    if not line or line.startswith('#'):\n"
        + "        continue\n"
        + "    parts = line.split()\n"
        + "    if len(parts) >= 2:\n"
        + "        metric = parts[0].split('{', 1)[0]\n"
        + "        try:\n"
        + "            vals[metric] = vals.get(metric, 0.0) + float(parts[1])\n"
        + "        except ValueError:\n"
        + "            pass\n"
        + "if 'fi_collector_writer_rows_accepted_total' not in vals:\n"
        + "    raise SystemExit('missing fi_collector_writer_rows_accepted_total')\n"
        + "accepted = vals['fi_collector_writer_rows_accepted_total']\n"
        + "inserted = vals.get('fi_collector_writer_rows_inserted_total', 0.0)\n"
        + "dead = vals.get('fi_collector_writer_rows_dead_lettered_total', 0.0)\n"
        + "lost = vals.get('fi_collector_writer_rows_lost_total', 0.0)\n"
        + "if not (dead == 0 and lost == 0):\n"
        + "    raise SystemExit(f'collector dropped rows (dead_lettered={dead}, lost={lost})')\n"
        + "usage_q = vals.get('fi_collector_usage_queue_depth', 0.0)\n"
        + "lag = max(0, int(round(accepted - inserted)) + int(round(usage_q)))\n"
        + "print(lag)\n"
    )


def _gateway_webhook_unflushed_script(gateway_url: str) -> str:
    endpoint = f"{gateway_url.rstrip('/')}/-/metrics"
    return (
        "import math, os, urllib.request\n"
        + _SAFE_OPENER_SNIPPET
        + "token = os.environ.get('AGENTCC_ADMIN_TOKEN', '').strip()\n"
        + "if not token:\n"
        + "    raise SystemExit('missing AGENTCC_ADMIN_TOKEN')\n"
        + f"req = urllib.request.Request({endpoint!r}, headers={{'Authorization': f'Bearer {{token}}'}})\n"
        + "with _opener.open(req, timeout=10) as resp:\n"
        + "    text = resp.read(1048576).decode('utf-8', errors='replace')\n"
        + "backlog_required = {\n"
        + "    'agentcc_log_flusher_buffer_records',\n"
        + "    'agentcc_log_flusher_spill_records',\n"
        + "}\n"
        + "backlog_targets = backlog_required | {'agentcc_logspool_pending_batches'}\n"
        + "drop_required = {'agentcc_log_flusher_dropped_records_total'}\n"
        + "drop_targets = drop_required | {'agentcc_logspool_dropped_batches_total'}\n"
        + "all_targets = backlog_targets | drop_targets\n"
        + "required = backlog_required | drop_required\n"
        + "seen = set()\n"
        + "total = 0.0\n"
        + "dropped_total = 0.0\n"
        + "for raw_line in text.splitlines():\n"
        + "    line = raw_line.strip()\n"
        + "    if not line or line.startswith('#'):\n"
        + "        continue\n"
        + "    if '{' in line:\n"
        + "        metric, rest = line.split('{', 1)\n"
        + "        metric = metric.strip()\n"
        + "        if metric not in all_targets:\n"
        + "            continue\n"
        + "        if '}' not in rest:\n"
        + "            raise SystemExit(f'malformed labeled metric line for {metric}')\n"
        + "        after_labels = rest.rsplit('}', 1)[1].split()\n"
        + "        if not after_labels:\n"
        + "            raise SystemExit(f'malformed metric line for {metric}')\n"
        + "        val_tok = after_labels[0]\n"
        + "    else:\n"
        + "        parts = line.split()\n"
        + "        metric = parts[0]\n"
        + "        if metric not in all_targets:\n"
        + "            continue\n"
        + "        if len(parts) < 2:\n"
        + "            raise SystemExit(f'malformed metric line for {metric}')\n"
        + "        val_tok = parts[1]\n"
        + "    try:\n"
        + "        val = float(val_tok)\n"
        + "    except ValueError as exc:\n"
        + "        raise SystemExit(f'non-numeric value for {metric}: {val_tok!r}') from exc\n"
        + "    if not math.isfinite(val) or val < 0:\n"
        + "        raise SystemExit(f'invalid value for {metric}: {val_tok!r}')\n"
        + "    seen.add(metric)\n"
        + "    if metric in drop_targets:\n"
        + "        dropped_total += val\n"
        + "    else:\n"
        + "        total += val\n"
        + "missing = sorted(required - seen)\n"
        + "if missing:\n"
        + "    raise SystemExit('missing gateway flusher metrics: ' + ', '.join(missing))\n"
        + "if dropped_total != 0.0:\n"
        + "    raise SystemExit(f'gateway flusher dropped webhook logs: dropped={dropped_total}')\n"
        + "print(max(0, int(round(total))))\n"
    )


_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")


def _validate_ident(label: str, value: str) -> str:
    if not isinstance(value, str) or not _SAFE_IDENT_RE.fullmatch(value):
        raise ValueError(f"invalid {label}: {value!r}")
    return value


def _validate_host_port(label: str, address: str) -> str:
    _validate_ident(label, address)
    host = address.rsplit(":", 1)[0] if ":" in address else address
    if not is_safe_target_host(host):
        raise ValueError(f"unsafe {label} host: {host!r}")
    return address


def _kafka_lag_shell(bootstrap: str, group: str, topic: str) -> str:
    _validate_host_port("kafka bootstrap", bootstrap)
    _validate_ident("kafka group", group)
    _validate_ident("kafka topic", topic)
    # Sums numeric LAG column (column 6) for the target topic, outputting one integer.
    # Empty unread partitions ($4 == "-" and $5 == "0" and $6 == "-") contribute 0;
    # non-empty unread partitions or broker errors exit non-zero.
    return (
        "out=$(/opt/kafka/bin/kafka-consumer-groups.sh "
        f"--bootstrap-server '{bootstrap}' --describe --group '{group}' 2>&1); rc=$?; "
        'if [ "$rc" -ne 0 ]; then '
        "printf '%s\\n' \"$out\" | grep -qi 'does not exist' && { echo 0; exit 0; }; "
        'exit "$rc"; fi; '
        f"printf '%s\\n' \"$out\" | awk -v topic='{topic}' "
        "'$2 == topic { if ($6 ~ /^[0-9]+$/) { s += $6 } "
        'else if ($4 == "-" && $5 == "0" && $6 == "-") { s += 0 } '
        "else { bad = 1 } } "
        "END { if (bad) exit 1; print s + 0 }'"
    )


def _validate_org_ids(org_ids: Sequence[str]) -> list[str]:
    if not org_ids:
        raise ValueError("orgs must contain at least one organization UUID")
    validated: list[str] = []
    for raw in org_ids:
        parsed = uuid.UUID(str(raw))
        validated.append(str(parsed))
    return validated


def assert_no_secrets_in_argv(config: Mapping[str, Any]) -> None:
    """Verify no command argument in ``drain-config.json`` carries a password or URI credential."""
    argvs: list[tuple[str, Sequence[str]]] = [("psql", config.get("psql") or [])]
    for name, argv in (config.get("infra_commands") or {}).items():
        argvs.append((f"infra_commands.{name}", argv))
    for where, argv in argvs:
        for token in argv:
            text = str(token)
            for pattern in _FORBIDDEN_ARGV_PATTERNS:
                if pattern.search(text):
                    raise ValueError(f"forbidden secret-like argument in {where}")


def build_drain_config(
    journey: str,
    org_ids: Sequence[str],
    *,
    pg_container: str,
    backend_container: str,
    kafka_container: str,
    simulation_runner_container: str | None = None,
    pg_user: str = "futureagi",
    pg_db: str = "futureagi",
    daytona_url: str | None = "http://mock-daytona:8080",
    gateway_url: str = "http://agentcc-gateway:8080",
    collector_admin_url: str = "http://fi-collector:9464",
    temporal_address: str = "temporal:7233",
    kafka_bootstrap: str = "property-catalog-kafka:9092",
    observed_attrs_kafka_group: str = "futureagi.observed-attributes.consumer.v1",
    timeout_seconds: int = 300,
    sets: Mapping[str, Any] | None = None,
    emit_daytona_url: bool = False,
) -> dict[str, Any]:
    """Build a complete ``drain-config.json`` object for ``scale_check.py drain``."""
    if journey not in JOURNEYS:
        raise ValueError(f"unknown journey: {journey!r}")
    validated_orgs = _validate_org_ids(org_ids)
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    if daytona_url is not None:
        daytona_url = validate_target_url(daytona_url)
    gateway_url = validate_target_url(gateway_url)
    collector_admin_url = validate_target_url(collector_admin_url)

    sim_container = simulation_runner_container or backend_container
    _validate_ident("pg_container", pg_container)
    _validate_ident("backend_container", backend_container)
    _validate_ident("kafka_container", kafka_container)
    _validate_ident("simulation_runner_container", sim_container)
    _validate_ident("pg_user", pg_user)
    _validate_ident("pg_db", pg_db)
    _validate_host_port("temporal_address", temporal_address)
    _validate_host_port("kafka_bootstrap", kafka_bootstrap)
    required = required_infra_for_journey(journey, sets=sets)

    all_builders: dict[str, list[str]] = {
        "mock_daytona_active_sandboxes": [
            "docker",
            "exec",
            backend_container,
            "python3",
            "-I",
            "-c",
            _mock_daytona_sandboxes_script(daytona_url or "http://mock-daytona:8080"),
        ],
        "temporal_open_hosted_harness_workflows": [
            "docker",
            "exec",
            backend_container,
            "python3",
            "-c",
            _temporal_open_prefix_script(temporal_address, "hosted-harness-"),
        ],
        "temporal_open_test_exec_workflows": [
            "docker",
            "exec",
            backend_container,
            "python3",
            "-c",
            _temporal_open_prefix_script(temporal_address, "test-exec-"),
        ],
        "temporal_open_call_exec_workflows": [
            "docker",
            "exec",
            backend_container,
            "python3",
            "-c",
            _temporal_open_prefix_script(temporal_address, "call-exec-"),
        ],
        "temporal_open_sim_runner_workflows": [
            "docker",
            "exec",
            backend_container,
            "python3",
            "-c",
            _temporal_open_prefix_script(temporal_address, "sim-runner-"),
        ],
        "temporal_dispatcher_active_slots": [
            "docker",
            "exec",
            backend_container,
            "python3",
            "-c",
            _temporal_dispatcher_slots_script(temporal_address),
        ],
        "alk_runner_processes": [
            "docker",
            "exec",
            sim_container,
            "python3",
            "-I",
            "-c",
            _alk_runner_processes_script(),
        ],
        "temporal_open_add_scenario_rows_workflows": [
            "docker",
            "exec",
            backend_container,
            "python3",
            "-c",
            _temporal_open_type_script(temporal_address, "AddScenarioRowsWorkflow"),
        ],
        "temporal_open_add_scenario_columns_workflows": [
            "docker",
            "exec",
            backend_container,
            "python3",
            "-c",
            _temporal_open_type_script(temporal_address, "AddScenarioColumnsWorkflow"),
        ],
        # No Kafka consumer for error-feed.trace-available.v1 exists in this repo;
        # J4 drains via Postgres TraceInvestigation* checks and observed-attributes Kafka lag.
        "kafka_lag_observed_attributes": [
            "docker",
            "exec",
            kafka_container,
            "sh",
            "-c",
            _kafka_lag_shell(
                kafka_bootstrap,
                observed_attrs_kafka_group,
                "futureagi.observed-attributes.v1",
            ),
        ],
        "kafka_lag_fi_collector": [
            "docker",
            "exec",
            backend_container,
            "python3",
            "-I",
            "-c",
            _fi_collector_lag_script(collector_admin_url),
        ],
        "gateway_webhook_batches_unflushed": [
            "docker",
            "exec",
            backend_container,
            "python3",
            "-I",
            "-c",
            _gateway_webhook_unflushed_script(gateway_url),
        ],
    }

    infra_commands: dict[str, list[str]] = {}
    for key in required:
        if key not in all_builders:
            raise ValueError(f"no drain infra command builder defined for {key!r}")
        infra_commands[key] = all_builders[key]

    config: dict[str, Any] = {
        # Container-local Unix-socket psql auth keeps database credentials out of argv.
        "psql": ["docker", "exec", pg_container, "psql", "-U", pg_user, "-d", pg_db],
        "orgs": validated_orgs,
        "infra_commands": infra_commands,
        "timeout_seconds": int(timeout_seconds),
    }
    # Omit daytona_url by default because mock-daytona has no host-exposed port in
    # the internal scale stack; scale_check.py uses infra_commands["mock_daytona_active_sandboxes"]
    # via docker exec inside the compose network unless daytona_url is explicitly enabled.
    if (
        emit_daytona_url
        and daytona_url is not None
        and "mock_daytona_active_sandboxes" in required
    ):
        config["daytona_url"] = daytona_url

    assert_no_secrets_in_argv(config)
    return config
