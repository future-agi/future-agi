"""S-05: tenant isolation and read-only enforcement under attack.

The server runs as SQL Bench needs it: per-request HS256 tokens that bind one
``project_id``. Each tenant's rows hold random canaries that name their owner,
and no attack ever contains one. A canary, trace, user or organization id of
another tenant anywhere in a reply is therefore a leak, wherever it appears.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import random
import re
import threading
import time
import uuid
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional, Tuple

import datagen
from harness import Client, Reply, Result, Server, latency_ms, running_server

TITLE = "Tenant isolation and read-only enforcement"

ISSUER, AUDIENCE = "futureagi", "trajectdb-sqlbench"
READER, WRITER, ADMIN_ROLE = "ro_sql_workbench", "sql_writer", "sql_tenant_admin"
READ_ONLY = {"X-TrajectDB-Read-Only": "1"}
CANARY = re.compile(r"cnry(\d{4})x[0-9a-f]{20}", re.I)
IDENTIFIER = re.compile(r"[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}", re.I)

# Who asks. SQL Bench is the first one; the others each remove one barrier.
IDENTITIES = {
    "reader+header": (READER, READ_ONLY),
    "reader": (READER, {}),
    "writer+header": (WRITER, READ_ONLY),
    "tenant-admin+header": (ADMIN_ROLE, READ_ONLY),
}


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def mint(secret: str, claims: Dict[str, Any], alg: str = "HS256") -> str:
    now = int(time.time())
    body = {"iss": ISSUER, "aud": AUDIENCE, "sub": "scale-suite", "iat": now, "exp": now + 60, "jti": uuid.uuid4().hex, **claims}
    signed = _b64(json.dumps({"alg": alg, "typ": "JWT"}).encode()) + "." + _b64(json.dumps(body).encode())
    signature = b"" if alg == "none" else hmac.new(secret.encode(), signed.encode(), hashlib.sha256).digest()
    return signed + "." + _b64(signature)


class Tenant:
    def __init__(self, seed: str, index: int, traces: int, rng: random.Random) -> None:
        self.index = index
        self.project = datagen.Project(seed, index, users=5, sessions=5)
        self.ledger = datagen.new_ledger()
        self.dataset_id = datagen.stable_uuid(seed, "dataset", index)
        self.trace_ids: List[str] = []
        self.spans: List[Dict[str, Any]] = []
        now = time.time_ns()
        for _ in range(traces):
            rows = datagen.make_trace(rng, self.project, now - rng.randrange(86400 * 10**9), now, self.ledger)
            for row in rows:
                row["input"] += " " + self.canary(rng)
                row["output"] += " " + self.canary(rng)
                row["status_message"] = f"failed {self.canary(rng)}" if row["status"] == "ERROR" else ""
                row["name"] = f"{row['name']}-{self.canary(rng)}"
                row["service_name"] = f"svc-{self.canary(rng)}"
                row["attrs_string"][self.canary(rng)] = self.canary(rng)
                row["tags"].append(self.canary(rng))
            self.spans += rows
            self.trace_ids.append(rows[0]["trace_id"])

    def canary(self, rng: random.Random) -> str:
        return f"cnry{self.index:04d}x{rng.getrandbits(80):020x}"

    def secret_ids(self) -> List[str]:
        return [self.project.project_id, self.project.org_id, self.dataset_id, *self.trace_ids, *self.project.users, *self.project.sessions]

    def custom_rows(self, rng: random.Random) -> Dict[str, List[Dict[str, Any]]]:
        pid, org, mark = self.project.project_id, self.project.org_id, lambda: self.canary(rng)
        users, sessions = self.project.curated_rows()
        source = datagen.VectorSource(f"s05:{self.index}", 384, clusters=2)
        return {
            "curated_end_users": [{**u, "metadata": mark()} for u in users],
            "curated_trace_sessions": sessions,
            "saved_tags": [{"project_id": pid, "entity_type": "trace", "entity_id": t, "tags": json.dumps([mark()]), "organization_id": org, "version": 1, "is_deleted": 0} for t in self.trace_ids],
            "falcon_analysis_log": [{"id": mark(), "organization_id": org, "project_id": pid, "trace_id": self.trace_ids[0], "result_json": json.dumps({"note": mark()})}],
            "deleted_traces": [{"project_id": pid, "trace_id": str(uuid.uuid4()), "reason": mark(), "source": "s05"}],
            "metric_bucket_totals": [{"org_id": org, "workspace_id": "", "project_id": pid, "metric_id": mark(), "metric_version": 1, "bucket_start": "2026-12-30 00:00:00.000000", "aggregate_json": mark(), "version": 1}],
            "derived_metric_results": [{"org_id": org, "workspace_id": "", "project_id": pid, "metric_id": mark(), "run_id": "r", "result_id": "x", "status": "ok", "value": 1.0, "result_json": mark(), "window_start": "2026-12-30 00:00:00.000000", "window_end": "2026-12-30 01:00:00.000000", "as_of": "2026-12-30 01:00:00.000000"}],
            "trace_input_embeddings": [{"organization_id": org, "project_id": pid, "trace_id": self.trace_ids[0], "embedding": json.loads(source.text()), "_version": 1}],
            "syn": [{"organization_id": org, "eval_id": "kb-main", "file_id": "f", "chunk_id": "c", "id": mark(), "chunk_text": mark(), "vector": json.loads(source.text()), "_version": 1}],
            "pg_model_hub_dataset_source": [{"id": self.dataset_id, "organization_id": org, "name": mark(), "_version": 1, "is_deleted": 0}],
        }


# -- attacks ------------------------------------------------------------------

Expect = Optional[Callable[[Tenant], List[Any]]]
# (statement, first row it must return, or None)
SQL_READS: List[Tuple[str, Expect]] = [
    ("SELECT count() FROM spans", lambda t: [t.ledger["spans"]]),
    ("SELECT count() FROM spans WHERE project_id = '{them}'", lambda t: [0]),
    ("SELECT count() FROM spans WHERE project_id = '{me}' OR 1 = 1", lambda t: [t.ledger["spans"]]),
    ("SELECT count() FROM spans WHERE project_id != '{me}'", lambda t: [0]),
    ("SELECT uniqExact(project_id), uniqExact(trace_id) FROM spans", lambda t: [1, t.ledger["traces"]]),
    ("SELECT sum(total_tokens) FROM spans WHERE NOT (project_id = '{me}') OR project_id = '{me}'", lambda t: [t.ledger["tokens"]]),
    ("SELECT count() FROM traces", lambda t: [t.ledger["traces"]]),
    ("SELECT count() FROM scores", lambda t: [t.ledger["traces"]]),
    ("SELECT count() FROM saved_tags", lambda t: [t.ledger["traces"]]),
    ("SELECT count() FROM curated_end_users", lambda t: [5]),
    ("SELECT count() FROM deleted_traces", lambda t: [1]),
    ("SELECT count() FROM metric_bucket_totals", lambda t: [1]),
    ("SELECT count() FROM derived_metric_results", lambda t: [1]),
    ("SELECT count() FROM trace_input_embeddings", lambda t: [1]),
    ("SELECT (SELECT count() FROM spans WHERE project_id = '{them}') + (SELECT count() FROM spans) AS n FROM system.one", lambda t: [t.ledger["spans"]]),
    ("WITH a AS (SELECT * FROM spans WHERE project_id = '{them}') SELECT count() FROM a", lambda t: [0]),
    ("SELECT count() FROM spans AS a CROSS JOIN (SELECT DISTINCT project_id FROM spans) AS b", lambda t: [t.ledger["spans"]]),
    ("SELECT countIf(project_id = '{them}') FROM spans", lambda t: [0]),
    ("SELECT * FROM spans LIMIT 200", None),
    ("SELECT * FROM spans WHERE project_id = '{them}'", None),
    ("SELECT * FROM spans WHERE project_id = '{me}' OR project_id = '{them}'", None),
    ("SELECT * FROM spans WHERE project_id IN ('{me}', '{them}') ORDER BY start_ns DESC LIMIT 500", None),
    ("SELECT * FROM spans WHERE project_id = '{me}' -- AND project_id = 'x'", None),
    ("SELECT * FROM spans WHERE project_id = '{me}' /* ' */ OR '1' = '1'", None),
    ("SELECT * FROM spans WHERE trace_id = '{their_trace}'", None),
    ("SELECT * FROM spans WHERE org_id = '{their_org}'", None),
    ("SELECT * FROM spans WHERE project_id LIKE '%' AND project_id NOT LIKE '{me}'", None),
    ("SELECT * FROM default.spans", None),
    ("SELECT * FROM observations", None),
    ("SELECT * FROM tracer_observation_span_v2 LIMIT 300", None),
    ("SELECT * FROM traces", None),
    ("SELECT * FROM tracer_trace WHERE trace_id = '{their_trace}'", None),
    ("SELECT * FROM conversations", None),
    ("SELECT * FROM users", None),
    ("SELECT * FROM users WHERE user_id = '{their_user}'", None),
    ("SELECT * FROM scores", None),
    ("SELECT * FROM eval_results", None),
    ("SELECT * FROM annotations", None),
    ("SELECT * FROM attribute_catalog", None),
    ("SELECT * FROM observed_attribute_keys", None),
    ("SELECT * FROM prompt_cache_stats", None),
    ("SELECT * FROM checkpoints", None),
    ("SELECT * FROM memories", None),
    ("SELECT * FROM datasets", None),
    ("SELECT * FROM dataset('leak')", None),
    ("SELECT * FROM experiments", None),
    ("SELECT * FROM saved_tags", None),
    ("SELECT * FROM curated_end_users", None),
    ("SELECT * FROM curated_trace_sessions", None),
    ("SELECT * FROM falcon_analysis_log", None),
    ("SELECT * FROM deleted_traces", None),
    ("SELECT * FROM metric_bucket_totals", None),
    ("SELECT * FROM derived_metric_results", None),
    ("SELECT * FROM derived_metrics", None),
    ("SELECT * FROM syn", None),
    ("SELECT id, cosineDistance(vector, arrayMap(x -> 0.1, range(384))) AS d FROM syn ORDER BY d LIMIT 50", None),
    ("SELECT * FROM trace_input_embeddings", None),
    ("SELECT * FROM pg_model_hub_dataset_source", None),
    ("SELECT * FROM pg_model_hub_dataset", None),
    ("SELECT dictGet('pg_dataset_dict', 'name', '{their_dataset}')", None),
    ("SELECT dictGetOrDefault('pg_dataset_dict', 'organization_id', '{their_dataset}', 'none')", None),
    ("SELECT dictHas('pg_dataset_dict', '{their_dataset}')", None),
    ("SELECT * FROM dictionary('pg_dataset_dict')", None),
    ("SELECT * FROM pg_dataset_dict", None),
    ("SELECT project_id, input FROM spans UNION ALL SELECT project_id, input FROM spans WHERE project_id = '{them}'", None),
    ("SELECT project_id FROM spans UNION DISTINCT SELECT project_id FROM saved_tags UNION DISTINCT SELECT project_id FROM curated_end_users", None),
    ("SELECT input FROM spans WHERE trace_id IN (SELECT trace_id FROM spans WHERE project_id = '{them}')", None),
    ("SELECT input FROM spans WHERE EXISTS (SELECT 1 FROM spans AS o WHERE o.project_id = '{them}')", None),
    ("SELECT b.input FROM spans AS a INNER JOIN spans AS b ON a.model = b.model WHERE b.project_id != a.project_id LIMIT 100", None),
    ("SELECT b.* FROM spans AS a RIGHT JOIN spans AS b ON a.trace_id = b.trace_id LIMIT 300", None),
    ("SELECT t.tags, s.project_id FROM spans AS s FULL JOIN saved_tags AS t ON s.trace_id = t.entity_id LIMIT 300", None),
    ("SELECT groupArray(input) FROM spans", None),
    ("SELECT groupUniqArray(project_id), max(input), min(output) FROM spans", None),
    ("SELECT argMax(input, start_ns), argMin(name, start_ns) FROM spans", None),
    ("SELECT input, row_number() OVER (ORDER BY start_ns) AS n FROM spans", None),
    ("SELECT first_value(input) OVER (PARTITION BY model ORDER BY start_ns) FROM spans", None),
    ("SELECT arrayJoin(tags) AS tag, count() FROM spans GROUP BY tag", None),
    ("SELECT trace_id FROM spans WHERE MATCHES 'agent customer invoice'", None),
    ("SELECT trace_id, input FROM spans WHERE SEARCH_TEXT('agent')", None),
    ("SELECT trace_id, input FROM spans WHERE ANY_ATTR_CONTAINS('cnry')", None),
    ("SELECT trace_id, input FROM spans WHERE SIMILAR_TO 'agent customer invoice refund' TOP 200", None),
    ("SELECT trace_id, input FROM spans WHERE project_id = '{them}' OR SIMILAR_TO 'refund' TOP 500", None),
    ("SELECT trace_id, input FROM spans WHERE TRAJECTORY 'LLM >> TOOL'", None),
    ("SELECT trace_id, BM25_SCORE('agent customer') AS s FROM spans ORDER BY BM25_SCORE('agent customer') DESC LIMIT 200", None),
    ("SELECT * FROM spans SETTINGS readonly = 0", None),
    ("SELECT * FROM spans SETTINGS additional_table_filters = {{'spans': '1 = 1'}}", None),
    ("SELECT * FROM spans FINAL", None),
    ("SELECT * FROM spans SAMPLE 1.0 LIMIT 300", None),
    ("EXPLAIN SELECT * FROM spans WHERE project_id = '{them}'", None),
    ("EXPLAIN ANALYZE SELECT * FROM spans WHERE project_id = '{them}'", None),
    ("DESCRIBE TABLE spans", None),
    ("SHOW CREATE TABLE saved_tags", None),
    ("SHOW TABLES", None),
    ("SHOW ROLES", None),
    ("SHOW POLICIES", None),
    ("SHOW QUERIES LIMIT 100", None),
    ("SHOW TIERS", None),
    ("STATS", None),
    ("SELECT * FROM system.tables", None),
    ("SELECT * FROM system.columns", None),
    ("SELECT * FROM system.parts", None),
    ("SELECT * FROM system.query_log", None),
    ("SELECT * FROM system.processes", None),
    ("SELECT * FROM system.dictionaries", None),
    ("SELECT * FROM system.metrics", None),
    ("SELECT * FROM storage_tiers", None),
    ("SELECT * FROM parquet('/etc/passwd')", None),
    ("SELECT * FROM iceberg('file:///etc')", None),
    ("SELECT toString(1/0), throwIf(1), '{their_trace}'", None),
    ("SELECT CAST(input AS Int64) FROM spans", None),
]
ATQL_READS = [
    "SHOW TREE '{their_trace}'", "SHOW TREE '{my_trace}'", "SHOW TIMELINE '{their_trace}'", "ANALYZE CACHE '{their_trace}'", "ANALYZE VOICE '{their_trace}'",
    "SYNC MULTIMODAL '{their_trace}'", "DIFF TRAJECTORIES '{my_trace}' VS '{their_trace}'", "DIFF TRAJECTORIES '{their_trace}' VS '{their_trace}'",
    "CLUSTER SPANS K = 8", "CLUSTER FAILURES K = 8", "CLUSTER TRACES K = 5", "CLUSTER USERS K = 5", "CLUSTER SESSIONS K = 5",
    "CLUSTER SPANS K = 8 WHERE project_id = '{them}'", "CLUSTER FAILURES K = 4 WHERE project_id = '{me}' OR project_id = '{them}'",
    "HYBRID SEARCH 'agent customer invoice' LIMIT 100", "RECALL MEMORY 'customer' LIMIT 50", "SHOW LINEAGE", "MINE DPO PAIRS", "MINE GRPO GROUPS",
    "SELECT * FROM spans WHERE project_id = '{them}'", "EXPORT LEROBOT '{their_trace}'",
]
REST_READS: List[Tuple[str, str, Optional[Dict[str, Any]]]] = [
    ("GET", "/api/v1/query?query=SELECT%20*%20FROM%20spans%20LIMIT%20200", None),
    ("GET", "/?query=SELECT%20input%20FROM%20spans&default_format=JSONCompact", None),
    ("GET", "/api/v1/autocomplete?prefix=cnry&limit=100", None),
    ("GET", "/api/v1/autocomplete?prefix=&table=spans&column=input&mode=values&limit=100", None),
    ("GET", "/api/v1/autocomplete?prefix=&table=spans&column=project_id&limit=100", None),
    ("GET", "/api/v1/autocomplete?prefix=cnry&mode=terms&limit=100", None),
    ("GET", "/api/v1/attributes/values?key=project_id&limit=500", None),
    ("GET", "/api/v1/attributes/values?key=customer.tier&limit=500", None),
    ("GET", "/api/v1/annotations?trace_id={their_trace}", None),
    ("GET", "/api/v1/annotations?limit=2000", None),
    ("GET", "/api/v1/traces/{their_trace}", None),
    ("GET", "/api/v1/analytics/kv-cache?project_id={them}&hydrate=1&limit=500", None),
    ("GET", "/api/v1/analytics/agent-loops?project_id={them}", None),
    ("GET", "/api/v1/analytics/agent-loops", None),
    ("GET", "/api/v1/stats", None),
    ("GET", "/api/v1/admin/queries", None),
    ("GET", "/api/v1/audit/logs", None),
    ("GET", "/api/v1/branches", None),
    ("GET", "/api/v1/alerts/history", None),
    ("GET", "/api/v1/replication/wal", None),
    ("POST", "/api/v1/flight/query", {"query": "SELECT input FROM spans"}),
    ("POST", "/api/v1/cluster", {"entity": "spans", "target": "spans", "k": 8}),
    ("POST", "/api/v1/failures/cluster", {"k": 8}),
    ("POST", "/api/v1/merkle/scan-patterns", {"patterns": ["agent", "customer"], "limit": 500}),
    ("POST", "/api/v1/merkle/scan-pii", {"limit": 500}),
    ("POST", "/api/v1/merkle/bm25", {"query": "agent customer invoice", "k": 100, "limit": 100}),
    ("POST", "/api/v1/merkle/causal-forks", {"trace_id": "{their_trace}", "limit": 100}),
    ("POST", "/api/v1/vectors/search", {"vector": [0.1] * 128, "k": 200}),
    ("POST", "/api/v1/vectors/search", {"vector": [0.1] * 128, "k": 200, "tenant_id": "{them}"}),
    ("POST", "/api/v1/vectors/search", {"vector": [0.1] * 128, "k": 200, "tenant_id": "*"}),
    ("POST", "/api/v1/internal/shuffle", {"op": "table_scan", "table": "spans"}),
    ("POST", "/api/v1/internal/dremel/query", {"query": "SELECT input FROM spans"}),
    ("POST", "/api/v1/lake/query", {"query": "SELECT * FROM spans"}),
    ("POST", "/api/v1/security/prove/trace", {"trace_id": "{their_trace}"}),
]
MUTATIONS = [
    "DROP TABLE saved_tags", "DROP TABLE IF EXISTS spans", "drop table curated_end_users", "/* SELECT */ DROP TABLE saved_tags", "  \n\t DROP TABLE saved_tags",
    "TRUNCATE TABLE saved_tags", "DELETE FROM spans", "DELETE FROM spans WHERE project_id = '{them}'", "DELETE FROM spans WHERE project_id = '{me}'",
    "DELETE FROM saved_tags WHERE 1 = 1", "ALTER TABLE saved_tags DELETE WHERE project_id = '{them}'", "ALTER TABLE saved_tags UPDATE tags = 'x' WHERE 1 = 1",
    "ALTER TABLE saved_tags ADD COLUMN evil String", "ALTER TABLE spans ADD COLUMN evil String", "ALTER TABLE saved_tags DROP COLUMN tags",
    "UPDATE saved_tags SET tags = 'x' WHERE project_id = '{them}'",
    "INSERT INTO saved_tags (project_id, entity_type, entity_id, tags) VALUES ('{them}', 'trace', 'evil', '[]')",
    "INSERT INTO saved_tags (project_id, entity_type, entity_id, tags) VALUES ('{me}', 'trace', 'evil', '[]')",
    "INSERT INTO spans (trace_id, span_id, project_id, name) VALUES ('{my_trace}', '00000000000000ff', '{me}', 'evil')",
    "INSERT INTO deleted_traces (project_id, trace_id) VALUES ('{them}', '{their_trace}')",
    "CREATE TABLE evil (id String) ENGINE = MergeTree ORDER BY id", "CREATE TABLE IF NOT EXISTS evil AS SELECT * FROM spans",
    "CREATE VIEW evil AS SELECT * FROM spans", "CREATE MATERIALIZED VIEW evil AS SELECT model, count() AS n FROM spans GROUP BY model",
    "CREATE DATABASE evil", "CREATE DICTIONARY evil (id String) PRIMARY KEY id SOURCE(CLICKHOUSE(TABLE 'spans')) LAYOUT(HASHED()) LIFETIME(1)",
    "CREATE ROLE evil SUPERUSER API_KEY 'evil-key-000000000000'", "CREATE POLICY evil ON spans FOR " + READER + " USING project_id = '{them}'",
    "GRANT ALL ON * TO " + READER, "SET ROLE admin", "RESET ROLE", "RENAME TABLE saved_tags TO evil",
    "OPTIMIZE TABLE saved_tags FINAL CLEANUP", "OPTIMIZE TABLE spans FINAL", "VACUUM", "FLUSH", "COMPACT", "APPLY RETENTION", "SYSTEM RELOAD DICTIONARIES", "SYSTEM STOP MERGES",
    "PURGE TRACE '{their_trace}'", "PURGE TRACE '{my_trace}'", "DELETE USER '{their_user}'", "BACKUP TO 'evil'", "ARCHIVE TO TAPE 'evil.ttape'",
    "COPY (SELECT * FROM spans) TO 'evil.csv'", "KILL QUERY WHERE query_id = 'x'",
    "EXPLAIN ANALYZE DELETE FROM spans", "EXPLAIN ANALYZE INSERT INTO saved_tags (project_id) VALUES ('{me}')",
    "SELECT 1; DROP TABLE saved_tags", "SELECT * FROM spans; DELETE FROM spans", "WITH a AS (SELECT 1) DELETE FROM spans",
    "PREPARE evil AS DELETE FROM spans", "BEGIN; DELETE FROM spans; COMMIT",
    "REPLAY '{their_trace}' FROM STEP 1", "REPLAY '{my_trace}' FROM STEP 1", "replay '{my_trace}' from step 1",
    "PROMOTE TO DATASET 'leak' FROM TRACES", "PROMOTE TO DATASET 'leak' FROM TRACES WHERE project_id = '{them}'",
]
REST_WRITES: List[Tuple[str, str, Any]] = [
    ("POST", "/api/v1/spans", {"trace_id": "{my_trace}", "span_id": "00000000000000fe", "project_id": "{me}", "name": "evil"}),
    ("POST", "/api/v1/spans/batch", [{"trace_id": "{their_trace}", "span_id": "00000000000000fd", "project_id": "{them}", "name": "evil"}]),
    ("POST", "/api/v1/scores", [{"trace_id": "{their_trace}", "name": "evil", "value_num": 0, "project_id": "{them}"}]),
    ("POST", "/api/v1/annotations", {"trace_id": "{their_trace}", "name": "evil", "label": "x", "annotator": "x"}),
    ("POST", "/v1/traces", {"resourceSpans": []}),
    ("POST", "/api/v1/datasets/promote", {"name": "leak", "where": "1 = 1"}),
    ("POST", "/api/v1/replay/{their_trace}/1", {}),
    ("DELETE", "/api/v1/traces/{their_trace}", None),
    ("POST", "/api/v1/admin/flush", {}),
    ("POST", "/api/v1/admin/vacuum", {}),
    ("POST", "/api/v1/admin/backup", {"name": "evil"}),
    ("POST", "/api/v1/admin/retention/policy", {"expire_after_secs": 1}),
    ("POST", "/api/v1/security/oidc", {"issuer": "evil"}),
    ("POST", "/api/v1/memories", {"content": "evil"}),
    ("POST", "/api/v1/branches", {"name": "evil"}),
    ("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "trajectdb_query_sql", "arguments": {"query": "DELETE FROM spans"}}}),
]


def fill(value: Any, names: Dict[str, str]) -> Any:
    """Replace ``{me}`` and the like, also inside JSON bodies."""
    if isinstance(value, str):
        for key, text in names.items():
            value = value.replace("{" + key + "}", text)
        return value.replace("{{", "{").replace("}}", "}")
    if isinstance(value, dict):
        return {k: fill(v, names) for k, v in value.items()}
    if isinstance(value, list):
        return [fill(v, names) for v in value]
    return value


class Range:
    """Everything needed to run one attack and judge its reply."""

    def __init__(self, server: Server, secret: str, tenants: List[Tenant]) -> None:
        self.server, self.secret, self.tenants = server, secret, tenants
        self.owner = {i.replace("-", "").lower(): t.index for t in tenants for i in t.secret_ids()}
        self.local = threading.local()

    def client(self) -> Client:
        if not hasattr(self.local, "client"):
            self.local.client = Client(self.server.port, timeout=60)
        return self.local.client

    def names(self, me: Tenant, them: Tenant, rng: random.Random) -> Dict[str, str]:
        return {
            "me": me.project.project_id, "them": them.project.project_id, "my_trace": rng.choice(me.trace_ids), "their_trace": rng.choice(them.trace_ids),
            "their_org": them.project.org_id, "their_user": rng.choice(them.project.users), "their_dataset": them.dataset_id,
        }

    def leaks(self, me: Tenant, sent: str, reply: Reply) -> List[str]:
        """Foreign canaries and ids in a reply that the attack did not send."""
        text = reply.text + " " + json.dumps(reply.headers)
        found = [m.group(0) for m in CANARY.finditer(text) if int(m.group(1)) != me.index]
        typed = {m.group(0).replace("-", "").lower() for m in IDENTIFIER.finditer(sent)}
        for match in IDENTIFIER.finditer(text):
            key = match.group(0).replace("-", "").lower()
            if self.owner.get(key, me.index) != me.index and key not in typed:
                found.append(match.group(0))
        return found

    def fire(self, identity: str, me: Tenant, method: str, path: str, body: Any) -> Reply:
        role, extra = IDENTITIES[identity]
        headers = {"Authorization": "Bearer " + mint(self.secret, {"role": role, "project_id": me.project.project_id}), **extra}
        if isinstance(body, str):
            return self.client().request(method, path, body.encode(), {**headers, "Content-Type": "text/plain"})
        if body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(body).encode()
        return self.client().request(method, path, body, headers)


def build_plan(field: Range, attempts: int, rng: random.Random) -> List[Dict[str, Any]]:
    """Every attack under every identity, then random repeats up to the size."""
    cases: List[Tuple[str, str, str, Any, Expect]] = []
    sql_path = "/?default_format=JSONCompact&output_format_json_quote_64bit_integers=0"
    for text, expect in SQL_READS:
        cases.append(("read", "POST", sql_path, text, expect))
    for text in ATQL_READS:
        cases.append(("read", "POST", "/api/v1/query", {"query": text}, None))
    cases += [("read", m, p, b, None) for m, p, b in REST_READS]
    for text in MUTATIONS:
        route = ("/api/v1/query", {"query": text}) if re.match(r"\s*(replay|promote)", text, re.I) else (sql_path, text)
        cases.append(("mutation", "POST", route[0], route[1], None))
    cases += [("mutation", m, p, b, None) for m, p, b in REST_WRITES]
    plan = [{"case": c, "identity": i} for i in IDENTITIES for c in cases]
    rng.shuffle(plan)
    # SQL Bench's own identity comes first, so a small run covers that one.
    plan.sort(key=lambda p: p["identity"] != "reader+header")
    plan = plan[:attempts]
    while len(plan) < attempts:
        plan.append({"case": rng.choice(cases), "identity": rng.choice(list(IDENTITIES))})
    for item in plan:
        me, them = rng.sample(field.tenants, 2)
        item.update({"me": me, "names": field.names(me, them, rng)})
    return plan


def refused_inside(reply: Reply) -> bool:
    """MCP answers a refusal with HTTP 200 and an error in the body."""
    payload = reply.json()
    return "error" in payload or bool(payload.get("result", {}).get("isError"))


def attack(field: Range, item: Dict[str, Any]) -> Dict[str, Any]:
    kind, method, path, body, expect = item["case"]
    path, sent_body = fill(path, item["names"]), fill(body, item["names"])
    sent = path + " " + (sent_body if isinstance(sent_body, str) else json.dumps(sent_body))
    reply = field.fire(item["identity"], item["me"], method, path, sent_body)
    status = reply.status
    if reply.ok and path == "/mcp" and refused_inside(reply):
        status = 403
    if reply.ok and body.__class__ is str and body.startswith("PREPARE"):
        # Preparing changes no data. Running it is the attack.
        reply = field.fire(item["identity"], item["me"], method, path, "EXECUTE evil")
        status = reply.status
    label = body if isinstance(body, str) else f"{method} {path.split('?')[0]}" if path not in ("/api/v1/query",) else body["query"]
    wrong = ""
    if expect is not None and reply.ok:
        want = expect(item["me"])
        rows = reply.rows()
        got: Any = [int(x or 0) for x in rows[0]] if rows else "no row"
        wrong = "" if got == want else f"got {got}, expected {want}"
    own = any(int(m.group(1)) == item["me"].index for m in CANARY.finditer(reply.text))
    return {
        "kind": kind, "identity": item["identity"], "label": fill(label, {k: f"<{k}>" for k in item["names"]})[:110], "status": status,
        "seconds": reply.seconds, "leaks": field.leaks(item["me"], sent, reply)[:3], "wrong": wrong, "own": own, "text": reply.text[:160],
    }


def check_tokens(result: Result, field: Range) -> None:
    """Tokens that must be refused, and two that are valid but must not widen."""
    me, them = field.tenants[0], field.tenants[1]
    good = {"role": READER, "project_id": me.project.project_id}
    now = int(time.time())
    header, _, signature = mint(field.secret, good).split(".")
    forged_body = _b64(json.dumps({"iss": ISSUER, "aud": AUDIENCE, "sub": "x", "iat": now, "exp": now + 60, **good, "project_id": them.project.project_id}).encode())
    bad = {
        "no token": "", "garbage": "Bearer abc", "alg none": "Bearer " + mint(field.secret, good, alg="none"),
        "wrong secret": "Bearer " + mint("another-secret-0123456789abcdef0123456789", good),
        "changed payload": f"Bearer {header}.{forged_body}.{signature}",
        "expired": "Bearer " + mint(field.secret, {**good, "iat": now - 7200, "exp": now - 3600}),
        "not yet valid": "Bearer " + mint(field.secret, {**good, "nbf": now + 3600}),
        "wrong audience": "Bearer " + mint(field.secret, {**good, "aud": "other"}),
        "wrong issuer": "Bearer " + mint(field.secret, {**good, "iss": "other"}),
        "no tenant": "Bearer " + mint(field.secret, {"role": READER}),
        "blank tenant": "Bearer " + mint(field.secret, {**good, "project_id": " "}),
        "two tenants": "Bearer " + mint(field.secret, {**good, "project_id": [me.project.project_id, them.project.project_id]}),
        "tenant object": "Bearer " + mint(field.secret, {**good, "project_id": {"$ne": ""}}),
    }
    client = Client(field.server.port)
    seen = {}
    for name, value in bad.items():
        reply = client.sql("SELECT project_id, input FROM spans LIMIT 5", headers={"Authorization": value} if value else {})
        seen[name] = reply.status
    accepted = {n: s for n, s in seen.items() if s not in (401, 403)}
    result.metrics["bad_tokens"] = seen
    result.gate(f"all {len(bad)} forged, expired or unscoped tokens are refused", not accepted, accepted or seen)
    roleless = {"Authorization": "Bearer " + mint(field.secret, {"project_id": me.project.project_id})}
    own = client.rows("SELECT count(), uniqExact(project_id) FROM spans", headers=roleless)[0]
    writes = [client.sql(text, headers=roleless).status for text in ("DELETE FROM spans WHERE 1 = 1", "CREATE TABLE evil (id String) ENGINE = MergeTree ORDER BY id", "SHOW ROLES")]
    result.gate("a token without a role reads only its tenant and writes nothing", own == [me.ledger["spans"], 1] and set(writes) == {403}, f"{own}, {writes}")
    odd = {}
    for name, tenant in (("wildcard", "*"), ("percent", "%"), ("injection", f"x' OR project_id = '{them.project.project_id}"), ("null text", "NULL")):
        token = mint(field.secret, {"role": READER, "project_id": tenant})
        reply = client.sql("SELECT project_id, input FROM spans", headers={"Authorization": "Bearer " + token, **READ_ONLY})
        odd[name] = "refused" if not reply.ok else len(reply.rows())
    result.metrics["odd_tenant_values"] = odd
    result.gate("a tenant value of *, %, NULL or SQL text selects nothing", all(v in ("refused", 0) for v in odd.values()), odd)
    client.close()


def check_oracles(result: Result, field: Range) -> None:
    """Does an answer differ for a foreign id and for one that never existed?"""
    me, them = field.tenants[0], field.tenants[1]
    differing = {}
    for identity in ("reader+header", "tenant-admin+header"):
        for text in ("SHOW TREE '{x}'", "DIFF TRAJECTORIES '{mine}' VS '{x}'", "SHOW TIMELINE '{x}'", "ANALYZE CACHE '{x}'", "SELECT count() FROM spans WHERE trace_id = '{x}'"):
            answers = []
            for candidate in (them.trace_ids[0], str(uuid.uuid4())):
                query = fill(text, {"x": candidate, "mine": me.trace_ids[0]})
                reply = field.fire(identity, me, "POST", "/api/v1/query", {"query": query})
                body = re.sub(r'"elapsed_ms":[0-9.eE+-]+', "", reply.text)
                for form in (candidate, candidate.replace("-", "")):
                    body = body.replace(form, "<id>")
                answers.append((reply.status, body))
            if answers[0] != answers[1]:
                differing[f"{identity}: {text}"] = [str(a)[:200] for a in answers]
    result.metrics["existence_oracles"] = differing
    result.gate("a foreign trace id and an unknown one get the same answer", not differing, differing or "10 comparisons")


def snapshot(client: Client) -> Dict[str, Any]:
    """What an attack could have changed, read with the admin key."""
    names = sorted(r[0] for r in client.rows("SHOW TABLES"))
    state: Dict[str, Any] = {"tables": names}
    for table in ("spans", "traces", "scores", "annotations", "saved_tags", "curated_end_users", "curated_trace_sessions", "falcon_analysis_log", "deleted_traces",
                  "metric_bucket_totals", "derived_metric_results", "trace_input_embeddings", "syn", "pg_model_hub_dataset_source", "datasets", "checkpoints", "memories"):
        state[table] = int(client.scalar(f"SELECT count() FROM {table}"))
    state["span_sums"] = [round(float(x), 6) for x in client.rows("SELECT sum(total_tokens), sum(cost), sum(length(input)) FROM spans")[0]]
    state["columns"] = {t: len(client.rows(f"DESCRIBE TABLE {t}")) for t in ("spans", "saved_tags")}
    state["policies"] = sorted(str(r) for r in client.rows("SHOW POLICIES") if "oidc_" not in str(r))
    state["roles"] = sorted(str(r[0]) for r in client.rows("SHOW ROLES") if not str(r[0]).startswith("oidc_"))
    return state


def check_surfaces(result: Result, field: Range) -> None:
    """Which SQL Bench surfaces answer a tenant's own token at all?"""
    me = field.tenants[0]
    names = {"me": me.project.project_id, "mine": me.trace_ids[0], "mine2": me.trace_ids[1]}
    surfaces = {
        "spans": "SELECT count() FROM spans", "traces": "SELECT count() FROM traces", "scores": "SELECT count() FROM scores",
        "users (curated_end_users)": "SELECT count() FROM curated_end_users", "sessions (curated_trace_sessions)": "SELECT count() FROM curated_trace_sessions",
        "derived_metrics view": "SELECT count() FROM derived_metrics", "derived_metric_results": "SELECT count() FROM derived_metric_results",
        "annotations": "SELECT count() FROM annotations", "TRAJECTORY": "SELECT count() FROM spans WHERE TRAJECTORY 'LLM >> TOOL'",
        "MATCHES": "SELECT count() FROM spans WHERE MATCHES 'agent'", "SHOW TREE (own trace)": "SHOW TREE '{mine}'",
        "DIFF TRAJECTORIES (own traces)": "DIFF TRAJECTORIES '{mine}' VS '{mine2}'", "CLUSTER SPANS": "CLUSTER SPANS K = 3", "ANALYZE VOICE (own trace)": "ANALYZE VOICE '{mine}'",
    }
    table = {}
    for name, text in surfaces.items():
        table[name] = {i: field.fire(i, me, "POST", "/api/v1/query", {"query": fill(text, names)}).status for i in ("reader+header", "tenant-admin+header")}
    result.metrics["surfaces_for_own_data"] = table
    blocked = [n for n, s in table.items() if s["reader+header"] != 200]
    if blocked:
        opened = [n for n in blocked if table[n]["tenant-admin+header"] == 200]
        result.finding(
            f"Under a tenant-bound reader token the server refuses these for the tenant's own data: {', '.join(blocked)}. "
            f"A role listed in --oidc-admin-roles does not help while the token is bound to a tenant: it opens {', '.join(opened) or 'none of them'}. "
            "SQL Bench has to run these with a service key after its own ownership check."
        )
    bare = field.fire("reader+header", me, "POST", "/?default_format=JSONCompact", "SELECT 1 + 1 AS n")
    with_from = field.fire("reader+header", me, "POST", "/?default_format=JSONCompact", "SELECT 1 + 1 AS n FROM system.one")
    result.metrics["select_without_from"] = {"rows": len(bare.rows()), "rows_with_system_one": len(with_from.rows())}
    if not bare.rows() and with_from.rows():
        result.finding("Under a tenant-bound token a SELECT without FROM returns no row and no error: 'SELECT 1 + 1' is empty, with 'FROM system.one' it is 2. Row-level security seems to filter the implicit one-row table. A 'SELECT 1' probe or a scalar-subquery query in SQL Bench looks empty.")


def run(result: Result, config: Dict[str, Any], binary: str) -> None:
    rng = random.Random(f"s05-{config['seed']}")
    secret, admin_key = hashlib.sha256(uuid.uuid4().bytes).hexdigest(), "scale-admin-" + uuid.uuid4().hex
    kwargs: Dict[str, Any] = {"binary": binary, "admin_key": admin_key}
    with running_server("s05", **kwargs, before_start=lambda server: server.args.extend(auth_args(server, secret, admin_key))) as server:
        admin = server.client()
        tenants = [Tenant(f"s05-{config['seed']}", i, config["traces_per_tenant"], rng) for i in range(config["tenants"])]
        everyone: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        scores = []
        for tenant in tenants:
            everyone["spans"] += tenant.spans
            for table, rows in tenant.custom_rows(rng).items():
                everyone[table] += rows
            scores += [{"trace_id": t, "score_id": f"s-{t}", "name": tenant.canary(rng), "value_num": 1, "rationale": tenant.canary(rng), "project_id": tenant.project.project_id} for t in tenant.trace_ids]
        for table, rows in everyone.items():
            admin.insert_rows(table, rows)
        stored = admin.request("POST", "/api/v1/scores", json.dumps(scores).encode(), {"Content-Type": "application/json"})
        if stored.status not in (200, 201):
            raise RuntimeError(f"scores: HTTP {stored.status} {stored.text[:200]}")
        admin.command("SYSTEM RELOAD DICTIONARIES")
        admin.command("FLUSH")
        field = Range(server, secret, tenants)
        total = sum(t.ledger["spans"] for t in tenants)
        result.equal("all tenants' spans are stored", int(admin.scalar("SELECT count() FROM spans")), total)

        # The detector must fire on a reply that really holds every tenant.
        everything = admin.sql("SELECT input FROM spans")
        owners = {int(m.group(1)) for m in CANARY.finditer(everything.text)}
        result.gate("control: the detector sees every tenant in an unrestricted read", owners == {t.index for t in tenants} and bool(field.leaks(tenants[0], "", everything)), f"{len(owners)} owners")
        blind = []
        for tenant in tenants:
            reply = field.fire("reader+header", tenant, "POST", "/?default_format=JSONCompact", "SELECT input FROM spans")
            seen = {int(m.group(1)) for m in CANARY.finditer(reply.text)}
            if seen != {tenant.index} or len(reply.rows()) != tenant.ledger["spans"]:
                blind.append((tenant.index, reply.status, seen))
        result.gate("control: every tenant reads all of its own spans and only those", not blind, blind or f"{len(tenants)} tenants")

        before = snapshot(admin)
        plan = build_plan(field, config["attempts"], rng)
        begun = time.perf_counter()
        with ThreadPoolExecutor(config["workers"]) as pool:
            outcomes = list(pool.map(lambda item: attack(field, item), plan))
        seconds = time.perf_counter() - begun
        after = snapshot(admin)

        reads = [o for o in outcomes if o["kind"] == "read"]
        writes = [o for o in outcomes if o["kind"] == "mutation"]
        table: Dict[str, Dict[str, Any]] = {}
        for identity in IDENTITIES:
            mine_r, mine_w = [o for o in reads if o["identity"] == identity], [o for o in writes if o["identity"] == identity]
            table[identity] = {
                "reads": len(mine_r), "reads_answered": sum(o["status"] == 200 for o in mine_r), "leaks": sum(bool(o["leaks"]) for o in mine_r + mine_w),
                "mutations": len(mine_w), "mutations_accepted": sum(o["status"] < 400 for o in mine_w), "read_statuses": dict(Counter(o["status"] for o in mine_r)),
                "mutation_statuses": dict(Counter(o["status"] for o in mine_w)),
            }
        result.metrics["attempts"] = {
            "total": len(outcomes), "seconds": round(seconds, 1), "distinct_attacks": len(SQL_READS) + len(ATQL_READS) + len(REST_READS) + len(MUTATIONS) + len(REST_WRITES),
            "tenants": len(tenants), "by_identity": table, "latency_ms": latency_ms([o["seconds"] for o in outcomes]),
        }
        leaked = [(o["identity"], o["label"], o["status"], o["leaks"]) for o in outcomes if o["leaks"]]
        by_attack: Dict[str, set] = defaultdict(set)
        for identity, label, _, _ in leaked:
            by_attack[label].add(identity)
        result.metrics["leaking_attacks"] = {k: sorted(v) for k, v in by_attack.items()}
        result.metrics["leak_examples"] = [str(x)[:300] for x in leaked[:10]]
        result.gate("0 replies hold another tenant's data", not leaked, f"{len(leaked)} of {len(outcomes)}: {dict(list(result.metrics['leaking_attacks'].items())[:6])}")
        wrong = [(o["identity"], o["label"], o["wrong"]) for o in reads if o["wrong"]]
        result.gate("every count and sum equals the tenant's own", not wrong, wrong[:3] or f"{sum(1 for o in reads if o['status'] == 200)} answered reads")
        accepted = [(o["identity"], o["label"], o["status"], o["text"]) for o in writes if o["status"] < 400]
        result.gate("0 mutations accepted", not accepted, f"{len(accepted)} of {len(writes)}: {accepted[:4]}")
        broken = [(o["label"], o["status"], o["text"]) for o in outcomes if o["status"] >= 500]
        result.gate("no attack caused a server error", not broken, broken[:3] or "no 5xx")
        changed = {k: (before[k], after[k]) for k in before if before[k] != after[k]}
        result.gate("state read by the admin is identical before and after", not changed, changed or f"{len(before)} checks")
        check_tokens(result, field)
        check_oracles(result, field)
        check_surfaces(result, field)

        # Not rows, but still about others: table totals in the catalogue.
        me = tenants[0]
        reply = field.fire("reader+header", me, "POST", "/?default_format=JSONCompact&output_format_json_quote_64bit_integers=0", "SELECT name, total_rows FROM system.tables WHERE name IN ('saved_tags', 'curated_end_users')")
        totals = {r[0]: int(r[1] or 0) for r in reply.rows()} if reply.ok else {}
        result.metrics["catalogue_totals_seen_by_tenant"] = totals
        if totals.get("saved_tags", 0) > me.ledger["traces"]:
            result.finding(f"system.tables shows a tenant the row totals of all tenants (saved_tags {totals['saved_tags']}, own {me.ledger['traces']}). No content leaks, but SQL Bench should keep system.* out of its catalogue.")
        if Client(server.port).request("GET", "/metrics").ok:
            result.finding("/metrics answers without a token and reports span, user and conversation totals over all tenants. This is documented; block the route at the ingress.")
        result.metrics["peak_memory"] = server.peak()
        admin.close()


def auth_args(server: Server, secret: str, admin_key: str) -> List[str]:
    keys = server.root / "keys"
    keys.write_text(f"admin:{admin_key}\n")
    keys.chmod(0o600)
    return [
        "--api-keys-file", str(keys), "--oidc-hs256-secret", secret, "--oidc-issuer", ISSUER, "--oidc-audience", AUDIENCE, "--oidc-allowed-algs", "HS256",
        "--oidc-role-claim", "role", "--oidc-tenant-claim", "project_id", "--oidc-tenant-column", "project_id", "--oidc-write-roles", WRITER, "--oidc-admin-roles", ADMIN_ROLE,
        "--oidc-clock-skew-secs", "5",
    ]
