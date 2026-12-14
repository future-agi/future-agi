"""Synthetic call rerun history for the update rehearsal's source PostgreSQL.

A dedicated run and scenario link real TestExecution and CallExecution parents
(one execution per 100 trials) to one historical snapshot per call. Registry
dispatch supports the snapshot and the CallExecution table. The call reference
is the same run, scenario, executions and calls without snapshots, so when both
are selected the snapshot fixture completes first and the call reference then
verifies its rows without writing. TestExecution has its own reference module.
Physical row and byte measurement remains independent.
"""
from __future__ import annotations

import time


CALL_SNAPSHOT_REFERENCE_MODELS = {('simulate', 'CallExecutionSnapshot'): 'simulate_call_execution_snapshot'}
CALL_EXECUTION_REFERENCE_MODELS = {('simulate', 'CallExecution'): 'simulate_call_execution'}
CHUNK_ROWS = 2500
TRIALS = 100
# Call statuses the payloads write: every tenth call, from ordinal 0, failed.
CALL_COHORTS = ('completed', 'failed')
# Reviewed snapshot inventory on the latest-stable source, including BaseModel
# fields and deprecated fields still mapped by Django. No target-only fields.
SNAPSHOT_FIELDS = '''id created_at updated_at deleted deleted_at call_execution snapshot_timestamp rerun_type
    service_provider_call_id status started_at completed_at ended_at duration_seconds recording_url stereo_recording_url
    cost_cents stt_cost_cents llm_cost_cents tts_cost_cents vapi_cost_cents call_summary ended_reason overall_score
    response_time_ms assistant_id customer_number call_type message_count transcript_available recording_available
    analysis_data evaluation_data eval_outputs tool_outputs provider_call_data monitor_call_data avg_agent_latency_ms
    user_interruption_count user_interruption_rate user_wpm bot_wpm talk_ratio ai_interruption_count ai_interruption_rate
    avg_stop_time_after_interruption_ms conversation_metrics_data transcripts'''.split()
COHORTS = ('eval_only:no_call_status', 'call_and_eval:completed', 'call_and_eval:failed')


def call_snapshot_reference_plan(rows):
    cycles, tail = divmod(rows, 10)
    return dict(zip(COHORTS, (6 * cycles + sum(i % 5 >= 2 for i in range(tail)),
        3 * cycles + sum(i != 0 and i % 5 < 2 for i in range(tail)), cycles + bool(tail))))


def call_execution_reference_plan(rows):
    failed = (rows + 9) // 10
    return dict(zip(CALL_COHORTS, (rows - failed, failed)))


ROWS = f'\nCHUNK_ROWS = {CHUNK_ROWS}\nTRIALS = {TRIALS}\n' + '''
import json
import uuid
from datetime import datetime, timedelta, timezone

def exact_values(fields,values):
    # Python considers JSON boolean true equal to the number 1. Compare the
    # encoded JSON values instead, ignoring only irrelevant object key order.
    return tuple(json.dumps(value,sort_keys=True,allow_nan=False) if f.get_internal_type()=='JSONField' else value
        for f,value in zip(fields,values))
namespace=uuid.uuid5(uuid.NAMESPACE_URL,'futureagi-qualification-call-snapshot:'+a['namespace'])
run=uuid.uuid5(namespace,'run')
scenario=uuid.uuid5(namespace,'scenario')
def identity(kind,ordinal):
    return uuid.uuid5(namespace,f'{kind}:{ordinal}')
def history(when):
    return dict(created_at=when,updated_at=when,deleted=False,deleted_at=None)
def roots():
    context=dict(history(datetime(2024,1,1,tzinfo=timezone.utc)),
        organization_id=uuid.UUID(a['organization_id']),workspace_id=uuid.UUID(a['workspace_id']))
    return dict(Run=[dict(context,id=run,name='Qualification rerun history '+namespace.hex[:12],
            description='Synthetic support-call rerun history for upgrade qualification')],
        Scenario=[dict(context,id=scenario,name='Qualification support call '+namespace.hex[:12],
            scenario_type='script',source='Ask the assistant to confirm a delivery window and recap the next step.')])
def payloads(start,stop):
    # A deterministic historical time per chunk allows a bounded set-wise fixup
    # of Django's auto_now(_add) fields after bulk_create.
    when=datetime(2024,1,2,tzinfo=timezone.utc)+timedelta(hours=(start//CHUNK_ROWS)%8760)
    base=history(when)
    rows=dict(Test=[],Call=[],Snapshot=[])
    for first in range(start,stop,TRIALS):
        size=min(TRIALS,stop-first)
        failures=(size+9)//10
        rows['Test'].append(dict(base,id=identity('test',first//TRIALS),run_test_id=run,
            started_at=when-timedelta(minutes=10),completed_at=when-timedelta(minutes=1),status='completed',
            trials=size,total_scenarios=1,scenario_ids=[str(scenario)],total_calls=size,completed_calls=size-failures,
            failed_calls=failures,picked_up_by_executor=True,execution_metadata={'qualification_reference':'call_snapshot'}))
    for ordinal in range(start,stop):
        call=identity('call',ordinal)
        failed=ordinal%10==0
        rerun='call_and_eval' if ordinal%5<2 else 'eval_only'
        started=when-timedelta(seconds=500-ordinal%240)
        duration=3 if failed else 24+ordinal%112
        ended=started+timedelta(seconds=duration)
        latency=270+ordinal%700
        cost=1+duration//8
        turns=[] if failed else [
            dict(speaker_role='user',content='Could you confirm the delivery window for my order?',
                start_time_ms=100,end_time_ms=1900,confidence_score=0.96),
            dict(speaker_role='assistant',content=f'Your delivery is scheduled for {9+ordinal%8}:00 local time. I can also help you reschedule.',
                start_time_ms=1900+latency,end_time_ms=6400,confidence_score=None)]
        score=None if failed else (75+ordinal%25)/100
        evaluation=dict(overall_score=score,
            eval_outputs={} if failed else {str(identity('eval',0)):{'score':score,'passed':score>=0.8}},
            provider_call_data={'livekit':{'duration_seconds':duration}}, tool_outputs={})
        details=dict(status='failed' if failed else 'completed',service_provider_call_id='qual-'+call.hex,
            started_at=started,completed_at=ended,ended_at=ended,duration_seconds=duration,cost_cents=cost,
            call_type='outbound',call_summary=None if failed else 'Confirmed the delivery window and offered to reschedule.',
            ended_reason='connect_timeout' if failed else 'assistant_ended',message_count=len(turns),
            transcript_available=bool(turns),recording_available=bool(turns),
            recording_url=None if failed else 'https://recordings.example.invalid/'+call.hex+'.wav',
            response_time_ms=None if failed else latency,avg_agent_latency_ms=None if failed else latency,
            talk_ratio=None if failed else (40+ordinal%21)/100,
            user_interruption_count=None if failed else ordinal%3,
            conversation_metrics_data=None if failed else {'turns':len(turns),'avg_agent_latency_ms':latency})
        rows['Call'].append(dict(base,**details,**evaluation,id=call,test_execution_id=identity('test',ordinal//TRIALS),
            scenario_id=scenario,simulation_call_type='voice',call_metadata={'fixture_ordinal':ordinal},
            error_message='Simulator connection timed out' if failed else None))
        # The released eval-only path stores evaluator data, not call history.
        snapshot=dict(base,**evaluation,id=identity('snapshot',ordinal),call_execution_id=call,
            snapshot_timestamp=when,rerun_type=rerun)
        if rerun=='call_and_eval':
            snapshot.update(details,transcripts=turns)
        rows['Snapshot'].append(snapshot)
    return rows
'''

COMMON = ROWS + '''
from django.apps import apps
from django.db import connection, transaction
from django.db.models import Count
models={kind:apps.get_model('simulate',name) for kind,name in dict(Run='RunTest',Scenario='Scenarios',
    Test='TestExecution',Call='CallExecution',Snapshot='CallExecutionSnapshot').items()}
def queryset(kind):
    return models[kind].all_objects.order_by()
def value_fields(kind):
    return [field for field in models[kind]._meta.concrete_fields if not field.primary_key]

def matching(kind,objects,expected):
    fields=value_fields(kind)
    stored=queryset(kind).filter(pk__in=[o.pk for o in objects]).values_list('pk',*(f.attname for f in fields))
    actual={row[0]:exact_values(fields,row[1:]) for row in stored}
    assert actual==expected, 'call_snapshot_reference: incompatible existing '+kind

def instances(rows):
    return {kind:[models[kind](**row) for row in data] for kind,data in rows.items()}

def values(kind,objects):
    fields=value_fields(kind)
    return {o.pk:exact_values(fields,(getattr(o,f.attname) for f in fields)) for o in objects}

def check_scenario_link():
    # Check the relationship itself; the related manager can hide deleted rows.
    links=models['Run'].scenarios.through._base_manager.filter(runtest_id=run).values_list('scenarios_id',flat=True)
    assert list(links)==[scenario], 'call_snapshot_reference: scenario linkage drift'

def write_chunk(rows):
    children=instances(rows)
    with transaction.atomic():
        counts=[queryset(kind).filter(pk__in=[o.pk for o in objects]).count() for kind,objects in children.items()]
        fresh=not any(counts)
        assert fresh or counts==[len(objects) for objects in children.values()], 'call_snapshot_reference: partial atomic chunk'
        for kind,objects in children.items():
            expected=values(kind,objects)
            if fresh:
                queryset(kind).bulk_create(objects,batch_size=250)
                first=rows[kind][0]
                timestamps={k:first[k] for k in ('created_at','updated_at','snapshot_timestamp') if k in first}
                queryset(kind).filter(pk__in=list(expected)).update(**timestamps)
            matching(kind,objects,expected)
    return not fresh

def read_only():
    with connection.cursor() as cursor:
        cursor.execute('SET TRANSACTION READ ONLY')

def bounds():
    start,stop=a['start'],a['stop']
    assert type(start) is int and type(stop) is int and 0<=start<stop<=a['rows'], 'call_snapshot_reference: invalid bounds'
    assert start%CHUNK_ROWS==0 and stop==min(start+CHUNK_ROWS,a['rows']), 'call_snapshot_reference: invalid chunk'
    return start,stop
'''

PREPARE = COMMON + '\nSNAPSHOT_FIELDS = ' + repr(SNAPSHOT_FIELDS) + '''
# Refuse a mismatched model or physical schema before creating any row.
assert connection.vendor=='postgresql', 'call_snapshot_reference: PostgreSQL required'
tables=dict(Run='simulate_run_test',Scenario='simulate_scenarios',Test='simulate_test_execution',
    Call='simulate_call_execution',Snapshot='simulate_call_execution_snapshot')
constraints={}
with connection.cursor() as cursor:
    for kind,model in models.items():
        table=tables[kind]
        fields=model._meta.concrete_fields
        assert model._meta.managed and model._meta.db_table==table, 'call_snapshot_reference: table drift '+kind
        assert model._meta.pk.name=='id' and model._meta.pk.get_internal_type()=='UUIDField', 'call_snapshot_reference: pk drift '+kind
        columns={c.name for c in connection.introspection.get_table_description(cursor,table)}
        mapped={f.column for f in fields}
        assert mapped<=columns, 'call_snapshot_reference: missing physical column '+kind
        if kind=='Snapshot':
            assert {f.name for f in fields}==set(SNAPSHOT_FIELDS) and mapped==columns, 'call_snapshot_reference: snapshot source inventory drift'
        constraints[kind]=connection.introspection.get_constraints(cursor,table)
        assert model._meta.pk.column in {c for key in constraints[kind].values() if key['primary_key'] for c in key['columns']}, 'call_snapshot_reference: physical pk drift '+kind
for kind,name,target in [('Test','run_test','Run'),('Call','test_execution','Test'),('Call','scenario','Scenario'),
        ('Snapshot','call_execution','Call')]:
    field=models[kind]._meta.get_field(name)
    assert field.many_to_one and field.db_constraint and not field.null and field.remote_field.model==models[target], 'call_snapshot_reference: relation drift '+name
    assert any(c.get('foreign_key')==(tables[target],field.target_field.column) and c['columns']==[field.column]
        for c in constraints[kind].values()), 'call_snapshot_reference: physical FK drift '+name
assert {'eval_only','call_and_eval'} <= {value for value,label in models['Snapshot']._meta.get_field('rerun_type').flatchoices}, 'call_snapshot_reference: rerun choice drift'
for name,columns in [('idx_snapshot_call_time',['call_execution_id','snapshot_timestamp']),('idx_snapshot_rerun_type',['rerun_type'])]:
    index=constraints['Snapshot'].get(name,{})
    assert index.get('index') and index['columns']==columns, 'call_snapshot_reference: missing snapshot index '+name
Workspace=apps.get_model('accounts','Workspace')
assert Workspace.all_objects.filter(pk=a['workspace_id'],organization_id=a['organization_id'],deleted=False,is_active=True).exists(), 'call_snapshot_reference: source workspace mismatch'
# Check that each cohort can be represented by this source model before writes.
instances(payloads(0,10))
with transaction.atomic():
    replay=write_chunk(roots())
    run_row=queryset('Run').get(pk=run)
    if not replay:
        run_row.scenarios.add(scenario)
    check_scenario_link()
print(json.dumps(dict(ready=True)))
'''

CHUNK = COMMON + '''
print(json.dumps(dict(skipped=write_chunk(payloads(*bounds())))))
'''

VERIFY = COMMON + '''
start,stop=bounds()
with transaction.atomic():
    read_only()
    children=instances(payloads(start,stop))
    for kind,objects in children.items():
        matching(kind,objects,values(kind,objects))
    tests=queryset('Test').filter(run_test_id=run)
    if start==0:
        assert tests.count()==(a['rows']+TRIALS-1)//TRIALS, 'call_snapshot_reference: execution count drift'
        for kind,objects in instances(roots()).items():
            matching(kind,objects,values(kind,objects))
        check_scenario_link()
    calls=queryset('Call').filter(test_execution_id__in=[o.pk for o in children['Test']])
    assert calls.count()==stop-start, 'call_snapshot_reference: call count drift'
    snapshots=queryset('Snapshot').filter(call_execution__in=calls)
    counts={f'{rerun}:{status if status is not None else "no_call_status"}':n
        for rerun,status,n in snapshots.values_list('rerun_type','status').annotate(total=Count('pk'))}
print(json.dumps(dict(cohorts=counts)))
'''

# Call reference programs: the snapshot fixture's run, scenario, executions and
# calls with the same ids and values, and no snapshot. They run inside the
# source app, so the source's own models define the call columns.
CALL_COMMON = COMMON + '\nCALL_COHORTS = ' + repr(CALL_COHORTS) + '''
from django.db.models import NOT_PROVIDED
def call_payloads(start,stop):
    rows=payloads(start,stop)
    return dict(Test=rows['Test'],Call=rows['Call'])
def call_columns(model,rows,kind):
    # Each payload column is a source column, and each source column the
    # payload leaves out is nullable, has a default or is filled by Django on
    # insert (auto_now, auto_now_add, generated), so the insert supplies it.
    fields={f.attname:f for f in model._meta.concrete_fields}
    for row in rows:
        assert set(row)<=set(fields), 'call_execution_reference: payload column not in source '+kind
        for key in sorted(set(fields)-set(row)):
            field=fields[key]
            default=getattr(field,'db_default',NOT_PROVIDED)
            filled=any(getattr(field,flag,False) for flag in ('auto_now','auto_now_add','generated'))
            assert field.null or field.has_default() or default is not NOT_PROVIDED or filled, (
                'call_execution_reference: source column without default '+kind+'.'+key)
    return fields
'''

CALL_PREPARE = CALL_COMMON + '''
# Refuse a mismatched source model or physical schema before creating any row.
assert connection.vendor=='postgresql', 'call_execution_reference: PostgreSQL required'
tables=dict(Run='simulate_run_test',Scenario='simulate_scenarios',Test='simulate_test_execution',
    Call='simulate_call_execution')
constraints={}
with connection.cursor() as cursor:
    for kind,table in tables.items():
        model=models[kind]
        assert model._meta.managed and model._meta.db_table==table, 'call_execution_reference: table drift '+kind
        assert model._meta.pk.name=='id' and model._meta.pk.get_internal_type()=='UUIDField', 'call_execution_reference: pk drift '+kind
        columns={c.name for c in connection.introspection.get_table_description(cursor,table)}
        mapped={f.column for f in model._meta.concrete_fields}
        assert mapped<=columns, 'call_execution_reference: missing physical column '+kind
        if kind=='Call':
            assert mapped==columns, 'call_execution_reference: call model columns differ from physical columns'
        constraints[kind]=connection.introspection.get_constraints(cursor,table)
        assert model._meta.pk.column in {c for key in constraints[kind].values() if key['primary_key'] for c in key['columns']}, 'call_execution_reference: physical pk drift '+kind
for kind,name,target in [('Test','run_test','Run'),('Call','test_execution','Test'),('Call','scenario','Scenario')]:
    field=models[kind]._meta.get_field(name)
    assert field.many_to_one and field.db_constraint and not field.null and field.remote_field.model==models[target], 'call_execution_reference: relation drift '+name
    assert any(c.get('foreign_key')==(tables[target],field.target_field.column) and c['columns']==[field.column]
        for c in constraints[kind].values()), 'call_execution_reference: physical FK drift '+name
assert set(CALL_COHORTS) <= {value for value,label in models['Call']._meta.get_field('status').flatchoices}, 'call_execution_reference: status choice drift'
# Every cohort's executions and calls fit the source models before writes.
sample=call_payloads(0,10)
for kind,rows in sample.items():
    call_columns(models[kind],rows,kind)
Workspace=apps.get_model('accounts','Workspace')
assert Workspace.all_objects.filter(pk=a['workspace_id'],organization_id=a['organization_id'],deleted=False,is_active=True).exists(), 'call_execution_reference: source workspace mismatch'
instances(sample)
with transaction.atomic():
    replay=write_chunk(roots())
    run_row=queryset('Run').get(pk=run)
    if not replay:
        run_row.scenarios.add(scenario)
    check_scenario_link()
print(json.dumps(dict(ready=True)))
'''

CALL_CHUNK = CALL_COMMON + '''
print(json.dumps(dict(skipped=write_chunk(call_payloads(*bounds())))))
'''

CALL_VERIFY = CALL_COMMON + '''
start,stop=bounds()
with transaction.atomic():
    read_only()
    children=instances(call_payloads(start,stop))
    for kind,objects in children.items():
        matching(kind,objects,values(kind,objects))
    if start==0:
        tests=queryset('Test').filter(run_test_id=run)
        assert tests.count()==(a['rows']+TRIALS-1)//TRIALS, 'call_execution_reference: execution count drift'
        for kind,objects in instances(roots()).items():
            matching(kind,objects,values(kind,objects))
        check_scenario_link()
    calls=queryset('Call').filter(test_execution_id__in=[o.pk for o in children['Test']])
    assert calls.count()==stop-start, 'call_execution_reference: call count drift'
    counts=dict(calls.values_list('status').annotate(total=Count('pk')))
print(json.dumps(dict(cohorts=counts)))
'''


def _requirement(producer):
    def require(ok):
        if not ok:
            raise producer.ManualRelease('high_volume_reference_unavailable')
    return require


def _verify(driver, arguments, *, prefix, require):
    totals = dict.fromkeys(COHORTS, 0)
    for start in range(0, arguments['rows'], CHUNK_ROWS):
        result = driver.app_python(prefix + VERIFY,
            dict(arguments, start=start, stop=min(start + CHUNK_ROWS, arguments['rows'])))
        require(isinstance(result, dict) and isinstance(result.get('cohorts'), dict))
        for name, count in result['cohorts'].items():
            require(name in totals and type(count) is int and 0 < count <= CHUNK_ROWS)
            totals[name] += count
    require(totals == call_snapshot_reference_plan(arguments['rows']))
    return totals


def verify_call_snapshot_reference(driver, *, prefix, producer):
    """Recheck a successfully seeded fixture without changing any source row."""
    require = _requirement(producer)
    arguments = getattr(driver, '_call_snapshot_reference', None)
    require(arguments is not None)
    return _verify(driver, arguments, prefix=prefix, require=require)


def _source_arguments(driver, rows, require):
    require(type(rows) is int and 100000 <= rows <= 100000000)
    namespaces = getattr(getattr(driver, 'witnesses', None), 'namespaces', None)
    require(isinstance(namespaces, dict))
    source = namespaces.get('source')
    require(isinstance(source, dict) and isinstance(source.get('headers'), dict))
    arguments = dict(namespace=source.get('namespace'), organization_id=source['headers'].get('X-Organization-Id'),
        workspace_id=source['headers'].get('X-Workspace-Id'))
    # Never forward credentials or the full headers to the product operation.
    require(all(isinstance(value, str) and bool(value) for value in arguments.values()))
    arguments['rows'] = rows
    return arguments


def seed_call_snapshot_reference(driver, rows, *, prefix, producer):
    require = _requirement(producer)
    arguments = _source_arguments(driver, rows, require)
    complete = getattr(driver, '_call_snapshot_reference', None)
    if complete is not None:
        require(complete == arguments)
        verify_call_snapshot_reference(driver, prefix=prefix, producer=producer)
        return
    # The call reference shares these executions and calls without snapshots,
    # so it can follow this fixture but never precede it.
    require(getattr(driver, '_call_execution_reference', None) is None)
    require(driver.app_python(prefix + PREPARE, arguments) == {'ready': True})
    chunk_seconds = []
    for start in range(0, rows, CHUNK_ROWS):
        began = time.monotonic()
        result = driver.app_python(prefix + CHUNK, dict(arguments, start=start, stop=min(start + CHUNK_ROWS, rows)))
        chunk_seconds.append(time.monotonic() - began)
        require(isinstance(result, dict) and type(result.get('skipped')) is bool)
    cohorts = _verify(driver, arguments, prefix=prefix, require=require)
    if getattr(driver, 'corpus', None) is not None:
        driver.corpus.setdefault('reference_seed_operations', []).append(dict(
            table=CALL_SNAPSHOT_REFERENCE_MODELS[('simulate', 'CallExecutionSnapshot')],
            operation='call_snapshot_reference_fixture', version=1, requested_rows=rows, chunks=len(chunk_seconds),
            chunk_seconds=chunk_seconds, counts={'simulate_call_execution_snapshot': rows}, cohorts=cohorts))
    driver._call_snapshot_reference = arguments


def _verify_calls(driver, arguments, *, prefix, require):
    totals = dict.fromkeys(CALL_COHORTS, 0)
    for start in range(0, arguments['rows'], CHUNK_ROWS):
        result = driver.app_python(prefix + CALL_VERIFY,
            dict(arguments, start=start, stop=min(start + CHUNK_ROWS, arguments['rows'])))
        require(isinstance(result, dict) and isinstance(result.get('cohorts'), dict))
        for name, count in result['cohorts'].items():
            require(name in totals and type(count) is int and 0 < count <= CHUNK_ROWS)
            totals[name] += count
    require(totals == call_execution_reference_plan(arguments['rows']))
    return totals


def verify_call_execution_reference(driver, *, prefix, producer):
    """Recheck a successfully seeded call reference without changing any source row."""
    require = _requirement(producer)
    arguments = getattr(driver, '_call_execution_reference', None)
    require(arguments is not None)
    return _verify_calls(driver, arguments, prefix=prefix, require=require)


def seed_call_execution_reference(driver, rows, *, prefix, producer):
    """Exactly `rows` calls in the snapshot fixture's call graph, without snapshots.

    After the snapshot fixture completed on this driver with the same
    arguments, every chunk must be a verified replay that writes nothing.
    """
    require = _requirement(producer)
    arguments = _source_arguments(driver, rows, require)
    complete = getattr(driver, '_call_execution_reference', None)
    if complete is not None:
        require(complete == arguments)
        verify_call_execution_reference(driver, prefix=prefix, producer=producer)
        return
    shared = getattr(driver, '_call_snapshot_reference', None)
    require(shared is None or shared == arguments)
    require(driver.app_python(prefix + CALL_PREPARE, arguments) == {'ready': True})
    chunk_seconds, replayed = [], 0
    for start in range(0, rows, CHUNK_ROWS):
        began = time.monotonic()
        result = driver.app_python(prefix + CALL_CHUNK, dict(arguments, start=start, stop=min(start + CHUNK_ROWS, rows)))
        chunk_seconds.append(time.monotonic() - began)
        require(isinstance(result, dict) and type(result.get('skipped')) is bool)
        require(shared is None or result['skipped'])
        replayed += result['skipped']
    cohorts = _verify_calls(driver, arguments, prefix=prefix, require=require)
    if getattr(driver, 'corpus', None) is not None:
        driver.corpus.setdefault('reference_seed_operations', []).append(dict(
            table=CALL_EXECUTION_REFERENCE_MODELS[('simulate', 'CallExecution')],
            operation='call_execution_reference_fixture', version=1, requested_rows=rows, chunks=len(chunk_seconds),
            chunk_seconds=chunk_seconds, replayed_chunks=replayed, counts={'simulate_call_execution': rows},
            cohorts=cohorts))
    driver._call_execution_reference = arguments
