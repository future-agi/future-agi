"""Deterministic test data, and the answers the database must give for it.

Every generator is a pure function of its seed and returns, next to the rows,
a ledger computed on the client. Suites compare query results to the ledger,
never to another query.
"""

from __future__ import annotations

import json
import math
import operator
import random
import re
import time
import uuid
from array import array
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from harness import MAX_CHUNK_BYTES, encode_row

try:
    import numpy as np  # optional: only makes the reference search faster
except ImportError:
    np = None

NAMESPACE = uuid.UUID("6f1c1a52-3a53-4a7e-9d5e-0f6a6d1f2b11")
# name, provider, USD per million input and output tokens
MODELS = (
    ("gpt-4o", "openai", 2.5, 10.0),
    ("claude-sonnet-5-6", "anthropic", 3.0, 15.0),
    ("gemini-2.5-pro", "google", 1.25, 10.0),
    ("gpt-4o-mini", "openai", 0.15, 0.6),
)
TOOLS = ("bash", "sql_query", "web_search", "stripe_invoices")
ERRORS = ("StripeCardError: card declined", "RateLimitError: 429 too many requests", "ToolTimeout: no answer in 30s")
TIERS = ("free", "team", "enterprise")
WORDS = (
    "agent customer invoice refund latency schema vector tenant deploy rollback "
    "summary retrieve context policy checkout webhook token budget retry cache "
    "answer question order shipment account ticket priority region quota export"
).split()
# Tags that differ only in case: the application filters them case-sensitively.
TAG_EXACT, TAG_LOWER = "VIP", "vip"


def stable_uuid(*parts: Any) -> str:
    return str(uuid.uuid5(NAMESPACE, ":".join(map(str, parts))))


def time_text(ns: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(ns // 10**9)) + f".{ns % 10**9:09d}"


# -- spans --------------------------------------------------------------------


class Project:
    def __init__(self, seed: str, index: int, users: int = 200, sessions: int = 500) -> None:
        self.project_id = stable_uuid(seed, "project", index)
        self.org_id = stable_uuid(seed, "org", index)
        self.users = [stable_uuid(seed, "user", index, i) for i in range(users)]
        self.sessions = [stable_uuid(seed, "session", index, i) for i in range(sessions)]

    def curated_rows(self) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        base = {"project_id": self.project_id, "org_id": self.org_id, "version": 1, "is_deleted": 0}
        users = [
            {**base, "end_user_id": u, "user_id_type": "email", "metadata": json.dumps({"plan": TIERS[i % 3]})}
            for i, u in enumerate(self.users)
        ]
        return users, [{**base, "trace_session_id": s} for s in self.sessions]


def new_ledger() -> Dict[str, Any]:
    return {
        "spans": 0, "traces": 0, "tokens": 0, "cost_micro": 0, "errors": 0, "roots": 0,
        "vip": 0, "vip_errors": 0, "stripe": 0, "bash_error_after_llm": 0,
        "model_spans": Counter(), "model_cost_micro": Counter(), "hour_spans": Counter(),
        "user_spans": Counter(), "session_spans": Counter(), "tier_spans": Counter(), "kind_spans": Counter(),
    }


def merge_ledgers(ledgers: Sequence[Dict[str, Dict[str, Any]]]) -> Dict[str, Dict[str, Any]]:
    """Add up ``{project_id: ledger}`` maps."""
    out: Dict[str, Dict[str, Any]] = defaultdict(new_ledger)
    for ledger in ledgers:
        for project_id, part in ledger.items():
            total = out[project_id]
            for key, value in part.items():
                if isinstance(value, Counter):
                    total[key].update(value)
                else:
                    total[key] += value
    return dict(out)


def _sentence(rng: random.Random, words: int) -> str:
    return " ".join(rng.choices(WORDS, k=words))


def make_trace(rng: random.Random, project: Project, start_ns: int, version: int, ledger: Dict[str, Any], release: str = "") -> List[Dict[str, Any]]:
    """One agent trace in the shape the collector's converter writes.

    A root agent span, then a chain of LLM, tool and retriever steps. About
    1 step in 12 fails.
    """
    trace_id = str(uuid.UUID(int=rng.getrandbits(128) | 1))
    user, session = rng.choice(project.users), rng.choice(project.sessions)
    tier = rng.choice(TIERS)
    tag = rng.choice((TAG_EXACT, TAG_LOWER, "beta"))
    steps = rng.randint(3, 17)
    root_id = f"{rng.getrandbits(64) | 1:016x}"
    parent = root_id
    clock = start_ns
    rows: List[Dict[str, Any]] = []
    llm_seen = matched = False
    for step in range(steps + 1):
        root = step == 0
        kind = "agent" if root else rng.choices(("llm", "tool", "retriever"), (5, 4, 1))[0]
        duration = rng.randint(5, 4000) * 1_000_000
        failed = not root and rng.random() < 1 / 12
        error = rng.choice(ERRORS) if failed else ""
        model, provider, price_in, price_out = rng.choice(MODELS)
        prompt = completion = micro = 0
        name, attrs = "support-agent", {}
        if kind == "llm":
            prompt, completion = rng.randint(200, 8000), rng.randint(20, 900)
            # USD per million tokens is micro-USD per token; keep an integer.
            micro = int(prompt * price_in + completion * price_out)
            name = "chat"
            attrs = {"gen_ai.system": provider, "gen_ai.request.model": model, "gen_ai.operation.name": "chat"}
        elif kind == "tool":
            name = rng.choice(TOOLS)
            attrs = {"tool.name": name, "tool.call.id": f"call_{rng.getrandbits(40):x}"}
        elif kind == "retriever":
            name = "search_docs"
            attrs = {"retrieval.source": "kb"}
        if kind == "tool" and name == "bash" and failed and llm_seen:
            matched = True
        llm_seen = llm_seen or kind == "llm"
        span_id = root_id if root else f"{rng.getrandbits(64) | 1:016x}"
        rows.append({
            "project_id": project.project_id, "org_id": project.org_id, "observation_type": kind,
            "service_name": "checkout-agent", "trace_id": trace_id, "id": span_id,
            "parent_span_id": "" if root else parent, "name": name,
            "start_time": time_text(clock), "end_time": time_text(clock + duration),
            "latency_ms": duration // 1_000_000,
            "end_user_id": user, "trace_session_id": session, "environment": "production",
            "release": release or "2026.12", "status": "ERROR" if failed else "OK", "status_message": error,
            "model": model if kind == "llm" else "", "provider": provider if kind == "llm" else "",
            "gen_ai_system": provider if kind == "llm" else "", "gen_ai_operation": "chat" if kind == "llm" else "",
            "operation_name": kind, "prompt_tokens": prompt, "completion_tokens": completion,
            "total_tokens": prompt + completion, "cost": micro / 1e6,
            "attrs_string": {**attrs, "customer.tier": tier, "session.locale": "en-IN", "step": f"s{step}"},
            "attrs_number": {"llm.temperature": 0.2, "queue.ms": float(rng.randint(0, 50))},
            "attrs_bool": {"llm.stream": 1}, "attributes_extra": {},
            "resource_attrs": {"service.name": "checkout-agent", "telemetry.sdk.language": "python"},
            "metadata": {}, "input": _sentence(rng, 40), "output": error or _sentence(rng, 25),
            "tags": [tag, "checkout"], "events": [], "semconv_source": "otel_genai",
            "ingested_at_ns": version, "_version": version, "is_deleted": 0,
        })
        ledger["spans"] += 1
        ledger["tokens"] += prompt + completion
        ledger["cost_micro"] += micro
        ledger["errors"] += failed
        ledger["stripe"] += error.startswith("Stripe")
        ledger["kind_spans"][kind] += 1
        ledger["hour_spans"][clock // (3600 * 10**9)] += 1
        ledger["user_spans"][user] += 1
        ledger["session_spans"][session] += 1
        ledger["tier_spans"][tier] += 1
        if kind == "llm":
            ledger["model_spans"][model] += 1
            ledger["model_cost_micro"][model] += micro
        if tag == TAG_EXACT:
            ledger["vip"] += 1
            ledger["vip_errors"] += failed
        # Tools hang off the model call before them; the rest off the root.
        parent = span_id if kind == "llm" else root_id
        clock += duration + 1_000_000
    ledger["traces"] += 1
    ledger["roots"] += 1
    ledger["bash_error_after_llm"] += matched
    return rows


def span_batch(
    seed: str, batch: int, spans: int, projects: Sequence[Project], weights: Sequence[float],
    now_ns: int, days: float = 7.0, release: str = "", max_bytes: int = MAX_CHUNK_BYTES,
) -> Tuple[bytes, int, Dict[str, Dict[str, Any]], List[Tuple[str, str, int]]]:
    """Whole traces until ``spans`` rows or ``max_bytes`` are reached.

    Returns the insert body, its rows, ``{project_id: ledger}`` and the
    ``(project_id, trace_id, spans)`` of every trace in it.
    """
    rng = random.Random(f"{seed}:{batch}")
    ledgers: Dict[str, Dict[str, Any]] = defaultdict(new_ledger)
    lines: List[bytes] = []
    traces: List[Tuple[str, str, int]] = []
    size = 0
    window = int(days * 86400 * 10**9)
    while len(lines) < spans:
        project = rng.choices(projects, weights)[0]
        scratch = new_ledger()
        rows = make_trace(rng, project, now_ns - rng.randrange(window), now_ns, scratch, release)
        encoded = [encode_row(row) for row in rows]
        grown = size + sum(map(len, encoded)) + len(encoded)
        if grown > max_bytes:
            break
        size = grown
        lines += encoded
        traces.append((project.project_id, rows[0]["trace_id"], len(rows)))
        ledgers[project.project_id] = merge_ledgers(
            [{project.project_id: ledgers[project.project_id]}, {project.project_id: scratch}]
        )[project.project_id]
    return b"\n".join(lines), len(lines), dict(ledgers), traces


def write_span_batches(job: Dict[str, Any]) -> Dict[str, Any]:
    """Worker process: generate batches ``job['batches']`` into files.

    Bodies go to disk before the clock starts, so a suite times the database
    and not this generator.
    """
    projects = [Project(job["seed"], i) for i in job["projects"]]
    files, ledgers, traces = [], [], []
    for batch in job["batches"]:
        body, rows, ledger, batch_traces = span_batch(
            job["seed"], batch, job["spans"], projects, job["weights"], job["now_ns"],
            job.get("days", 7.0), release=job.get("release_prefix", "") and f"{job['release_prefix']}{batch}",
        )
        if job.get("unsketched"):
            # Same rows, but of a kind the server builds no text sketch for.
            body = re.sub(rb'"observation_type":"\w+"', b'"observation_type":"chain"', body).replace(b'"status":"ERROR"', b'"status":"OK"')
        path = Path(job["folder"]) / f"{job['name']}-{batch:06d}.ndjson"
        path.write_bytes(body)
        files.append({"path": str(path), "rows": rows, "bytes": len(body), "key": f"{job['seed']}-{job['name']}-{batch}", "batch": batch})
        ledgers.append(ledger)
        traces += batch_traces if job.get("keep_traces") else []
    return {"files": files, "ledger": merge_ledgers(ledgers), "traces": traces}


# -- vectors ------------------------------------------------------------------


class VectorSource:
    """Clustered float32 vectors, closer to text embeddings than pure noise."""

    POOL = 1 << 16

    def __init__(self, seed: str, dim: int, clusters: int = 64) -> None:
        self.rng = random.Random(f"{seed}:{dim}")
        self.dim = dim
        gauss = self.rng.gauss
        self.pool = [gauss(0.0, 1.0) for _ in range(self.POOL + dim)]
        self.centers = [[gauss(0.0, 1.0) for _ in range(dim)] for _ in range(clusters)]

    def text(self) -> str:
        """One vector as a JSON array with six decimals."""
        center = self.rng.choice(self.centers)
        offset = self.rng.randrange(self.POOL)
        noise = self.pool[offset : offset + self.dim]
        scale = self.rng.uniform(0.5, 0.9)
        return "[" + ",".join(["%.6f" % (c + scale * n) for c, n in zip(center, noise)]) + "]"


def to_float32(text: str) -> array:
    """Round exactly as a Float32 column does."""
    return array("f", json.loads(text))


_sumprod = getattr(math, "sumprod", None)


def dot(a: Sequence[float], b: Sequence[float]) -> float:
    if _sumprod is not None:
        return _sumprod(a, b)
    return math.fsum(map(operator.mul, a, b))


class ReferenceIndex:
    """Exact cosine search on the client: the ground truth for recall."""

    def __init__(self, dim: int) -> None:
        self.dim = dim
        self.ids: List[str] = []
        self.flat = array("f")
        self._norms: List[float] = []
        self._matrix: Any = None

    def add(self, row_id: str, vector: array) -> None:
        self.ids.append(row_id)
        self.flat.extend(vector)
        self._matrix = None

    def add_flat(self, ids: Sequence[str], flat: array) -> None:
        self.ids.extend(ids)
        self.flat.extend(flat)
        self._matrix = None

    def vector(self, position: int) -> array:
        return self.flat[position * self.dim : (position + 1) * self.dim]

    def distances(self, query: array) -> List[float]:
        if np is not None:
            if self._matrix is None:
                raw = np.frombuffer(self.flat, dtype=np.float32).reshape(-1, self.dim).astype(np.float64)
                self._matrix = raw / np.linalg.norm(raw, axis=1, keepdims=True)
            q = np.asarray(query, dtype=np.float64)
            return list(1.0 - self._matrix @ (q / np.linalg.norm(q)))
        if len(self._norms) != len(self.ids):
            self._norms = []
            for i in range(len(self.ids)):
                v = self.vector(i).tolist()
                self._norms.append(math.sqrt(dot(v, v)))
        q = query.tolist()
        q_norm = math.sqrt(dot(q, q))
        flat, dim = self.flat, self.dim
        return [
            1.0 - dot(flat[i * dim : (i + 1) * dim].tolist(), q) / (norm * q_norm)
            for i, norm in enumerate(self._norms)
        ]

    def top(self, query: array, k: int, skip: Optional[set] = None) -> List[Tuple[float, str]]:
        scored = zip(self.distances(query), self.ids)
        if skip:
            scored = (pair for pair in scored if pair[1] not in skip)  # type: ignore[assignment]
        return sorted(scored)[:k]


def recall_at(got: Sequence[Tuple[float, str]], truth: Sequence[Tuple[float, str]], k: int, tolerance: float = 1e-6) -> float:
    """Share of the true top ``k`` found.

    A returned row that is not in the reference list still counts when its
    distance ties with the k-th true one: Float32 arithmetic may swap those.
    """
    if not truth:
        return 1.0
    wanted = {row_id for _, row_id in truth[:k]}
    limit = truth[min(k, len(truth)) - 1][0] + tolerance
    hits = sum(1 for distance, row_id in got[:k] if row_id in wanted or distance <= limit)
    return min(hits, len(wanted)) / len(wanted)


def write_vector_batches(job: Dict[str, Any]) -> Dict[str, Any]:
    """Worker process: one knowledge base of ``syn`` rows as insert files.

    The float32 values go to a binary file next to them, for the reference
    search.
    """
    org, base = job["org"], job["base"]
    source = VectorSource(f"{job['seed']}:{org}:{base}", job["dim"])
    folder = Path(job["folder"])
    files: List[Dict[str, Any]] = []
    lines: List[str] = []
    size = 0
    flat = array("f")

    def flush() -> None:
        nonlocal lines, size
        if not lines:
            return
        path = folder / f"syn-{org}-{base}-{len(files):05d}.ndjson"
        path.write_text("\n".join(lines))
        files.append({"path": str(path), "rows": len(lines), "bytes": size, "key": f"{job['seed']}-syn-{org}-{base}-{len(files)}", "batch": len(files)})
        lines, size = [], 0

    for i in range(job["rows"]):
        text = source.text()
        flat.extend(to_float32(text))
        line = (
            f'{{"organization_id":"{org}","eval_id":"{base}","file_id":"file-{i // 50}",'
            f'"chunk_id":"chunk-{i}","id":"{org}/{base}/{i}","item_id":"item-{i}",'
            f'"chunk_text":"{WORDS[i % len(WORDS)]} {WORDS[(i * 7) % len(WORDS)]} section {i}",'
            f'"vector":{text},"metadata_json":"{{}}","_version":1,"is_deleted":0}}'
        )
        if size + len(line) + 1 > MAX_CHUNK_BYTES or len(lines) >= job["batch_rows"]:
            flush()
        lines.append(line)
        size += len(line) + 1
    flush()
    vectors = folder / f"vectors-{org}-{base}.f32"
    vectors.write_bytes(flat.tobytes())
    return {"org": org, "base": base, "files": files, "vectors": str(vectors), "rows": job["rows"]}


def load_reference(dim: int, parts: Sequence[Dict[str, Any]]) -> ReferenceIndex:
    """The reference index over the results of ``write_vector_batches``."""
    index = ReferenceIndex(dim)
    for part in parts:
        flat = array("f")
        flat.frombytes(Path(part["vectors"]).read_bytes())
        index.add_flat([f"{part['org']}/{part['base']}/{i}" for i in range(part["rows"])], flat)
    return index
