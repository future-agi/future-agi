import json, struct
from futureagi_migrate.vector_etl import *
def test_chunk_flatten_and_float32():
    rows=[{'id':'a','vector':[1.0,2.0],'metadata':{'key':['tenant','kind'],'value':['t1','x']}}]
    chunks=list(iter_json_each_row(rows,500)); assert len(chunks)==1; row=json.loads(chunks[0]); assert row['tenant']=='t1'; assert row['vector_dim']==2; assert vector_sha256([1.0,2.0])==vector_sha256([struct.unpack('f',struct.pack('f',x))[0] for x in [1,2]])
def test_reference_topk():
    assert top_k_reference([1,0],[{'id':'b','vector':[0,1]},{'id':'a','vector':[1,0]}])==['a','b']
