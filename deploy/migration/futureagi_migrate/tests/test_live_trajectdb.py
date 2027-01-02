"""Live v1.14.2 migration path. Run with the supplied TrajectDB binary."""
import json, os, pathlib, shutil, signal, subprocess, time, urllib.request
import pytest
from futureagi_migrate.adapters import TrajectDBTarget
from futureagi_migrate.phases import DeltaReader, rollback_tables
from futureagi_migrate.reconcile import v1_counts, v2_aggregates, v3_sha256, v4_samples, v7_vectors
from futureagi_migrate.rollback import export_reverse_delta
from futureagi_migrate.schema import TrajectDBHTTP, apply_schema
from futureagi_migrate.vector_etl import iter_json_each_row
from futureagi_migrate.commands import bulk_convert_command, pg_mirror_command
from futureagi_migrate.routing import route_rows

BINARY = pathlib.Path(os.environ.get('TRAJECTDB_TEST_BINARY') or os.environ.get('TRAJECTDB_BINARY') or shutil.which('trajectdb') or '')
PORT = int(os.environ.get('TRAJECTDB_TEST_PORT', '14420'))
HEALTH = int(os.environ.get('TRAJECTDB_TEST_HEALTH_PORT', PORT+1))
DATA = pathlib.Path(os.environ.get('TRAJECTDB_TEST_DATA_DIR', '/tmp/tdb-mig-test'))
SCHEMA = pathlib.Path(__file__).parents[4]/'futureagi/tracer/services/trajectdb/schema'

def http(body: str, path: str = '/') -> str:
    req=urllib.request.Request(f'http://127.0.0.1:{PORT}{path}', data=body.encode(), method='POST')
    with urllib.request.urlopen(req, timeout=10) as response: return response.read().decode()

@pytest.fixture
def live_tdb(tmp_path):
    if not BINARY.is_file(): pytest.skip('live TrajectDB v1.14.2 binary unavailable')
    data=DATA
    subprocess.run(['rm','-rf',str(data)],check=True)
    log=open(tmp_path/'trajectdb.log','w')
    proc=subprocess.Popen(
        [str(BINARY),'serve','--data',str(data),'--bind',f'127.0.0.1:{PORT}','--health-bind',f'127.0.0.1:{HEALTH}','--allow-insecure-bind','--max-query-memory-mb','512'],
        stdout=log,stderr=subprocess.STDOUT,
        env={**os.environ, "TRAJECTDB_AUTO_COST_ESTIMATION": "false"},
    )
    try:
        deadline=time.time()+20
        while time.time()<deadline:
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{HEALTH}/readyz',timeout=1): break
            except Exception: time.sleep(.1)
        else: raise RuntimeError(log.name+' did not become ready')
        yield data
    finally:
        proc.send_signal(signal.SIGTERM)
        try: proc.wait(timeout=10)
        except subprocess.TimeoutExpired: proc.kill(); proc.wait()
        log.close(); subprocess.run(['rm','-rf',str(data)],check=True)

def insert(table, rows):
    payload=f'INSERT INTO {table} FORMAT JSONEachRow\n'+''.join(json.dumps(x,separators=(',',':'))+'\n' for x in rows)
    return http(payload)
def query(sql): return http(sql).strip()

def tsv_rows(text):
    return [dict(zip(('project_id','trace_id','span_id','timestamp','cost_usd','input_tokens','output_tokens','status'), line.split('\t'))) for line in text.splitlines() if line]

def test_live_schema_backfill_reconcile_rollback_smoke(live_tdb, tmp_path):
    client=TrajectDBHTTP(f'http://127.0.0.1:{PORT}')
    plan=apply_schema(client, SCHEMA, dry_run=False)
    assert len(plan)==len(list(SCHEMA.glob('*.sql')))>=7
    legacy=[{'project_id':'p','trace_id':'t1','span_id':'s1','timestamp':'2025-01-01T00:00:00Z','cost_usd':1.5,'input_tokens':2,'output_tokens':3,'status':'OK'}]
    insert('spans',[{'project_id':'p','trace_id':'t1','span_id':'s1','start_time_unix_nano':1735689600000000000,'end_time_unix_nano':1735689600000000100,'ingested_at_ns':100,'cost_usd':1.5,'input_tokens':2,'output_tokens':3,'status':'OK'}])
    vector=[{'organization_id':'o','eval_id':'e','item_key':'k','id':'v1','vector':[1.0,0.0],'vector_dim':2,'metadata_json':'{"tenant":"o"}','_version':1,'is_deleted':0}]
    chunks=list(iter_json_each_row(vector)); assert chunks and len(chunks[0])<=3_500_000
    for chunk in chunks: http('INSERT INTO feedbacks FORMAT JSONEachRow\n'+chunk.decode())
    target=[{'project_id':'p','trace_id':'t1','span_id':'s1','timestamp':'2025-01-01T00:00:00Z','cost_usd':1.5,'input_tokens':2,'output_tokens':3,'status':'OK'}]
    assert v1_counts(legacy,target).passed and v2_aggregates(legacy,target).passed and v3_sha256(legacy,target).passed and v4_samples(legacy,target).passed
    assert v7_vectors(vector,vector).passed
    drift=[dict(target[0],output_tokens=99)]; assert not v3_sha256(legacy,drift).passed
    # Post-cutover write and lossless reverse delta export.
    insert('spans',[{'project_id':'p','trace_id':'t2','span_id':'s2','start_time_unix_nano':1735689600000000001,'end_time_unix_nano':1735689600000000101,'ingested_at_ns':200,'cost_usd':2.0,'input_tokens':4,'output_tokens':5,'status':'OK'}])
    reader=DeltaReader(TrajectDBTarget(f'http://127.0.0.1:{PORT}'))
    receipt=export_reverse_delta(reader,t_cut_ns=150,tables=rollback_tables(reader.tables),output_dir=tmp_path/'rollback')
    assert receipt.verified and receipt.rows['spans']==1 and json.loads((tmp_path/'rollback/spans.jsonl').read_text())['span_id']=='s2'
    # Every table of the application can be exported, also those without a time.
    assert len(receipt.rows)>=30 and {'scores','f6_grouping_features','deleted_traces'} <= set(receipt.whole_tables)
    assert query('SELECT count() FROM spans') == '2'
    # Smoke probe is a real health request and a real query.
    with urllib.request.urlopen(f'http://127.0.0.1:{HEALTH}/readyz',timeout=5) as response: assert response.status == 200


def test_live_an_old_attribute_cannot_move_a_span(live_tdb):
    client=TrajectDBHTTP(f'http://127.0.0.1:{PORT}')
    apply_schema(client, SCHEMA, dry_run=False)
    evil={'project_id':'theirs','org_id':'theirs','is_deleted':1,'_version':'9999999999999999999','ingested_at_ns':1,'id':'gone','tracer_project_id':'theirs','region':'eu'}
    def span(name, **fields): return {'project_id':'mine','org_id':'org','trace_id':name,'span_id':name,'name':name,'start_ns':1735689600000000000,'end_ns':1735689600000000100,'_version':5,'ingested_at_ns':7,**fields}
    legacy=[span('plain')]+[span(c, **{c: evil}) for c in ('attributes','attrs_string','resource_attrs')]+[span(c, **{c: json.dumps(evil)}) for c in ('attributes_extra','metadata')]
    # The control: loaded as they are, some of them end up with the other project.
    insert('spans', [{**row, 'is_deleted': 0, 'trace_id': 'raw-'+row['trace_id'], 'span_id': 'raw-'+row['span_id']} for row in legacy])
    assert int(query("SELECT count() FROM spans WHERE project_id = 'theirs' FORMAT TSV")) > 0
    target,rows=route_rows('spans', legacy)
    insert(target, rows)
    stored=[line.split('\t') for line in query("SELECT span_id, project_id, org_id, id, is_deleted, _version, ingested_at_ns, attributes['region'] FROM spans WHERE NOT startsWith(span_id, 'raw-') ORDER BY span_id FORMAT TSV").splitlines()]
    assert len(stored)==len(legacy)
    for name,project,org,ident,deleted,version,ingested,region in stored:
        assert (project,org,ident,deleted,version,ingested)==('mine','org',name,'0','5','7'), name
        assert name=='plain' or region=='eu', name


def test_live_a_legacy_trace_keeps_its_own_fields(live_tdb):
    client=TrajectDBHTTP(f'http://127.0.0.1:{PORT}')
    apply_schema(client, SCHEMA, dry_run=False)
    legacy=[{'id':'t1','project_id':'p','session_id':'s1','name':'Checkout','external_id':'e','tags':'["vip"]','metadata':'{"plan":"pro"}','input':'q','output':'a','created_at':'2025-01-01 00:00:00.000000','_version':3,'is_deleted':0}]
    target,rows=route_rows('traces', legacy)
    insert(target, rows)
    row=json.loads(query("SELECT trace_id, name, trace_session_id, tags, metadata, version FROM curated_traces FINAL FORMAT JSONEachRow"))
    assert row=={'trace_id':'t1','name':'Checkout','trace_session_id':'s1','tags':'["vip"]','metadata':'{"plan":"pro"}','version':'3'}
    # The old route: the server takes no row for its rollup.
    with pytest.raises(Exception): insert('traces', [{'trace_id':'t1','project_id':'p'}])


def test_live_1_14_2_takes_these_commands_and_not_the_newer_options(tmp_path):
    if not BINARY.is_file(): pytest.skip('live TrajectDB v1.14.2 binary unavailable')
    spans=tmp_path/'spans.jsonl'
    _,rows=route_rows('spans',[{'project_id':'p','trace_id':'t1','span_id':'s1','name':'n','start_ns':1735689600000000000,'end_ns':1735689600000000100,'_version':1}])
    spans.write_text(''.join(json.dumps(r)+'\n' for r in rows))
    options=dict(out_dir=str(tmp_path/'out'),shards=2,cutoff_ts='2026-12-30T00:00:00Z',spans=[str(spans)],binary=str(BINARY))
    done=subprocess.run(bulk_convert_command(**options),capture_output=True,text=True,timeout=60)
    assert done.returncode==0, done.stderr[-500:]
    assert sorted(p.name for p in (tmp_path/'out').iterdir() if p.is_dir())==['shard_0','shard_1']
    newer=subprocess.run(bulk_convert_command(**{**options,'out_dir':str(tmp_path/'new')},version='1.14.10',broadcast_tables='default'),capture_output=True,text=True,timeout=60)
    assert newer.returncode!=0 and '--broadcast-tables' in newer.stderr+newer.stdout
    mirror=pg_mirror_command(target_url='http://127.0.0.1:1',slot='s',publication='p',tables=['t'],checkpoint=str(tmp_path/'c'),version='1.14.10',binary=str(BINARY))
    refused=subprocess.run(mirror,capture_output=True,text=True,timeout=60)
    assert refused.returncode!=0 and ('peerdb-typed' in refused.stderr+refused.stdout or '--snapshot-synced-at' in refused.stderr+refused.stdout)
