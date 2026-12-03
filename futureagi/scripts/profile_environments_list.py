import argparse
import cProfile
import faulthandler
import io
import json
import os
import pstats
import re
import sys
import time
import uuid
from collections import defaultdict
from datetime import timedelta

faulthandler.dump_traceback_later(30, repeat=True)

sys.path.insert(0, "/app/backend")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")

ENVIRONMENTS_URL = "/simulate/api/harness-environments/"
AGENTS_URL = "/simulate/agent-definitions/"

ANALYZED_TABLES = (
    "simulate_hosted_harness_job",
    "simulate_test_execution",
    "simulate_call_execution",
    "simulate_hosted_harness_scenario",
    "simulate_hosted_harness_stage_output",
    "simulate_run_test",
    "simulate_agent_definition",
)
STAGE_STATS = defaultdict(lambda: {"calls": 0, "seconds": 0.0, "queries": 0})


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--user", required=True, help="user id or email")
    parser.add_argument("--page-size", type=int, default=25)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument(
        "--endpoints",
        default="environments,agents",
        help="comma list of: environments, agents",
    )
    parser.add_argument("--agents-page-size", type=int, default=100)
    parser.add_argument("--extra-query", default="", help="e.g. status=running")
    parser.add_argument(
        "--sizes",
        default="",
        help="seed up to these total environment counts, e.g. 10,50,200; "
        "empty = measure the real data only",
    )
    parser.add_argument("--runs-per-env", type=int, default=10)
    parser.add_argument("--calls-per-run", type=int, default=10)
    parser.add_argument("--scenarios-per-env", type=int, default=20)
    parser.add_argument("--envs-per-agent", type=int, default=4)
    parser.add_argument("--payload-kb", type=int, default=4)
    parser.add_argument("--stage-kb", type=int, default=16)
    parser.add_argument("--call-kb", type=int, default=2)
    parser.add_argument("--run-payload-kb", type=int, default=0)
    parser.add_argument("--explain-lines", type=int, default=60)
    parser.add_argument(
        "--token-kb",
        type=int,
        default=0,
        help="add one unbroken token of this size to each seeded contract",
    )
    parser.add_argument(
        "--variants",
        default="",
        help="seed shapes run in turn, each rolled back: "
        "'name=heavy,payload_kb=64,stage_kb=64;name=token,token_kb=8'",
    )
    parser.add_argument("--top", type=int, default=12)
    parser.add_argument("--explain", type=int, default=3)
    parser.add_argument("--profile", action="store_true")
    parser.add_argument(
        "--analyze",
        action="store_true",
        help="ANALYZE the seeded tables inside the transaction so plans see "
        "the seeded row counts",
    )
    parser.add_argument("--redis-cache", action="store_true")
    return parser.parse_args()


def setup_django(args):
    started = time.perf_counter()
    import django

    django.setup()
    faulthandler.cancel_dump_traceback_later()
    faulthandler.dump_traceback_later(600, repeat=True)
    print(f"django.setup() {time.perf_counter() - started:.1f}s", flush=True)
    import logging
    import warnings

    logging.disable(logging.CRITICAL)
    warnings.simplefilter("ignore")
    if not args.redis_cache:
        from django.core.cache.backends.locmem import LocMemCache

        import simulate.services.run_results_v3_page as page_module

        page_module.cache = LocMemCache("profile-environments", {})


def resolve(args):
    from accounts.models import User
    from accounts.models.workspace import Workspace

    workspace = Workspace.no_workspace_objects.select_related("organization").get(
        id=args.workspace
    )
    users = User.objects.all()
    if "@" in args.user:
        user = users.get(email=args.user)
    else:
        user = users.get(id=args.user)
    if not user.can_access_workspace(workspace):
        raise SystemExit(f"{user.email} cannot access workspace {workspace.id}")
    return user, workspace


def timed(label, func):
    from django.db import connection

    def wrapper(*a, **kw):
        before = len(connection.queries_log)
        started = time.perf_counter()
        try:
            return func(*a, **kw)
        finally:
            stats = STAGE_STATS[label]
            stats["calls"] += 1
            stats["seconds"] += time.perf_counter() - started
            stats["queries"] += len(connection.queries_log) - before

    wrapper.__wrapped__ = func
    return wrapper


def install_stage_timers():
    import simulate.services.harness_environment as env_service
    import simulate.services.run_reliability_v3 as reliability
    import simulate.services.run_results_v3_page as results_page
    import simulate.views.agent_definition as agent_view
    import simulate.views.harness_environment as env_view
    from tfc.utils.pagination import ExtendedPageNumberPagination

    targets = [
        (
            ExtendedPageNumberPagination,
            "paginate_queryset",
            "paginate (count + page + prefetch)",
        ),
        (env_view, "environment_rows", "environment_rows (serialize page)"),
        (env_view, "status_counts", "status_counts (whole workspace)"),
        (env_service, "run_summaries", "  run_summaries (last runs)"),
        (env_service, "_agents_by_run_test", "  _agents_by_run_test"),
        (env_service, "environment_row", "  environment_row (per row)"),
        (env_service, "receipt_outcome_counts", "    receipt_outcome_counts"),
        (env_service, "trial_passes", "    trial_passes"),
        (reliability, "trial_passes", "    trial_passes"),
        (results_page, "graded_passes", "    graded_passes"),
        (agent_view, "environment_refs", "environment_refs (agents list)"),
        (
            agent_view.AgentDefinitionListResponseSerializer,
            "to_representation",
            "agent serializer (per row)",
        ),
    ]
    for owner, name, label in targets:
        if not hasattr(owner, name):
            continue
        setattr(owner, name, timed(label, getattr(owner, name)))


_UUID = re.compile(
    r"'?[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}'?", re.I
)
_STRING = re.compile(r"'(?:[^']|'')*'")
_NUMBER = re.compile(r"\b\d+(?:\.\d+)?\b")
_IN_LIST = re.compile(r"IN \((?:\?\s*,\s*)*\?\)")


def shape(sql):
    out = _UUID.sub("?", sql)
    out = _STRING.sub("?", out)
    out = _NUMBER.sub("?", out)
    out = _IN_LIST.sub("IN (...)", out)
    return re.sub(r"\s+", " ", out).strip()


def table_hint(sql):
    match = re.search(r'FROM "([a-z0-9_]+)"', sql)
    return match.group(1) if match else "?"


def call(client, url, params):
    response = client.get(url, params)
    body = response.content
    return response.status_code, len(body), body


def measure(client, url, params, args, label):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    print(f"\n=== {label}: GET {url} {params}", flush=True)
    runs = []
    last_queries = []
    last_body = b""
    for attempt in range(args.repeat):
        STAGE_STATS.clear()
        with CaptureQueriesContext(connection) as ctx:
            started = time.perf_counter()
            status_code, size, body = call(client, url, params)
            wall = time.perf_counter() - started
        queries = list(ctx.captured_queries)
        sql_time = sum(float(q["time"]) for q in queries)
        runs.append(
            {
                "wall": wall,
                "sql": sql_time,
                "count": len(queries),
                "status": status_code,
                "bytes": size,
                "stages": {k: dict(v) for k, v in STAGE_STATS.items()},
            }
        )
        last_queries = queries
        last_body = body
        print(
            f"  run {attempt + 1}: status={status_code} wall={wall * 1000:.0f}ms "
            f"sql={sql_time * 1000:.0f}ms queries={len(queries)} bytes={size}",
            flush=True,
        )
    best = min(runs, key=lambda r: r["wall"])
    print(
        f"  best: wall={best['wall'] * 1000:.0f}ms sql={best['sql'] * 1000:.0f}ms "
        f"python={(best['wall'] - best['sql']) * 1000:.0f}ms queries={best['count']}",
        flush=True,
    )
    print("  stages (last run, inclusive time, queries inside):")
    for name, stats in sorted(
        runs[-1]["stages"].items(), key=lambda item: -item[1]["seconds"]
    ):
        print(
            f"    {name:<42} calls={stats['calls']:<4} "
            f"{stats['seconds'] * 1000:8.1f}ms queries={stats['queries']}"
        )
    report_queries(last_queries, args)
    if args.explain:
        explain(last_queries, args.explain, args.explain_lines)
    if args.profile:
        profile(client, url, params)
    try:
        payload = json.loads(last_body)
        rows = len(payload.get("results") or [])
        print(
            f"  response: count={payload.get('count')} rows={rows} "
            f"status_counts={payload.get('status_counts')}"
        )
    except ValueError:
        print(f"  response not JSON: {last_body[:300]!r}")
    return best


def report_queries(queries, args):
    print(f"  top {args.top} slowest queries:")
    for q in sorted(queries, key=lambda q: -float(q["time"]))[: args.top]:
        print(
            f"    {float(q['time']) * 1000:8.1f}ms  {table_hint(q['sql']):<45} "
            f"{len(q['sql'])} chars: {q['sql'][:220]}"
        )
    groups = defaultdict(lambda: {"n": 0, "time": 0.0, "sample": ""})
    for q in queries:
        key = shape(q["sql"])
        groups[key]["n"] += 1
        groups[key]["time"] += float(q["time"])
        groups[key]["sample"] = q["sql"]
    repeated = [(k, v) for k, v in groups.items() if v["n"] > 1]
    print(
        f"  distinct query shapes: {len(groups)}; "
        f"repeated shapes (N+1 suspects): {len(repeated)}"
    )
    for key, value in sorted(repeated, key=lambda kv: -kv[1]["n"])[: args.top]:
        print(
            f"    x{value['n']:<4} {value['time'] * 1000:8.1f}ms  "
            f"{table_hint(value['sample']):<45} {key[:200]}"
        )


def explain(queries, limit, max_lines=60):
    from django.db import connection

    selects = [q for q in queries if q["sql"].lstrip().upper().startswith("SELECT")]
    for q in sorted(selects, key=lambda q: -float(q["time"]))[:limit]:
        took = float(q["time"]) * 1000
        print(f"  EXPLAIN ANALYZE ({took:.1f}ms, {table_hint(q['sql'])}):")
        try:
            with connection.cursor() as cursor:
                cursor.execute("EXPLAIN (ANALYZE, BUFFERS) " + q["sql"])
                lines = [row[0] for row in cursor.fetchall()]
        except Exception as exc:
            print(f"    explain failed: {exc}")
            continue
        for line in lines[:max_lines]:
            print(f"    {line}")
        if len(lines) > max_lines:
            print(f"    ... {len(lines) - max_lines} more lines")


def profile(client, url, params):
    profiler = cProfile.Profile()
    profiler.enable()
    client.get(url, params)
    profiler.disable()
    stream = io.StringIO()
    stats = pstats.Stats(profiler, stream=stream)
    stats.sort_stats("cumulative").print_stats(80)
    print("  cProfile top by cumulative time (below the view):")
    text = stream.getvalue()
    lines = text[text.find("ncalls") :].splitlines()
    view = next(
        (
            i
            for i, line in enumerate(lines)
            if "simulate/views" in line or "agent_definition.py" in line
        ),
        0,
    )
    for line in lines[view : view + 45]:
        print(f"    {line}")
    stream = io.StringIO()
    pstats.Stats(profiler, stream=stream).sort_stats("tottime").print_stats(20)
    text = stream.getvalue()
    print("  cProfile top by own time:")
    for line in text[text.find("ncalls") :].splitlines()[:22]:
        print(f"    {line}")


class Seeder:
    def __init__(self, user, workspace, args):
        self.user = user
        self.workspace = workspace
        self.organization = workspace.organization
        self.args = args
        self.seeded = 0
        self.agents = []
        self.scenario = None

    def _pad(self, kb):
        return "x" * (kb * 1024)

    def ensure_scenario(self):
        from simulate.models import Scenarios

        if self.scenario is None:
            self.scenario = Scenarios.objects.create(
                name="Profiler scenario",
                source="seed",
                scenario_type=Scenarios.ScenarioTypes.DATASET,
                organization=self.organization,
                workspace=self.workspace,
            )
        return self.scenario

    def seed_to(self, total):
        from django.utils import timezone

        from simulate.models import (
            AgentDefinition,
            CallExecution,
            HostedHarnessJob,
            HostedHarnessScenario,
            HostedHarnessStageOutput,
            RunTest,
            TestExecution,
        )

        count = total - self.seeded
        if count <= 0:
            return
        args = self.args
        started = time.perf_counter()
        scenario = self.ensure_scenario()
        needed_agents = (total + args.envs_per_agent - 1) // args.envs_per_agent
        new_agents = [
            AgentDefinition(
                agent_name=f"Profiler agent {i}",
                agent_type=AgentDefinition.AgentTypeChoices.TEXT,
                inbound=True,
                description="profiler",
                provider="",
                organization=self.organization,
                workspace=self.workspace,
            )
            for i in range(len(self.agents), needed_agents)
        ]
        self.agents += AgentDefinition.objects.bulk_create(new_agents)
        indexes = range(self.seeded, total)
        run_tests = RunTest.objects.bulk_create(
            [
                RunTest(
                    name=f"Profiler suite {i}",
                    agent_definition=self.agents[i // args.envs_per_agent],
                    organization=self.organization,
                    workspace=self.workspace,
                )
                for i in indexes
            ]
        )
        states = ["completed", "completed", "failed", "running", "received"]
        deadline = timezone.now() + timedelta(hours=1)
        contract = {
            "modality": "chat",
            "one_liner": "Profiler environment",
            "tools": [
                {
                    "name": f"tool_{n}",
                    "description": "Looks up a booking by reference. " * 12,
                    "parameters": {
                        "type": "object",
                        "properties": {
                            f"field_{p}": {
                                "type": "string",
                                "description": (
                                    f"Field {p} see https://docs.example.com/f{p}"
                                ),
                            }
                            for p in range(6)
                        },
                    },
                }
                for n in range(max(1, args.stage_kb))
            ],
        }
        if args.token_kb:
            contract["world"] = {"blob": "A" * (args.token_kb * 1024)}
        envs = HostedHarnessJob.no_workspace_objects.bulk_create(
            [
                HostedHarnessJob(
                    organization=self.organization,
                    workspace=self.workspace,
                    run_test=run_test,
                    name="",
                    run_id=uuid.uuid4(),
                    idempotency_key=uuid.uuid4().hex,
                    request_digest=uuid.uuid4().hex,
                    schema_version="1.6",
                    seed=1,
                    artifact_level="standard",
                    max_artifact_bytes=1024,
                    deadline_at=deadline,
                    scenario_count=args.scenarios_per_env or 1,
                    state=states[i % len(states)],
                    current_stage="authoring",
                    payload={
                        "source": {"kind": "github", "repository": f"acme/repo-{i}"},
                        "agent": {"connector": "auto"},
                        "metadata": {
                            "agent_name": f"Profiler env {i}",
                            "pad": self._pad(args.payload_kb),
                        },
                    },
                    stage_outputs=[{"kind": "contract", "data": contract}],
                )
                for i, run_test in zip(indexes, run_tests, strict=True)
            ]
        )
        HostedHarnessStageOutput.no_workspace_objects.bulk_create(
            [
                HostedHarnessStageOutput(
                    job=env, title=kind, summary="", kind=kind, data=data
                )
                for env in envs
                for kind, data in (
                    ("contract", contract),
                    (
                        "sub_goals",
                        {
                            "sub_goals": [
                                {"id": n, "pad": self._pad(1)} for n in range(10)
                            ]
                        },
                    ),
                )
            ]
        )
        HostedHarnessScenario.no_workspace_objects.bulk_create(
            [
                HostedHarnessScenario(
                    job=env,
                    scenario_key=f"s-{n:04d}",
                    number=n + 1,
                    name=f"Scenario {n + 1}",
                )
                for env in envs
                for n in range(args.scenarios_per_env)
            ],
            batch_size=5000,
        )
        executions = TestExecution.objects.bulk_create(
            [
                TestExecution(
                    run_test=env.run_test,
                    agent_definition=env.run_test.agent_definition,
                    status=TestExecution.ExecutionStatus.COMPLETED,
                    total_scenarios=args.calls_per_run,
                )
                for env in envs
                for _ in range(args.runs_per_env)
            ],
            batch_size=5000,
        )
        runs = []
        position = 0
        for env in envs:
            for _ in range(args.runs_per_env):
                execution = executions[position]
                position += 1
                runs.append(
                    HostedHarnessJob(
                        organization=self.organization,
                        workspace=self.workspace,
                        run_test=env.run_test,
                        environment=env,
                        test_execution=execution,
                        name="",
                        run_id=uuid.uuid4(),
                        idempotency_key=uuid.uuid4().hex,
                        request_digest=uuid.uuid4().hex,
                        schema_version="1.6",
                        seed=1,
                        artifact_level="standard",
                        max_artifact_bytes=1024,
                        deadline_at=deadline,
                        scenario_count=args.calls_per_run or 1,
                        state="completed",
                        current_stage="completed",
                        current_attempt_number=1,
                        payload={
                            "source": {"kind": "github"},
                            "metadata": {"pad": self._pad(args.run_payload_kb)}
                            if args.run_payload_kb
                            else {},
                        },
                    )
                )
        HostedHarnessJob.no_workspace_objects.bulk_create(runs, batch_size=2000)
        outcomes = ["passed", "failed", "passed", "errored"]
        CallExecution.objects.bulk_create(
            [
                CallExecution(
                    test_execution=execution,
                    scenario=scenario,
                    status=CallExecution.CallStatus.COMPLETED,
                    simulation_call_type=CallExecution.SimulationCallType.TEXT,
                    call_metadata={
                        "harness_outcome_status": outcomes[n % len(outcomes)],
                        "pad": self._pad(args.call_kb),
                    },
                )
                for execution in executions
                for n in range(args.calls_per_run)
            ],
            batch_size=5000,
        )
        self.seeded = total
        if args.analyze:
            from django.db import connection

            with connection.cursor() as cursor:
                for table in ANALYZED_TABLES:
                    cursor.execute(f"ANALYZE {table}")
        print(
            f"\n--- seeded {count} environments (total {total}): "
            f"{count * args.runs_per_env} runs, "
            f"{count * args.runs_per_env * args.calls_per_run} calls, "
            f"{count * args.scenarios_per_env} scenarios in "
            f"{time.perf_counter() - started:.1f}s",
            flush=True,
        )


def workspace_counts(workspace):
    from simulate.models import HostedHarnessJob

    jobs = HostedHarnessJob.no_workspace_objects.filter(workspace=workspace)
    return {
        "environments": jobs.filter(environment__isnull=True, deleted=False).count(),
        "runs": jobs.filter(environment__isnull=False, deleted=False).count(),
    }


def run_endpoints(client, args, label):
    results = {}
    endpoints = [e.strip() for e in args.endpoints.split(",") if e.strip()]
    extra = dict(p.split("=", 1) for p in args.extra_query.split("&") if "=" in p)
    if "environments" in endpoints:
        params = {"page": 1, "limit": args.page_size, **extra}
        results["environments"] = measure(
            client, ENVIRONMENTS_URL, params, args, f"{label} environments list"
        )
    if "agents" in endpoints:
        params = {"page": 1, "limit": args.agents_page_size}
        results["agents"] = measure(
            client, AGENTS_URL, params, args, f"{label} agent filter menu"
        )
    return results


def variants(args):
    if not args.variants:
        return [{"_name": "base"}]
    found = []
    for index, chunk in enumerate(args.variants.split(";")):
        overrides = {"_name": f"v{index + 1}"}
        for pair in chunk.split(","):
            if "=" not in pair:
                continue
            key, value = pair.split("=", 1)
            key = key.strip().replace("-", "_")
            if key == "name":
                overrides["_name"] = value.strip()
            else:
                overrides[key] = int(value)
        found.append(overrides)
    return found


def main():
    args = parse_args()
    setup_django(args)
    from django.db import transaction
    from rest_framework.test import APIClient

    user, workspace = resolve(args)
    install_stage_timers()
    client = APIClient(SERVER_NAME="localhost")
    client.force_authenticate(user=user)
    client.defaults["HTTP_X_WORKSPACE_ID"] = str(workspace.id)
    print(f"user={user.email} workspace={workspace.id} org={workspace.organization_id}")
    warm = time.perf_counter()
    client.get(ENVIRONMENTS_URL, {"page": 1, "limit": 1})
    client.get(AGENTS_URL, {"page": 1, "limit": 1})
    print(
        f"warm-up requests {time.perf_counter() - warm:.1f}s "
        "(url conf import, not measured)"
    )
    summary = []
    sizes = [int(s) for s in args.sizes.split(",") if s.strip()]
    if not sizes:
        counts = workspace_counts(workspace)
        print(f"real data: {counts}")
        summary.append(("real", counts, run_endpoints(client, args, "real")))
    else:
        for variant in variants(args):
            name = variant.pop("_name")
            run_args = argparse.Namespace(**{**vars(args), **variant})
            print(f"\n##### variant {name}: {variant or 'defaults'}", flush=True)
            with transaction.atomic():
                seeder = Seeder(user, workspace, run_args)
                cap = getattr(run_args, "max_envs", None)
                for size in sizes:
                    if cap is not None and size > cap:
                        continue
                    seeder.seed_to(size)
                    counts = workspace_counts(workspace)
                    print(f"workspace now: {counts}")
                    label = f"[{name} {size} envs]"
                    summary.append(
                        (name, counts, run_endpoints(client, run_args, label))
                    )
                transaction.set_rollback(True)
            print("seeded rows rolled back", flush=True)
    print("\n=== summary (best of repeats)")
    for variant_name, counts, results in summary:
        for name, best in results.items():
            print(
                f"  {variant_name:<10} envs={counts['environments']:<5} "
                f"runs={counts['runs']:<6} {name:<13} "
                f"wall={best['wall'] * 1000:7.0f}ms sql={best['sql'] * 1000:7.0f}ms "
                f"queries={best['count']:<4} bytes={best['bytes']}"
            )
    faulthandler.cancel_dump_traceback_later()


if __name__ == "__main__":
    main()
