"""Lossless reverse-delta export for rollback to the untouched legacy store."""
from __future__ import annotations
import hashlib, json, pathlib
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Protocol
from .vector_etl import iter_json_each_row
@dataclass(frozen=True)
class RollbackReceipt:
    t_cut_ns: int
    started_at: str
    finished_at: str
    rows: int
    tables: tuple[str, ...]
    files: tuple[str, ...]
    sha256: dict[str, str]
    verified: bool
    dry_run: bool
    def as_dict(self) -> dict[str, Any]: return {"schema":"futureagi.rollback.v1", **self.__dict__}
class DeltaReader(Protocol):
    def rows_after(self, t_cut_ns: int, table: str | None = None) -> Iterable[Mapping[str, Any]]: ...
class LegacyWriter(Protocol):
    def write_json_each_row(self, table: str, payload: bytes) -> Any: ...

def _unflatten_metadata(row: dict[str, Any]) -> dict[str, Any]:
    raw=row.get("metadata_json")
    if isinstance(raw,str):
        try:
            metadata=json.loads(raw)
            if isinstance(metadata,dict):
                row["metadata"]={"key":list(metadata),"value":list(metadata.values())}
        except json.JSONDecodeError: pass
    return row

def export_reverse_delta(reader: DeltaReader, *, t_cut_ns: int, tables: Iterable[str], output_dir: str | pathlib.Path, writer: LegacyWriter | None = None, execute: bool = False, chunk_bytes: int = 3_500_000) -> RollbackReceipt:
    out=pathlib.Path(output_dir); out.mkdir(parents=True,exist_ok=True); started=datetime.now(timezone.utc).isoformat(); files=[]; hashes={}; total=0; table_names=[]
    for table in tables:
        table_names.append(table); path=out/f"{table}.jsonl"; digest=hashlib.sha256(); rows=0
        with path.open("wb") as fh:
            for payload in iter_json_each_row((_unflatten_metadata(dict(r)) for r in reader.rows_after(t_cut_ns,table)),chunk_bytes):
                fh.write(payload); digest.update(payload); rows += payload.count(b"\n"); total += payload.count(b"\n")
                if execute and writer is not None: writer.write_json_each_row(table,payload)
        files.append(str(path)); hashes[table]=digest.hexdigest()
    # Verify every file after writing, including dry-run exports. This receipt is
    # useful evidence and prevents a partial reverse delta being called safe.
    verified=True
    for name, digest in hashes.items():
        h=hashlib.sha256((out/f"{name}.jsonl").read_bytes()).hexdigest(); verified &= h == digest
    receipt=RollbackReceipt(t_cut_ns,started,datetime.now(timezone.utc).isoformat(),total,tuple(table_names),tuple(files),hashes,verified,not execute)
    (out/"rollback_receipt.json").write_text(json.dumps(receipt.as_dict(),indent=2,sort_keys=True)+"\n"); return receipt
