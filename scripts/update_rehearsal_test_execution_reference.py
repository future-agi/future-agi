from __future__ import annotations

import runpy
import time
from collections import Counter
from functools import lru_cache
from pathlib import Path

# By path, not as scripts.update_rehearsal_inventory: Backend CI runs this file
# with runpy from futureagi/, where `scripts` is futureagi/scripts.
_INVENTORY = runpy.run_path(str(Path(__file__).resolve().with_name('update_rehearsal_inventory.py')))
shape_check, check_shapes, check_written = (
    _INVENTORY['shape_check'],
    _INVENTORY['check_shapes'],
    _INVENTORY['check_written'],
)
insert_check = _INVENTORY['insert_check']

TEST_EXECUTION_REFERENCE_MODELS = {
    ("simulate", "TestExecution"): "simulate_test_execution"
}
CHUNK_ROWS = 2500
BLOCK_ROWS = 100000
RUNS_PER_BLOCK = 1000
SCENARIOS = 4
# Reviewed field shapes (scripts/update_rehearsal_inventory.py): one shape from
# v1.66.0 to dev. The seed writes only the fields every shape shares.
TEST_EXECUTION_INVENTORY = check_shapes(
    {
        "TestExecution": {
            "v1.66.0": (
                "id",
                "created_at",
                "updated_at",
                "deleted",
                "deleted_at",
                "run_test",
                "status",
                "started_at",
                "completed_at",
                "total_scenarios",
                "scenario_ids",
                "trials",
                "total_calls",
                "completed_calls",
                "failed_calls",
                "execution_metadata",
                "picked_up_by_executor",
                "simulator_agent",
                "agent_definition",
                "agent_version",
                "eval_explanation_summary",
                "eval_explanation_summary_last_updated",
                "eval_explanation_summary_status",
                "agent_optimiser",
                "error_reason",
            )
        }
    }
)
TEST_EXECUTION_FIELDS = list(TEST_EXECUTION_INVENTORY["TestExecution"]["v1.66.0"])
# The fields every row the seed inserts carries (measured from the seed's own
# inserts); every other field of the model must be nullable or defaulted.
TEST_EXECUTION_WRITTEN = check_written(TEST_EXECUTION_INVENTORY, {
    "TestExecution": (
        "id", "created_at", "updated_at", "deleted", "deleted_at", "run_test", "status",
        "started_at", "completed_at", "total_scenarios", "scenario_ids", "trials",
        "total_calls", "completed_calls", "failed_calls", "execution_metadata",
        "picked_up_by_executor", "eval_explanation_summary",
        "eval_explanation_summary_last_updated", "eval_explanation_summary_status",
        "error_reason",
    ),
})
COHORTS = ("completed", "failed", "cancelled")


def execution_status(ordinal):
    position = ordinal % 20
    return (
        "failed"
        if position in (3, 11)
        else "cancelled"
        if position == 7
        else "completed"
    )


def test_execution_reference_plan(rows):
    cycles, tail = divmod(rows, 20)
    plan = {"completed": 17 * cycles, "failed": 2 * cycles, "cancelled": cycles}
    for ordinal in range(tail):
        plan[execution_status(ordinal)] += 1
    return plan


def _run_in_block(execution):
    # Mirrors run_index() in ROWS; the unit tests compare the two.
    spread = (execution % BLOCK_ROWS) * 61803 % BLOCK_ROWS
    return spread * spread * RUNS_PER_BLOCK // (BLOCK_ROWS * BLOCK_ROWS)


@lru_cache(maxsize=2)
def _block_summary(rows):
    counts = Counter(_run_in_block(index) for index in range(rows))
    return {
        "executions": rows,
        "runs": len(counts),
        "busiest": max(counts.values()),
        "quietest": min(counts.values()),
    }


ROWS = (
    (
        f"\nCHUNK_ROWS = {CHUNK_ROWS}\nBLOCK_ROWS = {BLOCK_ROWS}\nRUNS_PER_BLOCK = {RUNS_PER_BLOCK}\n"
        f"SCENARIOS = {SCENARIOS}\nCOHORTS = {COHORTS!r}\n"
    )
    + """
import json
import uuid
from datetime import datetime, timedelta, timezone

def exact_values(fields,values):
    return tuple(json.dumps(value,sort_keys=True,allow_nan=False) if f.get_internal_type()=='JSONField' else value
        for f,value in zip(fields,values))
def execution_status(ordinal):
    position=ordinal%20
    return 'failed' if position in (3,11) else 'cancelled' if position==7 else 'completed'
namespace=uuid.uuid5(uuid.NAMESPACE_URL,'futureagi-qualification-test-execution:'+a['namespace'])
EPOCH=datetime(2025,1,1,tzinfo=timezone.utc)
SPAN_SECONDS=540*86400
def identity(kind,*parts):
    return uuid.uuid5(namespace,':'.join(str(part) for part in (kind,)+parts))
scenarios=[identity('scenario',index) for index in range(SCENARIOS)]
def history(when):
    return dict(created_at=when,updated_at=when,deleted=False,deleted_at=None)
def tenancy(when):
    return dict(history(when),organization_id=uuid.UUID(a['organization_id']),workspace_id=uuid.UUID(a['workspace_id']))
def run_identity(block,index):
    return identity('run',block,index)
def run_scenarios(index):
    return scenarios[:1+index%SCENARIOS]
def run_index(ordinal):
    spread=(ordinal%BLOCK_ROWS)*61803%BLOCK_ROWS
    return ordinal//BLOCK_ROWS,spread*spread*RUNS_PER_BLOCK//(BLOCK_ROWS*BLOCK_ROWS)
def roots():
    when=datetime(2024,11,1,tzinfo=timezone.utc)
    return dict(Scenario=[dict(tenancy(when),id=scenario,name=f'Qualification run scenario {index} '+namespace.hex[:12],
        scenario_type='script',source='Ask the assistant to confirm an order status and recap the next step.')
        for index,scenario in enumerate(scenarios)])
def block_runs(block):
    runs,links=[],[]
    for index in range(RUNS_PER_BLOCK):
        when=datetime(2024,12,1,tzinfo=timezone.utc)+timedelta(days=index%30,minutes=block)
        run=run_identity(block,index)
        runs.append(dict(tenancy(when),id=run,name=f'Qualification run history {namespace.hex[:12]} {block}-{index}',
            description='Synthetic simulation run history for upgrade qualification'))
        links.extend((run,scenario) for scenario in run_scenarios(index))
    return runs,links
def payloads(start,stop):
    rows=dict(Run=[],Test=[])
    links=[]
    if start%BLOCK_ROWS==0:
        rows['Run'],links=block_runs(start//BLOCK_ROWS)
    for ordinal in range(start,stop):
        block,index=run_index(ordinal)
        offset=(ordinal%BLOCK_ROWS)*7919%BLOCK_ROWS*SPAN_SECONDS//BLOCK_ROWS
        created=EPOCH+timedelta(seconds=offset+block)
        selected=run_scenarios(index)
        trials=1+ordinal%3
        total=len(selected)*trials
        status=execution_status(ordinal)
        started=created+timedelta(seconds=2+ordinal%9)
        duration=45*total+ordinal%600
        completed=started+timedelta(seconds=duration if status!='cancelled' else duration//3)
        if status=='failed':
            completed_calls,failed_calls=0,total
        elif status=='cancelled':
            completed_calls,failed_calls=total//2,0
        else:
            failed_calls=(ordinal//20)%2 if total>1 else 0
            completed_calls=total-failed_calls
        summarised=status=='completed'
        summarised_at=completed+timedelta(minutes=2) if summarised else None
        rows['Test'].append(dict(history(created),id=identity('test',ordinal),run_test_id=run_identity(block,index),
            status=status,started_at=started,completed_at=completed,total_scenarios=len(selected),
            scenario_ids=[str(scenario) for scenario in selected],trials=trials,total_calls=total,
            completed_calls=completed_calls,failed_calls=failed_calls,picked_up_by_executor=True,
            execution_metadata={'qualification_reference':'test_execution','trigger':'scheduled' if index%4==0 else 'manual'},
            eval_explanation_summary={'calls_evaluated':completed_calls,'calls_passed':completed_calls-ordinal%2*(completed_calls>0)}
                if summarised else None,
            eval_explanation_summary_last_updated=summarised_at,
            eval_explanation_summary_status='completed' if summarised else 'pending',
            error_reason='Agent did not answer before the call timed out' if status=='failed' else None,
            updated_at=summarised_at or completed))
    return rows,links
"""
)

COMMON = (
    ROWS
    + insert_check("test_execution", TEST_EXECUTION_WRITTEN)
    + """
from collections import Counter
from django.apps import apps
from django.db import connection, transaction
from django.db.models import Count
models={kind:apps.get_model('simulate',name) for kind,name in dict(Scenario='Scenarios',Run='RunTest',
    Test='TestExecution').items()}
Link=models['Run'].scenarios.through
def queryset(kind):
    return models[kind].all_objects.order_by()
def value_fields(kind):
    return [field for field in models[kind]._meta.concrete_fields if not field.primary_key]

def matching(kind,objects,expected):
    fields=value_fields(kind)
    stored=queryset(kind).filter(pk__in=[o.pk for o in objects]).values_list('pk',*(f.attname for f in fields))
    actual={row[0]:exact_values(fields,row[1:]) for row in stored}
    assert actual==expected, 'test_execution_reference: incompatible existing '+kind

def instances(rows):
    return {kind:[build(models[kind],**row) for row in data] for kind,data in rows.items()}

def values(kind,objects):
    fields=value_fields(kind)
    return {o.pk:exact_values(fields,(getattr(o,f.attname) for f in fields)) for o in objects}

def check_links(links):
    runs={run for run,scenario in links}
    stored=set(Link._base_manager.filter(runtest_id__in=runs).values_list('runtest_id','scenarios_id'))
    assert stored==set(links), 'test_execution_reference: scenario linkage drift'

def write_chunk(rows,links):
    children=instances(rows)
    with transaction.atomic():
        counts=[queryset(kind).filter(pk__in=[o.pk for o in objects]).count() for kind,objects in children.items()]
        fresh=not any(counts)
        assert fresh or counts==[len(objects) for objects in children.values()], 'test_execution_reference: partial atomic chunk'
        for kind,objects in children.items():
            expected=values(kind,objects)
            if fresh:
                queryset(kind).bulk_create(objects,batch_size=250)
                fixes=[models[kind](pk=row['id'],created_at=row['created_at'],updated_at=row['updated_at'])
                    for row in rows[kind]]
                queryset(kind).bulk_update(fixes,['created_at','updated_at'],batch_size=250)
            matching(kind,objects,expected)
        if fresh and links:
            Link._base_manager.bulk_create([Link(runtest_id=run,scenarios_id=scenario) for run,scenario in links])
        if links:
            check_links(links)
    return not fresh

def read_only():
    with connection.cursor() as cursor:
        cursor.execute('SET TRANSACTION READ ONLY')

def bounds():
    start,stop=a['start'],a['stop']
    assert type(start) is int and type(stop) is int and 0<=start<stop<=a['rows'], 'test_execution_reference: invalid bounds'
    assert start%CHUNK_ROWS==0 and stop==min(start+CHUNK_ROWS,a['rows']), 'test_execution_reference: invalid chunk'
    return start,stop
"""
)

PREPARE = (
    COMMON
    + shape_check("test_execution")
    + "\nINVENTORY = "
    + repr(TEST_EXECUTION_INVENTORY)
    + "\nWRITTEN = "
    + repr(TEST_EXECUTION_WRITTEN)
    + """
assert connection.vendor=='postgresql', 'test_execution_reference: PostgreSQL required'
tables=dict(Scenario='simulate_scenarios',Run='simulate_run_test',Test='simulate_test_execution')
constraints={}
with connection.cursor() as cursor:
    for kind,model in models.items():
        table=tables[kind]
        fields=model._meta.concrete_fields
        assert model._meta.managed and model._meta.db_table==table, 'test_execution_reference: table drift '+kind
        assert model._meta.pk.name=='id' and model._meta.pk.get_internal_type()=='UUIDField', 'test_execution_reference: pk drift '+kind
        columns={c.name for c in connection.introspection.get_table_description(cursor,table)}
        mapped={f.column for f in fields}
        assert mapped<=columns, 'test_execution_reference: missing physical column '+kind
        if kind=='Test':
            inventory_shape(model,INVENTORY['TestExecution'],WRITTEN['TestExecution'])
            assert mapped==columns, 'test_execution_reference: execution source inventory drift'
        constraints[kind]=connection.introspection.get_constraints(cursor,table)
        assert model._meta.pk.column in {c for key in constraints[kind].values() if key['primary_key'] for c in key['columns']}, 'test_execution_reference: physical pk drift '+kind
    link_columns={c.name for c in connection.introspection.get_table_description(cursor,Link._meta.db_table)}
    assert {'runtest_id','scenarios_id'}<=link_columns, 'test_execution_reference: scenario link drift'
field=models['Test']._meta.get_field('run_test')
assert field.many_to_one and field.db_constraint and not field.null and field.remote_field.model==models['Run'], 'test_execution_reference: relation drift run_test'
assert any(c.get('foreign_key')==(tables['Run'],field.target_field.column) and c['columns']==[field.column]
    for c in constraints['Test'].values()), 'test_execution_reference: physical FK drift run_test'
assert set(COHORTS) <= {value for value,label in models['Test']._meta.get_field('status').flatchoices}, 'test_execution_reference: status choice drift'
assert {'completed','pending'} <= {value for value,label in models['Test']._meta.get_field('eval_explanation_summary_status').flatchoices}, 'test_execution_reference: summary choice drift'
Workspace=apps.get_model('accounts','Workspace')
assert Workspace.all_objects.filter(pk=a['workspace_id'],organization_id=a['organization_id'],deleted=False,is_active=True).exists(), 'test_execution_reference: source workspace mismatch'
instances(payloads(0,20)[0])
write_chunk(roots(),[])
print(json.dumps(dict(ready=True)))
"""
)

CHUNK = (
    COMMON
    + """
print(json.dumps(dict(skipped=write_chunk(*payloads(*bounds())))))
"""
)

VERIFY = (
    COMMON
    + """
start,stop=bounds()
result={}
with transaction.atomic():
    read_only()
    rows,links=payloads(start,stop)
    children=instances(rows)
    for kind,objects in children.items():
        matching(kind,objects,values(kind,objects))
    if links:
        check_links(links)
    if start==0:
        for kind,objects in instances(roots()).items():
            matching(kind,objects,values(kind,objects))
    if start%BLOCK_ROWS==0:
        block=start//BLOCK_ROWS
        expected=Counter(run_identity(*run_index(ordinal))
            for ordinal in range(start,min(start+BLOCK_ROWS,a['rows'])))
        runs=[run_identity(block,index) for index in range(RUNS_PER_BLOCK)]
        stored=dict(queryset('Test').filter(run_test_id__in=runs).values_list('run_test_id').annotate(total=Count('pk')))
        assert stored==dict(expected), 'test_execution_reference: run distribution drift'
        result['block']=dict(executions=sum(stored.values()),runs=len(stored),
            busiest=max(stored.values()),quietest=min(stored.values()))
    tests=queryset('Test').filter(pk__in=[o.pk for o in children['Test']])
    result['cohorts']=dict(tests.values_list('status').annotate(total=Count('pk')))
print(json.dumps(result))
"""
)

# Calls hang off this fixture's own executions and write only their own table,
# so a call fixture can never change an already measured registry table.
CALL_EXECUTION_REFERENCE_MODELS = {
    ("simulate", "CallExecution"): "simulate_call_execution"
}
CALLS_PER_EXECUTION = 4
# Reviewed source inventory: BaseModel fields plus every CallExecution field,
# including the deprecated vapi_cost_cents that Django still maps.
# Reviewed field shapes (scripts/update_rehearsal_inventory.py), labelled by the
# first release with each; the last is dev's. v1.68.0 adds the nullable
# surface_measurement_status, which the seed does not write.
CALL_EXECUTION_INVENTORY = check_shapes(
    {
        "CallExecution": {
            "v1.66.0": (
                "id",
                "created_at",
                "updated_at",
                "deleted",
                "deleted_at",
                "test_execution",
                "simulation_call_type",
                "scenario",
                "phone_number",
                "service_provider_call_id",
                "status",
                "started_at",
                "completed_at",
                "duration_seconds",
                "recording_url",
                "cost_cents",
                "call_metadata",
                "error_message",
                "provider_call_data",
                "monitor_call_data",
                "logs_ingested_at",
                "logs_summary",
                "customer_logs_summary",
                "stereo_recording_url",
                "customer_log_url",
                "call_summary",
                "ended_reason",
                "stt_cost_cents",
                "llm_cost_cents",
                "tts_cost_cents",
                "storage_cost_cents",
                "vapi_cost_cents",
                "overall_score",
                "response_time_ms",
                "assistant_id",
                "customer_number",
                "call_type",
                "ended_at",
                "analysis_data",
                "evaluation_data",
                "message_count",
                "transcript_available",
                "recording_available",
                "row_id",
                "eval_outputs",
                "tool_outputs",
                "agent_version",
                "customer_call_id",
                "customer_cost_cents",
                "customer_cost_breakdown",
                "customer_latency_metrics",
                "avg_agent_latency_ms",
                "user_interruption_count",
                "user_interruption_rate",
                "user_wpm",
                "bot_wpm",
                "talk_ratio",
                "ai_interruption_count",
                "ai_interruption_rate",
                "avg_stop_time_after_interruption_ms",
                "conversation_metrics_data",
            ),
            "v1.68.0": (
                "id",
                "created_at",
                "updated_at",
                "deleted",
                "deleted_at",
                "test_execution",
                "simulation_call_type",
                "scenario",
                "phone_number",
                "service_provider_call_id",
                "status",
                "surface_measurement_status",
                "started_at",
                "completed_at",
                "duration_seconds",
                "recording_url",
                "cost_cents",
                "call_metadata",
                "error_message",
                "provider_call_data",
                "monitor_call_data",
                "logs_ingested_at",
                "logs_summary",
                "customer_logs_summary",
                "stereo_recording_url",
                "customer_log_url",
                "call_summary",
                "ended_reason",
                "stt_cost_cents",
                "llm_cost_cents",
                "tts_cost_cents",
                "storage_cost_cents",
                "vapi_cost_cents",
                "overall_score",
                "response_time_ms",
                "assistant_id",
                "customer_number",
                "call_type",
                "ended_at",
                "analysis_data",
                "evaluation_data",
                "message_count",
                "transcript_available",
                "recording_available",
                "row_id",
                "eval_outputs",
                "tool_outputs",
                "agent_version",
                "customer_call_id",
                "customer_cost_cents",
                "customer_cost_breakdown",
                "customer_latency_metrics",
                "avg_agent_latency_ms",
                "user_interruption_count",
                "user_interruption_rate",
                "user_wpm",
                "bot_wpm",
                "talk_ratio",
                "ai_interruption_count",
                "ai_interruption_rate",
                "avg_stop_time_after_interruption_ms",
                "conversation_metrics_data",
            ),
        }
    }
)
CALL_EXECUTION_FIELDS = list(CALL_EXECUTION_INVENTORY["CallExecution"]["v1.68.0"])
# The fields every row the seed inserts carries (measured from the seed's own
# inserts); every other field of the model must be nullable or defaulted.
CALL_EXECUTION_WRITTEN = check_written(CALL_EXECUTION_INVENTORY, {
    "CallExecution": (
        "id", "created_at", "updated_at", "deleted", "deleted_at", "test_execution",
        "simulation_call_type", "scenario", "phone_number", "service_provider_call_id",
        "status", "started_at", "completed_at", "duration_seconds", "recording_url",
        "cost_cents", "call_metadata", "error_message", "provider_call_data", "call_summary",
        "ended_reason", "overall_score", "response_time_ms", "call_type", "ended_at",
        "message_count", "transcript_available", "recording_available", "eval_outputs",
        "avg_agent_latency_ms", "user_interruption_count", "talk_ratio",
        "conversation_metrics_data",
    ),
})
CALL_COHORTS = tuple(
    f"{kind}:{status}" for kind in ("voice", "text") for status in COHORTS
)


def call_cohort(ordinal):
    # Mirrors call_shape() in CALL_ROWS; the unit tests compare the two.
    execution, slot = divmod(ordinal, CALLS_PER_EXECUTION)
    spread = (execution % BLOCK_ROWS) * 61803 % BLOCK_ROWS
    run = spread * spread * RUNS_PER_BLOCK // (BLOCK_ROWS * BLOCK_ROWS)
    status = execution_status(execution)
    if status == "cancelled":
        status = "completed" if slot < 2 else "cancelled"
    elif status == "completed" and slot == 3 and (execution // 20) % 2 == 1:
        status = "failed"
    return ("text" if run % 3 == 0 else "voice") + ":" + status


@lru_cache(maxsize=None)
def _call_cohort_counts(stop):
    return Counter(call_cohort(ordinal) for ordinal in range(stop))


def call_execution_reference_plan(rows):
    # Cohorts repeat every BLOCK_ROWS executions (a multiple of the 40-execution
    # status cycle), so one counted block scales to any accepted size.
    period = BLOCK_ROWS * CALLS_PER_EXECUTION
    blocks, tail = divmod(rows, period)
    counts = Counter(_call_cohort_counts(tail))
    if blocks:
        for name, count in _call_cohort_counts(period).items():
            counts[name] += blocks * count
    return {name: counts[name] for name in CALL_COHORTS}


# The call programs extend ROWS rather than editing it, so the test execution
# programs above stay byte-identical for runs that already replayed them.
CALL_ROWS = (
    ROWS
    + f"\nCALLS_PER_EXECUTION = {CALLS_PER_EXECUTION}\n"
    + """
def call_shape(ordinal):
    execution,slot=divmod(ordinal,CALLS_PER_EXECUTION)
    status=execution_status(execution)
    if status=='cancelled':
        status='completed' if slot<2 else 'cancelled'
    elif status=='completed' and slot==3 and (execution//20)%2==1:
        status='failed'
    return 'text' if run_index(execution)[1]%3==0 else 'voice',status
def call_payloads(start,stop):
    # Only Call rows: the parents are the test execution fixture's own rows.
    rows=dict(Call=[])
    first=start//CALLS_PER_EXECUTION
    parents=payloads(first,(stop-1)//CALLS_PER_EXECUTION+1)[0]['Test']
    for ordinal in range(start,stop):
        execution,slot=divmod(ordinal,CALLS_PER_EXECUTION)
        kind,status=call_shape(ordinal)
        selected=run_scenarios(run_index(execution)[1])
        call=identity('call',ordinal)
        voice,completed,cancelled=kind=='voice',status=='completed',status=='cancelled'
        parent=parents[execution-first]
        window=int((parent['completed_at']-parent['started_at']).total_seconds())
        offset=slot*window//CALLS_PER_EXECUTION
        slot_seconds=(slot+1)*window//CALLS_PER_EXECUTION-offset
        created=parent['started_at']+timedelta(seconds=offset)
        started=None if cancelled else created+timedelta(seconds=1)
        duration=None if cancelled else min(24+ordinal%112 if completed else 3,
                                            slot_seconds-1)
        ended=(created+timedelta(seconds=slot_seconds) if cancelled
               else started+timedelta(seconds=duration))
        latency=270+ordinal%700
        score=(75+ordinal%25)/100 if completed else None
        turns=2+ordinal%6 if completed else 0
        rows['Call'].append(dict(history(created),id=call,test_execution_id=parent['id'],
            scenario_id=selected[slot%len(selected)],simulation_call_type=kind,status=status,
            phone_number=f'+1555{ordinal%10000000:07d}' if voice else None,
            service_provider_call_id='qual-'+call.hex if voice and not cancelled else None,
            started_at=started,completed_at=ended,ended_at=None if cancelled else ended,duration_seconds=duration,
            recording_url='https://recordings.example.invalid/'+call.hex+'.wav' if voice and completed else None,
            recording_available=voice and completed,transcript_available=completed,
            message_count=None if cancelled else turns,cost_cents=1+duration//8 if voice and not cancelled else None,
            call_type='outbound' if voice and not cancelled else None,
            # eval_completed keeps the open-call scoring filter away from these rows.
            call_metadata={'qualification_reference':'call_execution','fixture_ordinal':ordinal,'eval_completed':True},
            error_message=None if status!='failed' else 'Simulator connection timed out' if voice
                else 'Agent did not reply before the chat timed out',
            ended_reason='assistant_ended' if completed else None if cancelled else 'connect_timeout' if voice else 'agent_timeout',
            call_summary='Confirmed the order status and recapped the next step.' if completed else None,
            overall_score=score,response_time_ms=latency if completed else None,
            avg_agent_latency_ms=latency if completed else None,
            eval_outputs={str(identity('eval',0)):{'score':score,'passed':score>=0.8}} if completed else None,
            provider_call_data={'livekit':{'duration_seconds':duration}} if voice and not cancelled else None,
            talk_ratio=(40+ordinal%21)/100 if voice and completed else None,
            user_interruption_count=ordinal%3 if voice and completed else None,
            conversation_metrics_data={'turns':turns,'avg_agent_latency_ms':latency} if voice and completed else None,
            updated_at=ended+timedelta(minutes=1)))
    return rows
"""
)

CALL_COMMON = (
    CALL_ROWS
    + insert_check("call_execution", CALL_EXECUTION_WRITTEN)
    + """
from django.apps import apps
from django.db import connection, transaction
from django.db.models import Count
models={kind:apps.get_model('simulate',name) for kind,name in dict(Scenario='Scenarios',Test='TestExecution',
    Call='CallExecution').items()}
def queryset(kind):
    return models[kind].all_objects.order_by()
def value_fields(kind):
    return [field for field in models[kind]._meta.concrete_fields if not field.primary_key]

def matching(kind,objects,expected):
    fields=value_fields(kind)
    stored=queryset(kind).filter(pk__in=[o.pk for o in objects]).values_list('pk',*(f.attname for f in fields))
    actual={row[0]:exact_values(fields,row[1:]) for row in stored}
    assert actual==expected, 'call_execution_reference: incompatible existing '+kind

def instances(rows):
    return {kind:[build(models[kind],**row) for row in data] for kind,data in rows.items()}

def values(kind,objects):
    fields=value_fields(kind)
    return {o.pk:exact_values(fields,(getattr(o,f.attname) for f in fields)) for o in objects}

def write_chunk(rows):
    children=instances(rows)
    with transaction.atomic():
        counts=[queryset(kind).filter(pk__in=[o.pk for o in objects]).count() for kind,objects in children.items()]
        fresh=not any(counts)
        assert fresh or counts==[len(objects) for objects in children.values()], 'call_execution_reference: partial atomic chunk'
        for kind,objects in children.items():
            expected=values(kind,objects)
            if fresh:
                queryset(kind).bulk_create(objects,batch_size=250)
                fixes=[models[kind](pk=row['id'],created_at=row['created_at'],updated_at=row['updated_at'])
                    for row in rows[kind]]
                queryset(kind).bulk_update(fixes,['created_at','updated_at'],batch_size=250)
            matching(kind,objects,expected)
    return not fresh

def read_only():
    with connection.cursor() as cursor:
        cursor.execute('SET TRANSACTION READ ONLY')

def bounds():
    start,stop=a['start'],a['stop']
    assert type(start) is int and type(stop) is int and 0<=start<stop<=a['rows'], 'call_execution_reference: invalid bounds'
    assert start%CHUNK_ROWS==0 and stop==min(start+CHUNK_ROWS,a['rows']), 'call_execution_reference: invalid chunk'
    return start,stop
"""
)

CALL_PREPARE = (
    CALL_COMMON
    + shape_check("call_execution")
    + "\nINVENTORY = "
    + repr(CALL_EXECUTION_INVENTORY)
    + "\nWRITTEN = "
    + repr(CALL_EXECUTION_WRITTEN)
    + """
# Refuse a mismatched model, schema or missing parent fixture. Unlike the test
# execution PREPARE, this program writes nothing.
assert connection.vendor=='postgresql', 'call_execution_reference: PostgreSQL required'
tables=dict(Scenario='simulate_scenarios',Test='simulate_test_execution',Call='simulate_call_execution')
constraints={}
with connection.cursor() as cursor:
    for kind,model in models.items():
        table=tables[kind]
        fields=model._meta.concrete_fields
        assert model._meta.managed and model._meta.db_table==table, 'call_execution_reference: table drift '+kind
        assert model._meta.pk.name=='id' and model._meta.pk.get_internal_type()=='UUIDField', 'call_execution_reference: pk drift '+kind
        columns={c.name for c in connection.introspection.get_table_description(cursor,table)}
        mapped={f.column for f in fields}
        assert mapped<=columns, 'call_execution_reference: missing physical column '+kind
        if kind=='Call':
            inventory_shape(model,INVENTORY['CallExecution'],WRITTEN['CallExecution'])
            assert mapped==columns, 'call_execution_reference: call source inventory drift'
        constraints[kind]=connection.introspection.get_constraints(cursor,table)
        assert model._meta.pk.column in {c for key in constraints[kind].values() if key['primary_key'] for c in key['columns']}, 'call_execution_reference: physical pk drift '+kind
for name,target in [('test_execution','Test'),('scenario','Scenario')]:
    field=models['Call']._meta.get_field(name)
    assert field.many_to_one and field.db_constraint and not field.null and field.remote_field.model==models[target], 'call_execution_reference: relation drift '+name
    assert any(c.get('foreign_key')==(tables[target],field.target_field.column) and c['columns']==[field.column]
        for c in constraints['Call'].values()), 'call_execution_reference: physical FK drift '+name
assert set(COHORTS) <= {value for value,label in models['Call']._meta.get_field('status').flatchoices}, 'call_execution_reference: status choice drift'
assert {'voice','text'} <= {value for value,label in models['Call']._meta.get_field('simulation_call_type').flatchoices}, 'call_execution_reference: call type choice drift'
for name,columns in [('idx_callexecution_status',['status']),('idx_callexec_testexec_status',['test_execution_id','status'])]:
    index=constraints['Call'].get(name,{})
    assert index.get('index') and index['columns']==columns, 'call_execution_reference: missing call index '+name
Workspace=apps.get_model('accounts','Workspace')
assert Workspace.all_objects.filter(pk=a['workspace_id'],organization_id=a['organization_id'],deleted=False,is_active=True).exists(), 'call_execution_reference: source workspace mismatch'
# The first and last parent executions and every scenario must already exist.
parents=[identity('test',0),identity('test',(a['rows']-1)//CALLS_PER_EXECUTION)]
assert queryset('Test').filter(pk__in=parents).count()==len(set(parents)), 'call_execution_reference: parent executions missing'
assert queryset('Scenario').filter(pk__in=scenarios).count()==SCENARIOS, 'call_execution_reference: parent scenarios missing'
instances(call_payloads(0,2*CALLS_PER_EXECUTION))
print(json.dumps(dict(ready=True)))
"""
)

CALL_CHUNK = (
    CALL_COMMON
    + """
print(json.dumps(dict(skipped=write_chunk(call_payloads(*bounds())))))
"""
)

CALL_VERIFY = (
    CALL_COMMON
    + """
start,stop=bounds()
with transaction.atomic():
    read_only()
    children=instances(call_payloads(start,stop))
    for kind,objects in children.items():
        matching(kind,objects,values(kind,objects))
    # Chunks hold whole executions, so no other call may hang off them.
    executions=[identity('test',execution) for execution in
        range(start//CALLS_PER_EXECUTION,(stop-1)//CALLS_PER_EXECUTION+1)]
    calls=queryset('Call').filter(test_execution_id__in=executions)
    assert calls.count()==stop-start, 'call_execution_reference: call count drift'
    counts={f'{kind}:{status}':n
        for kind,status,n in calls.values_list('simulation_call_type','status').annotate(total=Count('pk'))}
print(json.dumps(dict(cohorts=counts)))
"""
)


def _requirement(producer):
    def require(ok):
        if not ok:
            raise producer.ManualRelease("high_volume_reference_unavailable")

    return require


def _verify(driver, arguments, *, prefix, require):
    totals = dict.fromkeys(COHORTS, 0)
    blocks = []
    for start in range(0, arguments["rows"], CHUNK_ROWS):
        result = driver.app_python(
            prefix + VERIFY,
            dict(
                arguments, start=start, stop=min(start + CHUNK_ROWS, arguments["rows"])
            ),
        )
        require(isinstance(result, dict) and isinstance(result.get("cohorts"), dict))
        for name, count in result["cohorts"].items():
            require(name in totals and type(count) is int and 0 < count <= CHUNK_ROWS)
            totals[name] += count
        block = result.get("block")
        require((block is not None) == (start % BLOCK_ROWS == 0))
        if block is not None:
            require(
                isinstance(block, dict)
                and all(type(value) is int for value in block.values())
                and block == _block_summary(min(BLOCK_ROWS, arguments["rows"] - start))
            )
            blocks.append(block)
    require(totals == test_execution_reference_plan(arguments["rows"]))
    require(sum(block["executions"] for block in blocks) == arguments["rows"])
    return totals, blocks


def verify_test_execution_reference(driver, *, prefix, producer):
    require = _requirement(producer)
    arguments = getattr(driver, "_test_execution_reference", None)
    require(arguments is not None)
    return _verify(driver, arguments, prefix=prefix, require=require)


def seed_test_execution_reference(driver, rows, *, prefix, producer):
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
    complete = getattr(driver, "_test_execution_reference", None)
    if complete is not None:
        require(complete == arguments)
        verify_test_execution_reference(driver, prefix=prefix, producer=producer)
        return
    require(driver.app_python(prefix + PREPARE, arguments) == {"ready": True})
    chunk_seconds = []
    for start in range(0, rows, CHUNK_ROWS):
        began = time.monotonic()
        result = driver.app_python(
            prefix + CHUNK,
            dict(arguments, start=start, stop=min(start + CHUNK_ROWS, rows)),
        )
        chunk_seconds.append(time.monotonic() - began)
        require(isinstance(result, dict) and type(result.get("skipped")) is bool)
    cohorts, blocks = _verify(driver, arguments, prefix=prefix, require=require)
    if getattr(driver, "corpus", None) is not None:
        driver.corpus.setdefault("reference_seed_operations", []).append(
            {
                "table": TEST_EXECUTION_REFERENCE_MODELS[("simulate", "TestExecution")],
                "operation": "test_execution_reference_fixture",
                "version": 1,
                "requested_rows": rows,
                "chunks": len(chunk_seconds),
                "chunk_seconds": chunk_seconds,
                "counts": {"simulate_test_execution": rows},
                "cohorts": cohorts,
                "run_blocks": blocks,
            }
        )
    driver._test_execution_reference = arguments


def _verify_calls(driver, arguments, *, prefix, require):
    totals = dict.fromkeys(CALL_COHORTS, 0)
    for start in range(0, arguments["rows"], CHUNK_ROWS):
        result = driver.app_python(
            prefix + CALL_VERIFY,
            dict(
                arguments, start=start, stop=min(start + CHUNK_ROWS, arguments["rows"])
            ),
        )
        require(isinstance(result, dict) and isinstance(result.get("cohorts"), dict))
        for name, count in result["cohorts"].items():
            require(name in totals and type(count) is int and 0 < count <= CHUNK_ROWS)
            totals[name] += count
    require(totals == call_execution_reference_plan(arguments["rows"]))
    return totals


def verify_call_execution_reference(driver, *, prefix, producer):
    require = _requirement(producer)
    arguments = getattr(driver, "_call_execution_reference", None)
    require(arguments is not None)
    return _verify_calls(driver, arguments, prefix=prefix, require=require)


def seed_call_execution_reference(driver, rows, *, prefix, producer):
    require = _requirement(producer)
    require(type(rows) is int and 100000 <= rows <= 100000000)
    namespaces = getattr(getattr(driver, "witnesses", None), "namespaces", None)
    require(isinstance(namespaces, dict))
    source = namespaces.get("source")
    require(isinstance(source, dict) and isinstance(source.get("headers"), dict))
    # Never forward credentials or the full headers to the product operation.
    arguments = {
        "namespace": source.get("namespace"),
        "organization_id": source["headers"].get("X-Organization-Id"),
        "workspace_id": source["headers"].get("X-Workspace-Id"),
    }
    require(all(isinstance(value, str) and bool(value) for value in arguments.values()))
    arguments["rows"] = rows
    # Calls reference this run's test execution fixture by identity, so it must
    # be complete, in the same namespace and at the same scale, before any call.
    require(getattr(driver, "_test_execution_reference", None) == arguments)
    complete = getattr(driver, "_call_execution_reference", None)
    if complete is not None:
        require(complete == arguments)
        verify_call_execution_reference(driver, prefix=prefix, producer=producer)
        return
    require(driver.app_python(prefix + CALL_PREPARE, arguments) == {"ready": True})
    chunk_seconds = []
    for start in range(0, rows, CHUNK_ROWS):
        began = time.monotonic()
        result = driver.app_python(
            prefix + CALL_CHUNK,
            dict(arguments, start=start, stop=min(start + CHUNK_ROWS, rows)),
        )
        chunk_seconds.append(time.monotonic() - began)
        require(isinstance(result, dict) and type(result.get("skipped")) is bool)
    cohorts = _verify_calls(driver, arguments, prefix=prefix, require=require)
    if getattr(driver, "corpus", None) is not None:
        driver.corpus.setdefault("reference_seed_operations", []).append(
            {
                "table": CALL_EXECUTION_REFERENCE_MODELS[("simulate", "CallExecution")],
                "operation": "call_execution_reference_fixture",
                "version": 1,
                "requested_rows": rows,
                "chunks": len(chunk_seconds),
                "chunk_seconds": chunk_seconds,
                "counts": {"simulate_call_execution": rows},
                "cohorts": cohorts,
            }
        )
    driver._call_execution_reference = arguments
