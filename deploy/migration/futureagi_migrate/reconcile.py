"""Deterministic V1--V7 reconciliation primitives."""
from __future__ import annotations
import hashlib, json, random
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Protocol
from .vector_etl import vector_sha256, top_k_reference
class QueryClient(Protocol):
    def query(self, sql: str) -> Any: ...
class ParityRunner(Protocol):
    def run(self, *args: Any, **kwargs: Any) -> Any: ...
@dataclass
class GateResult:
    level: str
    passed: bool
    checked: int = 0
    mismatches: list[dict[str, Any]] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)
    @property
    def status(self) -> str: return "PASS" if self.passed else "DRIFT"
class ReconciliationError(RuntimeError): pass

def _canon(value: Any) -> Any:
    if isinstance(value, float): return format(value, ".17g")
    if isinstance(value, Mapping): return {str(k): _canon(value[k]) for k in sorted(value, key=str)}
    if isinstance(value, (list, tuple)): return [_canon(x) for x in value]
    return value
def row_digest(row: Mapping[str, Any]) -> bytes: return hashlib.sha256(json.dumps(_canon(row), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).digest()
def _bucket(row: Mapping[str, Any], project_key: str = "project_id", timestamp_key: str = "timestamp") -> tuple[str, str]:
    project = str(row.get(project_key, row.get("organization_id", "")))
    day = str(row.get(timestamp_key, row.get("created_at", "")))[:10]
    return project, day

def v1_counts(source: Iterable[Mapping[str, Any]], target: Iterable[Mapping[str, Any]], project_key: str = "project_id", timestamp_key: str = "timestamp") -> GateResult:
    def count(rows):
        out = defaultdict(int)
        for r in rows: out[_bucket(r, project_key, timestamp_key)] += 1
        return out
    a,b=count(source),count(target); keys=set(a)|set(b); mismatches=[{"bucket":k,"source":a[k],"target":b[k]} for k in sorted(keys) if a[k] != b[k]]
    return GateResult("V1", not mismatches, len(keys), mismatches, {"source_buckets":len(a),"target_buckets":len(b)})

def v2_aggregates(source: Iterable[Mapping[str, Any]], target: Iterable[Mapping[str, Any]], *, cost_key: str = "cost_usd", input_key: str = "input_tokens", output_key: str = "output_tokens", error_key: str = "status", trace_key: str = "trace_id") -> GateResult:
    def agg(rows):
        out=defaultdict(lambda: {"cost":0.0,"input":0,"output":0,"errors":0,"traces":set()})
        for r in rows:
            x=out[_bucket(r)]; x["cost"] += float(r.get(cost_key,0) or 0); x["input"] += int(r.get(input_key,0) or 0); x["output"] += int(r.get(output_key,0) or 0); x["errors"] += int(str(r.get(error_key,"" )).upper() in {"ERROR","FAILED","FAIL"}); x["traces"].add(r.get(trace_key))
        return {k:{**v,"traces":len(v["traces"])} for k,v in out.items()}
    a,b=agg(source),agg(target); mismatches=[]
    for k in sorted(set(a)|set(b)):
        x,y=a.get(k,{}),b.get(k,{})
        if any(x.get(n) != y.get(n) for n in ("input","output","errors","traces")) or abs(x.get("cost",0)-y.get("cost",0)) > 1e-9*max(1,abs(x.get("cost",0))): mismatches.append({"bucket":k,"source":x,"target":y})
    return GateResult("V2",not mismatches,len(set(a)|set(b)),mismatches)

def v3_sha256(source: Iterable[Mapping[str, Any]], target: Iterable[Mapping[str, Any]], *, project_key: str = "project_id", timestamp_key: str = "timestamp") -> GateResult:
    # Keep only count, XOR, and SUM accumulators so rows can be streamed in any
    # order without retaining the bucket. SHA-256 is computed client-side and
    # never delegated to either database engine.
    def digest(rows):
        out=defaultdict(lambda:[0,0,0])
        for row in rows:
            x=out[_bucket(row,project_key,timestamp_key)]; n=int.from_bytes(row_digest(row), "big"); x[0]+=1; x[1] ^= n; x[2]=(x[2]+n) % (1 << 256)
        return {k:(n,f"{xor:064x}",f"{total:064x}") for k,(n,xor,total) in out.items()}
    a,b=digest(source),digest(target); mismatches=[{"bucket":k,"source":a.get(k),"target":b.get(k)} for k in sorted(set(a)|set(b)) if a.get(k)!=b.get(k)]
    return GateResult("V3",not mismatches,len(set(a)|set(b)),mismatches,{"algorithm":"sha256","combiner":"xor+sum","engine_hashes_compared":False})

def v4_samples(source: Iterable[Mapping[str, Any]], target: Iterable[Mapping[str, Any]], *, sample_size: int = 10_000, seed: int = 0, key: str = "id") -> GateResult:
    a={str(r.get(key)):r for r in source}; b={str(r.get(key)):r for r in target}; ids=sorted(set(a)|set(b)); random.Random(seed).shuffle(ids); ids=ids[:sample_size]
    mismatches=[{"id":i,"source":a.get(i),"target":b.get(i)} for i in ids if _canon(a.get(i)) != _canon(b.get(i))]
    return GateResult("V4",not mismatches,len(ids),mismatches,{"seed":seed})

def v5_query_parity(runner: Callable[..., Any], corpus: Iterable[Any]) -> GateResult:
    mismatches=[]; checked=0
    for case in corpus:
        checked += 1; result=runner(case)
        if isinstance(result, tuple) and len(result)==2 and _canon(result[0]) != _canon(result[1]): mismatches.append({"case":case,"source":result[0],"target":result[1]})
        elif result is False: mismatches.append({"case":case})
    return GateResult("V5",not mismatches,checked,mismatches)

def v6_pg_mirror(runner: Callable[..., Any], *, heal_drift: bool = False) -> GateResult:
    result=runner(verify_parity_deep=True, heal_drift=heal_drift); mismatches=[] if result in (None,True,0,[]) else (result if isinstance(result,list) else [{"result":result}])
    return GateResult("V6",not mismatches,1,mismatches,{"verify_parity_deep":True,"heal_drift":heal_drift})

def v7_vectors(source: Iterable[Mapping[str, Any]], target: Iterable[Mapping[str, Any]], *, id_key: str = "id", vector_key: str = "vector", tenant_key: str = "project_id", queries: Iterable[Mapping[str, Any]] = (), k: int = 10) -> GateResult:
    a={str(r.get(id_key)):r for r in source}; b={str(r.get(id_key)):r for r in target}; mismatches=[]
    if set(a) != set(b): mismatches.append({"ids_source_only":sorted(set(a)-set(b)),"ids_target_only":sorted(set(b)-set(a))})
    # Tenant assignment is itself a parity gate, even when no query samples are
    # supplied. This catches a row accidentally copied into another tenant.
    for ident in sorted(set(a)&set(b)):
        if a[ident].get(tenant_key) != b[ident].get(tenant_key): mismatches.append({"id":ident,"reason":"tenant assignment"})
    for ident in sorted(set(a)&set(b)):
        av=a[ident].get(vector_key) or a[ident].get("embedding"); bv=b[ident].get(vector_key) or b[ident].get("embedding")
        if av is not None and bv is not None and vector_sha256(av) != vector_sha256(bv): mismatches.append({"id":ident,"reason":"float32 hash"})
    for q in queries:
        tenant=q.get(tenant_key); candidates=[r for r in b.values() if r.get(tenant_key)==tenant]
        if len(candidates) != len([r for r in a.values() if r.get(tenant_key)==tenant]): mismatches.append({"tenant":tenant,"reason":"cross-tenant count"})
        if top_k_reference(q["vector"], candidates, k, vector_key) != top_k_reference(q["vector"], [r for r in a.values() if r.get(tenant_key)==tenant], k, vector_key): mismatches.append({"tenant":tenant,"reason":"top-k"})
    return GateResult("V7",not mismatches,len(set(a)|set(b)),mismatches,{"float32_hash":"sha256","cross_tenant":True})

def run_ladder(data: Mapping[str, tuple[Iterable[Mapping[str, Any]], Iterable[Mapping[str, Any]]]], *, levels: Iterable[str] = ("V1","V2","V3","V4","V7"), v5_runner=None, v6_runner=None, v7_kwargs=None) -> list[GateResult]:
    out=[]
    for level in levels:
        if level == "V5": out.append(v5_query_parity(v5_runner, data.get(level,([],[]))[0])); continue
        if level == "V6": out.append(v6_pg_mirror(v6_runner)); continue
        source,target=data[level] if level in data else ([],[])
        out.append({"V1":v1_counts,"V2":v2_aggregates,"V3":v3_sha256,"V4":v4_samples,"V7":lambda a,b:v7_vectors(a,b,**(v7_kwargs or {}))}[level](source,target))
    return out
