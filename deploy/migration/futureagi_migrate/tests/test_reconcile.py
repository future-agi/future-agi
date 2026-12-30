from futureagi_migrate.reconcile import *
def rows(): return [{'id':'1','project_id':'p','timestamp':'2025-01-01T00:00:00Z','trace_id':'t','cost_usd':1.0,'input_tokens':2,'output_tokens':3,'status':'OK','vector':[1,0]}]
def test_v1_v2_v3_v4_v7_pass():
    a,b=rows(),rows()
    for r in [v1_counts(a,b),v2_aggregates(a,b),v3_sha256(a,b),v4_samples(a,b),v7_vectors(a,b)]: assert r.passed, r

def test_v3_detects_drift():
    a,b=rows(),rows(); b[0]['output_tokens']=99; assert not v3_sha256(a,b).passed

def test_v5_v6():
    assert v5_query_parity(lambda c: ({'x':1},{'x':1}),[1]).passed
    assert v6_pg_mirror(lambda **kw: True).passed
