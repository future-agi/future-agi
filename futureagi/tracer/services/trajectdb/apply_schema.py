"""Idempotent HTTP schema applier for TrajectDB.

The applier deliberately uses only the database's HTTP endpoint so it works in
minimal management images. Each numbered SQL file is sent statement by
statement. A checksum row is written only after every statement returns HTTP
200. ``--dry-run`` prints the plan, while ``--validate`` checks that all files
are readable and syntactically split without changing the database.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

try:
    import blake3  # type: ignore
except ImportError:  # pragma: no cover
    blake3 = None

DEFAULT_SCHEMA_DIR = Path(__file__).with_name("schema")
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def checksum(data: bytes) -> tuple[str, str]:
    if blake3 is not None:
        return "blake3", blake3.blake3(data).hexdigest()
    return "sha256", hashlib.sha256(data).hexdigest()


def split_statements(sql: str) -> list[str]:
    """Split SQL while respecting quoted strings and line/block comments."""
    out: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    line_comment = False
    block_comment = False
    i = 0
    while i < len(sql):
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < len(sql) else ""
        if line_comment:
            buf.append(ch)
            if ch == "\n":
                line_comment = False
            i += 1
            continue
        if block_comment:
            buf.append(ch)
            if ch == "*" and nxt == "/":
                buf.append(nxt)
                i += 2
                block_comment = False
            else:
                i += 1
            continue
        if quote:
            buf.append(ch)
            if ch == quote:
                if nxt == quote:
                    buf.append(nxt)
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch == "-" and nxt == "-":
            buf.extend((ch, nxt))
            i += 2
            line_comment = True
            continue
        if ch == "/" and nxt == "*":
            buf.extend((ch, nxt))
            i += 2
            block_comment = True
            continue
        if ch in "'\"`":
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == ";":
            statement = "".join(buf).strip()
            if statement and not _comment_only(statement):
                out.append(statement)
            buf = []
        else:
            buf.append(ch)
        i += 1
    statement = "".join(buf).strip()
    if statement and not _comment_only(statement):
        out.append(statement)
    return out


def sql_literal(value: str) -> str:
    """``value`` as a quoted literal for ``POST /``.

    That route reads backslash escapes whatever the dialect header says, so a
    text with a backslash before a quote would run past the closing quote.
    Backslashes go first, or the ones added here would be escaped too.
    """
    return "'" + str(value).replace("\\", "\\\\").replace("'", "''") + "'"


def _comment_only(statement: str) -> bool:
    return not re.sub(r"(?s)(?:--[^\n]*|/\*.*?\*/|\s)+", "", statement)


@dataclass(frozen=True)
class SchemaFile:
    path: Path
    algorithm: str
    digest: str
    statements: tuple[str, ...]

    @classmethod
    def read(cls, path: Path) -> "SchemaFile":
        raw = path.read_bytes()
        algorithm, digest = checksum(raw)
        return cls(path, algorithm, digest, tuple(split_statements(raw.decode("utf-8"))))


class TrajectDBError(RuntimeError):
    pass


class TrajectDBHTTP:
    def __init__(self, url: str, *, api_key: str = "", timeout: float = 120.0, ca_cert: str | None = None):
        """``ca_cert`` is the PEM file that signed the server's certificate,
        ``TRAJECTDB_CA_CERT`` unless given. As in ``TrajectDbClient``, only that
        CA is trusted then."""
        ca_cert = os.environ.get("TRAJECTDB_CA_CERT", "") if ca_cert is None else ca_cert
        self._tls = ssl.create_default_context(cafile=ca_cert) if ca_cert else None
        self.url = url.rstrip("/") + "/"
        self.api_key = api_key
        self.timeout = timeout

    def execute(self, sql: str) -> str:
        headers = {"Content-Type": "text/plain; charset=utf-8"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
            headers["X-API-Key"] = self.api_key
        request = urllib.request.Request(self.url, data=sql.encode("utf-8"), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout, context=self._tls) as response:  # noqa: S310
                body = response.read().decode("utf-8", "replace")
                if response.status != 200:
                    raise TrajectDBError(f"HTTP {response.status}: {body[:1000]}")
                return body
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            # TrajectDB can answer /readyz before its audit-intent journal is
            # writable. Retry this narrow startup window so migration runners
            # never record a false DDL failure during process bring-up.
            if exc.code >= 500 and "audit intent unavailable" in body.lower():
                for delay in (0.05, 0.1, 0.2, 0.4, 0.8, 1.6, 2.5):
                    time.sleep(delay)
                    try:
                        with urllib.request.urlopen(request, timeout=self.timeout, context=self._tls) as response:  # noqa: S310
                            payload = response.read().decode("utf-8", "replace")
                            if response.status == 200:
                                return payload
                    except urllib.error.HTTPError as retry_exc:
                        body = retry_exc.read().decode("utf-8", "replace")
                        if retry_exc.code < 500 or "audit intent unavailable" not in body.lower():
                            break
                    except urllib.error.URLError:
                        pass
            raise TrajectDBError(f"HTTP {exc.code}: {body[:2000]}") from exc
        except urllib.error.URLError as exc:
            raise TrajectDBError(f"TrajectDB unavailable at {self.url}: {exc}") from exc


BOOTSTRAP = """CREATE TABLE IF NOT EXISTS fi_schema_migrations (
    filename String, checksum String, checksum_algorithm String DEFAULT 'sha256',
    applied_at DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC'), applied_by String DEFAULT '',
    statement_count UInt32 DEFAULT 0, mode String DEFAULT 'apply'
) ENGINE = MergeTree() ORDER BY (filename, applied_at)"""


def _parse_rows(body: str) -> list[list[str]]:
    rows = []
    for line in body.splitlines():
        if line.strip() and not line.lower().startswith("filename\t"):
            rows.append(line.split("\t"))
    return rows


def applied_files(client: TrajectDBHTTP) -> dict[str, tuple[str, str]]:
    body = client.execute("SELECT filename, checksum, checksum_algorithm FROM fi_schema_migrations ORDER BY applied_at")
    result: dict[str, tuple[str, str]] = {}
    for row in _parse_rows(body):
        if len(row) >= 3:
            result[row[0]] = (row[1], row[2])
    return result


class SchemaApplier:
    def __init__(self, client: TrajectDBHTTP, schema_dir: Path = DEFAULT_SCHEMA_DIR):
        self.client = client
        self.schema_dir = schema_dir

    def files(self, selected: Iterable[str] | None = None) -> list[SchemaFile]:
        paths = [self.schema_dir / name for name in selected] if selected else sorted(self.schema_dir.glob("[0-9][0-9][0-9]_*.sql"))
        missing = [p for p in paths if not p.is_file()]
        if missing:
            raise FileNotFoundError(", ".join(map(str, missing)))
        return [SchemaFile.read(p) for p in paths]

    def validate(self, selected: Iterable[str] | None = None) -> list[SchemaFile]:
        files = self.files(selected)
        if not files:
            raise ValueError(f"no schema files under {self.schema_dir}")
        for sf in files:
            if not sf.statements:
                raise ValueError(f"{sf.path.name} contains no SQL statements")
        return files

    def apply(self, *, dry_run: bool = False, validate: bool = False, selected: Iterable[str] | None = None, force: bool = False) -> list[dict[str, object]]:
        files = self.validate(selected)
        plan = [{"file": sf.path.name, "checksum": sf.digest, "algorithm": sf.algorithm, "statements": len(sf.statements)} for sf in files]
        if validate:
            return plan
        if dry_run:
            return plan
        self.client.execute(BOOTSTRAP)
        prior = applied_files(self.client)
        actor = os.environ.get("FI_MIGRATION_USER", os.environ.get("USER", "unknown"))
        applied: list[dict[str, object]] = []
        for sf in files:
            old = prior.get(sf.path.name)
            if old and old != (sf.digest, sf.algorithm):
                if not force:
                    raise TrajectDBError(f"schema drift for {sf.path.name}: prior={old[1]}:{old[0]} current={sf.algorithm}:{sf.digest}")
            if old == (sf.digest, sf.algorithm):
                applied.append({"file": sf.path.name, "status": "skipped", "statements": 0, "checksum": sf.digest})
                continue
            for number, statement in enumerate(sf.statements, 1):
                try:
                    self.client.execute(statement)
                except Exception as exc:
                    raise TrajectDBError(f"{sf.path.name} statement {number}/{len(sf.statements)} failed: {exc}") from exc
            texts = (sf.path.name, sf.digest, sf.algorithm, actor)
            self.client.execute(
                "INSERT INTO fi_schema_migrations (filename, checksum, checksum_algorithm, applied_by, statement_count, mode) "
                f"VALUES ({', '.join(map(sql_literal, texts))}, {len(sf.statements)}, 'apply')"
            )
            applied.append({"file": sf.path.name, "status": "applied", "statements": len(sf.statements), "checksum": sf.digest})
        return applied


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=os.environ.get("TRAJECTDB_URL", "http://127.0.0.1:4318"))
    parser.add_argument("--schema-dir", type=Path, default=DEFAULT_SCHEMA_DIR)
    parser.add_argument("--api-key", default=os.environ.get("TRAJECTDB_API_KEY", ""))
    parser.add_argument("--ca-cert", default=os.environ.get("TRAJECTDB_CA_CERT", ""), help="PEM file of the CA that signed the server's certificate")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--validate", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--files", nargs="*")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = SchemaApplier(TrajectDBHTTP(args.url, api_key=args.api_key, ca_cert=args.ca_cert), args.schema_dir).apply(
            dry_run=args.dry_run, validate=args.validate, selected=args.files or None, force=args.force
        )
    except Exception as exc:
        print(f"schema apply failed: {exc}", file=sys.stderr)
        return 3
    for item in result:
        print(f"{item.get('status', 'validated')} {item['file']} statements={item['statements']} checksum={item['checksum']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
