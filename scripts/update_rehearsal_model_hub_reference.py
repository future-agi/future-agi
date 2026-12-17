"""Reference fixtures for model_hub Row, Cell, QueueItem, and Score tables.

Imports only the standard library so backend tests can load the programs
with runpy from futureagi/, where `scripts` names a different package.
"""
from __future__ import annotations


MODEL_HUB_ROW_REFERENCE_MODELS = {('model_hub', 'Row'): 'model_hub_row'}
MODEL_HUB_QUEUEITEM_REFERENCE_MODELS = {('model_hub', 'QueueItem'): 'model_hub_queueitem'}
MODEL_HUB_SCORE_REFERENCE_MODELS = {('model_hub', 'Score'): 'model_hub_score'}
MODEL_HUB_CELL_REFERENCE_MODELS = {('model_hub', 'Cell'): 'model_hub_cell'}
MODEL_HUB_REFERENCE_CHUNK_ROWS = 2500
MODEL_HUB_ROW_COHORTS = ('active', 'deleted')
MODEL_HUB_QUEUEITEM_STATUSES = ('pending', 'in_progress', 'completed', 'skipped')
MODEL_HUB_QUEUEITEM_COHORTS = tuple('active:' + s for s in MODEL_HUB_QUEUEITEM_STATUSES) + ('deleted',)
MODEL_HUB_SCORE_SOURCES = ('human', 'api', 'auto', 'imported')
MODEL_HUB_SCORE_COHORTS = tuple('active:' + s for s in MODEL_HUB_SCORE_SOURCES) + ('deleted',)
MODEL_HUB_CELL_COLUMNS_PER_DATASET = 10
MODEL_HUB_CELL_COHORTS = ('pass', 'error', 'legacy_fail_json_str', 'legacy_fail_dict')
MODEL_HUB_CELL_COLUMN_SPECS = (
    ('prompt_input', 'run_prompt', 'text', 'Completed'),
    ('expected_answer', 'evaluation', 'json', 'Completed'),
    ('api_enrichment_mixed', 'api_call', 'json', 'Completed'),
    ('api_enrichment_all_legacy_fail', 'api_call', 'json', 'Completed'),
    ('conditional_branch', 'conditional', 'json', 'PartialCompleted'),
    ('api_running_job', 'api_call', 'json', 'Running'),
    ('api_failed_job', 'api_call', 'json', 'Failed'),
    ('structured_output', 'extracted_json', 'json', 'Completed'),
    ('conditional_completed', 'conditional', 'json', 'Completed'),
    ('eval_score', 'evaluation', 'float', 'Completed'),
)


def model_hub_row_reference_plan(rows):
    deleted = rows // 10
    return {'active': rows - deleted, 'deleted': deleted}


def model_hub_queueitem_reference_plan(rows):
    plan = dict.fromkeys(MODEL_HUB_QUEUEITEM_COHORTS, 0)
    for ordinal in range(rows):
        if ordinal % 10 == 9:
            plan['deleted'] += 1
        else:
            plan['active:' + MODEL_HUB_QUEUEITEM_STATUSES[ordinal % 4]] += 1
    return {k: v for k, v in plan.items() if v}


def model_hub_score_reference_plan(rows):
    plan = dict.fromkeys(MODEL_HUB_SCORE_COHORTS, 0)
    for ordinal in range(rows):
        if ordinal % 10 == 9:
            plan['deleted'] += 1
        else:
            plan['active:' + MODEL_HUB_SCORE_SOURCES[ordinal % 4]] += 1
    return {k: v for k, v in plan.items() if v}



def model_hub_cell_cohort(ordinal):
    col_idx = ordinal % MODEL_HUB_CELL_COLUMNS_PER_DATASET
    row_idx = ordinal // MODEL_HUB_CELL_COLUMNS_PER_DATASET
    if col_idx == 3:
        return 'legacy_fail_json_str' if row_idx % 2 == 0 else 'legacy_fail_dict'
    if col_idx in (2, 4, 8):
        mod = row_idx % 6
        if mod == 0:
            return 'legacy_fail_json_str'
        if mod == 1:
            return 'legacy_fail_dict'
        if mod == 2:
            return 'error'
        return 'pass'
    if col_idx == 6:
        return 'error' if row_idx % 2 == 0 else 'pass'
    return 'error' if ordinal % 15 == 0 else 'pass'


def model_hub_cell_reference_plan(rows):
    cycles, tail = divmod(rows, 60)
    per_cycle = dict.fromkeys(MODEL_HUB_CELL_COHORTS, 0)
    for index in range(60):
        per_cycle[model_hub_cell_cohort(index)] += 1
    plan = {name: per_cycle[name] * cycles for name in MODEL_HUB_CELL_COHORTS}
    for ordinal in range(tail):
        plan[model_hub_cell_cohort(ordinal)] += 1
    return {k: v for k, v in plan.items() if v}


_MODEL_HUB_SOURCE_FIELDS = {
    'Dataset': frozenset({
        'id', 'created_at', 'updated_at', 'deleted', 'deleted_at', 'source', 'name',
        'column_order', 'organization', 'workspace', 'model_type', 'column_config',
        'dataset_config', 'synthetic_dataset_config', 'eval_reasons',
        'eval_reason_last_updated', 'eval_reason_status', 'user',
    }),
    'Column': frozenset({
        'id', 'created_at', 'updated_at', 'deleted', 'deleted_at', 'name', 'data_type',
        'dataset', 'source', 'source_id', 'metadata', 'status',
    }),
    'Row': frozenset({
        'id', 'created_at', 'updated_at', 'deleted', 'deleted_at', 'dataset', 'order', 'metadata',
    }),
    'Cell': frozenset({
        'id', 'created_at', 'updated_at', 'deleted', 'deleted_at', 'dataset', 'column', 'row',
        'value', 'value_infos', 'feedback_info', 'status', 'column_metadata',
        'prompt_tokens', 'completion_tokens', 'response_time',
    }),
    'AnnotationQueue': frozenset({
        'id', 'created_at', 'updated_at', 'deleted', 'deleted_at', 'name', 'description',
        'instructions', 'status', 'assignment_strategy', 'annotations_required',
        'reservation_timeout_minutes', 'requires_review', 'auto_assign',
        'organization', 'workspace', 'project', 'dataset', 'agent_definition',
        'is_default', 'created_by',
    }),
    'QueueItem': frozenset({
        'id', 'created_at', 'updated_at', 'deleted', 'deleted_at', 'queue', 'source_type',
        'status', 'priority', 'order', 'metadata', 'assigned_to', 'reserved_by',
        'reserved_at', 'reservation_expires_at', 'review_status', 'reviewed_by',
        'reviewed_at', 'review_notes', 'dataset_row', 'trace', 'observation_span',
        'prototype_run', 'call_execution', 'trace_session', 'organization',
        'workspace', 'project', 'source_preview',
    }),
    'AnnotationsLabels': frozenset({
        'id', 'created_at', 'updated_at', 'deleted', 'deleted_at', 'name', 'type',
        'organization', 'workspace', 'settings', 'description', 'project',
        'metadata', 'allow_notes',
    }),
    'Score': frozenset({
        'id', 'created_at', 'updated_at', 'deleted', 'deleted_at', 'source_type',
        'trace', 'observation_span', 'trace_session', 'call_execution', 'prototype_run',
        'dataset_row', 'label', 'value', 'value_history', 'annotator', 'score_source',
        'notes', 'queue_item', 'organization', 'project', 'tracer_project_id', 'workspace',
    }),
}

_MODEL_HUB_TABLES = {
    'Dataset': 'model_hub_dataset',
    'Column': 'model_hub_column',
    'Row': 'model_hub_row',
    'Cell': 'model_hub_cell',
    'AnnotationQueue': 'model_hub_annotationqueue',
    'QueueItem': 'model_hub_queueitem',
    'AnnotationsLabels': 'model_hub_annotationslabels',
    'Score': 'model_hub_score',
}

MODEL_HUB_REFERENCE_ROWS = (
    f'\nCHUNK_ROWS = {MODEL_HUB_REFERENCE_CHUNK_ROWS}'
    f'\nQUEUEITEM_STATUSES = {MODEL_HUB_QUEUEITEM_STATUSES!r}'
    f'\nSCORE_SOURCES = {MODEL_HUB_SCORE_SOURCES!r}'
    f'\nCELL_COLUMNS_PER_DATASET = {MODEL_HUB_CELL_COLUMNS_PER_DATASET}'
    f'\nCELL_COLUMN_SPECS = {MODEL_HUB_CELL_COLUMN_SPECS!r}'
    f'\nCELL_COHORTS = {MODEL_HUB_CELL_COHORTS!r}'
    f'\nSOURCE_FIELDS = {_MODEL_HUB_SOURCE_FIELDS!r}'
    f'\nTABLES = {_MODEL_HUB_TABLES!r}\n'
    + """
import json
import uuid
from datetime import datetime, timedelta, timezone

def exact_values(fields, values):
    return tuple(
        json.dumps(value, sort_keys=True, allow_nan=False)
        if f.get_internal_type() == 'JSONField' else value
        for f, value in zip(fields, values)
    )
namespace = uuid.uuid5(uuid.NAMESPACE_URL, 'futureagi-qualification-model-hub:' + a['namespace'])
dataset_id = uuid.uuid5(namespace, 'dataset:0')
queue_id = uuid.uuid5(namespace, 'queue:0')
label_id = uuid.uuid5(namespace, 'label:0')
def identity(kind, ordinal):
    return uuid.uuid5(namespace, f'{kind}:{ordinal}')
def history(when):
    return dict(created_at=when, updated_at=when, deleted=False, deleted_at=None)
def chunk_when(start):
    return datetime(2024, 1, 2, tzinfo=timezone.utc) + timedelta(hours=(start // CHUNK_ROWS) % 8760)
def root_dataset():
    when = datetime(2024, 1, 1, tzinfo=timezone.utc)
    return dict(Dataset=[dict(
        history(when), id=dataset_id, organization_id=uuid.UUID(a['organization_id']),
        workspace_id=uuid.UUID(a['workspace_id']), source='build', model_type='GenerativeLLM',
        name='Qualification dataset ' + namespace.hex[:12], column_order=[], eval_reason_status='pending',
    )])
def root_queue():
    when = datetime(2024, 1, 1, tzinfo=timezone.utc)
    return dict(AnnotationQueue=[dict(
        history(when), id=queue_id, organization_id=uuid.UUID(a['organization_id']),
        workspace_id=uuid.UUID(a['workspace_id']), name='Qualification queue ' + namespace.hex[:12],
        status='active', assignment_strategy='manual', annotations_required=1,
        reservation_timeout_minutes=60, requires_review=False, auto_assign=False, is_default=False,
    )])
def root_label():
    when = datetime(2024, 1, 1, tzinfo=timezone.utc)
    return dict(AnnotationsLabels=[dict(
        history(when), id=label_id, organization_id=uuid.UUID(a['organization_id']),
        workspace_id=uuid.UUID(a['workspace_id']), name='Qualification label ' + namespace.hex[:12],
        type='categorical', allow_notes=False,
        settings={'rule_prompt': 'Classify pass or fail', 'multi_choice': False,
                  'options': [{'label': 'pass'}, {'label': 'fail'}],
                  'auto_annotate': False, 'strategy': None},
    )])
def row_payloads(start, stop):
    when = chunk_when(start)
    rows = []
    for ordinal in range(start, stop):
        deleted = ordinal % 10 == 9
        rows.append(dict(
            created_at=when, updated_at=when, deleted=deleted,
            deleted_at=when if deleted else None,
            id=identity('row', ordinal), dataset_id=dataset_id, order=ordinal,
            metadata={'qualification_reference': 'row', 'ordinal': ordinal},
        ))
    return dict(Row=rows)
def queueitem_payloads(start, stop):
    when = chunk_when(start)
    items = []
    org_id, ws_id = uuid.UUID(a['organization_id']), uuid.UUID(a['workspace_id'])
    for ordinal in range(start, stop):
        deleted = ordinal % 10 == 9
        items.append(dict(
            created_at=when, updated_at=when, deleted=deleted,
            deleted_at=when if deleted else None,
            id=identity('queueitem', ordinal), queue_id=queue_id,
            source_type='dataset_row', dataset_row_id=identity('row', ordinal),
            status=QUEUEITEM_STATUSES[ordinal % 4], priority=ordinal % 5, order=ordinal,
            organization_id=org_id, workspace_id=ws_id,
            metadata={'qualification_reference': 'queueitem', 'ordinal': ordinal},
        ))
    return dict(QueueItem=items)
def score_payloads(start, stop):
    when = chunk_when(start)
    scores = []
    org_id, ws_id = uuid.UUID(a['organization_id']), uuid.UUID(a['workspace_id'])
    for ordinal in range(start, stop):
        deleted = ordinal % 10 == 9
        scores.append(dict(
            created_at=when, updated_at=when, deleted=deleted,
            deleted_at=when if deleted else None,
            id=identity('score', ordinal), source_type='dataset_row',
            dataset_row_id=identity('row', ordinal), label_id=label_id,
            value={'choice': 'pass' if ordinal % 5 != 0 else 'fail'},
            value_history=[], annotator_id=None,
            score_source=SCORE_SOURCES[ordinal % 4], queue_item_id=None,
            organization_id=org_id, project_id=None, tracer_project_id=None, workspace_id=ws_id,
        ))
    return dict(Score=scores)
LEGACY_FAIL_INFO = {'response_status': 400}
LEGACY_FAIL_JSON = json.dumps(LEGACY_FAIL_INFO)
LEGACY_ERROR_TEXTS = (
    '401 Client Error: Unauthorized for url: https://token:secret@api.example/v1/enrich',
    "HTTPSConnectionPool(host='internal.example', port=443): Read timed out.",
    'SSLError: CERTIFICATE_VERIFY_FAILED connecting to api.example',
    'The selected secret was not found.',
)
cell_column_ids = [identity('column', idx) for idx in range(CELL_COLUMNS_PER_DATASET)]
def cell_cohort(ordinal):
    col_idx = ordinal % CELL_COLUMNS_PER_DATASET
    row_idx = ordinal // CELL_COLUMNS_PER_DATASET
    if col_idx == 3:
        return 'legacy_fail_json_str' if row_idx % 2 == 0 else 'legacy_fail_dict'
    if col_idx in (2, 4, 8):
        mod = row_idx % 6
        if mod == 0:
            return 'legacy_fail_json_str'
        if mod == 1:
            return 'legacy_fail_dict'
        if mod == 2:
            return 'error'
        return 'pass'
    if col_idx == 6:
        return 'error' if row_idx % 2 == 0 else 'pass'
    return 'error' if ordinal % 15 == 0 else 'pass'
def root_columns():
    when = datetime(2024, 1, 1, tzinfo=timezone.utc)
    base = history(when)
    columns = []
    for idx, (col_name, source, data_type, status) in enumerate(CELL_COLUMN_SPECS):
        columns.append(dict(
            base, id=cell_column_ids[idx], name=col_name, data_type=data_type,
            dataset_id=dataset_id, source=source, source_id=f'ref-source-{idx}',
            metadata={'qualification_col': idx}, status=status,
        ))
    return dict(Column=columns)
def cell_payloads(start, stop):
    when = chunk_when(start)
    base = history(when)
    cells = []
    for ordinal in range(start, stop):
        row_idx = ordinal // CELL_COLUMNS_PER_DATASET
        col_idx = ordinal % CELL_COLUMNS_PER_DATASET
        cohort = cell_cohort(ordinal)
        if cohort == 'legacy_fail_json_str':
            status = 'pass'
            value = LEGACY_ERROR_TEXTS[ordinal % len(LEGACY_ERROR_TEXTS)]
            value_infos = LEGACY_FAIL_JSON
        elif cohort == 'legacy_fail_dict':
            status = 'pass'
            value = LEGACY_ERROR_TEXTS[ordinal % len(LEGACY_ERROR_TEXTS)]
            value_infos = dict(LEGACY_FAIL_INFO)
        elif cohort == 'error':
            status = 'error'
            value = None
            value_infos = {
                'error': 'API call failed. Check the endpoint URL, credentials, and response.',
                'response_status': 502,
            }
        else:
            status = 'pass'
            value = f'Sample cell output {row_idx}:{col_idx}'
            value_infos = []
        cells.append(dict(
            base, id=identity('cell', ordinal), dataset_id=dataset_id,
            column_id=cell_column_ids[col_idx], row_id=identity('row', row_idx),
            value=value, value_infos=value_infos, feedback_info={}, status=status,
            column_metadata={}, prompt_tokens=16 + (ordinal % 64),
            completion_tokens=8 + (ordinal % 32),
            response_time=round(0.05 + (ordinal % 20) * 0.01, 3),
        ))
    return dict(Cell=cells)
"""
)

_MODEL_HUB_REFERENCE_COMMON = MODEL_HUB_REFERENCE_ROWS + """
from django.apps import apps
from django.db import connection, transaction
from django.db.models import Count

models = {name: apps.get_model('model_hub', name) for name in TABLES}
def queryset(kind):
    return models[kind].all_objects.order_by()
def value_fields(kind):
    return [field for field in models[kind]._meta.concrete_fields if not field.primary_key]
def matching(kind, objects, expected):
    fields = value_fields(kind)
    stored = queryset(kind).filter(pk__in=[o.pk for o in objects]).values_list('pk', *(f.attname for f in fields))
    actual = {row[0]: exact_values(fields, row[1:]) for row in stored}
    assert actual == expected, 'model_hub_reference: incompatible existing ' + kind
def instances(rows):
    return {kind: [models[kind](**row) for row in data] for kind, data in rows.items()}
def values(kind, objects):
    fields = value_fields(kind)
    return {o.pk: exact_values(fields, (getattr(o, f.attname) for f in fields)) for o in objects}
def write_chunk(rows):
    children = instances(rows)
    with transaction.atomic():
        counts = [queryset(kind).filter(pk__in=[o.pk for o in objects]).count() for kind, objects in children.items()]
        fresh = not any(counts)
        assert fresh or counts == [len(objects) for objects in children.values()], 'model_hub_reference: partial atomic chunk'
        for kind, objects in children.items():
            expected = values(kind, objects)
            if fresh:
                queryset(kind).bulk_create(objects, batch_size=250)
                fixes = [models[kind](pk=row['id'], created_at=row['created_at'], updated_at=row['updated_at'])
                         for row in rows[kind]]
                queryset(kind).bulk_update(fixes, ['created_at', 'updated_at'], batch_size=250)
            matching(kind, objects, expected)
    return not fresh
def read_only():
    with connection.cursor() as cursor:
        cursor.execute('SET TRANSACTION READ ONLY')
def bounds():
    start, stop = a['start'], a['stop']
    assert type(start) is int and type(stop) is int and 0 <= start < stop <= a['rows'], 'model_hub_reference: invalid bounds'
    assert start % CHUNK_ROWS == 0 and stop == min(start + CHUNK_ROWS, a['rows']), 'model_hub_reference: invalid chunk'
    return start, stop
def check_schema(kinds, constraints):
    assert connection.vendor == 'postgresql', 'model_hub_reference: PostgreSQL required'
    with connection.cursor() as cursor:
        for kind in kinds:
            model = models[kind]
            table = TABLES[kind]
            fields = model._meta.concrete_fields
            assert model._meta.managed and model._meta.db_table == table, 'model_hub_reference: table drift ' + kind
            assert model._meta.pk.name == 'id' and model._meta.pk.get_internal_type() == 'UUIDField', 'model_hub_reference: pk drift ' + kind
            assert SOURCE_FIELDS[kind] <= {f.name for f in fields}, 'model_hub_reference: field drift ' + kind
            columns = {c.name for c in connection.introspection.get_table_description(cursor, table)}
            assert {f.column for f in fields} <= columns, 'model_hub_reference: missing physical column ' + kind
            constraints[kind] = connection.introspection.get_constraints(cursor, table)
            assert model._meta.pk.column in {col for key in constraints[kind].values() if key['primary_key'] for col in key['columns']}, 'model_hub_reference: physical pk drift ' + kind
def check_fk(kind, name, target, constraints, *, nullable=False):
    field = models[kind]._meta.get_field(name)
    assert field.many_to_one and field.db_constraint and field.null == nullable and field.remote_field.model == models[target], 'model_hub_reference: relation drift ' + name
    assert any(c.get('foreign_key') == (TABLES[target], field.target_field.column) and c['columns'] == [field.column]
               for c in constraints[kind].values()), 'model_hub_reference: physical FK drift ' + name
def check_workspace():
    Workspace = apps.get_model('accounts', 'Workspace')
    assert Workspace.all_objects.filter(
        pk=a['workspace_id'], organization_id=a['organization_id'], deleted=False, is_active=True
    ).exists(), 'model_hub_reference: source workspace mismatch'
"""

MODEL_HUB_ROW_REFERENCE_PREPARE = _MODEL_HUB_REFERENCE_COMMON + """
constraints = {}
check_schema(('Dataset', 'Row'), constraints)
check_fk('Row', 'dataset', 'Dataset', constraints)
assert any(c.get('index') and c['columns'] == ['dataset_id', 'order'] for c in constraints['Row'].values()), 'model_hub_reference: missing row index'
check_workspace()
instances(row_payloads(0, min(10, a['rows'])))
write_chunk(root_dataset())
print(json.dumps(dict(ready=True)))
"""

MODEL_HUB_ROW_REFERENCE_CHUNK = _MODEL_HUB_REFERENCE_COMMON + """
print(json.dumps(dict(skipped=write_chunk(row_payloads(*bounds())))))
"""

MODEL_HUB_ROW_REFERENCE_VERIFY = _MODEL_HUB_REFERENCE_COMMON + """
start, stop = bounds()
with transaction.atomic():
    read_only()
    children = instances(row_payloads(start, stop))
    for kind, objects in children.items():
        matching(kind, objects, values(kind, objects))
    if start == 0:
        for kind, objects in instances(root_dataset()).items():
            matching(kind, objects, values(kind, objects))
        assert queryset('Row').filter(dataset_id=dataset_id).count() == a['rows'], 'model_hub_reference: row count drift'
    rows_qs = queryset('Row').filter(pk__in=[o.pk for o in children['Row']])
    counts = {'deleted' if deleted else 'active': n for deleted, n in rows_qs.values_list('deleted').annotate(total=Count('pk'))}
print(json.dumps(dict(cohorts=counts)))
"""

MODEL_HUB_QUEUEITEM_REFERENCE_PREPARE = _MODEL_HUB_REFERENCE_COMMON + """
constraints = {}
check_schema(('Dataset', 'Row', 'AnnotationQueue', 'QueueItem'), constraints)
check_fk('QueueItem', 'queue', 'AnnotationQueue', constraints)
check_fk('QueueItem', 'dataset_row', 'Row', constraints, nullable=True)
assert any(c.get('index') and c['columns'] == ['queue_id', 'status'] for c in constraints['QueueItem'].values()), 'model_hub_reference: missing queueitem status index'
assert any(c.get('unique') and c['columns'] == ['queue_id', 'dataset_row_id'] for c in constraints['QueueItem'].values()), 'model_hub_reference: missing queueitem unique row index'
assert set(QUEUEITEM_STATUSES) <= {v for v, _ in models['QueueItem']._meta.get_field('status').flatchoices}, 'model_hub_reference: queueitem status drift'
assert 'dataset_row' in {v for v, _ in models['QueueItem']._meta.get_field('source_type').flatchoices}, 'model_hub_reference: queueitem source_type drift'
parents = list({identity('row', 0), identity('row', a['rows'] - 1)})
assert queryset('Row').filter(pk__in=parents).count() == len(parents), 'model_hub_reference: parent rows missing'
check_workspace()
instances(queueitem_payloads(0, min(10, a['rows'])))
write_chunk(root_queue())
print(json.dumps(dict(ready=True)))
"""

MODEL_HUB_QUEUEITEM_REFERENCE_CHUNK = _MODEL_HUB_REFERENCE_COMMON + """
print(json.dumps(dict(skipped=write_chunk(queueitem_payloads(*bounds())))))
"""

MODEL_HUB_QUEUEITEM_REFERENCE_VERIFY = _MODEL_HUB_REFERENCE_COMMON + """
start, stop = bounds()
with transaction.atomic():
    read_only()
    children = instances(queueitem_payloads(start, stop))
    for kind, objects in children.items():
        matching(kind, objects, values(kind, objects))
    if start == 0:
        for kind, objects in instances(root_queue()).items():
            matching(kind, objects, values(kind, objects))
        assert queryset('QueueItem').filter(queue_id=queue_id).count() == a['rows'], 'model_hub_reference: queueitem count drift'
    qs = queryset('QueueItem').filter(pk__in=[o.pk for o in children['QueueItem']])
    counts = {}
    for deleted, status, n in qs.values_list('deleted', 'status').annotate(total=Count('pk')):
        key = 'deleted' if deleted else 'active:' + status
        counts[key] = counts.get(key, 0) + n
print(json.dumps(dict(cohorts=counts)))
"""

MODEL_HUB_SCORE_REFERENCE_PREPARE = _MODEL_HUB_REFERENCE_COMMON + """
constraints = {}
check_schema(('Dataset', 'Row', 'AnnotationsLabels', 'Score'), constraints)
check_fk('Score', 'label', 'AnnotationsLabels', constraints)
check_fk('Score', 'dataset_row', 'Row', constraints, nullable=True)
assert any(c.get('index') and c['columns'] == ['dataset_row_id', 'label_id'] for c in constraints['Score'].values()), 'model_hub_reference: missing score row index'
assert any(c.get('unique') and c['columns'] == ['dataset_row_id', 'label_id'] for c in constraints['Score'].values()), 'model_hub_reference: missing score unique row index'
assert set(SCORE_SOURCES) <= {v for v, _ in models['Score']._meta.get_field('score_source').flatchoices}, 'model_hub_reference: score source drift'
assert 'dataset_row' in {v for v, _ in models['Score']._meta.get_field('source_type').flatchoices}, 'model_hub_reference: score source_type drift'
parents = list({identity('row', 0), identity('row', a['rows'] - 1)})
assert queryset('Row').filter(pk__in=parents).count() == len(parents), 'model_hub_reference: parent rows missing'
check_workspace()
instances(score_payloads(0, min(10, a['rows'])))
write_chunk(root_label())
print(json.dumps(dict(ready=True)))
"""

MODEL_HUB_SCORE_REFERENCE_CHUNK = _MODEL_HUB_REFERENCE_COMMON + """
print(json.dumps(dict(skipped=write_chunk(score_payloads(*bounds())))))
"""

MODEL_HUB_SCORE_REFERENCE_VERIFY = _MODEL_HUB_REFERENCE_COMMON + """
start, stop = bounds()
with transaction.atomic():
    read_only()
    children = instances(score_payloads(start, stop))
    for kind, objects in children.items():
        matching(kind, objects, values(kind, objects))
    if start == 0:
        for kind, objects in instances(root_label()).items():
            matching(kind, objects, values(kind, objects))
        assert queryset('Score').filter(label_id=label_id).count() == a['rows'], 'model_hub_reference: score count drift'
    qs = queryset('Score').filter(pk__in=[o.pk for o in children['Score']])
    counts = {}
    for deleted, score_source, n in qs.values_list('deleted', 'score_source').annotate(total=Count('pk')):
        key = 'deleted' if deleted else 'active:' + score_source
        counts[key] = counts.get(key, 0) + n
print(json.dumps(dict(cohorts=counts)))
"""


MODEL_HUB_CELL_REFERENCE_PREPARE = _MODEL_HUB_REFERENCE_COMMON + """
constraints = {}
check_schema(('Dataset', 'Column', 'Row', 'Cell'), constraints)
check_fk('Column', 'dataset', 'Dataset', constraints, nullable=True)
check_fk('Cell', 'dataset', 'Dataset', constraints, nullable=True)
check_fk('Cell', 'column', 'Column', constraints)
check_fk('Cell', 'row', 'Row', constraints)
assert any(c.get('index') and c['columns'] == ['row_id', 'column_id', 'dataset_id'] for c in constraints['Cell'].values()), 'model_hub_reference: missing cell row/column/dataset index'
assert {'pass', 'error'} <= {v for v, _ in models['Cell']._meta.get_field('status').flatchoices}, 'model_hub_reference: cell status drift'
assert {'api_call', 'conditional', 'evaluation', 'run_prompt', 'extracted_json'} <= {v for v, _ in models['Column']._meta.get_field('source').flatchoices}, 'model_hub_reference: column source drift'
assert {'text', 'json', 'float'} <= {v for v, _ in models['Column']._meta.get_field('data_type').flatchoices}, 'model_hub_reference: column data_type drift'
assert {'Completed', 'PartialCompleted', 'Running', 'Failed'} <= {v for v, _ in models['Column']._meta.get_field('status').flatchoices}, 'model_hub_reference: column status drift'
parents = list({identity('row', 0), identity('row', (a['rows'] - 1) // CELL_COLUMNS_PER_DATASET)})
assert queryset('Row').filter(pk__in=parents).count() == len(parents), 'model_hub_reference: parent rows missing'
check_workspace()
instances(cell_payloads(0, min(10, a['rows'])))
write_chunk(root_columns())
print(json.dumps(dict(ready=True)))
"""

MODEL_HUB_CELL_REFERENCE_CHUNK = _MODEL_HUB_REFERENCE_COMMON + """
print(json.dumps(dict(skipped=write_chunk(cell_payloads(*bounds())))))
"""

MODEL_HUB_CELL_REFERENCE_VERIFY = _MODEL_HUB_REFERENCE_COMMON + """
start, stop = bounds()
with transaction.atomic():
    read_only()
    children = instances(cell_payloads(start, stop))
    for kind, objects in children.items():
        matching(kind, objects, values(kind, objects))
    if start == 0:
        for kind, objects in instances(root_columns()).items():
            matching(kind, objects, values(kind, objects))
        assert queryset('Cell').filter(column_id__in=cell_column_ids).count() == a['rows'], 'model_hub_reference: cell count drift'
    qs = queryset('Cell').filter(pk__in=[o.pk for o in children['Cell']])
    counts = {}
    for status, raw_infos in qs.values_list('status', 'value_infos'):
        if status == 'error':
            key = 'error'
        elif status == 'pass' and isinstance(raw_infos, str):
            try:
                parsed = json.loads(raw_infos)
            except (ValueError, TypeError):
                parsed = None
            key = 'legacy_fail_json_str' if parsed == LEGACY_FAIL_INFO else 'pass'
        elif status == 'pass' and raw_infos == LEGACY_FAIL_INFO:
            key = 'legacy_fail_dict'
        else:
            key = 'pass'
        counts[key] = counts.get(key, 0) + 1
print(json.dumps(dict(cohorts=counts)))
"""
