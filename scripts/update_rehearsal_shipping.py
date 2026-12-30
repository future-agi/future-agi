"""Disposable driver of the unmodified shipping cold-backup/runtime/restore APIs.

This module is producer code, never a customer plugin or a runtime admission
bypass. Image code runs only inside digest-verified product containers. Host
code is Python 3.9+ stdlib. Missing witness operations, registry seed workloads,
or per-migration execution boundaries are qualification failures, not skips.
No external command/report is accepted as an assertion.
"""
from __future__ import annotations

import base64
import copy
from dataclasses import fields, is_dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
from types import SimpleNamespace
import uuid

from deploy.update.contracts import STANDALONE_SERVICES
from scripts.rehearse_update_compatibility import RehearsalError
from scripts.update_rehearsal_trace_reference import TRACE_REFERENCE_MODELS, seed_trace_reference_family
from scripts.update_rehearsal_eval_task_reference import (
    EVAL_TASK_REFERENCE_MODELS, seed_eval_task_reference, verify_eval_task_reference,
)
from scripts.update_rehearsal_usage_reference import (
    USAGE_REFERENCE_MODELS, seed_usage_reference, verify_usage_reference,
)
from scripts.update_rehearsal_inventory import check_shapes, check_written, insert_check, shape_check
from scripts.update_rehearsal_investigation_reference import (
    INVESTIGATION_REFERENCE_MODELS, INVESTIGATION_REFERENCE_SHARED_TABLES, seed_investigation_reference_family,
)
from scripts.update_rehearsal_call_snapshot_reference import (
    CALL_SNAPSHOT_REFERENCE_MODELS, seed_call_snapshot_reference,
)
from scripts.update_rehearsal_test_execution_reference import (
    TEST_EXECUTION_REFERENCE_MODELS, seed_test_execution_reference,
    CALL_EXECUTION_REFERENCE_MODELS, seed_call_execution_reference,
)
from scripts.update_rehearsal_model_hub_reference import (
    MODEL_HUB_CELL_REFERENCE_CHUNK, MODEL_HUB_CELL_REFERENCE_MODELS,
    MODEL_HUB_CELL_REFERENCE_PREPARE, MODEL_HUB_CELL_REFERENCE_VERIFY,
    MODEL_HUB_QUEUEITEM_REFERENCE_CHUNK, MODEL_HUB_QUEUEITEM_REFERENCE_MODELS,
    MODEL_HUB_QUEUEITEM_REFERENCE_PREPARE, MODEL_HUB_QUEUEITEM_REFERENCE_VERIFY,
    MODEL_HUB_REFERENCE_CHUNK_ROWS, MODEL_HUB_ROW_REFERENCE_CHUNK, MODEL_HUB_ROW_REFERENCE_MODELS,
    MODEL_HUB_ROW_REFERENCE_PREPARE, MODEL_HUB_ROW_REFERENCE_VERIFY, MODEL_HUB_SCORE_REFERENCE_CHUNK,
    MODEL_HUB_SCORE_REFERENCE_MODELS, MODEL_HUB_SCORE_REFERENCE_PREPARE, MODEL_HUB_SCORE_REFERENCE_VERIFY,
    model_hub_cell_reference_plan, model_hub_queueitem_reference_plan,
    model_hub_row_reference_plan, model_hub_score_reference_plan,
)

REHEARSAL_CONTRACT = 'standalone-disposable-rehearsal-v1'
# Explicit incompleteness, not an admission flag. Do not flip this constant to
# qualify: the complete Updater transaction, registry workloads and all six
# executable assertion sets must replace the incomplete methods below first.
SHIPPING_TRANSACTION_INTEGRATED = False
PREFIX = 'fagi-upd-e2e-release-'


# An opted-out install sends nothing; the loopback URL keeps any send local anyway.
REHEARSAL_TELEMETRY = {
    'FUTURE_AGI_TELEMETRY_DISABLED': 'true',
    'FUTURE_AGI_TELEMETRY_URL': 'http://127.0.0.1:9',
}


def require_rehearsal_telemetry(model):
    # A retained Compose definition may ignore or override the generated .env.
    environment = model['services']['app'].get('environment') or {}
    if any(environment.get(key) != value for key, value in REHEARSAL_TELEMETRY.items()):
        raise ValueError('retained app must disable telemetry and use the loopback URL')


# Each product witness signs up its own account, before and after the update.
# Once the first owner exists, self-hosted OSS closes sign-up (403
# SIGNUP_CLOSED) unless the operator sets SIGNUP_MODE=open.
REHEARSAL_SIGNUP = {
    'SIGNUP_MODE': 'open',
}


def require_rehearsal_signup_open(model):
    # As for telemetry, a retained Compose definition may drop or override it.
    environment = model['services']['app'].get('environment') or {}
    if any(environment.get(key) != value for key, value in REHEARSAL_SIGNUP.items()):
        raise ValueError('retained app must keep sign-up open for the product witnesses')


def producer():
    # The CLI installs its __main__ module at this canonical name before calling
    # us. Imports from tests/library callers already have that identity.
    from scripts import rehearse_update_compatibility
    return rehearse_update_compatibility


def wire(value):
    from collections.abc import Mapping
    if is_dataclass(value):
        return {f.name: wire(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        return {k: wire(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [wire(v) for v in value]
    if isinstance(value, (datetime, Path)):
        return value.isoformat() if isinstance(value, datetime) else str(value)
    return value


def configuration_preimage(inst):
    from deploy.update.manifest import hash_path
    from deploy.update.settings import CONFIG_FILE
    p = inst.root / CONFIG_FILE
    return dict(config=inst.config(refresh=True), env=dict(inst.env),
        files={str(f): hash_path(f.parent, f.name) for f in inst._ownership_files()},
        environment=dict(inst.environ), updater_config=hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None)


def retain_source_preimages(inst, registration, release, observation):
    """Independently capture the actual preimages while the source is healthy."""
    from deploy.update.standalone_state import _runtime
    from deploy.update.compatibility import topology_profile, plain
    from deploy.update.docker_host import inspect_volume_storage
    p = producer()
    _, identities, _ = _runtime(inst, registration.binding, release, topology_profile('standalone', ()))
    storage = inspect_volume_storage(inst, registration, helper_image_id=identities['app']['image'],
                                     timeout=90, measure_used_bytes=False)
    p.need(storage.status == 'available', 'source storage preimage unavailable')
    result = dict(configuration=configuration_preimage(inst), containers=plain(identities),
        volume_storage={v.role: dict(name=v.name, root_identity=v.root_identity, device=v.device,
            filesystem=v.filesystem, backing_sha256=v.backing_sha256) for v in storage.volumes})
    runtime = observation.runtime_observation
    p.equal(p.manifest_hash(result['configuration']), runtime.config_sha256, 'source changed during preimage capture')
    p.equal(p.manifest_hash(result['containers']), runtime.container_roster_sha256, 'source changed during preimage capture')
    p.equal(storage.storage_sha256, observation.volume_storage_sha256, 'source storage changed during preimage capture')
    return result


# Fixed, checked-in product operations. Arguments are JSON data on stdin. These
# run through the app's own installed libraries, never through a host dependency.
DJANGO_PREFIX = """
import sys, os, json
sys.path.insert(0, '/app/backend')
os.environ.setdefault('DJANGO_SETTINGS_MODULE','tfc.settings.settings')
os.environ['NO_STARTUP_DB_MUTATIONS']='true'
os.environ['FI_SKIP_TRAJECTDB_MIGRATION']='1'
import django
django.setup()
a=json.load(sys.stdin)
"""

# Offline REAL B loader against A's observed applied set. Runs only in an
# isolated, networkless B image helper; never imports image code on the host.
# Historical product logging opens /app/backend/tfc/logs/wsgi.log during
# django.setup(). An offline, read-only loader has no writable product stores:
# disable only logging configuration, not app loading or the migration graph.
OFFLINE_DJANGO_PREFIX = DJANGO_PREFIX.replace('import django\ndjango.setup()',
    'from django.conf import settings\nsettings.LOGGING_CONFIG=None\nimport django\ndjango.setup()')
if OFFLINE_DJANGO_PREFIX.count('settings.LOGGING_CONFIG=None') != 1:
    # Not an assert: -O must not silently reintroduce the read-only log open.
    raise RuntimeError('offline loader logging seam no longer matches DJANGO_PREFIX')
# What the failed offline loader says about itself. The target loader and the
# table-scope probe run in a networkless container and their output is
# untrusted text, so the program ends a failure with one line of closed words:
# the step it was in, the exception's class name and, for one of our own
# asserts, its reason code. The class name is cut to what the host accepts and
# the missing count is capped, so one odd field never costs the step. The host
# keeps only values that match these lists (loader_failure_from). A hook, not
# a try block: the programs stay top-level statements, which tests read. A
# sys.exit with a failure code (settings do this inside django.setup()) skips
# excepthook, so the hook wraps sys.exit too (a non-int code such as 0.0 or a
# message exits 1, so it counts; the hook prints the message itself first and
# exits 1, so the marker is the last line and a message shaped like it cannot
# replace it). A bare raise SystemExit and os._exit print no marker.

LOADER_STEPS = ('setup', 'build_graph', 'applied_subset', 'plan',
                'scope_input', 'scope_operations', 'scope_output')
# Every closed reason PENDING_TABLE_SCOPE asserts with; a test ties this list
# to the program text.
LOADER_REASONS = ('custom_operation_table_scope_unavailable',
                  'opaque_operation_table_scope_unavailable',
                  'unclassified_operation_table_scope_unavailable',
                  'unresolved_model_table_scope_unavailable',
                  'unresolved_table_identity')
LOADER_FAILURE_HOOK = """
import sys as _lf_sys
_loader_step = 'setup'
_loader_missing = None
def _lf_emit(_lf_kind, _lf_value):
    try:
        _lf_name = ''.join(_lf_c for _lf_c in str(getattr(_lf_kind, '__name__', '')) if _lf_c.isascii() and (_lf_c.isalnum() or _lf_c == '_'))[:60]
        if not _lf_name or _lf_name[0].isdigit():
            _lf_name = 'Error'
        _lf_line = 'LOADER_FAILED ' + _loader_step + ' ' + _lf_name
        if _lf_kind is AssertionError and str(_lf_value) in %r:
            _lf_line += ' ' + str(_lf_value)
        if _loader_step == 'applied_subset' and type(_loader_missing) is int:
            _lf_line += ' missing=' + str(max(0, min(_loader_missing, 100000)))
        _lf_sys.stderr.write('\\n' + _lf_line + '\\n')
        _lf_sys.stderr.flush()
    except BaseException:
        pass
_lf_prev = _lf_sys.excepthook
def _lf_hook(_lf_kind, _lf_value, _lf_tb):
    try:
        _lf_prev(_lf_kind, _lf_value, _lf_tb)
    finally:
        _lf_emit(_lf_kind, _lf_value)
_lf_sys.excepthook = _lf_hook
_lf_prev_exit = _lf_sys.exit
def _lf_exit(_lf_code=None):
    # Settings call sys.exit(1) during django.setup(), which skips excepthook.
    if not (_lf_code is None or (isinstance(_lf_code, int) and _lf_code == 0)):
        if not isinstance(_lf_code, int):
            # Python prints a non-int exit code to stderr and exits 1, after this
            # returns. Print it first and exit 1 here, so that a message shaped
            # like the marker cannot come after the real one.
            try:
                _lf_sys.stderr.write(str(_lf_code) + '\\n')
                _lf_sys.stderr.flush()
            except BaseException:
                pass
            _lf_code = 1
        _lf_emit(SystemExit, None)
    _lf_prev_exit(_lf_code)
_lf_sys.exit = _lf_exit
""" % (LOADER_REASONS,)

_LOADER_LINE = re.compile(
    r'LOADER_FAILED (?P<step>[a-z_]{1,32}) (?P<exception>[A-Za-z_][A-Za-z0-9_]{0,59})'
    r'(?: (?P<reason>[a-z_]{1,80}))?(?: missing=(?P<missing>[0-9]{1,7}))?', re.ASCII)


def project_loader_failure(item):
    """Closed values only; anything of another type or outside its list is dropped."""
    from deploy.update.processes import STDERR_CLASSES
    result = {}
    if type(item) is not dict:
        return result
    code = item.get('exit_code')
    if type(code) is int and -255 <= code <= 255:
        result['exit_code'] = code
    if type(item.get('oom_killed')) is bool:
        result['oom_killed'] = item['oom_killed']
    if type(item.get('stderr_class')) is str and item['stderr_class'] in STDERR_CLASSES:
        result['stderr_class'] = item['stderr_class']
    if type(item.get('step')) is str and item['step'] in LOADER_STEPS:
        result['step'] = item['step']
    name = item.get('exception')
    if type(name) is str and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,59}', name, re.ASCII):
        result['exception'] = name
    if type(item.get('reason_code')) is str and item['reason_code'] in LOADER_REASONS:
        result['reason_code'] = item['reason_code']
    missing = item.get('missing')
    if type(missing) is int and 0 <= missing <= 100000:
        result['missing'] = missing
    return result


def loader_failure_from(stderr, *, exit_code, oom_killed, stderr_class=None):
    """The closed fields of a failed loader run; never any of its text.

    The last line that fully matches the marker wins: the program writes it
    after the traceback, so a multi-line exception message cannot beat it, and
    anything the interpreter prints while finishing does not lose it.
    """
    fields = dict(exit_code=exit_code, oom_killed=oom_killed)
    if stderr_class is not None:
        fields['stderr_class'] = stderr_class
    if isinstance(stderr, bytes):
        stderr = stderr.decode('utf-8', errors='replace')
    for line in reversed(str(stderr or '').split('\n')[-200:]):
        match = _LOADER_LINE.fullmatch(line)
        if match is None:
            continue
        found = dict(step=match['step'], exception=match['exception'])
        if match['reason'] is not None:
            found['reason_code'] = match['reason']
        if match['missing'] is not None:
            found['missing'] = int(match['missing'])
        kept = project_loader_failure(found)
        if 'step' not in kept or 'exception' not in kept or len(kept) != len(found):
            continue
        if 'missing' in kept and kept['step'] != 'applied_subset':
            del kept['missing']
        fields.update(kept)
        break
    return project_loader_failure(fields)


TARGET_LOADER_PLAN = LOADER_FAILURE_HOOK + OFFLINE_DJANGO_PREFIX + """
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.executor import MigrationExecutor
from pathlib import Path
import inspect, hashlib
_loader_step = 'build_graph'
loader=MigrationLoader(None,ignore_no_migrations=True)
assert all(not migration.replaces for migration in loader.disk_migrations.values())
_loader_step = 'applied_subset'
loader.applied_migrations={tuple(node):None for node in a['applied']}
_loader_missing=len(set(loader.applied_migrations)-set(loader.graph.nodes))
assert set(loader.applied_migrations) <= set(loader.graph.nodes)
_loader_step = 'plan'
executor=object.__new__(MigrationExecutor)
executor.loader=loader
plan=executor.migration_plan(loader.graph.leaf_nodes())
assert all(not backwards for migration,backwards in plan)
inventory=[dict(app_label=app,name=name,source_sha256=hashlib.sha256(
    Path(inspect.getsourcefile(migration.__class__)).read_bytes()).hexdigest())
    for (app,name),migration in sorted(loader.disk_migrations.items())]
print(json.dumps(dict(planned=sorted([list(node) for node in loader.graph.nodes]),
    inventory=inventory,inventory_sha256=hashlib.sha256(json.dumps(inventory,sort_keys=True,
    separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()).hexdigest(),
    pending=[dict(app_label=migration.app_label,name=migration.name) for migration,backwards in plan])))
"""

S3_OPERATION = """
import sys, os, json, base64, hashlib, boto3
a=json.load(sys.stdin)
s=boto3.client('s3', endpoint_url='http://127.0.0.1:9005',
    aws_access_key_id=os.environ['MINIO_ROOT_USER'], aws_secret_access_key=os.environ['MINIO_ROOT_PASSWORD'],
    region_name='us-east-1')
if a['action']=='create':
    s.create_bucket(Bucket=a['bucket'])
    s.put_object(Bucket=a['bucket'],Key=a['key'],Body=base64.b64decode(a['body'],validate=True))
r=s.get_object(Bucket=a['bucket'],Key=a['key'])['Body'].read(1048577)
assert len(r)<=1048576
print(json.dumps({'identity':a['bucket']+'/'+a['key'],'payload_sha256':hashlib.sha256(r).hexdigest()}))
"""

TEMPORAL_OPERATION = DJANGO_PREFIX + """
import asyncio, hashlib
from tfc.temporal.common.client import get_client
from tfc.temporal.drop_in.workflow import TaskRunnerWorkflow, TaskRunnerInput
async def main():
    c=await get_client()
    if a['action']=='create':
        h=await c.start_workflow(TaskRunnerWorkflow.run,TaskRunnerInput(
            activity_name='dispatch_export_schedules',args=[],kwargs={},queue='tasks_s',time_limit=60,max_retries=0),
            id=a['id'],task_queue='tasks_s')
        await asyncio.wait_for(h.result(),120)
        rid=h.first_execution_run_id
    else:
        rid=a['run_id']
    h=c.get_workflow_handle(a['id'],run_id=rid)
    d=await h.describe()
    assert d.status.name=='COMPLETED'
    history=await h.fetch_history()
    raw=history.to_json().encode()
    assert len(raw)<=4*1024*1024
    print(json.dumps({'identity':a['id']+'/'+d.run_id,'run_id':d.run_id,
                     'payload_sha256':hashlib.sha256(raw).hexdigest()}))
asyncio.run(main())
"""

# One read of TrajectDB with the app's own URL and key, which therefore never appear in an argv. The
# read-only header makes the server refuse writes. A 200 counts only in the exact result shape.
TRAJECTDB_QUERY = """
import sys, os, json, urllib.parse, urllib.request
a=json.load(sys.stdin)
key=os.environ.get('TRAJECTDB_ADMIN_API_KEY') or os.environ['TRAJECTDB_API_KEY']
url=os.environ['TRAJECTDB_URL'].rstrip('/')+'/?'+urllib.parse.urlencode({'param_'+k:v for k,v in a['params'].items()})
request=urllib.request.Request(url,data=(a['sql']+' FORMAT JSONCompact').encode(),headers={
    'Authorization':'Bearer '+key,'Content-Type':'text/plain; charset=utf-8','X-TrajectDB-Read-Only':'1'})
with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request,timeout=30) as response:
    raw=response.read(4*1024*1024+1)
assert len(raw)<=4*1024*1024
d=json.loads(raw)
assert type(d.get('data')) is list and d.get('rows')==len(d['data']) and type(d.get('meta')) is list
names=[c['name'] for c in d['meta']]
assert len(set(names))==len(names) and all(len(row)==len(names) for row in d['data'])
print(json.dumps([dict(zip(names,row)) for row in d['data']]))
"""

REDIS_OPERATION = """
import sys,os,json,redis
a=json.load(sys.stdin)
r=redis.Redis.from_url(os.environ['REDIS_URL'],socket_connect_timeout=5,socket_timeout=5)
assert r.config_get('appendonly').get('appendonly')=='no'
assert r.config_get('save').get('save')==''
if a['action']=='seed':
    assert r.set(a['key'],a['value'],nx=True)
    assert r.get(a['key'])==a['value'].encode()
    result={'seeded':True}
else:
    assert a['action']=='verify_reset'
    result={'absent':r.get(a['key']) is None}
print(json.dumps(result))
"""

SPOOL_OPERATION = """
import sys,json,hashlib,os,stat
from pathlib import Path
a=json.load(sys.stdin)
rows=[]
for root in (Path('/data/collector'),Path('/data/telemetry')):
    if not root.exists(): continue
    for path in sorted(root.rglob('*')):
        info=path.lstat()
        if not stat.S_ISREG(info.st_mode): continue
        if a['paths'] is not None and str(path) not in a['paths']: continue
        assert info.st_size<=4*1024*1024
        fd=os.open(str(path),os.O_RDONLY|os.O_NOFOLLOW)
        with os.fdopen(fd,'rb') as f: raw=f.read(4*1024*1024+1)
        after=path.lstat()
        assert (info.st_ino,info.st_size,info.st_mtime_ns)==(after.st_ino,after.st_size,after.st_mtime_ns)
        # A background spool changing during seeding is not attribution. Only
        # claim files containing this controlled namespace/trace, when supplied.
        if a.get('contains') and not any(value.encode() in raw for value in a['contains']): continue
        rows.append({'identity':str(path),'payload_sha256':hashlib.sha256(raw).hexdigest()})
        assert len(rows)<=4096
print(json.dumps(rows))
"""

# Reference workloads are separate from A4 witnesses. The append-only branch
# below never guesses required FKs, disables constraints, copies another DB, or
# claims an empty/unavailable table reached scale. It clones existing real rows
# only for reviewed append-only logs; relational fixtures have their own path.
APPEND_ONLY_MODELS = frozenset({('prism', 'AgentccRequestLog'), ('prism', 'AgentccShadowResult'),
    ('prism', 'AgentccWebhookEvent')})
REFERENCE_SEED = DJANGO_PREFIX + """
from django.apps import apps
from django.db import transaction
from copy import deepcopy
import uuid
m=apps.get_model(a['app_label'],a['model'])
assert m._meta.db_table==a['table'] and m._meta.managed
query=m.objects
if a.get('sample_request_id') is not None:
    assert m._meta.db_table=='agentcc_request_log'
    query=query.filter(request_id=a['sample_request_id'])
sample=query.order_by(m._meta.pk.name).first()
assert sample is not None, 'reference_seed_operation_unavailable'
count=m.objects.count()
# Never copy unique values/relationships or synthesize semantically invalid
# required fields. A table that needs a different workload needs a reviewed
# seeder, rather than silently removing its constraints or rows.
for field in m._meta.concrete_fields:
    assert not field.unique or field.primary_key
assert not m._meta.unique_together
request_unique = (m._meta.db_table=='agentcc_request_log' and
    all(c.name=='agentcc_req_log_live_request_uniq' and tuple(c.fields)==('organization','request_id')
        for c in m._meta.constraints))
assert not m._meta.constraints or request_unique
while count<a['rows']:
    batch=[]
    for _ in range(min(500,a['rows']-count)):
        obj=deepcopy(sample)
        obj._state.adding=True
        pk=m._meta.pk
        if pk.get_internal_type()=='UUIDField': setattr(obj,pk.attname,uuid.uuid4())
        elif pk.get_internal_type() in ('AutoField','BigAutoField','SmallAutoField'): setattr(obj,pk.attname,None)
        else: raise RuntimeError('reference_seed_operation_unavailable')
        if request_unique and m._meta.constraints:
            obj.request_id='qualification-'+uuid.uuid4().hex
        batch.append(obj)
    with transaction.atomic(): m.objects.bulk_create(batch,batch_size=500)
    count+=len(batch)
print(json.dumps({'seeded_rows':count}))
"""


# Reviewed relational fixtures, NOT append-only clones or product API witnesses.
# All three tables must be final before the first per-table measurement.
ERROR_FEED_REFERENCE_MODELS = {
    ('tracer', 'EvalLogger'): 'tracer_eval_logger',
    ('tracer', 'ErrorClusterTraces'): 'tracer_error_cluster_traces',
    ('tracer', 'TraceErrorGroup'): 'tracer_trace_error_group',
}
ERROR_FEED_REFERENCE_CHUNK_GROUPS = 5000
# Per 100k-group block: groups, memberships, logs, 0119-stale, deleted logs.
ERROR_FEED_REFERENCE_COHORTS = {
    'A': (70000, 70000, 70000, 30000, 30000),
    'B': (2000, 20000, 20000, 10000, 10000),
    'C': (100, 5000, 5000, 1000, 1500),
    'D': (3000, 4000, 4000, 0, 1000),
    'E': (500, 500, 0, 0, 0),
    'F': (500, 500, 500, 0, 500),
    'G': (23400, 0, 0, 0, 0),
    'H': (500, 0, 0, 0, 0),
    'passing': (0, 0, 500, 0, 0),
}


def error_feed_reference_plan(scale):
    """Counts of ADDED fixture rows, independently of preexisting product rows."""
    assert type(scale) is int and scale > 0
    totals = tuple(sum(row[i] for row in ERROR_FEED_REFERENCE_COHORTS.values()) for i in range(5))
    assert totals == (100000, 100000, 100000, 41000, 43000)
    groups, members, logs, stale, deleted = (n * scale for n in totals)
    return dict(counts=dict(tracer_trace_error_group=groups,
        tracer_error_cluster_traces=members, tracer_eval_logger=logs), cohorts={
            'live_eval_groups': 98500 * scale, 'stale_memberships': stale,
            'session_anchors': 3000 * scale, 'provenance_only_memberships': 1000 * scale,
            'deleted_eval_logs': deleted, 'owned_empty_groups': 2400 * scale,
            'unowned_empty_groups': 21000 * scale, 'deleted_memberships': 500 * scale,
            'live_scanner_groups': 1000 * scale, 'deleted_groups': 500 * scale,
            'unclustered_passing_logs': 500 * scale})


# Reviewed field shapes per model, labelled by the first release with each
# shape; the last is dev's (scripts/update_rehearsal_inventory.py). The seed
# writes only the fields every shape shares.
ERROR_FEED_REFERENCE_INVENTORY = check_shapes({
    'TraceErrorGroup': {
        'v1.66.0': (
            'id', 'created_at', 'updated_at', 'deleted', 'deleted_at', 'redirect_to', 'project',
            'source', 'eval_target_type', 'target_type', 'test_execution', 'issue_group',
            'issue_category', 'fix_layer', 'title', 'status', 'eval_config', 'success_trace',
            'cluster_id', 'error_type', 'total_events', 'unique_traces', 'unique_users',
            'first_seen', 'last_seen', 'error_ids', 'combined_impact', 'combined_description',
            'error_count', 'assignee', 'priority', 'severity_assessment_status', 'severity_source',
            'severity_reason', 'external_issue_url', 'external_issue_id', 'rca_synthesis',
            'rca_fix', 'rca_confidence', 'rca_evidence_trace_ids', 'rca_at', 'rca_failures_at_run',
            'rca_trace', 'trace_impact', 'status_origin', 'status_changed_at', 'status_changed_by',
            'status_revision', 'escalation_state', 'escalation_next_evaluation_at',
        ),
    },
    'ErrorClusterTraces': {
        'v1.66.0': (
            'id', 'created_at', 'updated_at', 'deleted', 'deleted_at', 'trace', 'span',
            'trace_session', 'cluster', 'scan_issue', 'finding', 'eval_logger', 'occurred_at',
            'occurrence_time_source',
        ),
    },
    'EvalLogger': {
        'v1.66.0': (
            'id', 'created_at', 'updated_at', 'deleted', 'deleted_at', 'trace', 'observation_span',
            'trace_session', 'target_type', 'eval_type_id', 'output_metadata', 'results_tags',
            'results_explanation', 'eval_tags', 'eval_explanation', 'output_bool', 'output_float',
            'output_str', 'output_str_list', 'eval_id', 'eval_task_id', 'custom_eval_config',
            'error', 'error_message', 'skipped_reason', 'status', 'config_hash', 'attempts',
        ),
        # v1.68.0 adds next_attempt_at and upstream_wait (both nullable).
        'v1.68.0': (
            'id', 'created_at', 'updated_at', 'deleted', 'deleted_at', 'trace', 'observation_span',
            'trace_session', 'target_type', 'eval_type_id', 'output_metadata', 'results_tags',
            'results_explanation', 'eval_tags', 'eval_explanation', 'output_bool', 'output_float',
            'output_str', 'output_str_list', 'eval_id', 'eval_task_id', 'custom_eval_config',
            'error', 'error_message', 'skipped_reason', 'status', 'config_hash', 'attempts',
            'next_attempt_at', 'upstream_wait',
        ),
    },
})

# The fields every row the seed inserts carries (measured from the seed's own
# inserts); every other field of the model must be nullable or defaulted.
ERROR_FEED_REFERENCE_WRITTEN = check_written(ERROR_FEED_REFERENCE_INVENTORY, {
    'TraceErrorGroup': (
        'id', 'deleted', 'deleted_at', 'project', 'source', 'eval_target_type', 'target_type',
        'test_execution', 'issue_group', 'title', 'severity_reason', 'status', 'eval_config', 'cluster_id',
        'error_type', 'total_events', 'unique_traces', 'first_seen', 'last_seen',
        'combined_impact', 'combined_description', 'error_count', 'status_origin',
    ),
    'ErrorClusterTraces': (
        'id', 'deleted', 'deleted_at', 'trace', 'span', 'trace_session', 'cluster',
        'eval_logger',
    ),
    'EvalLogger': (
        'id', 'deleted', 'deleted_at', 'trace', 'observation_span', 'trace_session',
        'target_type', 'output_metadata', 'results_tags', 'results_explanation', 'eval_tags',
        'eval_explanation', 'output_bool', 'output_float', 'output_str_list', 'eval_task_id',
        'custom_eval_config', 'error', 'status', 'config_hash', 'attempts',
    ),
})


_ERROR_FEED_REFERENCE_COMMON = DJANGO_PREFIX + shape_check('error_feed') + (
    '\nINVENTORY = ' + repr(ERROR_FEED_REFERENCE_INVENTORY)
    + '\nWRITTEN = ' + repr(ERROR_FEED_REFERENCE_WRITTEN) + '\n'
    + insert_check('error_feed', ERROR_FEED_REFERENCE_WRITTEN)) + """
import uuid, hashlib
from datetime import datetime, timedelta
from django.apps import apps
from django.db import connection, transaction, models
from django.db.models import Q, Exists, OuterRef
Group=apps.get_model('tracer','TraceErrorGroup')
Member=apps.get_model('tracer','ErrorClusterTraces')
Log=apps.get_model('tracer','EvalLogger')
Project=apps.get_model('tracer','Project')
Config=apps.get_model('tracer','CustomEvalConfig')
Task=apps.get_model('tracer','EvalTask')
Template=apps.get_model('model_hub','EvalTemplate')
NAMESPACE=uuid.uuid5(uuid.NAMESPACE_URL,'futureagi-qualification-reference:'+a['namespace'])
def identity(kind,ordinal,index=0):
    return uuid.uuid5(NAMESPACE,f'{kind}:{ordinal}:{index}')
def project():
    found=list(Project.all_objects.filter(name=a['namespace'],
        organization_id=a['organization_id'],workspace_id=a['workspace_id'],
        trace_type='observe',deleted=False)[:2])
    assert len(found)==1, 'error_feed_reference: exactly one source witness project required'
    return found[0]
def physical_counts():
    counts={}
    with connection.cursor() as cursor:
        for model in (Group,Member,Log):
            cursor.execute('SELECT count(*) FROM '+connection.ops.quote_name(model._meta.db_table))
            counts[model._meta.db_table]=cursor.fetchone()[0]
    return counts
def subsets(context):
    groups=Group.all_objects.filter(project_id=context['project_id'],cluster_id__startswith='QR')
    members=Member.all_objects.filter(cluster_id__in=groups.values('id'))
    logs=Log.all_objects.filter(custom_eval_config_id__in=list(context['configs'].values()),
        custom_eval_config__project_id=context['project_id'])
    return groups,members,logs
def seeded_counts(context):
    return {query.model._meta.db_table:query.count() for query in subsets(context)}
"""

ERROR_FEED_REFERENCE_PREPARE = _ERROR_FEED_REFERENCE_COMMON + """
# Fail closed on source-model drift before inserting any supporting context.
assert connection.vendor=='postgresql', 'error_feed_reference: PostgreSQL required'
expected_tables={Group:'tracer_trace_error_group',Member:'tracer_error_cluster_traces',Log:'tracer_eval_logger'}
for model in (Group,Member,Log):
    assert model._meta.managed and model._meta.db_table==expected_tables[model], 'error_feed_reference: table/managed drift'
    inventory_shape(model,INVENTORY[model.__name__],WRITTEN[model.__name__])
    assert model._meta.pk.get_internal_type()=='UUIDField', 'error_feed_reference: UUID pk required'
    assert not any(f.unique and not f.primary_key for f in model._meta.concrete_fields), 'error_feed_reference: unexpected unique field'
    for name,kind in [('deleted','BooleanField'),('deleted_at','DateTimeField'),('created_at','DateTimeField'),('updated_at','DateTimeField')]:
        assert model._meta.get_field(name).get_internal_type()==kind, 'error_feed_reference: history field drift'
    # CHUNK never writes the later optional fields; inventory_shape refuses any of them without a default.
if 'status_origin' in {f.name for f in Group._meta.concrete_fields}:
    assert 'manual' in {value for value,label in Group._meta.get_field('status_origin').flatchoices}, 'error_feed_reference: status origin drift'
for model,names in [(Log,('trace','observation_span','trace_session')),(Member,('trace','span','trace_session'))]:
    for name in names:
        field=model._meta.get_field(name)
        assert field.many_to_one and field.null and field.db_constraint is False, 'error_feed_reference: logical telemetry FK drift'
        target='ObservationSpan' if name in ('span','observation_span') else ('TraceSession' if name=='trace_session' else 'Trace')
        assert field.remote_field.model==apps.get_model('tracer',target), 'error_feed_reference: telemetry target drift'
        if target=='ObservationSpan':
            assert field.target_field.get_internal_type()=='CharField' and field.target_field.max_length>=32, 'error_feed_reference: span identity drift'
        else:
            assert field.target_field.get_internal_type()=='UUIDField', 'error_feed_reference: telemetry identity drift'
for model,name,target in [(Group,'project',Project),(Group,'eval_config',Config),
        (Member,'cluster',Group),(Member,'eval_logger',Log),(Log,'custom_eval_config',Config)]:
    field=model._meta.get_field(name)
    assert field.many_to_one and field.db_constraint and field.remote_field.model==target, 'error_feed_reference: provenance FK drift'
# Check the payload and supporting factory fields, not merely their names.
def fields(model,specifications):
    known={f.name:f for f in model._meta.get_fields()}
    for kind,names in specifications.items():
        for name in names.split():
            assert name in known and known[name].get_internal_type()==kind, 'error_feed_reference: field type drift '+model.__name__+'.'+name
fields(Log,dict(BooleanField='output_bool error',FloatField='output_float',
    CharField='target_type eval_task_id config_hash status',TextField='eval_explanation',
    JSONField='output_metadata results_tags results_explanation eval_tags output_str_list',IntegerField='attempts'))
fields(Group,dict(CharField='cluster_id source eval_target_type target_type issue_group error_type status combined_impact',
    TextField='title combined_description',IntegerField='error_count total_events unique_traces',DateTimeField='first_seen last_seen'))
fields(Template,dict(UUIDField='id',CharField='name description owner output_type_normalized',
    ForeignKey='organization workspace',JSONField='config',FloatField='pass_threshold'))
fields(Config,dict(UUIDField='id',CharField='name',ForeignKey='project eval_template',JSONField='config mapping filters'))
fields(Task,dict(UUIDField='id',CharField='name row_type run_type status',ForeignKey='project',
    JSONField='filters',FloatField='sampling_rate',IntegerField='spans_limit',ManyToManyField='evals'))
assert Task._meta.get_field('evals').remote_field.model==Config, 'error_feed_reference: task eval relation drift'
assert Config._meta.constraints==[models.UniqueConstraint(fields=['name','project'],
    condition=Q(deleted=False),name='unique_name_project_idx')], 'error_feed_reference: config uniqueness drift'
for model,name,choices in [(Log,'target_type',{'span','trace','session'}),(Log,'status',{'completed'}),
        (Group,'source',{'eval','scanner'}),(Group,'status',{'escalating','acknowledged','resolved'}),
        (Group,'target_type',{'error_feed'}),(Group,'eval_target_type',{'span','trace','session'}),
        (Task,'row_type',{'spans','traces','sessions'}),(Task,'run_type',{'historical'}),(Task,'status',{'completed'})]:
    assert choices <= {value for value,label in model._meta.get_field(name).flatchoices}, 'error_feed_reference: choice drift '+name
for model,names in [(Log,'output_bool output_float'),(Group,'eval_target_type eval_config test_execution'),
        (Group,'deleted_at'),(Member,'deleted_at'),(Log,'deleted_at')]:
    assert all(model._meta.get_field(name).null for name in names.split()), 'error_feed_reference: nullable field drift'
assert Group._meta.get_field('cluster_id').max_length==20, 'error_feed_reference: cluster code drift'
assert Log._meta.get_field('config_hash').max_length>=64, 'error_feed_reference: config hash drift'
expected_constraints={
    Log:[models.CheckConstraint(name='eval_logger_target_type_fks',condition=(
        (Q(target_type__in=['span','trace']) & Q(observation_span__isnull=False) & Q(trace__isnull=False) & Q(trace_session__isnull=True)) |
        (Q(target_type='session') & Q(observation_span__isnull=True) & Q(trace__isnull=True) & Q(trace_session__isnull=False))))],
    Group:[models.UniqueConstraint(fields=['project','cluster_id'],condition=Q(deleted=False),name='unique_project_cluster_if_not_deleted'),
        models.CheckConstraint(name='valid_error_group_target_scope',condition=(
            Q(target_type='error_feed',test_execution__isnull=True) | Q(target_type='simulation',test_execution__isnull=False)))],
    Member:[],
}
for target,field in [('span','observation_span'),('trace','trace'),('session','trace_session')]:
    expected_constraints[Log].append(models.UniqueConstraint(fields=['eval_task_id',field,'custom_eval_config'],
        condition=Q(target_type=target,deleted=False,eval_task_id__isnull=False),name='eval_logger_live_'+target+'_uniq'))
for model,constraints in expected_constraints.items():
    assert {c.name:c.deconstruct() for c in model._meta.constraints}=={c.name:c.deconstruct() for c in constraints}, 'error_feed_reference: constraint drift '+model.__name__
    expected_unique={('cluster','trace','span'),('cluster','trace_session')} if model==Member else set()
    assert {tuple(fields) for fields in model._meta.unique_together}==expected_unique, 'error_feed_reference: unique_together drift'
    with connection.cursor() as cursor:
        columns={column.name for column in connection.introspection.get_table_description(cursor,model._meta.db_table)}
        assert {f.column for f in model._meta.concrete_fields}<=columns, 'error_feed_reference: missing physical column'
        actual=connection.introspection.get_constraints(cursor,model._meta.db_table)
    for constraint in constraints:
        found=actual.get(constraint.name,{})
        if isinstance(constraint,models.CheckConstraint):
            assert found.get('check'), 'error_feed_reference: missing physical check '+constraint.name
        else:
            assert found.get('unique') and found['columns']==[model._meta.get_field(f).column for f in constraint.fields], 'error_feed_reference: missing physical unique '+constraint.name
    for fields in expected_unique:
        columns=[model._meta.get_field(f).column for f in fields]
        assert any(c.get('unique') and c['columns']==columns for c in actual.values()), 'error_feed_reference: missing physical membership unique'

p=project()
# Private templates follow v1.56.1 eval_task_factories, avoiding dependence on
# whichever system templates happen to be installed. No evaluator is executed.
prefix='qualification-reference-'+NAMESPACE.hex[:12]+'-'
def reuse(model,kind,ordinal,defaults):
    obj,created=model.all_objects.get_or_create(id=identity(kind,ordinal),defaults=defaults)
    assert not obj.deleted and all(getattr(obj,key)==value for key,value in defaults.items()), 'error_feed_reference: incompatible existing context '+kind
    return obj,created
with transaction.atomic():
    templates={}
    for output,label in [('pass_fail','Pass/Fail'),('percentage','score')]:
        template,_=reuse(Template,'template',output,dict(name=prefix+output.replace('_','-'),
            description='Synthetic qualification reference; no provider execution.',
            organization_id=p.organization_id,workspace_id=p.workspace_id,owner='user',
            output_type_normalized=output,config={'output':label},pass_threshold=1.0))
        templates[output]=template
    configs={}
    hashes={}
    tasks={}
    for target,row_type,output in [('span','spans','pass_fail'),('trace','traces','percentage'),('session','sessions','pass_fail')]:
        cfg,_=reuse(Config,'config',target,dict(name=prefix+target,project_id=p.id,
            eval_template_id=templates[output].id,config={},mapping={},filters={}))
        configs[target]=str(cfg.id)
        hashes[target]=hashlib.sha256(json.dumps(dict(template=str(cfg.eval_template_id),
            config=cfg.config,mapping=cfg.mapping,filters=cfg.filters,target=target),sort_keys=True).encode()).hexdigest()
        for key in ([target,'session-repeat'] if target=='session' else [target]):
            task,created=reuse(Task,'task',key,dict(name=prefix+key,project_id=p.id,
                filters={},sampling_rate=100.0,spans_limit=100000,row_type=row_type,
                run_type='historical',status='completed'))
            if created: task.evals.add(cfg)
            assert list(task.evals.values_list('id',flat=True))==[cfg.id], 'error_feed_reference: task/config mismatch'
            tasks[key]=str(task.id)
context=dict(project_id=str(p.id),configs=configs,tasks=tasks,config_hashes=hashes,
    historical_at=(p.created_at-timedelta(days=7)).isoformat())
print(json.dumps(dict(context=context,counts=physical_counts(),seeded_counts=seeded_counts(context))))
"""

ERROR_FEED_REFERENCE_CHUNK = _ERROR_FEED_REFERENCE_COMMON + (
    '\nCOHORTS = ' + repr(ERROR_FEED_REFERENCE_COHORTS) + '\n') + """
context=a['context']
start,stop,scale=a['start'],a['stop'],a['scale']
assert type(scale) is int and scale>0 and 0<=start<stop<=100000*scale, 'error_feed_reference: invalid slice'
assert stop-start<=5000, 'error_feed_reference: unbounded slice'
when=datetime.fromisoformat(context['historical_at'])
def code(ordinal):
    digits='0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ'
    value=''
    while ordinal:
        ordinal,remainder=divmod(ordinal,36)
        value=digits[remainder]+value
    result='QR'+(value or '0').zfill(12)
    assert len(result)<=20
    return result
def cohort(ordinal):
    local=ordinal%100000
    for name,counts in COHORTS.items():
        if local<counts[0]: return name,local
        local-=counts[0]
    raise AssertionError('error_feed_reference: ordinal outside cohort plan')
def make_log(ordinal,index,target,deleted=False,passing=False,hot=False):
    # Explicit reviewed qualification choice: synthetic telemetry UUIDs, not
    # product telemetry. These FKs have db_constraint=False and 0119 never joins
    # telemetry tables. Config/task/project provenance is real PostgreSQL data.
    trace=identity('trace',ordinal,index%7 if hot else index)
    span=identity('span',ordinal,index).hex
    session=identity('session',ordinal)
    task='session-repeat' if target=='session' and index else target
    score=1.0 if passing else ((ordinal*17+index*13)%100)/100.0
    return build(Log,id=identity('log',ordinal,index),target_type=target,
        trace_id=None if target=='session' else trace,
        observation_span_id=None if target=='session' else span,
        trace_session_id=session if target=='session' else None,
        custom_eval_config_id=context['configs'][target],eval_task_id=context['tasks'][task],
        config_hash=context['config_hashes'][target],status='completed',error=False,attempts=1,
        output_bool=(passing if target!='trace' else None),output_float=(score if target=='trace' else None),
        eval_explanation=('Reference answer satisfies the expected evidence.' if passing else
            'Reference answer omits required evidence and cannot support the requested conclusion.'),
        output_metadata={'qualification_reference':True,'target':target},
        results_tags=['passing' if passing else 'missing-evidence'],
        results_explanation={'evidence':'synthetic qualification history'},
        eval_tags=['qualification-reference'],output_str_list=[],
        deleted=deleted,deleted_at=when if deleted else None)

group_ids=[identity('group',ordinal) for ordinal in range(start,stop)]
# On post-0117 sources the running escalation sweep rewrites open system-owned
# issues, which would change the measured history after seeding. Manual
# ownership keeps the fixture out of automation, as the investigation fixture does.
group_origin=(dict(status_origin='manual') if 'status_origin' in {f.name for f in Group._meta.concrete_fields} else {})
with transaction.atomic():
    existing=Group.all_objects.filter(id__in=group_ids).count()
    assert existing in (0,len(group_ids)), 'error_feed_reference: partial atomic chunk'
    if Group.all_objects.filter(id=group_ids[-1]).exists():
        assert existing==len(group_ids), 'error_feed_reference: partial chunk sentinel'
        result={'skipped':True}
    else:
        assert existing==0, 'error_feed_reference: missing chunk sentinel'
        groups,logs,members=[],[],[]
        for ordinal in range(start,stop):
            name,local=cohort(ordinal)
            scanner=name in ('E','H')
            target='session' if name=='D' else ('span' if name=='C' or ordinal%2==0 else 'trace')
            count={'A':1,'B':10,'C':50,'D':1 if local<2000 else 2,'E':1,'F':1,'G':0,'H':0}[name]
            owned=(name=='A' and 27000<=local<30000) or (name=='G' and local>=21000)
            correct=name=='A' and 30000<=local<31000
            group_id=identity('group',ordinal)
            eval_name='qualification-reference-'+NAMESPACE.hex[:12]+'-'+('legacy-scanner' if scanner else target)
            score=((ordinal*17)%100)/100.0 if target=='trace' else None
            impact='MEDIUM' if score is None else ('HIGH' if score<0.3 else ('MEDIUM' if score<0.6 else 'LOW'))
            groups.append(build(Group,id=group_id,project_id=context['project_id'],cluster_id=code(ordinal),
                **group_origin,
                source='scanner' if scanner else 'eval',target_type='error_feed',test_execution_id=None,
                eval_target_type=None if scanner else target,eval_config_id=None if scanner else context['configs'][target],
                issue_group=eval_name,error_type=eval_name,
                title='Historical reference issue '+code(ordinal),
                # A TextField with no default: write the '' Django would fill in.
                severity_reason='',
                combined_description='Synthetic qualification history: '+name+' cohort, missing supporting evidence.',
                status=('acknowledged' if ordinal%2==0 else 'resolved') if owned else 'escalating',
                error_count=1 if correct else count+7,total_events=1 if correct else count+11,
                unique_traces=1 if correct else count+3,combined_impact=impact if correct else 'HIGH',
                first_seen=when if correct else when-timedelta(days=1),
                last_seen=when if correct else when+timedelta(hours=1),
                deleted=name=='F',deleted_at=when if name=='F' else None))
            for index in range(count):
                deleted_log=(name=='A' and local<30000) or (name=='B' and index<5) or (
                    name=='C' and (index<10 or index>=45)) or name=='F' or (
                    name=='D' and ((2000<=local<2500 and index==0) or (2500<=local<3000 and index==1)))
                deleted_member=name=='C' and index>=45
                log=None if scanner else make_log(ordinal,index,target,deleted=deleted_log,hot=name=='C')
                if log is not None: logs.append(log)
                # Mirror create_cluster/assign_to_cluster: span NULL even for
                # span evals; repeat sessions retain only result provenance.
                # Scanner controls are explicitly legacy provenance-free rows.
                members.append(build(Member,id=identity('member',ordinal,index),cluster_id=group_id,
                    trace_id=(identity('trace',ordinal,index) if scanner else log.trace_id),span_id=None,
                    trace_session_id=log.trace_session_id if target=='session' and index==0 else None,
                    eval_logger_id=log.id if log is not None else None,
                    deleted=deleted_member,deleted_at=when if deleted_member else None))
            # One unclustered passing log per empty scanner group, in the SAME
            # atomic chunk, so its group sentinel also covers these 500 logs.
            if name=='H': logs.append(make_log(ordinal,0,target,passing=True))
        for model,batch in [(Group,groups),(Log,logs),(Member,members)]:
            if not batch: continue
            model.all_objects.bulk_create(batch,batch_size=1000)
            # auto_now_add ignores constructor dates. Backdate explicitly, with
            # constraints enabled, to give correct singletons matching dates.
            model.all_objects.filter(id__in=[obj.id for obj in batch]).update(created_at=when,updated_at=when)
        result={'skipped':False}
print(json.dumps(result))
"""

ERROR_FEED_REFERENCE_VERIFY = _ERROR_FEED_REFERENCE_COMMON + """
context=a['context']
assert str(project().id)==context['project_id'], 'error_feed_reference: witness project changed'
assert context['configs']=={target:str(identity('config',target)) for target in ('span','trace','session')}, 'error_feed_reference: config namespace changed'
groups,members,logs=subsets(context)
live_eval=groups.filter(source='eval',deleted=False)
# This is EXACTLY 0119's stale predicate, plus the explicit fixture scope.
stale=members.filter(deleted=False,trace_id__isnull=False,eval_logger__deleted=True,
    cluster__source='eval',cluster__deleted=False)
sessions=members.filter(deleted=False,cluster__source='eval',cluster__deleted=False,
    cluster__eval_target_type='session',eval_logger__isnull=False,trace_id__isnull=True,span_id__isnull=True)
# Empty means no membership at all BEFORE 0119 (G), not all-stale A singletons.
empty=live_eval.annotate(has_member=Exists(Member.all_objects.filter(cluster_id=OuterRef('pk')))).filter(has_member=False)
unowned=Q(assignee_id__isnull=True) & (Q(external_issue_url__isnull=True)|Q(external_issue_url='')) & (
    Q(external_issue_id__isnull=True)|Q(external_issue_id='')) & Q(status__in=['escalating','for_review'])
passing=logs.filter(deleted=False).filter(Q(output_bool=True)|Q(output_float=1.0)).annotate(
    has_member=Exists(Member.all_objects.filter(eval_logger_id=OuterRef('pk')))).filter(has_member=False)
cohorts=dict(live_eval_groups=live_eval.count(),stale_memberships=stale.count(),
    session_anchors=sessions.filter(trace_session_id__isnull=False).count(),
    provenance_only_memberships=sessions.filter(trace_session_id__isnull=True).count(),
    deleted_eval_logs=logs.filter(deleted=True).count(),
    owned_empty_groups=empty.exclude(unowned).count(),unowned_empty_groups=empty.filter(unowned).count(),
    deleted_memberships=members.filter(deleted=True).count(),
    live_scanner_groups=groups.filter(deleted=False,source='scanner').count(),deleted_groups=groups.filter(deleted=True).count(),
    unclustered_passing_logs=passing.count())
print(json.dumps(dict(counts=physical_counts(),seeded_counts=seeded_counts(context),cohorts=cohorts)))
"""




def decode_product_output(raw):
    """Read a fixed operation's final JSON value, after product startup logging.

    The manifest decoder deliberately accepts only objects; spool enumeration is
    a list. Wrap the final line so duplicate keys, nonfinite numbers, depth and
    size still use the same strict decoder, rather than relaxing manifest input.
    """
    p = producer()
    raw = raw.encode('utf-8') if isinstance(raw, str) else raw
    p.need(type(raw) is bytes and len(raw) <= p.MAX_EVIDENCE_BYTES, 'product operation output bound')
    lines = raw.splitlines()
    p.need(bool(lines) and bool(lines[-1].strip()), 'missing product operation result')
    return p.decode_document(b'{"value":' + lines[-1] + b'}', p.MAX_EVIDENCE_BYTES)['value']


class ProductShutdownCrash(RehearsalError):
    """Complete output before an interpreter exit crash is still a failure."""

    refusal_code = 'shutdown_crash_after_complete_output'


def _complete_output_before_shutdown_crash(result):
    from deploy.update.compatibility import CompatibilityError

    if result.returncode != 134:
        return False
    stderr = result.stderr
    if isinstance(stderr, str):
        stderr = stderr.encode('utf-8', errors='replace')
    if not stderr or b'Fatal Python error: ' not in stderr or b'Python runtime state: finalizing' not in stderr:
        return False
    try:
        decode_product_output(result.stdout)
    except (RehearsalError, CompatibilityError, UnicodeEncodeError):
        return False
    return True


# A seed program's own assert messages are its '<family>_reference: ...' literals.
_REFERENCE_LITERAL = re.compile(r"""(['"])([a-z][a-z_]*_reference: [^'"\\\n]*)\1""")
_PROGRAM_WORD = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
# Every suffixed reference assert appends one to three dot-separated names
# (a model, model.field or app.model.field).
_MAX_SUFFIX_PARTS = 3
_MAX_SUFFIX_CHARS = 160


def program_assertion(source, message):
    """Rebuild `message` from words of the program `source`, or return None.

    Public diagnostics carry closed values, never process output
    (update_rehearsal_milestone.py). A literal of the program without a
    trailing space must be the whole message. A literal ending in a space
    starts a message that continues after that space, or is the message
    without it. The longest such literal is kept, copied from the program.
    What follows it is kept only when it is one to three dot-separated whole
    words of the program (a model, field or kind name), at most 160
    characters, each copied from the program, so the result only holds text
    the repository already publishes. Applying it to its own result returns it.
    """
    if not isinstance(source, str) or not isinstance(message, str):
        return None
    literals = []
    for match in _REFERENCE_LITERAL.finditer(source):
        literal = match.group(2)
        core = literal.rstrip()
        if message == core or (literal != core and message.startswith(literal)):
            literals.append(literal)
    if not literals:
        return None
    literal = max(literals, key=lambda value: (len(value.rstrip()), len(value)))
    core = literal.rstrip()
    if literal == core or not message.startswith(literal):
        return core
    tail = message[len(literal):]
    parts = tail.split('.')
    words = {word: word for word in _PROGRAM_WORD.findall(source)}
    if (len(tail) <= _MAX_SUFFIX_CHARS and len(parts) <= _MAX_SUFFIX_PARTS
            and all(part in words for part in parts)):
        return literal + '.'.join(words[part] for part in parts)
    return core


def failed_reference_assertion(source, stderr):
    """The failed reference assert of `source`, if stderr's last line is one."""
    if isinstance(stderr, str):
        stderr = stderr.encode('utf-8', errors='replace')
    if not stderr:
        return None
    lines = [line for line in bytes(stderr[-65536:]).decode('utf-8', errors='replace').splitlines() if line.strip()]
    prefix = 'AssertionError: '
    if not lines or not lines[-1].startswith(prefix):
        return None
    return program_assertion(source, lines[-1][len(prefix):])


RELATIONAL_ABSENCE = DJANGO_PREFIX + '''
from django.contrib.auth import get_user_model
from accounts.models import Organization, Workspace
from tracer.models.project import Project
rows={
 'user':get_user_model().objects.filter(email=a['email']).exists(),
 'organization':Organization.objects.filter(id=a['organization']).exists(),
 'workspace':Workspace.objects.filter(id=a['workspace']).exists(),
 'project':Project.no_workspace_objects.filter(name=a['namespace']).exists(),
}
sys.stdout.write(json.dumps(rows) + '\\n')
'''
S3_ABSENCE = S3_OPERATION.split("if a['action']=='create':", 1)[0] + '''
from botocore.exceptions import ClientError
try:
    s.head_object(Bucket=a['bucket'],Key=a['key'])
except ClientError as exc:
    assert exc.response['ResponseMetadata']['HTTPStatusCode']==404
    absent=True
else:
    absent=False
sys.stdout.write(json.dumps({'absent': absent}) + '\\n')
'''
TEMPORAL_ABSENCE = DJANGO_PREFIX + '''
import asyncio
from temporalio.service import RPCError, RPCStatusCode
from tfc.temporal.common.client import get_client
async def main():
    client=await get_client()
    handle=client.get_workflow_handle(a['id'],run_id=a['run_id'])
    try:
        await handle.describe()
    except RPCError as exc:
        assert exc.status==RPCStatusCode.NOT_FOUND
        absent=True
    else:
        absent=False
    sys.stdout.write(json.dumps({'absent': absent}) + '\\n')
asyncio.run(main())
'''


class ProductWitnesses:
    """Own exact API/S3/collector/mirror/workflow identities, not a whole-database dump."""
    def __init__(self, driver):
        self.d = driver
        self.namespaces = {}

    def _http(self, path, *, payload=None, headers=None, port='BACKEND_PORT'):
        from urllib.request import Request, ProxyHandler, build_opener
        p = producer()
        raw = None if payload is None else p.canonical_json(payload)
        url = 'http://127.0.0.1:' + str(self.d.ports[port]) + path
        request = Request(url, data=raw, headers=dict({'Content-Type':'application/json'}, **(headers or {})))
        from urllib.error import HTTPError
        try:
            with build_opener(ProxyHandler({})).open(request, timeout=30) as response:
                result = response.read(p.MAX_EVIDENCE_BYTES + 1)
                p.need(len(result) <= p.MAX_EVIDENCE_BYTES, 'witness API response bound')
                document = p.decode_document(result) if result else {}
                # GeneralMethods.success_response wraps signup/login in `result`;
                # user-info and keys use their own documented response shapes.
                return document['result'] if 'result' in document else document
        except HTTPError as error:
            # These paths are fixed product operations. Keep the HTTP reason,
            # never credentials, request payloads or arbitrary server errors.
            raise p.RehearsalError('product witness HTTP '+str(error.code)+' on '+path) from None

    def create(self, label):
        p = producer()
        p.need(label not in self.namespaces, 'duplicate witness namespace')
        namespace = PREFIX + label + '-' + uuid.uuid4().hex
        self.d._secret_values.add(namespace)
        spool = getattr(self.d, 'spool_witness', None)
        initial_spool = ({r['identity']:r['payload_sha256'] for r in
            self.d.app_python(SPOOL_OPERATION,{'paths':None})} if spool is None else {})
        account = dict(email=namespace+'@example.test',full_name=namespace,company_name=namespace,
                       password=secrets.token_urlsafe(32))
        self.d._secret_values.update((account['email'], account['password']))
        # The supported local OSS API creates the relational user/org/workspace;
        # collector ingestion creates the project through the product path.
        self._http('/accounts/signup/',payload=account)
        tokens = self._http('/accounts/token/',payload=dict(email=account['email'],password=account['password'],remember_me=True))
        self.d._secret_values.update(str(v) for v in tokens.values() if isinstance(v, str))
        headers = {'Authorization':'Bearer '+tokens['access']}
        info = self._http('/accounts/user-info/',headers=headers)
        if info.get('id') is not None:
            self.d._secret_values.add(str(info['id']))
        p.need(info.get('default_workspace_id') and info.get('organization',{}).get('id'), 'relational witness missing')
        headers.update({'X-Organization-Id':str(info['organization']['id']), 'X-Workspace-Id':str(info['default_workspace_id'])})
        keys = self._http('/accounts/keys/',headers=headers)['data']
        self.d._secret_values.update(str(v) for v in keys.values() if isinstance(v, str))
        trace = uuid.uuid4()
        span = secrets.token_hex(8)
        self.d._secret_values.update((str(trace), trace.hex, span))
        start = int(time.time()*1000000)*1000
        attrs = lambda doc:[dict(key=k,value={'stringValue':v}) for k,v in doc.items()]
        payload = dict(resourceSpans=[dict(resource=dict(attributes=attrs({'project_name':namespace,'service.name':namespace,
            'project_type':'observe'})),scopeSpans=[dict(scope={'name':'update-qualification'},spans=[dict(
                traceId=trace.hex,spanId=span,name=namespace,kind=1,startTimeUnixNano=str(start),
                endTimeUnixNano=str(start+50000000),attributes=attrs({'qualification.namespace':namespace}),status={'code':1})])])])
        ingest = dict(headers={'X-Api-Key':keys['api_key'],'X-Secret-Key':keys['secret_key']},port='FI_COLLECTOR_OTLP_HTTP_PORT')
        self._http('/v1/traces',payload=payload,**ingest)
        kept_trace, kept_span = uuid.uuid4(), secrets.token_hex(8)
        if spool is not None:
            from scripts.update_rehearsal_spool import undeliverable_spans
            self.d._secret_values.update((str(kept_trace), kept_trace.hex, kept_span))
            self._http('/v1/traces',payload=undeliverable_spans(namespace,kept_trace.hex,kept_span,start),**ingest)
        dataset = self._create_dataset(headers, namespace)
        obj = dict(action='create',bucket='qualification-'+uuid.uuid4().hex,key=namespace,
                   body=base64.b64encode(secrets.token_bytes(4096)).decode())
        self.d._secret_values.add(obj['bucket'])
        s3 = self.d.app_python(S3_OPERATION,obj)
        p.equal(s3,dict(identity=obj['bucket']+'/'+obj['key'],
                       payload_sha256=p.sha(base64.b64decode(obj['body'],validate=True))),
                'S3 witness differs from seeded payload')
        workflow = self.d.app_python(TEMPORAL_OPERATION,dict(action='create',id=namespace))
        final_spool = (self.d.app_python(SPOOL_OPERATION,{'paths':None,'contains':[namespace,trace.hex,str(trace)]})
                       if spool is None else [])
        produced = [r['identity'] for r in final_spool if initial_spool.get(r['identity'])!=r['payload_sha256']]
        self.namespaces[label] = dict(namespace=namespace,account=account,headers=headers,trace_id=str(trace),
            span_id=span,object=obj,workflow=workflow,spool_paths=produced,dataset_id=dataset)
        if spool is not None:
            project = str(self._span_row(self.namespaces[label])['project_id'])
            spool.capture(label, namespace, str(kept_trace), kept_span, project)
        else:
            for family in ('collector','telemetry'):
                if not any(path.startswith('/data/'+family+'/') for path in produced):
                    self.d.corpus.setdefault('witness_gaps',[]).append({'domain':'shared_files','family':family,
                        'reason':'no_attributable_naturally_produced_spool'})
            if not produced:
                raise p.ManualRelease('witness_operation_unavailable')
        return self.read(label)

    def _create_dataset(self, headers, name):
        """A row of a table the pg-mirror copies, made by the product's own API."""
        created = self._http('/model-hub/develops/create-empty-dataset/',payload={'new_dataset_name':name},headers=headers)
        producer().need(created.get('dataset_name') == name, 'dataset API created another dataset')
        dataset = str(uuid.UUID(created['dataset_id']))
        self.d._secret_values.add(dataset)
        return dataset

    def _mirrored_dataset(self, dataset_id, *, wait):
        """The mirror's copy in TrajectDB. It arrives by logical replication, so a new row is waited for."""
        p = producer()
        sql = ("SELECT id, name, organization_id, workspace_id, deleted FROM pg_model_hub_dataset "
               "WHERE id = {dataset:String}")
        deadline = time.monotonic() + (120 if wait else 0)
        while True:
            rows = self.d.trajectdb(sql, params={'dataset': dataset_id})
            if rows or time.monotonic() >= deadline: break
            time.sleep(.5)
        p.need(len(rows) <= 1, 'ambiguous mirrored witness')
        return rows[0] if rows else None

    def mirror_follows(self, label):
        """A change made NOW in PostgreSQL reaches TrajectDB.

        The mirror's own readiness is not proof: restored beside a checkpoint of another snapshot it
        reports ready and never delivers what lies in between.
        """
        dataset = self._create_dataset(self.namespaces[label]['headers'], PREFIX + 'mirror-' + uuid.uuid4().hex)
        producer().need(self._mirrored_dataset(dataset, wait=True) is not None,
                        'the pg-mirror does not follow PostgreSQL')

    def read(self, label):
        p, n = producer(), self.namespaces[label]
        if label == 'source':
            # Separate ORM-fixture preservation, not a fabricated API witness.
            # This read is used before backup, on B, and after restoring A.
            verify_eval_task_reference(self.d, prefix=DJANGO_PREFIX, producer=p)
            verify_usage_reference(self.d, prefix=DJANGO_PREFIX, producer=p)
        info = self._http('/accounts/user-info/',headers=n['headers'])
        p.equal(info.get('email'),n['account']['email'],'witness API returned another user')
        relational = {
            'user/'+str(info['id']): {k:info.get(k) for k in ('id','email','name')},
            'organization/'+str(info['organization']['id']): info['organization'],
            'workspace/'+str(info['default_workspace_id']): {k:info.get(k) for k in
                ('default_workspace_id','default_workspace_name','default_workspace_display_name')},
        }
        result = [dict(domain='postgres_app',identity=identity,origin='product_api',
                       payload_sha256=p.sha(p.canonical_json(payload))) for identity,payload in relational.items()]
        span = self._span_row(n)
        result.append(dict(domain='trajectdb',identity=n['trace_id']+'/'+n['span_id'],origin='collector_ingestion',payload_sha256=p.sha(p.canonical_json(span))))
        mirrored = self._mirrored_dataset(n['dataset_id'], wait=True)
        p.need(mirrored is not None and mirrored['name'] == n['namespace'], 'mirrored dataset witness not visible')
        result.append(dict(domain='pg_mirror',identity='model_hub_dataset/'+n['dataset_id'],origin='product_api_replicated',payload_sha256=p.sha(p.canonical_json(mirrored))))
        obj = self.d.app_python(S3_OPERATION,dict(n['object'],action='read'))
        result.append(dict(domain='object_store',origin='bundled_s3_api',**obj))
        workflow = self.d.app_python(TEMPORAL_OPERATION,dict(action='read',id=n['namespace'],run_id=n['workflow']['run_id']))
        result.append(dict(domain='temporal',origin='completed_product_workflow',**{k:workflow[k] for k in ('identity','payload_sha256')}))
        witness = getattr(self.d, 'spool_witness', None)
        if witness is not None:
            result.append(witness.read(label))
        else:
            spool=self.d.app_python(SPOOL_OPERATION,{'paths':n['spool_paths']})
            p.equal(sorted(r['identity'] for r in spool),sorted(n['spool_paths']),'product spool disappeared')
            result.extend(dict(domain='shared_files',origin='product_spool',**r) for r in spool)
        return sorted(result,key=lambda r:(r['domain'],r['identity']))

    def _span_row(self, namespace):
        p = producer()
        sql = ("SELECT id, trace_id, name, project_id, service_name, start_ns, end_ns, status, "
               "JSONExtractString(attributes, 'qualification.namespace') AS namespace FROM spans "
               "WHERE trace_id = {trace:String} AND id = {span:String}")
        deadline = time.monotonic()+120
        while True:
            rows = self.d.trajectdb(sql,params={'trace':namespace['trace_id'],'span':namespace['span_id']})
            if rows: break
            p.need(time.monotonic()<deadline, 'collector witness not visible')
            time.sleep(.5)
        p.need(len(rows)==1, 'ambiguous collector witness')
        p.need(rows[0]['namespace']==namespace['namespace'], 'collector witness lost its attributes')
        return rows[0]

    def assert_absent(self, label):
        p, n = producer(), self.namespaces[label]
        survivors, failed_probes = [], []
        self.d._diagnostic_data['witness_absence'] = dict(
            survivors=survivors, failed_probes=failed_probes
        )

        def relational():
            present = self.d.app_python(
                RELATIONAL_ABSENCE,
                dict(
                    email=n['account']['email'],
                    organization=n['headers']['X-Organization-Id'],
                    workspace=n['headers']['X-Workspace-Id'],
                    namespace=n['namespace'],
                ),
            )
            relations = ('user', 'organization', 'workspace', 'project')
            p.need(
                isinstance(present, dict) and set(present) == set(relations)
                and all(value in (True, False) for value in present.values()),
                'invalid relational witness observation',
            )
            survivors.extend(kind for kind in relations if present[kind])

        def collector():
            rows = self.d.trajectdb(
                'SELECT id FROM spans WHERE trace_id={trace:String} AND id={span:String}',
                params={'trace': n['trace_id'], 'span': n['span_id']},
            )
            p.need(isinstance(rows, list), 'invalid collector witness observation')
            if rows:
                survivors.append('collector span')

        def mirror():
            if self._mirrored_dataset(n['dataset_id'], wait=False) is not None:
                survivors.append('mirrored dataset')

        def record_absence(kind, result):
            if result == {'absent': False}:
                survivors.append(kind)
            else:
                p.equal(result, {'absent': True}, 'invalid absence observation')

        def object_store():
            record_absence('stored object', self.d.app_python(S3_ABSENCE, n['object']))

        def temporal():
            workflow = dict(id=n['namespace'], run_id=n['workflow']['run_id'])
            result = self.d.app_python(TEMPORAL_ABSENCE, workflow)
            record_absence('Temporal workflow', result)

        def shared_files():
            spool = getattr(self.d, 'spool_witness', None)
            detail = 'target-only shared-file absence was not observed'
            p.need(spool is not None, detail)
            absent = spool.assert_absent(label)
            if absent is False:
                survivors.append('dead-letter record')
            else:
                p.need(absent is True, detail)

        first_error = None
        for store, probe in (
            ('postgres_app', relational), ('trajectdb', collector), ('pg_mirror', mirror),
            ('object_store', object_store), ('temporal', temporal),
            ('shared_files', shared_files),
        ):
            if time.monotonic() >= self.d.deadline:
                if first_error is None:
                    raise p.ManualRelease('suite_timed_out')
                break
            try:
                probe()
            except Exception as exc:  # noqa: BLE001 - retain the first probe failure
                failed_probes.append(store)
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error
        p.need(
            not survivors,
            'target-only witnesses present after restore: ' + ', '.join(survivors),
        )
        return True


def copy_retained_files(source, destination, execution):
    """Copy data, not a checkout or an executable; recheck the expected hashes."""
    from deploy.update.manifest import hash_path
    p = producer()
    p.need(source.is_dir() and not source.is_symlink(), 'retained deployment unavailable')
    for name,digest in execution['files'].items():
        relative = Path(name)
        p.need(not relative.is_absolute() and '..' not in relative.parts and name != '.env', 'invalid retained deployment path')
        path = source / relative
        p.need(not any(parent.is_symlink() for parent in (path,*path.parents)), 'symlink in retained deployment')
        p.equal(hash_path(source,name),digest,'retained deployment hash differs')
        target = destination / relative
        target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        if path.is_dir():
            for current,dirs,files in os.walk(path,followlinks=False):
                p.need(not any((Path(current)/entry).is_symlink() for entry in dirs+files),'retained deployment symlink')
            shutil.copytree(path,target,dirs_exist_ok=True)
        else:
            shutil.copyfile(path,target)
    for name,digest in execution['files'].items():
        p.equal(hash_path(destination,name),digest,'copied deployment hash differs')


def locked_dependency_ref(service, reference, locks):
    """The name@digest a retained lock fixes for this Compose service, else None.

    Only a lock row for this service, with the same canonical repository and
    tag as the Compose reference, applies. Any other row is not applied here,
    so the caller's lock comparison still refuses it.
    """
    from deploy.update.manifest import parse_image_ref
    wanted = parse_image_ref(reference)
    if wanted.digest is not None or wanted.tag is None:
        return None
    rows = []
    for row in locks or ():
        if not isinstance(row, dict) or row.get('service') != service:
            continue
        image = parse_image_ref(row['image'])
        if (image.name, image.tag, image.digest) == (wanted.name, wanted.tag, None):
            rows.append(row)
    if len(rows) != 1:
        return None
    return str(parse_image_ref(wanted.name+'@'+rows[0]['digest']))


def pull_compose_image(docker, platform, service, reference, locks=()):
    """Pull one Compose service image; a locked dependency is pulled by digest.

    Retained Compose files name dependencies by tag (postgres:16). The tag can
    be pushed again upstream after a release locked the digest it qualified,
    and pulling the tag would then boot another image. A locked dependency is
    fetched as name@digest and tagged locally as the Compose reference, so
    `up --pull never` boots the locked image. Callers still compare the
    daemon's RepoDigests with the lock. Returns the pinned reference or None.
    """
    pinned = locked_dependency_ref(service, reference, locks)
    if pinned is None:
        docker('pull','--platform',platform,reference)
        return None
    docker('pull','--platform',platform,pinned)
    docker('image','tag',pinned,reference)
    return pinned


ACCOUNT_EVENTS = (
    "login_config_save_failed",
    "login_deactivated_user",
    "login_infrastructure_unavailable",
    "login_new_org_flag_failed",
    "login_unexpected_error",
    "signup_auto_login",
    "signup_blocked_update_attempt",
    "signup_rejected_personal_email",
    "signup_request",
    "signup_validation_failed",
)


def artifact_log_summary(*streams):
    """Count known events and omitted lines without retaining any log payload."""
    counts = {}
    dropped = 0
    for stream in streams:
        if isinstance(stream, bytes):
            stream = stream.decode("utf-8", "replace")
        for line in stream.splitlines():
            record = re.sub(r"^\d{4}-\d\d-\d\dT\S+ ", "", line).strip()
            if record.startswith("{"):
                try:
                    event = json.loads(record).get("event")
                except (ValueError, RecursionError):
                    event = None
            else:
                # The console renderer prefixes the event with a timestamp and level.
                console = re.sub(r"\x1b\[[0-9;]*m", "", record)
                message = re.sub(
                    r"^(?:\d{4}-\d\d-\d\dT\S+ )?"
                    r"\[(?:debug|info|warning|error|critical) *\] +",
                    "",
                    console,
                )
                event = message.partition(" ")[0]
            if event in ACCOUNT_EVENTS:
                counts[event] = counts.get(event, 0) + 1
            else:
                dropped += 1
    return {"events": counts, "dropped_lines": dropped}


def redacted_tail(value, secret_values=(), *, limit=8192):
    """Keep identity-bearing account events as labels, without their payloads."""
    text = value.decode('utf-8', 'replace') if isinstance(value, bytes) else str(value)
    identity_field = re.compile(
        r'\b(?:user_id|email|full_name|company_name|trace_id|span_id)'
        r'''["']?[ \t]*[:=]''',
        re.I,
    )

    def project(line):
        for event in ACCOUNT_EVENTS:
            if event in line:
                return event
        return 'identity_event' if identity_field.search(line) else line

    text = '\n'.join(project(line) for line in text.split('\n'))
    secrets = {str(value) for value in secret_values if len(str(value)) >= 6}
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, '[REDACTED]')
    text = re.sub(r'(?i)(bearer\s+)[A-Za-z0-9_.~+/=-]+', r'\1[REDACTED]', text)
    text = re.sub(
        r'(?i)((?:password|secret|token|api[_-]?key)["\s:=]+)[^\s,;]+',
        r'\1[REDACTED]',
        text,
    )
    text = re.sub(r'(?i)(https?://)[^/\s:@]+:[^/\s@]+@', r'\1[REDACTED]@', text)
    return ''.join(c for c in text if c in '\n\r\t' or ord(c) >= 32)[-limit:]


class ShippingRehearsal:
    """One owned stack. Mutation methods delegate to the actual shipping APIs."""
    def __init__(self,workspace,row,target,*,docker_context,resource_prefix,budgets,deadline,registry):
        p = producer()
        p.need(resource_prefix==PREFIX,'release resource prefix required')
        p._validate_context(docker_context,workspace)
        self.row,self.target,self.context,self.budgets,self.deadline,self.registry = row,target,docker_context,budgets,deadline,registry
        self.project = PREFIX+uuid.uuid4().hex[:12]
        self.directory = Path(workspace)/self.project
        self.root = self.directory/'installation'
        self.cleanup_verified = False
        self._secret_values = set()
        self._diagnostic_data = dict(schema_version=1, qualification_evidence=False,
            first_boot_budget_seconds=budgets.startup_seconds, phase_timings=[],
            resources=[], product_logs={}, product_operations=[], collection_errors=[])
        self.corpus,self.executed,self.tables = {},{},[]
        self.owned_containers,self.owned_volumes,self.owned_networks = {},{},{}
        self.dependencies = tuple(row.dependencies)
        from deploy.update.standalone_restore import StandaloneRestore
        # Calling shipping primitives is not a complete Updater transaction.
        # Do not attest merely by importing the class (the old protocol accepted
        # that assertion without establishing an engine invocation).
        self.shipping_executor_class,self.shipping_restore_class = None,StandaloneRestore

    def _redact(self, value, limit=8192):
        return redacted_tail(value, getattr(self, '_secret_values', ()), limit=limit)

    def _phase(self, name, operation, *args, **kwargs):
        started = time.monotonic()
        entry = dict(phase=name, outcome='failed')
        self._diagnostic_data['active_phase'] = name
        try:
            result = operation(*args, **kwargs)
            entry['outcome'] = 'passed'
            return result
        except BaseException as exc:
            entry['refusal'] = producer().failure_diagnostics(exc)['refusal_code']
            raise
        finally:
            entry['duration_seconds'] = time.monotonic() - started
            self._diagnostic_data['phase_timings'].append(entry)

    def _collect_diagnostics(self):
        """Bounded read-only exact-project snapshots, before disposable cleanup.

        This uses an independent READ supervisor. It cannot reset or extend the
        mutation supervisor, consume its protected restore reserve, or bless an
        ambiguous child. Samples/logs are for CI diagnosis, never proof metrics.
        """
        if not hasattr(self, 'installation'):
            return
        from deploy.update.docker_host import bounded_installation
        inst = bounded_installation(self.installation, 15)
        # One `docker inspect` covers all three containers, and a failing
        # healthcheck's log alone can approach 20 KB; 64 KB refused every sample
        # taken while the target migrated. Stored logs stay bounded below.
        inst.runner.max_output = 1024 * 1024
        sample = dict(monotonic=time.monotonic(), containers={})
        try:
            rows = inst.containers()
            ids = []
            for item in rows[:len(STANDALONE_SERVICES)]:
                record = json.loads(inst.docker_run('inspect', item['id']).stdout)[0]
                if record['Config']['Labels'].get('com.docker.compose.project') != self.project:
                    raise RuntimeError('foreign diagnostic container')
                service = record['Config']['Labels'].get('com.docker.compose.service')
                if service not in STANDALONE_SERVICES:
                    raise RuntimeError('foreign diagnostic service')
                ids.append(record['Id'])
                state = record['State']
                sample['containers'][service] = dict(status=state.get('Status'),
                    health=state.get('Health', {}).get('Status'), oom_killed=state.get('OOMKilled'),
                    exit_code=state.get('ExitCode'), restart_count=record['RestartCount'])
                logs = inst.docker_run(
                    "logs",
                    "--timestamps",
                    "--tail",
                    "60",
                    record["Id"],
                    check=False,
                )
                self._diagnostic_data["product_logs"][service] = {
                    "stdout": artifact_log_summary(logs.stdout),
                    "stderr": artifact_log_summary(logs.stderr),
                }
                if logs.returncode:
                    # The status file is a separate read: a failed log read
                    # leaves bootstrap and migration diagnostics available.
                    self._diagnostic_data["collection_errors"].append(
                        {"kind": "log_read_failed"}
                    )
                if service == 'app' and state.get('Running'):
                    result = inst.docker_run('exec', record['Id'], 'cat', '/run/futureagi/status.json', check=False)
                    if result.returncode == 0:
                        status = producer().decode_document(result.stdout.encode(), 16384)
                        sample['bootstrap'] = {k: v for k, v in status.items()
                            if k in ('phase', 'migration', 'current_migration') and isinstance(v, str)
                            and re.fullmatch(r'[A-Za-z0-9_.-]{0,257}', v)}
            if ids:
                stats = inst.docker_run('stats', '--no-stream', '--format', '{{json .}}', *ids)
                sample['stats'] = [{k: str(v)[:80] for k, v in json.loads(line).items()
                    if k in ('ID', 'CPUPerc', 'MemUsage', 'MemPerc', 'BlockIO', 'NetIO', 'PIDs')}
                    for line in stats.stdout.splitlines() if line.strip()]
        except Exception as exc:
            kind = getattr(exc, 'code', None)
            self._diagnostic_data['collection_errors'].append(dict(exception_type=type(exc).__name__,
                refusal=producer().failure_diagnostics(exc)['refusal_code'],
                # ObservationFailure's closed vocabulary (timeout, output_limit, ...).
                kind=kind if isinstance(kind, str) and re.fullmatch(r'[a-z_]{1,40}', kind) else None))
        del self._diagnostic_data["collection_errors"][:-16]
        self._diagnostic_data['resources'].append(sample)
        self._diagnostic_data['resources'] = self._diagnostic_data['resources'][-128:]

    def diagnostics(self):
        result = copy.deepcopy(self._diagnostic_data)
        result['cleanup_verified'] = self.cleanup_verified
        # Check membership again where it is published: the program that ran
        # must produce this exact assertion, or the key is dropped.
        sources = getattr(self, '_operation_sources', {})
        for entry in result.get('product_operations', []):
            if 'assertion' in entry:
                source = sources.get(entry.get('script_sha256'))
                value = entry['assertion']
                if not isinstance(value, str) or program_assertion(source, value) != value:
                    del entry['assertion']
        return result

    def _docker(self,*args,check=True):
        from deploy.update.compatibility import decode_document
        result=self.installation.docker_run(*args,check=check)
        return result.stdout

    def _json(self,*args):
        return json.loads(self._docker(*args))

    def __enter__(self):
        p = producer()
        self.directory.mkdir(mode=0o700,parents=True)
        self.root.mkdir(mode=0o700)
        try:
            self._phase('provision_and_first_boot', self._prepare)
            return self
        except BaseException:
            self.__exit__(*sys.exc_info())
            raise

    def _prepare(self):
        p=producer()
        from deploy.update.install import Installation,resolve_compose_command
        from deploy.update.processes import ProcessSupervisor
        from deploy.update.contracts import AutomationPolicy,InstallationBinding
        from deploy.update.envfile import read_env
        from deploy.update.standalone_backup import CONFIG_FILES,create_destination
        source=getattr(self.row,'deployment_directory',None)
        if source is None:
            self.row=p.retained_deployment(self.row,self.directory/'retained-deployment')
            source=self.row.deployment_directory
        copy_retained_files(Path(source),self.root,self.row.execution_deployment)
        # Deliberately do not copy source .env, user state or provider credentials.
        values={}
        self.ports={}
        sockets=[]
        try:
            for key in ('FRONTEND_PORT','BACKEND_PORT','FI_COLLECTOR_OTLP_PORT','FI_COLLECTOR_OTLP_HTTP_PORT','AGENTCC_GATEWAY_PORT','MINIO_API_PORT'):
                sock=socket.socket(); sock.bind(('127.0.0.1',0)); sockets.append(sock)
                self.ports[key]=sock.getsockname()[1]
        finally:
            for sock in sockets: sock.close()
        values.update(self.ports,COMPOSE_PROJECT_NAME=self.project,COMPOSE_PROFILES='',GOOGLE_APPLICATION_CREDENTIALS='/dev/null',
            FUTURE_AGI_VERSION=self.row.release.manifest['version'], **REHEARSAL_TELEMETRY, **REHEARSAL_SIGNUP)
        values['INTEGRATION_ENCRYPTION_KEY']=base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
        for key in ('SECRET_KEY','REDIS_PASSWORD','PG_PASSWORD','TRAJECTDB_API_KEY','TRAJECTDB_OIDC_HS256_SECRET','MINIO_ROOT_PASSWORD','AGENTCC_INTERNAL_API_KEY','AGENTCC_ADMIN_TOKEN'):
            values[key]=secrets.token_hex(32)
        self._secret_values.update(str(values[k]) for k in values if any(part in k for part in ('KEY', 'PASSWORD', 'TOKEN', 'SECRET')))
        path=self.root/'.env'
        path.write_text(''.join(str(k)+'='+str(v)+'\n' for k,v in values.items()))
        path.chmod(0o600)
        self.policy=AutomationPolicy(probe_timeout_seconds=90,wait_timeout_seconds=self.budgets.startup_seconds,
            recovery_startup_timeout_seconds=self.budgets.startup_seconds,stability_period_seconds=self.budgets.stability_seconds,
            qualification_policy='standalone-cold-restore-v1',migration_timeout_seconds=self.budgets.startup_seconds,
            migration_stall_timeout_seconds=300)
        env={k:os.environ[k] for k in ('PATH','HOME','TMPDIR') if k in os.environ}
        env['DOCKER_CONTEXT']=self.context
        self.runner=ProcessSupervisor(self.policy,docker_context=self.context,environment=env)
        self.runner.deadline=self.deadline
        self.installation=Installation(self.root,environ=env,runner=self.runner,
            docker=[shutil.which('docker') or 'docker','--context',self.context],compose=resolve_compose_command())
        for kind,args in (('container',('ps','-aq','--no-trunc')),('volume',('volume','ls','-q')),('network',('network','ls','-q'))):
            p.need(not self._docker(*args,'--filter','label=com.docker.compose.project='+self.project).strip(),'pre-existing rehearsal resource')
        daemon_info=self._json('info','--format','{{json .}}')
        arch={'aarch64':'arm64','x86_64':'amd64'}.get(daemon_info['Architecture'],daemon_info['Architecture'])
        p.equal(daemon_info['OSType']+'/'+arch,self.row.platform,'native product rehearsal required')
        model=self.installation.config(refresh=True)
        p.need(set(model['services'])==set(STANDALONE_SERVICES) and set(model['volumes'])==set(p.VOLUME_ROLES),'unsupported rehearsal model')
        require_rehearsal_telemetry(model)
        require_rehearsal_signup_open(model)
        for service in model['services'].values():
            p.need(not service.get('build') and service.get('restart','no') in ('no','unless-stopped') and not service.get('privileged'),'unsupported rehearsal model')
            for mount in service.get('volumes',[]):
                if mount['type']=='bind' and sys.platform=='darwin':
                    # The shipped /dev/null bind is intentionally NOT rewritten.
                    p.need(Path(mount['source']).is_relative_to(Path('/Users/nikhilpareek')),'home-only Docker bind required')
        from deploy.update.manifest import parse_image_ref
        dependencies=[]
        for name,service in model['services'].items():
            pull_compose_image(self.installation.docker_run,self.row.platform,name,service['image'],
                               () if name=='app' else self.dependencies)
            inspection=self._json('image','inspect',service['image'])[0]
            p.equal(inspection['Os']+'/'+inspection['Architecture'],self.row.platform,'non-native image')
            if name=='app':
                expected=self.row.release.manifest['components']['standalone']
                p.need(any(parse_image_ref(ref).repository==parse_image_ref(expected['image']).repository and
                    parse_image_ref(ref).digest==expected['digest'] for ref in inspection.get('RepoDigests',[])),
                    'source image tag differs from explicit pin')
            if name!='app':
                # Signed proofs require canonical tagged refs; Compose keeps short Hub names.
                image=parse_image_ref(service['image'])
                digests={parse_image_ref(ref).digest for ref in inspection.get('RepoDigests',[])
                         if parse_image_ref(ref).name==image.name}
                p.need(len(digests)==1,'dependency digest ambiguous')
                dependencies.append(dict(service=name,image=str(image),digest=digests.pop()))
        if self.dependencies:
            p.equal(sorted(dependencies,key=lambda r:r['service']),
                    sorted((dict(r,image=str(parse_image_ref(r['image']))) for r in self.dependencies),
                           key=lambda r:r['service']), 'retained dependency lock differs')
        self.dependencies=tuple(sorted(dependencies,key=lambda r:r['service']))
        target=self.target['components']['standalone']
        pin=target['image']+'@'+target['digest']
        self.installation.docker_run('pull','--platform',self.row.platform,pin)
        pinned=self._json('image','inspect',pin)[0]
        p.equal(pinned['Architecture'],self.row.platform.split('/')[1],'non-native target image')
        self.installation.docker_run('pull','--platform',self.row.platform,target['image'])
        p.equal(self._json('image','inspect',target['image'])[0]['Id'],pinned['Id'],'target tag differs from explicit pin')
        self._phase('source_compose_up', self.installation.compose_run, 'up','-d','--no-build','--pull','never')
        self._phase('source_first_boot', self._wait_healthy)
        self._remember_resources()
        daemon=self._docker('info','--format','{{.ID}}').strip()
        identity=self.installation.identity()
        binding=InstallationBinding(uuid.uuid4().hex,p.sha(p.canonical_json(identity)),p.sha(p.canonical_json(identity)),
            self.root,self.root/'.env',self.root/'.env','standalone',False,self.project,(self.root/'docker-compose.yml',),(),self.context,daemon,os.geteuid())
        self.registration=SimpleNamespace(binding=binding)
        self.destination=self.directory/'backups'; create_destination(self.destination)
        self.proofs=self.directory/'proofs'; create_destination(self.proofs)
        from deploy.update.standalone_state import StandaloneStateObserver
        self.observer=StandaloneStateObserver(self.registration,timeout=180,stability_period_seconds=self.budgets.stability_seconds)
        self.witnesses=ProductWitnesses(self)

    def _remember_resources(self):
        p=producer()
        for row in self.installation.containers():
            raw=self._json('inspect',row['id'])[0]
            p.need(raw['Config']['Labels']['com.docker.compose.project']==self.project,'foreign rehearsal container')
            self.owned_containers[raw['Id']]=raw['Created']
        for kind,destination in (('volume',self.owned_volumes),('network',self.owned_networks)):
            names=self._docker(kind,'ls','-q','--filter','label=com.docker.compose.project='+self.project).split()
            for name in names:
                raw=self._json(kind,'inspect',name)[0]
                p.need(raw['Name'].startswith(self.project+'_') and raw['Labels']['com.docker.compose.project']==self.project,'foreign rehearsal storage')
                destination[name]=raw.get('CreatedAt') or raw.get('Created')

    def _wait_healthy(self):
        p=producer(); deadline=min(self.deadline,time.monotonic()+self.budgets.startup_seconds)
        next_sample = 0
        try:
            while time.monotonic()<deadline:
                rows=self.installation.containers()
                if len(rows)==3:
                    records=[self._json('inspect',r['id'])[0] for r in rows]
                    if all(r['State']['Running'] and r['State'].get('Health',{}).get('Status')=='healthy' for r in records): return
                    p.need(not any(r['State'].get('OOMKilled') or r['RestartCount'] for r in records),'source boot failed')
                if time.monotonic() >= next_sample:
                    self._collect_diagnostics()
                    next_sample = time.monotonic() + 30
                time.sleep(min(2, max(0, deadline-time.monotonic())))
            raise p.ManualRelease('suite_timed_out')
        finally:
            self._collect_diagnostics()

    def _record_product_failure(self, operation, result, *, script_sha256=None, source=None):
        from deploy.update.processes import stderr_class

        entry = dict(
            operation=operation,
            exit_code=result.returncode,
            stderr_class=stderr_class(result.stderr),
        )
        if script_sha256 is not None:
            entry['script_sha256'] = script_sha256
            # Words of the program that ran, never output (program_assertion).
            assertion = failed_reference_assertion(source, result.stderr)
            if assertion is not None:
                entry['assertion'] = assertion
                sources = getattr(self, '_operation_sources', {})
                self._operation_sources = {**sources, script_sha256: source}
        operations = self._diagnostic_data['product_operations']
        self._diagnostic_data['product_operations'] = [*operations[-7:], entry]
        kept = {row.get('script_sha256') for row in self._diagnostic_data['product_operations']}
        self._operation_sources = {sha: text for sha, text in getattr(self, '_operation_sources', {}).items()
                                   if sha in kept}

    def app_python(self,source,argument):
        p=producer()
        app=next(r['id'] for r in self.installation.containers() if r['service']=='app')
        # Attach Python's command like the shipping helpers: a standalone -c
        # is a Docker routing flag to the supervisor. JSON stays on stdin.
        result=self.runner([*self.installation.docker,'exec','-i',app,'python','-I','-B','-c'+source],
            input=p.canonical_json(argument),cwd=str(self.root),env=self.installation.subprocess_env(),
            capture_output=True,timeout=180)
        if result.returncode != 0:
            operation = {
                RELATIONAL_ABSENCE: 'relational_absence',
                S3_ABSENCE: 'object_store_absence',
                TEMPORAL_ABSENCE: 'temporal_absence',
                TRAJECTDB_QUERY: 'trajectdb_read',
            }.get(source, 'app_python')
            self._record_product_failure(
                operation, result, script_sha256=p.sha(source.encode()), source=source
            )
            self._collect_diagnostics()
            if _complete_output_before_shutdown_crash(result):
                raise ProductShutdownCrash('product witness operation crashed at interpreter exit after complete output')
        p.need(result.returncode==0,'product witness operation failed')
        return decode_product_output(result.stdout)

    def trajectdb(self, sql, *, params=None):
        """Rows of one fixed read-only query, as {column: value}."""
        return self.app_python(TRAJECTDB_QUERY, dict(sql=sql, params=params or {}))

    def pending_migration_tables(self):
        # Must be captured from the target's real MigrationLoader/model state
        # against the source's applied set BEFORE any reference workload/start.
        # Never infer this from a successful target or the rate's own tables.
        if 'pending_migration_tables' not in self.corpus or 'target_pending_plan' not in self.corpus:
            raise producer().ManualRelease('migration_measurement_unavailable')
        scope = copy.deepcopy(self.corpus['pending_migration_tables'])
        self.reference_registry = producer().select_reference_registry(self.registry, scope,
            plan=self.corpus['target_pending_plan'])
        return scope

    def seed_reference_table(self,entry,rows):
        p=producer()
        key=(entry.get('app_label'),entry.get('model'))
        if hasattr(self, '_diagnostic_data'):
            # Closed registry identity only; never invocation args or owner IDs.
            known = next((row for row in p.load_high_volume_registry() if all(
                entry.get(name) == row.get(name) for name in ('database','app_label','model','table'))), None)
            self._diagnostic_data['last_reference'] = (dict(
                {name: known.get(name) for name in ('database','app_label','model','table')},
                requested_rows=rows if type(rows) is int and 0 <= rows <= 100000000 else None)
                if known is not None else None)
        if (entry.get('database')=='postgres' and entry.get('table') in INVESTIGATION_REFERENCE_SHARED_TABLES
                and ERROR_FEED_REFERENCE_MODELS.get(key)==entry.get('table')
                and any(row.get('database')=='postgres' and row.get('table') in INVESTIGATION_REFERENCE_MODELS.values()
                        for row in getattr(self, 'reference_registry', None) or ())):
            # The investigation fixture also writes these Error Feed tables, which
            # registry order measures first. Seed-time and pre-backup measurements
            # must be equal, so complete that family before this table is seeded.
            self.seed_investigation_reference_family(rows)
        if key in USAGE_REFERENCE_MODELS or entry.get('table') in USAGE_REFERENCE_MODELS.values():
            if (entry.get('database')=='postgres' and key in USAGE_REFERENCE_MODELS
                    and entry.get('table')==USAGE_REFERENCE_MODELS[key]):
                return self.seed_usage_reference(rows)
            raise p.ManualRelease('high_volume_reference_unavailable')
        if key in TRACE_REFERENCE_MODELS or entry.get('table') in TRACE_REFERENCE_MODELS.values():
            if (entry.get('database')=='postgres' and key in TRACE_REFERENCE_MODELS
                    and entry.get('table')==TRACE_REFERENCE_MODELS[key]):
                return self.seed_trace_reference_family(rows)
            raise p.ManualRelease('high_volume_reference_unavailable')
        if key in ERROR_FEED_REFERENCE_MODELS or entry.get('table') in ERROR_FEED_REFERENCE_MODELS.values():
            if (entry.get('database')=='postgres' and key in ERROR_FEED_REFERENCE_MODELS
                    and entry.get('table')==ERROR_FEED_REFERENCE_MODELS[key]):
                return self.seed_error_feed_reference_family(rows)
            raise p.ManualRelease('high_volume_reference_unavailable')
        if key in EVAL_TASK_REFERENCE_MODELS or entry.get('table') in EVAL_TASK_REFERENCE_MODELS.values():
            if (entry.get('database')=='postgres' and key in EVAL_TASK_REFERENCE_MODELS
                    and entry.get('table')==EVAL_TASK_REFERENCE_MODELS[key]):
                return self.seed_eval_task_reference(rows)
            raise p.ManualRelease('high_volume_reference_unavailable')
        if key in INVESTIGATION_REFERENCE_MODELS or entry.get('table') in INVESTIGATION_REFERENCE_MODELS.values():
            if (entry.get('database')=='postgres' and key in INVESTIGATION_REFERENCE_MODELS
                    and entry.get('table')==INVESTIGATION_REFERENCE_MODELS[key]):
                return self.seed_investigation_reference_family(rows)
            raise p.ManualRelease('high_volume_reference_unavailable')
        if key in CALL_SNAPSHOT_REFERENCE_MODELS or entry.get('table') in CALL_SNAPSHOT_REFERENCE_MODELS.values():
            if (entry.get('database')=='postgres' and key in CALL_SNAPSHOT_REFERENCE_MODELS
                    and entry.get('table')==CALL_SNAPSHOT_REFERENCE_MODELS[key]):
                return self.seed_call_snapshot_reference(rows)
            raise p.ManualRelease('high_volume_reference_unavailable')
        if key in TEST_EXECUTION_REFERENCE_MODELS or entry.get('table') in TEST_EXECUTION_REFERENCE_MODELS.values():
            if (entry.get('database')=='postgres' and key in TEST_EXECUTION_REFERENCE_MODELS
                    and entry.get('table')==TEST_EXECUTION_REFERENCE_MODELS[key]):
                if any(row.get('database')=='postgres' and row.get('table') in CALL_SNAPSHOT_REFERENCE_MODELS.values()
                       for row in getattr(self, 'reference_registry', None) or ()):
                    self.seed_call_snapshot_reference(rows)
                return self.seed_test_execution_reference(rows)
            raise p.ManualRelease('high_volume_reference_unavailable')
        if key in CALL_EXECUTION_REFERENCE_MODELS or entry.get('table') in CALL_EXECUTION_REFERENCE_MODELS.values():
            if (entry.get('database')=='postgres' and key in CALL_EXECUTION_REFERENCE_MODELS
                    and entry.get('table')==CALL_EXECUTION_REFERENCE_MODELS[key]):
                # The snapshot fixture also writes calls, so it goes first; the
                # calls then hang off the test execution fixture's own rows.
                if any(row.get('database')=='postgres' and row.get('table') in CALL_SNAPSHOT_REFERENCE_MODELS.values()
                       for row in getattr(self, 'reference_registry', None) or ()):
                    self.seed_call_snapshot_reference(rows)
                self.seed_test_execution_reference(rows)
                return self.seed_call_execution_reference(rows)
            raise p.ManualRelease('high_volume_reference_unavailable')
        if key in MODEL_HUB_ROW_REFERENCE_MODELS or entry.get('table') in MODEL_HUB_ROW_REFERENCE_MODELS.values():
            if (entry.get('database')=='postgres' and key in MODEL_HUB_ROW_REFERENCE_MODELS
                    and entry.get('table')==MODEL_HUB_ROW_REFERENCE_MODELS[key]):
                return self.seed_model_hub_row_reference(rows)
            raise p.ManualRelease('high_volume_reference_unavailable')
        if key in MODEL_HUB_QUEUEITEM_REFERENCE_MODELS or entry.get('table') in MODEL_HUB_QUEUEITEM_REFERENCE_MODELS.values():
            if (entry.get('database')=='postgres' and key in MODEL_HUB_QUEUEITEM_REFERENCE_MODELS
                    and entry.get('table')==MODEL_HUB_QUEUEITEM_REFERENCE_MODELS[key]):
                self.seed_model_hub_row_reference(rows)
                return self.seed_model_hub_queueitem_reference(rows)
            raise p.ManualRelease('high_volume_reference_unavailable')
        if key in MODEL_HUB_SCORE_REFERENCE_MODELS or entry.get('table') in MODEL_HUB_SCORE_REFERENCE_MODELS.values():
            if (entry.get('database')=='postgres' and key in MODEL_HUB_SCORE_REFERENCE_MODELS
                    and entry.get('table')==MODEL_HUB_SCORE_REFERENCE_MODELS[key]):
                self.seed_model_hub_row_reference(rows)
                return self.seed_model_hub_score_reference(rows)
            raise p.ManualRelease('high_volume_reference_unavailable')
        if key in MODEL_HUB_CELL_REFERENCE_MODELS or entry.get('table') in MODEL_HUB_CELL_REFERENCE_MODELS.values():
            if (entry.get('database')=='postgres' and key in MODEL_HUB_CELL_REFERENCE_MODELS
                    and entry.get('table')==MODEL_HUB_CELL_REFERENCE_MODELS[key]):
                self.seed_model_hub_row_reference(rows)
                return self.seed_model_hub_cell_reference(rows)
            raise p.ManualRelease('high_volume_reference_unavailable')
        if entry['database']!='postgres' or key not in APPEND_ONLY_MODELS:
            # A6 needs product-specific distributions for each registered table.
            # Never create a generic all-default row or silently skip a table.
            raise p.ManualRelease('high_volume_reference_unavailable')
        self.app_python(REFERENCE_SEED,dict(entry,rows=rows))

    def seed_trace_reference_family(self, rows):
        return seed_trace_reference_family(self, rows, prefix=DJANGO_PREFIX, producer=producer())

    def seed_eval_task_reference(self, rows):
        return seed_eval_task_reference(self, rows, prefix=DJANGO_PREFIX, producer=producer())

    def seed_usage_reference(self, rows):
        return seed_usage_reference(self, rows, prefix=DJANGO_PREFIX, producer=producer())

    def seed_investigation_reference_family(self, rows):
        return seed_investigation_reference_family(self, rows, prefix=DJANGO_PREFIX, producer=producer())

    def seed_call_snapshot_reference(self, rows):
        return seed_call_snapshot_reference(self, rows, prefix=DJANGO_PREFIX, producer=producer())

    def seed_test_execution_reference(self, rows):
        return seed_test_execution_reference(self, rows, prefix=DJANGO_PREFIX, producer=producer())

    def seed_call_execution_reference(self, rows):
        return seed_call_execution_reference(self, rows, prefix=DJANGO_PREFIX, producer=producer())

    def seed_error_feed_reference_family(self, rows):
        """Build the whole graph once; later callbacks can only re-verify it.

        Pending preparation survives a failed chunk on this instance. A fresh
        instance can also resume: PREPARE reports both physical and fixture
        counts, so already committed fixture rows are not mistaken for baseline
        product data. No retry here can turn a failed invocation into a pass.
        """
        p = producer()
        def require(ok):
            if not ok:
                raise p.ManualRelease('high_volume_reference_unavailable')
        require(type(rows) is int and 100000 <= rows <= 100000000)
        scale = (rows + 99999) // 100000
        plan = error_feed_reference_plan(scale)
        namespaces = getattr(getattr(self, 'witnesses', None), 'namespaces', None)
        require(isinstance(namespaces, dict))
        source = namespaces.get('source')
        require(isinstance(source, dict))
        headers = source.get('headers')
        require(isinstance(headers, dict))
        # Deliberately do NOT forward bearer tokens, API keys, or other headers.
        arguments = dict(namespace=source.get('namespace'),
            organization_id=headers.get('X-Organization-Id'), workspace_id=headers.get('X-Workspace-Id'))
        require(all(isinstance(value, str) and bool(value) for value in arguments.values()))
        complete = getattr(self, '_error_feed_reference', None)
        pending = getattr(self, '_error_feed_reference_pending', None)
        state = complete or pending
        if state is not None:
            require(state['rows'] == rows and state['arguments'] == arguments)
        else:
            prepared = self.app_python(ERROR_FEED_REFERENCE_PREPARE, arguments)
            require(isinstance(prepared, dict) and isinstance(prepared.get('context'), dict))
            before = prepared.get('counts')
            seeded = prepared.get('seeded_counts')
            require(isinstance(before, dict) and isinstance(seeded, dict))
            require(set(before) == set(plan['counts']) and set(seeded) == set(plan['counts']))
            for table, expected in plan['counts'].items():
                require(type(before[table]) is int and type(seeded[table]) is int
                    and 0 <= seeded[table] <= expected and before[table] >= seeded[table])
            state = dict(rows=rows, arguments=arguments, context=prepared['context'],
                baseline={table: before[table] - seeded[table] for table in plan['counts']})
            self._error_feed_reference_pending = state
        if complete is None:
            chunk_seconds = []
            for start in range(0, plan['counts']['tracer_trace_error_group'], ERROR_FEED_REFERENCE_CHUNK_GROUPS):
                stop = min(start + ERROR_FEED_REFERENCE_CHUNK_GROUPS, plan['counts']['tracer_trace_error_group'])
                began = time.monotonic()
                result = self.app_python(ERROR_FEED_REFERENCE_CHUNK, dict(arguments,
                    context=state['context'], start=start, stop=stop, scale=scale))
                chunk_seconds.append(time.monotonic() - began)
                require(isinstance(result, dict) and type(result.get('skipped')) is bool)
        verified = self.app_python(ERROR_FEED_REFERENCE_VERIFY, dict(arguments, context=state['context']))
        require(isinstance(verified, dict))
        counts, seeded, cohorts = (verified.get(key) for key in ('counts', 'seeded_counts', 'cohorts'))
        for actual, expected in ((seeded, plan['counts']), (cohorts, plan['cohorts'])):
            require(isinstance(actual, dict) and set(actual) == set(expected))
            require(all(type(actual[key]) is int and actual[key] == value for key, value in expected.items()))
        require(isinstance(counts, dict) and set(counts) == set(plan['counts']))
        # The fixture-scoped counts above are exact. Physical totals only need to
        # include the baseline plus the whole fixture: the running product may
        # legitimately add rows (e.g. onboarding demo results), and each table's
        # reference is its independent measurement, not this self-report.
        for table, added in plan['counts'].items():
            require(type(counts[table]) is int and counts[table] >= rows
                and counts[table] >= state['baseline'][table] + added)
        if complete is not None:
            require(cohorts == complete['cohorts'])
            return
        corpus = getattr(self, 'corpus', None)
        if corpus is not None:
            corpus.setdefault('reference_seed_operations', []).append(dict(
                table='tracer_error_feed_family', operation='error_feed_reference_fixture', version=1,
                requested_rows=rows, scale=scale, chunks=len(chunk_seconds), chunk_seconds=chunk_seconds,
                counts=dict(counts), cohorts=dict(cohorts)))
        self._error_feed_reference = dict(state, counts=dict(counts), cohorts=dict(cohorts))
        del self._error_feed_reference_pending

    def _verify_model_hub_reference(self, arguments, *, verify_program, expected_cohorts, require):
        totals = {}
        program = DJANGO_PREFIX + verify_program
        for start in range(0, arguments['rows'], MODEL_HUB_REFERENCE_CHUNK_ROWS):
            stop = min(start + MODEL_HUB_REFERENCE_CHUNK_ROWS, arguments['rows'])
            result = self.app_python(program, dict(arguments, start=start, stop=stop))
            require(isinstance(result, dict) and isinstance(result.get('cohorts'), dict))
            for name, count in result['cohorts'].items():
                require(name in expected_cohorts and type(count) is int and 0 < count <= stop - start)
                totals[name] = totals.get(name, 0) + count
        require(totals == expected_cohorts)
        return totals

    def _seed_model_hub_reference(
        self, rows, *, state_attr, table_name, operation, prepare_program,
        chunk_program, verify_program, plan_fn, require_row_parent=False,
    ):
        p = producer()
        def require(ok):
            if not ok:
                raise p.ManualRelease('high_volume_reference_unavailable')
        require(type(rows) is int and 100000 <= rows <= 100000000)
        namespaces = getattr(getattr(self, 'witnesses', None), 'namespaces', None)
        require(isinstance(namespaces, dict))
        source = namespaces.get('source')
        require(isinstance(source, dict) and isinstance(source.get('headers'), dict))
        arguments = dict(
            namespace=source.get('namespace'),
            organization_id=source['headers'].get('X-Organization-Id'),
            workspace_id=source['headers'].get('X-Workspace-Id'),
        )
        require(all(isinstance(value, str) and bool(value) for value in arguments.values()))
        arguments['rows'] = rows
        if require_row_parent:
            require(getattr(self, '_model_hub_row_reference', None) == arguments)
        expected_cohorts = plan_fn(rows)
        complete = getattr(self, state_attr, None)
        if complete is not None:
            require(complete == arguments)
            return self._verify_model_hub_reference(
                arguments, verify_program=verify_program, expected_cohorts=expected_cohorts, require=require
            )
        require(self.app_python(DJANGO_PREFIX + prepare_program, arguments) == {'ready': True})
        chunk_seconds = []
        full_chunk = DJANGO_PREFIX + chunk_program
        for start in range(0, rows, MODEL_HUB_REFERENCE_CHUNK_ROWS):
            began = time.monotonic()
            result = self.app_python(
                full_chunk,
                dict(arguments, start=start, stop=min(start + MODEL_HUB_REFERENCE_CHUNK_ROWS, rows)),
            )
            chunk_seconds.append(time.monotonic() - began)
            require(isinstance(result, dict) and type(result.get('skipped')) is bool)
        cohorts = self._verify_model_hub_reference(
            arguments, verify_program=verify_program, expected_cohorts=expected_cohorts, require=require
        )
        if getattr(self, 'corpus', None) is not None:
            self.corpus.setdefault('reference_seed_operations', []).append(dict(
                table=table_name, operation=operation, version=1, requested_rows=rows,
                chunks=len(chunk_seconds), chunk_seconds=chunk_seconds,
                counts={table_name: rows}, cohorts=cohorts,
            ))
        setattr(self, state_attr, arguments)
        return cohorts

    def verify_model_hub_row_reference(self):
        p = producer()
        def require(ok):
            if not ok:
                raise p.ManualRelease('high_volume_reference_unavailable')
        arguments = getattr(self, '_model_hub_row_reference', None)
        require(arguments is not None)
        return self._verify_model_hub_reference(
            arguments, verify_program=MODEL_HUB_ROW_REFERENCE_VERIFY,
            expected_cohorts=model_hub_row_reference_plan(arguments['rows']), require=require,
        )

    def seed_model_hub_row_reference(self, rows):
        return self._seed_model_hub_reference(
            rows, state_attr='_model_hub_row_reference', table_name='model_hub_row',
            operation='model_hub_row_reference_fixture',
            prepare_program=MODEL_HUB_ROW_REFERENCE_PREPARE,
            chunk_program=MODEL_HUB_ROW_REFERENCE_CHUNK,
            verify_program=MODEL_HUB_ROW_REFERENCE_VERIFY,
            plan_fn=model_hub_row_reference_plan,
        )

    def verify_model_hub_queueitem_reference(self):
        p = producer()
        def require(ok):
            if not ok:
                raise p.ManualRelease('high_volume_reference_unavailable')
        arguments = getattr(self, '_model_hub_queueitem_reference', None)
        require(arguments is not None)
        return self._verify_model_hub_reference(
            arguments, verify_program=MODEL_HUB_QUEUEITEM_REFERENCE_VERIFY,
            expected_cohorts=model_hub_queueitem_reference_plan(arguments['rows']), require=require,
        )

    def seed_model_hub_queueitem_reference(self, rows):
        return self._seed_model_hub_reference(
            rows, state_attr='_model_hub_queueitem_reference', table_name='model_hub_queueitem',
            operation='model_hub_queueitem_reference_fixture',
            prepare_program=MODEL_HUB_QUEUEITEM_REFERENCE_PREPARE,
            chunk_program=MODEL_HUB_QUEUEITEM_REFERENCE_CHUNK,
            verify_program=MODEL_HUB_QUEUEITEM_REFERENCE_VERIFY,
            plan_fn=model_hub_queueitem_reference_plan,
            require_row_parent=True,
        )

    def verify_model_hub_score_reference(self):
        p = producer()
        def require(ok):
            if not ok:
                raise p.ManualRelease('high_volume_reference_unavailable')
        arguments = getattr(self, '_model_hub_score_reference', None)
        require(arguments is not None)
        return self._verify_model_hub_reference(
            arguments, verify_program=MODEL_HUB_SCORE_REFERENCE_VERIFY,
            expected_cohorts=model_hub_score_reference_plan(arguments['rows']), require=require,
        )

    def seed_model_hub_score_reference(self, rows):
        return self._seed_model_hub_reference(
            rows, state_attr='_model_hub_score_reference', table_name='model_hub_score',
            operation='model_hub_score_reference_fixture',
            prepare_program=MODEL_HUB_SCORE_REFERENCE_PREPARE,
            chunk_program=MODEL_HUB_SCORE_REFERENCE_CHUNK,
            verify_program=MODEL_HUB_SCORE_REFERENCE_VERIFY,
            plan_fn=model_hub_score_reference_plan,
            require_row_parent=True,
        )

    def verify_model_hub_cell_reference(self):
        p = producer()
        def require(ok):
            if not ok:
                raise p.ManualRelease('high_volume_reference_unavailable')
        arguments = getattr(self, '_model_hub_cell_reference', None)
        require(arguments is not None)
        return self._verify_model_hub_reference(
            arguments, verify_program=MODEL_HUB_CELL_REFERENCE_VERIFY,
            expected_cohorts=model_hub_cell_reference_plan(arguments['rows']), require=require,
        )

    def seed_model_hub_cell_reference(self, rows):
        return self._seed_model_hub_reference(
            rows, state_attr='_model_hub_cell_reference', table_name='model_hub_cell',
            operation='model_hub_cell_reference_fixture',
            prepare_program=MODEL_HUB_CELL_REFERENCE_PREPARE,
            chunk_program=MODEL_HUB_CELL_REFERENCE_CHUNK,
            verify_program=MODEL_HUB_CELL_REFERENCE_VERIFY,
            plan_fn=model_hub_cell_reference_plan,
            require_row_parent=True,
        )

    def measure_reference_table(self,entry):
        p=producer()
        # Registry identifiers are validated by the producer, then quoted by the
        # product DB adapter. Never interpolate a release-supplied SQL program.
        if entry['database']=='postgres':
            source=DJANGO_PREFIX+"""
from django.db import connection
with connection.cursor() as c:
    c.execute('SELECT n.nspname,c.relname,pg_total_relation_size(c.oid) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE c.relname=%s AND n.nspname=ANY(current_schemas(false))',[a['table']])
    rows=c.fetchall(); assert len(rows)==1
    schema,table,size=rows[0]
    q=connection.ops.quote_name
    c.execute('SELECT count(*) FROM '+q(schema)+'.'+q(table))
    count=c.fetchone()[0]
print(json.dumps(dict(engine='postgres',table=schema+'.'+table,rows=count,bytes=size)))
"""
            return self.app_python(source,entry)
        # The parts are summed here: sum() of these columns is a float, and null for no parts.
        parts=self.trajectdb('SELECT database, rows, bytes_on_disk FROM system.parts WHERE active AND table={table:String}',params={'table':entry['table']})
        databases={r['database'] for r in parts}
        p.need(len(databases)==1,'ambiguous/missing registered TrajectDB table')
        return dict(engine='trajectdb',table=databases.pop()+'.'+entry['table'],
            rows=sum(int(r['rows']) for r in parts),bytes=sum(int(r['bytes_on_disk']) for r in parts))

    def cold_backup(self):
        p=producer()
        from deploy.update.standalone_backup import capture_binding,StandaloneBackup,BackupPolicy
        from deploy.update.backup_proof import BackupExpectation
        from deploy.update.contracts import installation_binding_hash
        from deploy.update.recovery import RecoveryLedger
        self.source=self.observer.observe(self.installation,current_release=self.row.release,
            execution_deployment=self.row.execution_deployment,boundary='enrollment')
        self.corpus['source_observation_preimages']=retain_source_preimages(self.installation,self.registration,self.row.release,self.source)
        self.binding=capture_binding(self.installation,installation_fingerprint=self.registration.binding.installation_fingerprint,
            docker_context=self.context,daemon_id=self.registration.binding.daemon_identity,project=self.project,profiles=(),
            verified_images={s:r['image'] for s,r in self.source.containers.items()},deployment_hashes=self.row.execution_deployment['files'])
        self.expected=BackupExpectation(uuid.uuid4().hex,self.registration.binding.installation_fingerprint,
            p.manifest_hash(self.target),self.row.release.version,datetime.now(timezone.utc).replace(microsecond=0),
            p.topology_profile('standalone',()).backup_domains)
        self.ledger=RecoveryLedger.reserve(self.destination,self.expected,operation_token=uuid.uuid4().hex,run_id=uuid.uuid4().hex,
            binding_sha256=installation_binding_hash(self.registration.binding))
        self.backup=StandaloneBackup(self.installation,self.binding,self.destination,
            policy=BackupPolicy(timeout_seconds=3600,readiness_seconds=self.budgets.startup_seconds))
        fd=os.open(self.proofs,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:
            self.artifact,self.backup_measurement,self.backup_transfer=p.measure_transfer(
                lambda:self.backup.run_quiesced(self.expected,self.ledger,self.source.runtime_observation,proof_directory_fd=fd),
                self.capture_snapshot)
        finally: os.close(fd)
        self.backup.retire_helpers(self.ledger)
        self.corpus.update(source_runtime_observation=wire(self.source.runtime_observation),
            source_installation_binding=wire(self.registration.binding),source_backup_seal=wire(self.artifact.seal),
            source_backup_proof=json.loads((self.ledger.directory/'proof.json').read_bytes()),
            source_image_inspections={s:{k:self._json('image','inspect',image)[0][k] for k in ('Id','Os','Architecture','RepoDigests')}
                for s,image in json.loads(self.binding.raw)['images'].items()})
        self.corpus['source_snapshot_inventory'],self.corpus['source_snapshot_members']=self.capture_snapshot()
        self.corpus['backup_transfer']=self.backup_transfer

    def capture_snapshot(self):
        directory=self.ledger.directory
        return json.loads((directory/'inventory.json').read_bytes()),{role:[json.loads(line) for line in
            (directory/(role+'.members.jsonl')).read_bytes().splitlines()] for role in producer().VOLUME_ROLES}

    def start_target(self,estimate):
        """Use normal envcommit + AutomaticRuntime; never a manual migrate."""
        p=producer()
        from deploy.update import envfile
        from deploy.update.automatic_runtime import AutomaticRuntime,HostRuntimeObserver
        from deploy.update.manifest import parse_image_ref
        image=self.target['components']['standalone']
        tag=parse_image_ref(image['image']).tag
        self.inverse=envfile.recovery_record(self.root/'.env',{'FUTURE_AGI_VERSION':tag})
        op=self.ledger.begin('env_commit',identity={'run_id':self.ledger.snapshot['run_id']})
        envfile.write_changes(self.root/'.env',{'FUTURE_AGI_VERSION':tag},recovery=self.inverse)
        self.installation.reload_env()
        self.ledger.complete(op,{'env_sha256':p.sha((self.root/'.env').read_bytes())})
        b=json.loads(self.binding.raw)
        self.runtime=AutomaticRuntime(self.installation,self.ledger,b,observer=HostRuntimeObserver(self.installation,self.registration,b,timeout=30))
        ids=dict(b['images']); ids['app']=self._json('image','inspect',image['image']+'@'+image['digest'])[0]['Id']
        self.ledger.checkpoint(target_model=self.installation.config(refresh=True))
        roster=self.runtime.create(ids)
        self.runtime.start_and_wait(roster,self.policy,estimate)
        self._remember_resources()
        return roster

    def restore(self):
        """Storage is restored in place; original volume objects remain enrolled."""
        from deploy.update.standalone_restore import StandaloneRestore
        from deploy.update.automatic_runtime import AutomaticRuntime,HostRuntimeObserver
        p=producer()
        self.ledger.decide_restore()
        before=json.loads(self.binding.raw)['volumes']
        adapter=StandaloneRestore(self.installation,self.binding,self.destination,policy=self.backup.policy)
        try:
            _,self.restore_measurement,self.restore_transfer=p.measure_transfer(
                lambda:adapter.resume(self.expected,self.ledger,env_recovery=getattr(self,'inverse',None)),self.capture_snapshot)
        finally: adapter.close()
        self.installation.reload_env()
        b=json.loads(self.binding.raw)
        runtime=AutomaticRuntime(self.installation,self.ledger,b,observer=HostRuntimeObserver(self.installation,self.registration,b,timeout=30))
        roster=runtime.create(b['images'],previous=True)
        runtime.start_and_wait(roster,self.policy,previous=True)
        self._remember_resources()
        after={role:{k:self._json('volume','inspect',v['Name'])[0].get(k) for k in v} for role,v in before.items()}
        p.equal(after,before,'restore replaced physical source volumes')
        self.corpus['restore_transfer']=self.restore_transfer

    def _source_snapshot(self):
        p=producer()
        self.corpus['source_witnesses']=p.witness_inventory(self.witnesses.create('source'))
        self.redis_key='update-qualification:'+uuid.uuid4().hex
        p.equal(self.app_python(REDIS_OPERATION,dict(action='seed',key=self.redis_key,value=uuid.uuid4().hex)),
                {'seeded':True},'source Redis witness was not independently read')
        self.corpus['redis_source_seeded']=True
        self.corpus['source_witnesses_rechecked']=p.witness_inventory(self.witnesses.read('source'))
        p.equal(self.corpus['source_witnesses_rechecked'],self.corpus['source_witnesses'],'source witnesses changed before backup')
        p.need(hasattr(self, 'reference_registry'), 'pre-start reference scope not measured')
        self.corpus['reference_tables_before_backup']=[self.measure_reference_table(r) for r in self.reference_registry]
        self.cold_backup()
        snapshot=self.corpus['source_snapshot_inventory']
        self.corpus['large_volume_reference']=dict(snapshot_generation=p.sha(p.canonical_json(snapshot)),
            registry_sha256=p.sha(p.read_bytes(p.ROOT/'deploy/update/high-volume-tables.json',p.MAX_EVIDENCE_BYTES)),
            reference_rows=p.REFERENCE_ROWS,tables=self.corpus['reference_tables_before_backup'])
        p.equal(self.source.runtime_observation.release_version,self.row.release.version,'source version differs')
        p.need(self.backup.verify_hold(self.ledger,self.source.runtime_observation) is not None,'source cold hold unavailable')

    def _source_migrations(self):
        p=producer(); runtime=self.source.runtime_observation
        # The shipping full observer only returns after independently checking
        # exact applied migrations against the complete image inventory.
        p.need(runtime.ready and runtime.stable and runtime.migration_inventory_sha256 and
               runtime.applied_migrations_sha256 and runtime.active_app_mapping_sha256,'source migrations not observed')
        p.equal(self.corpus['source_runtime_observation']['migration_inventory_sha256'],runtime.migration_inventory_sha256,
                'source migration inventory changed')

    def _snapshot_sealed(self):
        p=producer()
        p.equal(self.artifact.seal.inventory_sha256,p.sha(p.canonical_json(self.corpus['source_snapshot_inventory'])),
                'shipping cold snapshot seal differs')
        p.need(self.ledger.backup_seal==self.artifact.seal and self.ledger.direction=='forward_pending','cold snapshot not authoritative')

    def _domain_mapping(self):
        p=producer()
        p.equal(set(self.corpus['source_snapshot_inventory']['archives']),set(p.VOLUME_ROLES),'incomplete persistent stores')
        p.equal(set(self.artifact.proof.covered_domains),set(p.topology_profile('standalone',()).backup_domains),'incomplete persistent domains')

    def _source_domain(self,domain):
        p=producer()
        observed=[r for r in self.corpus['source_witnesses_rechecked'] if r['domain']==domain]
        p.need(bool(observed),'unrun source domain witness')
        p.equal(observed,[r for r in self.corpus['source_witnesses'] if r['domain']==domain],'source domain witness differs')

    def _normal_model(self):
        p=producer()
        p.equal(self.installation.config(refresh=True),self.ledger.snapshot['target_model'],'runtime transformed Compose model')
        p.need(self.ledger.snapshot.get('target_roster') is not None,'target not started through shipping runtime')

    def _target_health(self):
        p=producer()
        rows=self.runtime.sample(self.ledger.snapshot['target_roster'],progress=False)
        p.need(all(v[0] and v[1] for v in rows.containers.values()),'target health failed')

    def _target_stability(self):
        p=producer()
        roster=self.ledger.snapshot['target_roster']
        baseline=self.runtime.sample(roster,progress=False)
        started=time.monotonic()
        while time.monotonic()-started<self.policy.stability_period_seconds:
            current=self.runtime.sample(roster,progress=False)
            p.equal(current.containers,baseline.containers,'target restart/start identity changed during stability')
            p.need(all(v[0] and v[1] and v[2]==0 for v in current.containers.values()),'target unstable')
            time.sleep(.5)

    def _target_identities(self):
        p=producer(); roster=self.ledger.snapshot['target_roster']
        for service,identity in roster.items():
            p.equal(self.runtime._exact(identity)['Image'],identity['Image'],'target image identity changed')
        self.runtime._stores()
        p.equal(self._json('image','inspect',self.target['components']['standalone']['image']+'@'+
            self.target['components']['standalone']['digest'])[0]['Id'],roster['app']['Image'],'target image differs from qualified pin')

    def _redis_ephemeral(self):
        p=producer()
        p.need(self.corpus.get('redis_source_seeded') is True and hasattr(self,'redis_key'),
               'source Redis witness was not seeded')
        result=self.app_python(REDIS_OPERATION,dict(action='verify_reset',key=self.redis_key))
        p.equal(result,{'absent':True},'Redis persisted source cache data into target')
        self.corpus['redis_target_reset']=result

    def _reference_scope_verified(self):
        producer().validate_reference_inventory(self.corpus['large_volume_reference'], registry=self.registry,
            pending_migration_tables=self.corpus['pending_migration_tables'], plan=self.corpus['target_pending_plan'])

    def suite_assertions(self,suite):
        p=producer()
        if suite=='source_snapshot':
            result={'source_identity':self._source_snapshot,'source_migrations_exact':self._source_migrations,
                'snapshot_sealed':self._snapshot_sealed,'persistent_domain_mapping':self._domain_mapping,
                'witness_namespace_complete':lambda:p.witness_inventory(self.corpus['source_witnesses']) and
                    p.equal(self.corpus['source_witnesses'],self.corpus['source_witnesses_rechecked'],'source namespace differs'),
                'large_volume_reference':self._reference_scope_verified}
            result.update({'source_witness:'+domain:lambda d=domain:self._source_domain(d)
                           for domain in p.topology_profile('standalone',()).backup_domains})
            return result
        if suite=='target_readiness':
            return {'normal_compose_direct_start':self._normal_model, 'health':self._target_health,
                'restart_count_stability':self._target_stability, 'final_identities':self._target_identities,
                'redis_ephemeral':self._redis_ephemeral}
        # Per-migration *execution* boundaries and the complete registry-specific
        # workloads are not yet available. Do not turn migration recorder times,
        # API health or a manual migrate into the missing A6 assertions.
        raise p.ManualRelease('migration_measurement_unavailable' if suite=='migration_forward' else 'suite_unrun')

    def measurements(self):
        raise producer().ManualRelease('migration_measurement_unavailable')

    def private_evidence(self):
        return copy.deepcopy(self.corpus)

    def __exit__(self,*exc):
        if not hasattr(self,'installation'): return
        p=producer()
        from deploy.update.processes import ProcessSupervisor
        # Cleanup has its own bounded supervisor; never clear uncertainty or
        # extend the original mutation authority after its deadline.
        cleanup=copy.copy(self.installation)
        cleanup.runner=ProcessSupervisor(self.policy,docker_context=self.context,
            environment=self.runner.environment,grace_seconds=1)
        cleanup.runner.deadline=time.monotonic()+180
        self._collect_diagnostics()
        self.installation=cleanup
        # Discover only our exact unique project after partially failed create.
        # Verify physical identity again before removing it; never prune by prefix.
        self._remember_resources()
        for cid,created in list(self.owned_containers.items()):
            rows=json.loads(self._docker('inspect',cid,check=False) or '[]')
            if not rows: continue
            row=rows[0]
            p.need(row['Id']==cid and row['Created']==created and row['Config']['Labels']['com.docker.compose.project']==self.project,'cleanup container identity changed')
            self._docker('rm','-f',cid)
        for kind,owned in (('volume',self.owned_volumes),('network',self.owned_networks)):
            for name,created in owned.items():
                row=self._json(kind,'inspect',name)[0]
                p.need((row.get('CreatedAt') or row.get('Created'))==created and row['Labels']['com.docker.compose.project']==self.project,'cleanup storage identity changed')
                self._docker(kind,'rm',name)
        for args in (('ps','-aq'),('volume','ls','-q'),('network','ls','-q')):
            p.need(not self._docker(*args,'--filter','label=com.docker.compose.project='+self.project).strip(),'rehearsal cleanup unverified')
        self.cleanup_verified=True


def create_disposable_rehearsal(*args,**kwargs):
    # Refuse BEFORE provisioning a product stack that cannot complete. This is
    # deliberately not a passing product executor: see the lane report's gaps.
    if not SHIPPING_TRANSACTION_INTEGRATED:
        raise producer().ManualRelease('shipping_executor_unavailable')
    return ShippingRehearsal(*args,**kwargs)
