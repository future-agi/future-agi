"""Synthetic call execution history for the update rehearsal's source PostgreSQL.

Creates dedicated run and scenario roots linking real TestExecution parents
(one execution per 100 calls) to CallExecution rows in bounded atomic chunks.
Only CallExecution is registered here for dispatch; parent tables are populated
for referential integrity, while physical row and byte measurement stays independent.
"""
from __future__ import annotations

import time


CALL_EXECUTION_REFERENCE_MODELS = {("simulate", "CallExecution"): "simulate_call_execution"}
CHUNK_ROWS = 2500
TRIALS = 100
# Reviewed base CallExecution field inventory (latest stable pre-0171).
# surface_measurement_status (simulate/0171) is handled conditionally when present on the source model.
CALL_EXECUTION_BASE_FIELDS = (
    """id created_at updated_at deleted deleted_at test_execution simulation_call_type scenario
    phone_number service_provider_call_id status started_at completed_at duration_seconds recording_url
    cost_cents call_metadata error_message provider_call_data monitor_call_data logs_ingested_at
    logs_summary customer_logs_summary stereo_recording_url customer_log_url call_summary ended_reason
    stt_cost_cents llm_cost_cents tts_cost_cents storage_cost_cents vapi_cost_cents overall_score
    response_time_ms assistant_id customer_number call_type ended_at analysis_data evaluation_data
    message_count transcript_available recording_available row_id eval_outputs tool_outputs
    agent_version customer_call_id customer_cost_cents customer_cost_breakdown
    customer_latency_metrics avg_agent_latency_ms user_interruption_count user_interruption_rate
    user_wpm bot_wpm talk_ratio ai_interruption_count ai_interruption_rate
    avg_stop_time_after_interruption_ms conversation_metrics_data""".split()
)
SURFACE_MEASUREMENT_STATUSES = (
    "measured",
    "bot_challenge",
    "provider_error",
    "agent_induced_block",
)
COHORTS = ("completed", "failed", "cancelled")


def call_status(ordinal):
    position = ordinal % 20
    return (
        "failed"
        if position in (3, 11)
        else "cancelled"
        if position == 7
        else "completed"
    )


def surface_status(ordinal):
    if ordinal % 5 >= 2:
        return None
    status = call_status(ordinal)
    if status == "completed":
        return "measured"
    if status == "failed":
        return SURFACE_MEASUREMENT_STATUSES[1 + (ordinal // 20) % 3]
    return None


def call_execution_reference_plan(rows):
    cycles, tail = divmod(rows, 20)
    plan = {"completed": 17 * cycles, "failed": 2 * cycles, "cancelled": cycles}
    for ordinal in range(tail):
        plan[call_status(ordinal)] += 1
    return plan


def call_execution_surface_plan(rows):
    cycles, tail = divmod(rows, 60)
    plan = {
        "measured": 21 * cycles,
        "bot_challenge": cycles,
        "provider_error": cycles,
        "agent_induced_block": cycles,
        "no_surface_status": 36 * cycles,
    }
    for ordinal in range(tail):
        key = surface_status(ordinal) or "no_surface_status"
        plan[key] += 1
    return plan


ROWS = f"""
CHUNK_ROWS = {CHUNK_ROWS}
TRIALS = {TRIALS}
SURFACE_MEASUREMENT_STATUSES = {SURFACE_MEASUREMENT_STATUSES!r}
""" + """
import json
import uuid
from datetime import datetime, timedelta, timezone

def exact_values(fields, values):
    return tuple(
        json.dumps(value, sort_keys=True, allow_nan=False)
        if f.get_internal_type() == 'JSONField'
        else value
        for f, value in zip(fields, values)
    )

def call_status(ordinal):
    position = ordinal % 20
    return 'failed' if position in (3, 11) else 'cancelled' if position == 7 else 'completed'

def surface_status(ordinal):
    if ordinal % 5 >= 2:
        return None
    status = call_status(ordinal)
    if status == 'completed':
        return 'measured'
    if status == 'failed':
        return SURFACE_MEASUREMENT_STATUSES[1 + (ordinal // 20) % 3]
    return None

namespace = uuid.uuid5(uuid.NAMESPACE_URL, 'futureagi-qualification-call-execution:' + a['namespace'])
run = uuid.uuid5(namespace, 'run')
scenario_voice = uuid.uuid5(namespace, 'scenario:voice')
scenario_text = uuid.uuid5(namespace, 'scenario:text')

def identity(kind, ordinal):
    return uuid.uuid5(namespace, f'{kind}:{ordinal}')

def history(when):
    return dict(created_at=when, updated_at=when, deleted=False, deleted_at=None)

def roots():
    context = dict(
        history(datetime(2024, 1, 1, tzinfo=timezone.utc)),
        organization_id=uuid.UUID(a['organization_id']),
        workspace_id=uuid.UUID(a['workspace_id']),
    )
    return dict(
        Run=[
            dict(
                context,
                id=run,
                name='Qualification call execution history ' + namespace.hex[:12],
                description='Synthetic call execution history for upgrade qualification',
            )
        ],
        Scenario=[
            dict(
                context,
                id=scenario_voice,
                name='Qualification voice call ' + namespace.hex[:12],
                scenario_type='script',
                source='Ask the assistant to confirm a delivery window and recap the next step.',
            ),
            dict(
                context,
                id=scenario_text,
                name='Qualification text call ' + namespace.hex[:12],
                scenario_type='script',
                source='Confirm the order status and live-web surface measurement result.',
            ),
        ],
    )

def payloads(start, stop, include_surface_status=False):
    when = datetime(2024, 1, 2, tzinfo=timezone.utc) + timedelta(hours=(start // CHUNK_ROWS) % 8760)
    base = history(when)
    rows = dict(Test=[], Call=[])
    for first in range(start, stop, TRIALS):
        size = min(TRIALS, stop - first)
        statuses = [call_status(i) for i in range(first, first + size)]
        completed_count = sum(s == 'completed' for s in statuses)
        failed_count = sum(s == 'failed' for s in statuses)
        rows['Test'].append(
            dict(
                base,
                id=identity('test', first // TRIALS),
                run_test_id=run,
                started_at=when - timedelta(minutes=10),
                completed_at=when - timedelta(minutes=1),
                status='completed',
                trials=size,
                total_scenarios=2,
                scenario_ids=[str(scenario_voice), str(scenario_text)],
                total_calls=size,
                completed_calls=completed_count,
                failed_calls=failed_count,
                picked_up_by_executor=True,
                eval_explanation_summary_status='completed',
                execution_metadata={'qualification_reference': 'call_execution'},
            )
        )
    for ordinal in range(start, stop):
        call = identity('call', ordinal)
        status = call_status(ordinal)
        completed = status == 'completed'
        call_kind = 'text' if ordinal % 4 == 0 else 'voice'
        started = when - timedelta(seconds=500 - ordinal % 240)
        duration = 3 if not completed else 24 + ordinal % 112
        ended = started + timedelta(seconds=duration)
        latency = 270 + ordinal % 700
        cost = 1 + duration // 8
        score = None if not completed else (75 + ordinal % 25) / 100
        record = dict(
            base,
            id=call,
            test_execution_id=identity('test', ordinal // TRIALS),
            scenario_id=scenario_text if call_kind == 'text' else scenario_voice,
            simulation_call_type=call_kind,
            phone_number=None if call_kind == 'text' else f'+1555{1000000 + ordinal % 9000000}',
            service_provider_call_id='qual-' + call.hex,
            status=status,
            started_at=started,
            completed_at=None if status == 'cancelled' else ended,
            ended_at=ended,
            duration_seconds=duration,
            recording_url=(
                None
                if (not completed or call_kind == 'text')
                else 'https://recordings.example.invalid/' + call.hex + '.wav'
            ),
            cost_cents=cost,
            stt_cost_cents=1 if call_kind == 'voice' else None,
            llm_cost_cents=max(1, cost // 2),
            tts_cost_cents=1 if call_kind == 'voice' else None,
            storage_cost_cents=0.25 if (completed and call_kind == 'voice') else None,
            call_metadata={
                'qualification_reference': 'call_execution',
                'eval_completed': True,
                'fixture_ordinal': ordinal,
            },
            error_message=(
                'Simulator connection timed out'
                if status == 'failed'
                else 'Execution cancelled before completion'
                if status == 'cancelled'
                else None
            ),
            provider_call_data={"livekit": {"duration_seconds": duration}} if call_kind == 'voice' else None,
            tool_outputs={},
            call_summary=None if not completed else 'Confirmed the delivery window and offered to reschedule.',
            ended_reason=(
                'connect_timeout'
                if status == 'failed'
                else 'user_cancelled'
                if status == 'cancelled'
                else 'assistant_ended'
            ),
            overall_score=score,
            eval_outputs={} if not completed else {str(identity('eval', 0)): {'score': score, 'passed': score >= 0.8}},
            response_time_ms=None if not completed else latency,
            call_type='chat' if call_kind == 'text' else 'outbound',
            message_count=0 if not completed else 2,
            transcript_available=completed,
            recording_available=completed and call_kind == 'voice',
            avg_agent_latency_ms=None if not completed else latency,
            talk_ratio=None if not completed else (40 + ordinal % 21) / 100,
            user_interruption_count=None if not completed else ordinal % 3,
            conversation_metrics_data=None if not completed else {'turns': 2, 'avg_agent_latency_ms': latency},
        )
        if include_surface_status:
            record['surface_measurement_status'] = surface_status(ordinal)
        rows['Call'].append(record)
    return rows
"""

COMMON = ROWS + """
from django.apps import apps
from django.db import connection, transaction
from django.db.models import Count

models = {
    kind: apps.get_model('simulate', name)
    for kind, name in dict(
        Run='RunTest',
        Scenario='Scenarios',
        Test='TestExecution',
        Call='CallExecution',
    ).items()
}
HAS_SURFACE_STATUS = any(
    f.name == 'surface_measurement_status' for f in models['Call']._meta.concrete_fields
)

def queryset(kind):
    return models[kind].all_objects.order_by()

def value_fields(kind):
    return [field for field in models[kind]._meta.concrete_fields if not field.primary_key]

def matching(kind, objects, expected):
    fields = value_fields(kind)
    stored = queryset(kind).filter(pk__in=[o.pk for o in objects]).values_list('pk', *(f.attname for f in fields))
    actual = {row[0]: exact_values(fields, row[1:]) for row in stored}
    assert actual == expected, 'call_execution_reference: incompatible existing ' + kind

def instances(rows):
    return {kind: [models[kind](**row) for row in data] for kind, data in rows.items()}

def values(kind, objects):
    fields = value_fields(kind)
    return {o.pk: exact_values(fields, (getattr(o, f.attname) for f in fields)) for o in objects}

def check_scenario_link():
    links = set(models['Run'].scenarios.through._base_manager.filter(runtest_id=run).values_list('scenarios_id', flat=True))
    assert links == {scenario_voice, scenario_text}, 'call_execution_reference: scenario linkage drift'

def write_chunk(rows):
    children = instances(rows)
    with transaction.atomic():
        counts = [queryset(kind).filter(pk__in=[o.pk for o in objects]).count() for kind, objects in children.items()]
        fresh = not any(counts)
        assert fresh or counts == [len(objects) for objects in children.values()], 'call_execution_reference: partial atomic chunk'
        for kind, objects in children.items():
            expected = values(kind, objects)
            if fresh:
                queryset(kind).bulk_create(objects, batch_size=250)
                first = rows[kind][0]
                timestamps = {k: first[k] for k in ('created_at', 'updated_at') if k in first}
                queryset(kind).filter(pk__in=list(expected)).update(**timestamps)
            matching(kind, objects, expected)
    return not fresh

def read_only():
    with connection.cursor() as cursor:
        cursor.execute('SET TRANSACTION READ ONLY')

def bounds():
    start, stop = a['start'], a['stop']
    assert type(start) is int and type(stop) is int and 0 <= start < stop <= a['rows'], 'call_execution_reference: invalid bounds'
    assert start % CHUNK_ROWS == 0 and stop == min(start + CHUNK_ROWS, a['rows']), 'call_execution_reference: invalid chunk'
    return start, stop
"""

PREPARE = COMMON + f"\nCALL_EXECUTION_BASE_FIELDS = {CALL_EXECUTION_BASE_FIELDS!r}\n" + """
assert connection.vendor == 'postgresql', 'call_execution_reference: PostgreSQL required'
tables = dict(
    Run='simulate_run_test',
    Scenario='simulate_scenarios',
    Test='simulate_test_execution',
    Call='simulate_call_execution',
)
constraints = {}
with connection.cursor() as cursor:
    for kind, model in models.items():
        table = tables[kind]
        fields = model._meta.concrete_fields
        assert model._meta.managed and model._meta.db_table == table, 'call_execution_reference: table drift ' + kind
        assert model._meta.pk.name == 'id' and model._meta.pk.get_internal_type() == 'UUIDField', 'call_execution_reference: pk drift ' + kind
        columns = {c.name for c in connection.introspection.get_table_description(cursor, table)}
        mapped = {f.column for f in fields}
        assert mapped <= columns, 'call_execution_reference: missing physical column ' + kind
        if kind == 'Call':
            actual_fields = {f.name for f in fields}
            base_fields = set(CALL_EXECUTION_BASE_FIELDS)
            assert base_fields <= actual_fields <= (base_fields | {'surface_measurement_status'}) and mapped == columns, 'call_execution_reference: call source inventory drift'
        constraints[kind] = connection.introspection.get_constraints(cursor, table)
        assert model._meta.pk.column in {c for key in constraints[kind].values() if key['primary_key'] for c in key['columns']}, 'call_execution_reference: physical pk drift ' + kind
for kind, name, target in [('Test', 'run_test', 'Run'), ('Call', 'test_execution', 'Test'), ('Call', 'scenario', 'Scenario')]:
    field = models[kind]._meta.get_field(name)
    assert field.many_to_one and field.db_constraint and not field.null and field.remote_field.model == models[target], 'call_execution_reference: relation drift ' + name
    assert any(
        c.get('foreign_key') == (tables[target], field.target_field.column) and c['columns'] == [field.column]
        for c in constraints[kind].values()
    ), 'call_execution_reference: physical FK drift ' + name
assert {'completed', 'failed', 'cancelled'} <= {value for value, label in models['Call']._meta.get_field('status').flatchoices}, 'call_execution_reference: status choice drift'
assert {'voice', 'text'} <= {value for value, label in models['Call']._meta.get_field('simulation_call_type').flatchoices}, 'call_execution_reference: call type choice drift'
if HAS_SURFACE_STATUS:
    surface_field = models['Call']._meta.get_field('surface_measurement_status')
    assert surface_field.null and set(SURFACE_MEASUREMENT_STATUSES) <= {value for value, label in surface_field.flatchoices}, 'call_execution_reference: surface status choice drift'
Workspace = apps.get_model('accounts', 'Workspace')
assert Workspace.all_objects.filter(pk=a['workspace_id'], organization_id=a['organization_id'], deleted=False, is_active=True).exists(), 'call_execution_reference: source workspace mismatch'
instances(payloads(0, 20, include_surface_status=HAS_SURFACE_STATUS))
with transaction.atomic():
    replay = write_chunk(roots())
    run_row = queryset('Run').get(pk=run)
    if not replay:
        run_row.scenarios.add(scenario_voice, scenario_text)
    check_scenario_link()
print(json.dumps(dict(ready=True, has_surface_status=HAS_SURFACE_STATUS)))
"""

CHUNK = COMMON + """
print(json.dumps(dict(skipped=write_chunk(payloads(*bounds(), include_surface_status=HAS_SURFACE_STATUS)))))
"""

VERIFY = COMMON + """
start, stop = bounds()
with transaction.atomic():
    read_only()
    children = instances(payloads(start, stop, include_surface_status=HAS_SURFACE_STATUS))
    for kind, objects in children.items():
        matching(kind, objects, values(kind, objects))
    tests = queryset('Test').filter(run_test_id=run)
    if start == 0:
        assert tests.count() == (a['rows'] + TRIALS - 1) // TRIALS, 'call_execution_reference: execution count drift'
        for kind, objects in instances(roots()).items():
            matching(kind, objects, values(kind, objects))
        check_scenario_link()
    calls = queryset('Call').filter(test_execution_id__in=[o.pk for o in children['Test']])
    assert calls.count() == stop - start, 'call_execution_reference: call count drift'
    counts = {status: n for status, n in calls.values_list('status').annotate(total=Count('pk'))}
    payload = dict(cohorts=counts)
    if HAS_SURFACE_STATUS:
        payload['surface_cohorts'] = {
            (status if status is not None else 'no_surface_status'): n
            for status, n in calls.values_list('surface_measurement_status').annotate(total=Count('pk'))
        }
print(json.dumps(payload))
"""


def _requirement(producer):
    def require(ok):
        if not ok:
            raise producer.ManualRelease("high_volume_reference_unavailable")

    return require


def _verify(driver, arguments, *, has_surface_status, prefix, require):
    totals = dict.fromkeys(COHORTS, 0)
    surface_totals = (
        {**dict.fromkeys(SURFACE_MEASUREMENT_STATUSES, 0), "no_surface_status": 0}
        if has_surface_status
        else None
    )
    for start in range(0, arguments["rows"], CHUNK_ROWS):
        result = driver.app_python(
            prefix + VERIFY,
            dict(arguments, start=start, stop=min(start + CHUNK_ROWS, arguments["rows"])),
        )
        require(isinstance(result, dict) and isinstance(result.get("cohorts"), dict))
        for name, count in result["cohorts"].items():
            require(name in totals and type(count) is int and 0 < count <= CHUNK_ROWS)
            totals[name] += count
        if has_surface_status:
            sc = result.get("surface_cohorts")
            require(isinstance(sc, dict))
            for name, count in sc.items():
                require(name in surface_totals and type(count) is int and 0 < count <= CHUNK_ROWS)
                surface_totals[name] += count
        else:
            require("surface_cohorts" not in result)
    require(totals == call_execution_reference_plan(arguments["rows"]))
    if has_surface_status:
        require(surface_totals == call_execution_surface_plan(arguments["rows"]))
    return totals, surface_totals


def verify_call_execution_reference(driver, *, prefix, producer):
    """Recheck a successfully seeded fixture without changing any source row."""
    require = _requirement(producer)
    state = getattr(driver, "_call_execution_reference", None)
    require(isinstance(state, tuple) and len(state) == 2)
    arguments, has_surface_status = state
    return _verify(
        driver, arguments, has_surface_status=has_surface_status, prefix=prefix, require=require
    )


def seed_call_execution_reference(driver, rows, *, prefix, producer):
    require = _requirement(producer)
    require(type(rows) is int and 100000 <= rows <= 100000000)
    namespaces = getattr(getattr(driver, "witnesses", None), "namespaces", None)
    require(isinstance(namespaces, dict))
    source = namespaces.get("source")
    require(isinstance(source, dict) and isinstance(source.get("headers"), dict))
    arguments = {
        "namespace": source.get("namespace"),
        "organization_id": source["headers"].get("X-Organization-Id"),
        "workspace_id": source["headers"].get("X-Workspace-Id"),
    }
    require(all(isinstance(value, str) and bool(value) for value in arguments.values()))
    arguments["rows"] = rows
    complete = getattr(driver, "_call_execution_reference", None)
    if complete is not None:
        require(isinstance(complete, tuple) and len(complete) == 2 and complete[0] == arguments)
        verify_call_execution_reference(driver, prefix=prefix, producer=producer)
        return
    prepared = driver.app_python(prefix + PREPARE, arguments)
    require(
        isinstance(prepared, dict)
        and prepared.get("ready") is True
        and type(prepared.get("has_surface_status")) is bool
    )
    has_surface_status = prepared["has_surface_status"]
    chunk_seconds = []
    for start in range(0, rows, CHUNK_ROWS):
        began = time.monotonic()
        result = driver.app_python(
            prefix + CHUNK,
            dict(arguments, start=start, stop=min(start + CHUNK_ROWS, rows)),
        )
        chunk_seconds.append(time.monotonic() - began)
        require(isinstance(result, dict) and type(result.get("skipped")) is bool)
    cohorts, surface_cohorts = _verify(
        driver, arguments, has_surface_status=has_surface_status, prefix=prefix, require=require
    )
    if getattr(driver, "corpus", None) is not None:
        record = {
            "table": CALL_EXECUTION_REFERENCE_MODELS[("simulate", "CallExecution")],
            "operation": "call_execution_reference_fixture",
            "version": 1,
            "requested_rows": rows,
            "chunks": len(chunk_seconds),
            "chunk_seconds": chunk_seconds,
            "counts": {"simulate_call_execution": rows},
            "cohorts": cohorts,
        }
        if has_surface_status:
            record["surface_cohorts"] = surface_cohorts
        driver.corpus.setdefault("reference_seed_operations", []).append(record)
    driver._call_execution_reference = (arguments, has_surface_status)
