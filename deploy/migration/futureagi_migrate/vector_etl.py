"""Lossless ClickHouse vector export and TrajectDB JSONEachRow loading."""
from __future__ import annotations
import base64, hashlib, json, math, struct
from dataclasses import dataclass
from typing import Any, Iterable, Iterator, Mapping, Protocol
MAX_CHUNK_BYTES = 3_500_000

class RowSource(Protocol):
    def __iter__(self) -> Iterator[Mapping[str, Any]]: ...
class Loader(Protocol):
    def load_json_each_row(self, table: str, payload: bytes) -> Any: ...

# A key of the old Nested metadata became a column of its own: the tenant of a
# vector (organization_id) was only kept there. These never do: they decide whose
# row it is and whether it counts, and stay in metadata_json.
_OWN_COLUMNS = frozenset({"project_id", "org_id", "ingested_at_ns", "is_deleted", "_version", "_peerdb_version", "_peerdb_is_deleted"})
def _set_column(row: dict[str, Any], key: Any, value: Any) -> None:
    if key is not None and str(key).lower() not in _OWN_COLUMNS: row.setdefault(str(key), value)
def _nested_to_metadata(row: dict[str, Any]) -> dict[str, Any]:
    """Flatten CH Nested(key,value) while retaining a lossless JSON metadata copy."""
    for key in ("metadata", "attributes", "metadata_nested"):
        value = row.get(key)
        if isinstance(value, dict) and {"key", "value"} <= set(value):
            keys, values = value["key"], value["value"]
            for k, v in zip(keys if isinstance(keys, list) else [keys], values if isinstance(values, list) else [values]):
                _set_column(row, k, v)
            row["metadata_json"] = json.dumps({str(k): v for k, v in zip(keys, values)}, sort_keys=True, separators=(",", ":"))
            row.pop(key, None)
            return row
        if isinstance(value, list) and value and all(isinstance(x, dict) for x in value):
            metadata = {str(x.get("key")): x.get("value") for x in value if x.get("key") is not None}
            for k, v in metadata.items(): _set_column(row, k, v)
            row["metadata_json"] = json.dumps(metadata, sort_keys=True, separators=(",", ":"))
            row.pop(key, None)
            return row
    if "metadata_json" not in row:
        row["metadata_json"] = "{}"
    return row

def _float32(value: Any) -> float:
    return struct.unpack("!f", struct.pack("!f", float(value)))[0]
def preserve_float32(values: Iterable[Any]) -> list[float]:
    return [_float32(v) for v in values]
def normalize_vector(row: dict[str, Any]) -> dict[str, Any]:
    row = _nested_to_metadata(dict(row))
    for key in ("vector", "embedding", "centroid"):
        value = row.get(key)
        if isinstance(value, (list, tuple)):
            row[key] = preserve_float32(value)
            row.setdefault("vector_dim", len(value))
    return row

def canonical_json(row: Mapping[str, Any]) -> bytes:
    return (json.dumps(normalize_vector(dict(row)), sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n").encode()

def iter_json_each_row(rows: Iterable[Mapping[str, Any]], max_bytes: int = MAX_CHUNK_BYTES) -> Iterator[bytes]:
    if max_bytes <= 0 or max_bytes > MAX_CHUNK_BYTES: raise ValueError(f"chunk size must be 1..{MAX_CHUNK_BYTES} bytes")
    buf = bytearray()
    for row in rows:
        line = canonical_json(row)
        if len(line) > max_bytes: raise ValueError("single vector row exceeds chunk limit")
        if buf and len(buf) + len(line) > max_bytes:
            yield bytes(buf); buf.clear()
        buf.extend(line)
    if buf: yield bytes(buf)

def flatten_rows(rows: Iterable[Mapping[str, Any]]) -> Iterator[dict[str, Any]]:
    for row in rows: yield normalize_vector(dict(row))

def load_rows(table: str, rows: Iterable[Mapping[str, Any]], loader: Loader, max_bytes: int = MAX_CHUNK_BYTES) -> int:
    count = 0
    for payload in iter_json_each_row(rows, max_bytes):
        loader.load_json_each_row(table, payload)
        count += payload.count(b"\n")
    return count

def vector_bytes(values: Iterable[Any]) -> bytes:
    return b"".join(struct.pack("<f", _float32(v)) for v in values)
def vector_sha256(values: Iterable[Any]) -> str: return hashlib.sha256(vector_bytes(values)).hexdigest()
def cosine(a: Iterable[float], b: Iterable[float]) -> float:
    aa, bb = list(a), list(b)
    if len(aa) != len(bb): return float("nan")
    den = math.sqrt(sum(x*x for x in aa) * sum(x*x for x in bb))
    return sum(x*y for x,y in zip(aa,bb)) / den if den else 0.0

def top_k_reference(query: Iterable[float], rows: Iterable[Mapping[str, Any]], k: int = 10, vector_field: str = "vector") -> list[str]:
    q = list(query); scored = []
    for row in rows:
        vector = row.get(vector_field) or row.get("embedding") or row.get("centroid")
        if vector is not None: scored.append((cosine(q, vector), str(row.get("id", row.get("item_id", "")))))
    return [x[1] for x in sorted(scored, key=lambda x: (-x[0], x[1]))[:k]]
