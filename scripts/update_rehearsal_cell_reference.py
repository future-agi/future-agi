"""Synthetic dataset-cell history for the update rehearsal's source PostgreSQL.

A dedicated dataset and four columns (input text, two api_call columns in
Completed and Running states, and one conditional column) own historical rows
and cells across pass, running, error, soft-deleted, and legacy failed
`{"response_status": 400}` states. Only `model_hub_cell` is registered for
seed/measurement dispatch; its Dataset, Column, and Row parents provide real FK
and partial trigram-index context.
"""
from __future__ import annotations

import time


CELL_REFERENCE_MODELS = {('model_hub', 'Cell'): 'model_hub_cell'}
CHUNK_ROWS = 2500
COLS = 4
COHORTS = (
    'input_pass',
    'api_legacy_failure',
    'api_error',
    'api_pass',
    'conditional_legacy_failure',
    'conditional_pass',
    'api_running_legacy_failure',
    'soft_deleted',
    'api_running',
)

# Reviewed source-field contracts on v1.56.1 (6840e44914cf7c85cd0ae65d98761f7728b8afcc)
# and v1.58.0 (28e729aab169d75a2ca856fb4ed67fd1dda5901a): type, nullability,
# max_length, and FK target label. Kept literal, not derived from target models.
SOURCE_FIELDS = {
    'Dataset': {
        'column_config': ('JSONField', True, None, None),
        'column_order': ('ArrayField', False, None, None),
        'created_at': ('DateTimeField', False, None, None),
        'dataset_config': ('JSONField', True, None, None),
        'deleted': ('BooleanField', False, None, None),
        'deleted_at': ('DateTimeField', True, None, None),
        'eval_reason_last_updated': ('DateTimeField', True, None, None),
        'eval_reason_status': ('CharField', False, 20, None),
        'eval_reasons': ('JSONField', True, None, None),
        'id': ('UUIDField', False, 32, None),
        'model_type': ('CharField', False, 50, None),
        'name': ('CharField', False, 2000, None),
        'organization': ('ForeignKey', False, None, 'accounts.Organization'),
        'source': ('CharField', False, 50, None),
        'synthetic_dataset_config': ('JSONField', True, None, None),
        'updated_at': ('DateTimeField', False, None, None),
        'user': ('ForeignKey', True, None, 'accounts.User'),
        'workspace': ('ForeignKey', True, None, 'accounts.Workspace'),
    },
    'Column': {
        'created_at': ('DateTimeField', False, None, None),
        'data_type': ('CharField', False, 50, None),
        'dataset': ('ForeignKey', True, None, 'model_hub.Dataset'),
        'deleted': ('BooleanField', False, None, None),
        'deleted_at': ('DateTimeField', True, None, None),
        'id': ('UUIDField', False, 32, None),
        'metadata': ('JSONField', True, None, None),
        'name': ('CharField', False, 2000, None),
        'source': ('CharField', False, 50, None),
        'source_id': ('CharField', True, 2000, None),
        'status': ('CharField', False, 50, None),
        'updated_at': ('DateTimeField', False, None, None),
    },
    'Row': {
        'created_at': ('DateTimeField', False, None, None),
        'dataset': ('ForeignKey', False, None, 'model_hub.Dataset'),
        'deleted': ('BooleanField', False, None, None),
        'deleted_at': ('DateTimeField', True, None, None),
        'id': ('UUIDField', False, 32, None),
        'metadata': ('JSONField', True, None, None),
        'order': ('IntegerField', False, None, None),
        'updated_at': ('DateTimeField', False, None, None),
    },
    'Cell': {
        'column': ('ForeignKey', False, None, 'model_hub.Column'),
        'column_metadata': ('JSONField', True, None, None),
        'completion_tokens': ('IntegerField', True, None, None),
        'created_at': ('DateTimeField', False, None, None),
        'dataset': ('ForeignKey', True, None, 'model_hub.Dataset'),
        'deleted': ('BooleanField', False, None, None),
        'deleted_at': ('DateTimeField', True, None, None),
        'feedback_info': ('JSONField', True, None, None),
        'id': ('UUIDField', False, 32, None),
        'prompt_tokens': ('IntegerField', True, None, None),
        'response_time': ('FloatField', True, None, None),
        'row': ('ForeignKey', False, None, 'model_hub.Row'),
        'status': ('CharField', False, 50, None),
        'updated_at': ('DateTimeField', False, None, None),
        'value': ('TextField', True, None, None),
        'value_infos': ('JSONField', True, None, None),
    },
}


def _cohort_for(ordinal):
    col = ordinal % COLS
    row_ord = ordinal // COLS
    slot = row_ord % 5
    if col == 0:
        return 'input_pass'
    if col == 1:
        if slot == 0:
            return 'api_legacy_failure'
        if slot == 1:
            return 'api_error'
        return 'api_pass'
    if col == 2:
        if slot == 0:
            return 'conditional_legacy_failure'
        return 'conditional_pass'
    if slot == 0:
        return 'api_running_legacy_failure'
    if slot == 1:
        return 'soft_deleted'
    return 'api_running'


_CYCLE_COHORTS = {}
for _i in range(20):
    _name = _cohort_for(_i)
    _CYCLE_COHORTS[_name] = _CYCLE_COHORTS.get(_name, 0) + 1


def cell_reference_plan(rows):
    cycles, tail = divmod(rows, 20)
    plan = {name: _CYCLE_COHORTS.get(name, 0) * cycles for name in COHORTS}
    for i in range(tail):
        plan[_cohort_for(i)] += 1
    return plan


ROWS = f'\nCHUNK_ROWS = {CHUNK_ROWS}\nCOLS = {COLS}\n' + '\nSOURCE_FIELDS = ' + repr(SOURCE_FIELDS) + """
import json
import uuid
from datetime import datetime, timedelta, timezone

def exact_values(fields,values):
    return tuple(json.dumps(value,sort_keys=True,allow_nan=False) if f.get_internal_type()=='JSONField' else value
        for f,value in zip(fields,values))

namespace=uuid.uuid5(uuid.NAMESPACE_URL,'futureagi-qualification-cell-reference:'+a['namespace'])
dataset_id=uuid.uuid5(namespace,'dataset')
def identity(kind,ordinal):
    return uuid.uuid5(namespace,f'{kind}:{ordinal}')
column_ids=[identity('column',idx) for idx in range(COLS)]

COLUMN_SPECS=[
    ('prompt_input','text','OTHERS','Completed'),
    ('api_enrichment','json','api_call','Completed'),
    ('conditional_route','text','conditional','Completed'),
    ('api_running','json','api_call','Running'),
]

LEGACY_API_ERRORS=(
    '404 Client Error: Not Found for url: https://api.example.invalid/v1/score',
    'HTTPSConnectionPool(host="api.example.invalid", port=443): Read timed out.',
    'The selected secret was not found.',
    'SSLError: CERTIFICATE_VERIFY_FAILED',
    'Expecting value: line 1 column 1 (char 0)',
)

def history(when,deleted=False):
    return dict(created_at=when,updated_at=when,deleted=deleted,
        deleted_at=when+timedelta(minutes=5) if deleted else None)

def roots():
    when=datetime(2024,1,1,tzinfo=timezone.utc)
    base=history(when)
    org_id=uuid.UUID(a['organization_id'])
    ws_id=uuid.UUID(a['workspace_id'])
    ds=dict(base,id=dataset_id,source='build',
        name='Qualification cell reference '+namespace.hex[:12],
        column_order=[str(cid) for cid in column_ids],
        organization_id=org_id,workspace_id=ws_id,model_type='GenerativeLLM',
        column_config={str(cid):{'name':spec[0]} for cid,spec in zip(column_ids,COLUMN_SPECS)},
        dataset_config={'qualification_reference':'model_hub_cell'},
        synthetic_dataset_config={},eval_reasons=[],eval_reason_last_updated=None,
        eval_reason_status='pending',user_id=None)
    cols=[dict(base,id=column_ids[idx],name=name,data_type=dtype,dataset_id=dataset_id,
        source=src,source_id=f'qual-col-{idx}',metadata={'ordinal':idx},status=st)
        for idx,(name,dtype,src,st) in enumerate(COLUMN_SPECS)]
    return dict(Dataset=[ds],Column=cols)

def payloads(start,stop):
    when=datetime(2024,1,2,tzinfo=timezone.utc)+timedelta(hours=(start//CHUNK_ROWS)%8760)
    base=history(when)
    first_row=start//COLS
    last_row=(stop-1)//COLS
    rows=[]
    for row_ord in range(first_row,last_row+1):
        rows.append(dict(base,id=identity('row',row_ord),dataset_id=dataset_id,
            order=row_ord,metadata={'batch_hour':row_ord%24}))
    cells=[]
    for ordinal in range(start,stop):
        col=ordinal%COLS
        row_ord=ordinal//COLS
        slot=row_ord%5
        cell_when=when+timedelta(seconds=ordinal%900)
        deleted=False
        status='pass'
        value=None
        value_infos=[]
        prompt_tokens=None
        completion_tokens=None
        response_time=None
        if col==0:
            value=f'Customer delivery inquiry sample #{row_ord} requesting tracking confirmation.'
        elif col==1:
            if slot==0:
                value=LEGACY_API_ERRORS[(row_ord//5)%len(LEGACY_API_ERRORS)]
                value_infos={'response_status':400}
            elif slot==1:
                status='error'
                value_infos={'reason':'The API returned HTTP 502.','error_code':'http_error','response_status':502}
            else:
                value=json.dumps({'decision':'approved','tier':row_ord%3},sort_keys=True)
                value_infos={'status':200}
                prompt_tokens=40+(ordinal%32)
                completion_tokens=16+(ordinal%16)
                response_time=round(0.12+(ordinal%40)*0.01,3)
        elif col==2:
            if slot==0:
                value='The API host could not be resolved.'
                value_infos='{"response_status": 400}'
            else:
                value=f'route: tier_{(row_ord%3)+1}'
        else:
            if slot==0:
                value='HTTPSConnectionPool(host="api.example.invalid", port=443): Read timed out.'
                value_infos={'response_status':400}
            elif slot==1:
                deleted=True
                value=f'archived payload row {row_ord}'
            else:
                status='running'
        cells.append(dict(history(cell_when,deleted=deleted),id=identity('cell',ordinal),
            dataset_id=dataset_id,column_id=column_ids[col],row_id=identity('row',row_ord),
            value=value,value_infos=value_infos,feedback_info={},status=status,
            column_metadata={},prompt_tokens=prompt_tokens,completion_tokens=completion_tokens,
            response_time=response_time))
    return dict(Row=rows,Cell=cells)
"""

COMMON = ROWS + """
from django.apps import apps
from django.db import connection, transaction
models={kind:apps.get_model('model_hub',kind) for kind in ('Dataset','Column','Row','Cell')}
def queryset(kind):
    return models[kind]._base_manager.order_by()
def value_fields(kind):
    return [field for field in models[kind]._meta.concrete_fields if not field.primary_key]

def matching(kind,objects,expected):
    fields=value_fields(kind)
    stored=queryset(kind).filter(pk__in=[o.pk for o in objects]).values_list('pk',*(f.attname for f in fields))
    actual={row[0]:exact_values(fields,row[1:]) for row in stored}
    assert actual==expected, 'cell_reference: incompatible existing '+kind

def instances(rows):
    return {kind:[models[kind](**row) for row in data] for kind,data in rows.items()}

def values(kind,objects):
    fields=value_fields(kind)
    return {o.pk:exact_values(fields,(getattr(o,f.attname) for f in fields)) for o in objects}

def _fix_timestamps(kind,objects,rows_data):
    when=rows_data[0]['created_at']
    if all(row['created_at']==when and row['updated_at']==when for row in rows_data):
        queryset(kind).filter(pk__in=[row['id'] for row in rows_data]).update(created_at=when,updated_at=when)
        return
    for obj,row in zip(objects,rows_data):
        obj.created_at,obj.updated_at=row['created_at'],row['updated_at']
    queryset(kind).bulk_update(objects,['created_at','updated_at'],batch_size=500)

def write_chunk(rows):
    children=instances(rows)
    with transaction.atomic():
        counts=[queryset(kind).filter(pk__in=[o.pk for o in objects]).count() for kind,objects in children.items()]
        fresh=not any(counts)
        assert fresh or counts==[len(objects) for objects in children.values()], 'cell_reference: partial atomic chunk'
        for kind,objects in children.items():
            expected=values(kind,objects)
            if fresh:
                queryset(kind).bulk_create(objects,batch_size=500)
                _fix_timestamps(kind,objects,rows[kind])
            matching(kind,objects,expected)
    return not fresh

def read_only():
    with connection.cursor() as cursor:
        cursor.execute('SET TRANSACTION READ ONLY')

def bounds():
    start,stop=a['start'],a['stop']
    assert type(start) is int and type(stop) is int and 0<=start<stop<=a['rows'], 'cell_reference: invalid bounds'
    assert start%CHUNK_ROWS==0 and stop==min(start+CHUNK_ROWS,a['rows']), 'cell_reference: invalid chunk'
    return start,stop
"""

PREPARE = COMMON + """
assert connection.vendor=='postgresql', 'cell_reference: PostgreSQL required'
tables=dict(Dataset='model_hub_dataset',Column='model_hub_column',Row='model_hub_row',Cell='model_hub_cell')
constraints={}
with connection.cursor() as cursor:
    for kind,model in models.items():
        table=tables[kind]
        specs=SOURCE_FIELDS[kind]
        fields=model._meta.concrete_fields
        assert model._meta.managed and model._meta.db_table==table, 'cell_reference: table drift '+kind
        assert {f.name for f in fields}==set(specs), 'cell_reference: source inventory drift '+kind
        assert model._meta.pk.name=='id' and model._meta.pk.get_internal_type()=='UUIDField', 'cell_reference: pk drift '+kind
        for name,(ftype,nullable,length,target) in specs.items():
            field=model._meta.get_field(name)
            assert (field.get_internal_type(),field.null,field.max_length)==(ftype,nullable,length), 'cell_reference: field drift '+kind+'.'+name
            if target:
                assert field.many_to_one and field.db_constraint and field.remote_field.model._meta.label==target, 'cell_reference: FK drift '+kind+'.'+name
        columns={c.name for c in connection.introspection.get_table_description(cursor,table)}
        mapped={f.column for f in fields}
        assert mapped==columns if kind=='Cell' else mapped<=columns, 'cell_reference: physical column drift '+kind
        constraints[kind]=connection.introspection.get_constraints(cursor,table)
        assert model._meta.pk.column in {c for key in constraints[kind].values() if key['primary_key'] for c in key['columns']}, 'cell_reference: physical pk drift '+kind
for kind,name,target in [(Column,dataset,Dataset),(Row,dataset,Dataset),
        (Cell,dataset,Dataset),(Cell,column,Column),(Cell,row,Row)]:
    field=models[kind]._meta.get_field(name)
    assert any(c.get('foreign_key')==(tables[target],field.target_field.column) and c['columns']==[field.column]
        for c in constraints[kind].values()), 'cell_reference: physical FK drift '+kind+'.'+name
assert {'error','running','pass'} <= {v for v,_ in models['Cell']._meta.get_field('status').flatchoices}, 'cell_reference: status choices drift'
assert {'api_call','conditional','OTHERS'} <= {v for v,_ in models['Column']._meta.get_field('source').flatchoices}, 'cell_reference: source choices drift'
assert {'Completed','Running'} <= {v for v,_ in models['Column']._meta.get_field('status').flatchoices}, 'cell_reference: col status choices drift'
assert any(c.get('index') and c.get('columns')==['row_id','column_id','dataset_id'] for c in constraints['Cell'].values()), 'cell_reference: missing Cell index'
trgm=constraints['Cell'].get('model_hub_cell_value_trgm_idx',{})
assert trgm.get('index') and trgm.get('columns')==['value'], 'cell_reference: missing Cell trgm index'
Workspace=apps.get_model('accounts','Workspace')
assert Workspace.all_objects.filter(pk=a['workspace_id'],organization_id=a['organization_id'],deleted=False,is_active=True).exists(), 'cell_reference: source workspace mismatch'
instances(payloads(0,20))
write_chunk(roots())
print(json.dumps(dict(ready=True)))
"""

CHUNK = COMMON + """
print(json.dumps(dict(skipped=write_chunk(payloads(*bounds())))))
"""

VERIFY = COMMON + """
start,stop=bounds()
def _is_legacy_400(raw):
    if isinstance(raw,dict):
        return raw=={'response_status':400}
    if isinstance(raw,str):
        try:
            return json.loads(raw)=={'response_status':400}
        except (ValueError,TypeError):
            return False
    return False
col_index={cid:idx for idx,cid in enumerate(column_ids)}
with transaction.atomic():
    read_only()
    children=instances(payloads(start,stop))
    for kind,objects in children.items():
        matching(kind,objects,values(kind,objects))
    if start==0:
        for kind,objects in instances(roots()).items():
            matching(kind,objects,values(kind,objects))
        assert queryset('Row').filter(dataset_id=dataset_id).count()==(a['rows']+COLS-1)//COLS, 'cell_reference: row count drift'
        assert queryset('Cell').filter(dataset_id=dataset_id).count()==a['rows'], 'cell_reference: cell count drift'
    cells=queryset('Cell').filter(pk__in=[o.pk for o in children['Cell']])
    assert cells.count()==stop-start, 'cell_reference: chunk cell count drift'
    counts={}
    for col_id,status,deleted,infos in cells.values_list('column_id','status','deleted','value_infos'):
        idx=col_index[col_id]
        if idx==0:
            cohort='input_pass'
        elif idx==1:
            cohort='api_legacy_failure' if status=='pass' and _is_legacy_400(infos) else ('api_error' if status=='error' else 'api_pass')
        elif idx==2:
            cohort='conditional_legacy_failure' if status=='pass' and _is_legacy_400(infos) else 'conditional_pass'
        else:
            cohort='api_running_legacy_failure' if not deleted and status=='pass' and _is_legacy_400(infos) else ('soft_deleted' if deleted else 'api_running')
        counts[cohort]=counts.get(cohort,0)+1
print(json.dumps(dict(cohorts=counts)))
"""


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
    require(totals == cell_reference_plan(arguments['rows']))
    return totals


def verify_cell_reference(driver, *, prefix, producer):
    """Recheck a successfully seeded Cell fixture without modifying any row."""
    require = _requirement(producer)
    arguments = getattr(driver, '_cell_reference', None)
    require(arguments is not None)
    return _verify(driver, arguments, prefix=prefix, require=require)


def seed_cell_reference(driver, rows, *, prefix, producer):
    require = _requirement(producer)
    require(type(rows) is int and 100000 <= rows <= 100000000)
    namespaces = getattr(getattr(driver, 'witnesses', None), 'namespaces', None)
    require(isinstance(namespaces, dict))
    source = namespaces.get('source')
    require(isinstance(source, dict) and isinstance(source.get('headers'), dict))
    arguments = dict(namespace=source.get('namespace'),
        organization_id=source['headers'].get('X-Organization-Id'),
        workspace_id=source['headers'].get('X-Workspace-Id'))
    # Never forward credentials or unrelated headers to the product operation.
    require(all(isinstance(value, str) and bool(value) for value in arguments.values()))
    arguments['rows'] = rows
    complete = getattr(driver, '_cell_reference', None)
    if complete is not None:
        require(complete == arguments)
        verify_cell_reference(driver, prefix=prefix, producer=producer)
        return
    require(driver.app_python(prefix + PREPARE, arguments) == {'ready': True})
    chunk_seconds = []
    for start in range(0, rows, CHUNK_ROWS):
        began = time.monotonic()
        result = driver.app_python(prefix + CHUNK,
            dict(arguments, start=start, stop=min(start + CHUNK_ROWS, rows)))
        chunk_seconds.append(time.monotonic() - began)
        require(isinstance(result, dict) and type(result.get('skipped')) is bool)
    cohorts = _verify(driver, arguments, prefix=prefix, require=require)
    if getattr(driver, 'corpus', None) is not None:
        driver.corpus.setdefault('reference_seed_operations', []).append(dict(
            table=CELL_REFERENCE_MODELS[('model_hub', 'Cell')],
            operation='cell_reference_fixture', version=1, requested_rows=rows,
            chunks=len(chunk_seconds), chunk_seconds=chunk_seconds,
            counts={'model_hub_cell': rows}, cohorts=cohorts))
    driver._cell_reference = arguments
