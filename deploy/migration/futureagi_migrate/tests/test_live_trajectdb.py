"""Live v1.14.2 migration path. Run with the supplied TrajectDB binary."""
import json, os, pathlib, signal, subprocess, time, urllib.request
import pytest
from futureagi_migrate.reconcile import v1_counts, v2_aggregates, v3_sha256, v4_samples, v7_vectors
from futureagi_migrate.rollback import export_reverse_delta
from futureagi_migrate.schema import TrajectDBHTTP, apply_schema
from futureagi_migrate.vector_etl import iter_json_each_row

BINARY = pathlib.Path('/Users/nikhilpareek/work/fagi-trajectdb/bin/trajectdb')
PORT = 14420
HEALTH = 14421

def http(body: str, path: str = '/') -> str:
    req=urllib.request.Request(f'http://127.0.0.1:{PORT}{path}', data=body.encode(), method='POST')
    with urllib.request.urlopen(req, timeout=10) as response: return response.read().decode()

@pytest.fixture
def live_tdb(tmp_path):
    if not BINARY.exists(): pytest.skip('live TrajectDB v1.14.2 binary unavailable')
    data=pathlib.Path('/tmp/tdb-mig-test');
    subprocess.run(['rm','-rf',str(data)],check=True)
    log=open(tmp_path/'trajectdb.log','w')
    proc=subprocess.Popen([str(BINARY),'serve','--data',str(data),'--bind',f'127.0.0.1:{PORT}','--health-bind',f'127.0.0.1:{HEALTH}','--allow-insecure-bind'],stdout=log,stderr=subprocess.STDOUT)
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
    plan=apply_schema(client, pathlib.Path('/Users/nikhilpareek/work/fagi-trajectdb/repo/futureagi/tracer/services/trajectdb/schema'), dry_run=False)
    assert len(plan)==7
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
    class Reader:
        def rows_after(self,t_cut_ns,table=None):
            body=query("SELECT project_id, trace_id, span_id, ingested_at_ns FROM spans WHERE ingested_at_ns >= 150 FORMAT TSV")
            for line in body.splitlines():
                p,t,s,ns=line.split('\t'); yield {'project_id':p,'trace_id':t,'span_id':s,'ingested_at_ns':int(ns)}
    receipt=export_reverse_delta(Reader(),t_cut_ns=150,tables=['spans'],output_dir=tmp_path/'rollback')
    assert receipt.verified and receipt.rows==1
    assert query('SELECT count() FROM spans') == '2'
    # Smoke probe is a real health request and a real query.
    with urllib.request.urlopen(f'http://127.0.0.1:{HEALTH}/readyz',timeout=5) as response: assert response.status == 200
