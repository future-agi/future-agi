"""A small ClickHouse HTTP server for the migration tests.

It runs the statements it gets on SQLite, after a few textual changes, and
answers 400 to everything SQLite does not understand. So a statement cannot
pass because a test expected it, but a statement ClickHouse alone would refuse
can: this shows that rows arrive, not that every ClickHouse accepts the SQL.
"""

from __future__ import annotations

import base64
import json
import re
import sqlite3
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

STRUCTURED = ("Map(", "Array(", "JSON")


# In a row that is inserted: two bytes that are no UTF-8 in every answer.
NOT_UTF8 = "<not utf-8>"


class _Uniq:
    def __init__(self):
        self.seen = set()

    def step(self, value):
        self.seen.add(value)

    def finalize(self):
        return len(self.seen)


class MockClickHouse:
    def __init__(self, *, password="", database="default"):
        self.password, self.database = password, database
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.create_function("toString", 1, lambda v: "" if v is None else str(v))
        self.db.create_function("toDate", 1, lambda v: v[:10])
        self.db.create_function("version", 0, lambda: "24.8.4.13")
        self.db.create_aggregate("uniqExact", 1, _Uniq)
        self.db.executescript("""
            CREATE TABLE system_tables(database, name, engine, sorting_key, total_rows, total_bytes);
            CREATE TABLE system_columns(database, "table", name, type, default_kind, position);
            CREATE TABLE system_mutations(is_done); CREATE TABLE system_asynchronous_inserts(x); CREATE TABLE system_processes(query_kind);
        """)
        self.lock, self.types, self.queries, self.refused = threading.Lock(), {}, [], []
        self.fail_next, self.break_next = 0, ""
        # Mid-stream socket drop (IncompleteRead), transient ClickHouse stream exception,
        # or truncated JSON line without trailing newline on matching SELECTs.
        self.drop_mid_stream, self.drop_mid_stream_count = "", 0
        self.drop_mid_stream_mode = "socket"  # "socket" | "net_exception" | "truncated"
        self.last_query_params: dict[str, list[str]] = {}
        # Inserts whose rows are stored and whose answer gets lost.
        self.lose_answers = 0
        mock = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                mock._answer(self)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def create(self, name, columns, *, engine, key, version="", sign="", unique=None, derived=()):
        """``version`` and ``sign`` are the arguments of a ReplacingMergeTree,
        ``unique`` the sorting key as SQLite takes it."""
        database, table_name = name.split(".", 1) if "." in name else (self.database, name)
        with self.lock:
            quoted = ", ".join(f'"{c}"' for c in columns)
            self.db.execute(f'CREATE TABLE "{name}" ({quoted})')
            by = unique or key
            if any(kind in engine for kind in ("Replacing", "Aggregating")):
                newest = f"{version} DESC, rowid DESC" if version else "rowid DESC"
                hide = f"AND {sign} = 0" if sign else ""
                self.db.execute(
                    f'CREATE VIEW "{name}__final" AS SELECT {quoted} FROM (SELECT *, row_number() OVER (PARTITION BY {by} ORDER BY {newest}) AS rn_ FROM "{name}") WHERE rn_ = 1 {hide}'
                )
            for position, (column, kind) in enumerate({**columns, **dict.fromkeys(derived, "String")}.items()):
                self.db.execute("INSERT INTO system_columns VALUES (?,?,?,?,?,?)", (database, table_name, column, kind, "MATERIALIZED" if column in derived else "", position))
            self.db.execute("INSERT INTO system_tables VALUES (?,?,?,?,0,0)", (database, table_name, engine, key))
            self.types[name] = columns

    def insert(self, name, *rows):
        columns = self.types[name]
        database, table_name = name.split(".", 1) if "." in name else (self.database, name)
        with self.lock:
            for row in rows:
                assert set(row) <= set(columns), set(row) - set(columns)
                values = [json.dumps(row.get(c)) if columns[c].startswith(STRUCTURED) else row.get(c) for c in columns]
                self.db.execute(f'INSERT INTO "{name}" VALUES ({", ".join("?" * len(columns))})', values)
            self.db.execute("UPDATE system_tables SET total_rows = total_rows + ?, total_bytes = total_bytes + ? WHERE database = ? AND name = ?", (len(rows), 100 * len(rows), database, table_name))

    def change(self, sql, *values):
        with self.lock:
            self.db.execute(sql, values)

    @property
    def inserts(self):
        return [sql for sql in self.queries if sql.startswith("INSERT")]

    def _insert(self, query, sql):
        """As ClickHouse with the settings of the restore: all rows of a body or
        none, no unknown column, and the types it is strict about."""
        found = re.match(r"INSERT INTO `(\w+)` FORMAT JSONEachRow\n", sql)
        if not found or found[1] not in self.types:
            raise ValueError("only INSERT INTO `table` FORMAT JSONEachRow into a table that is there")
        if query.get("input_format_skip_unknown_fields") != ["0"] or query.get("wait_end_of_query") != ["1"]:
            raise ValueError("an insert that would drop a column, or answer before it is stored")
        columns = self.types[found[1]]
        rows = [json.loads(line) for line in sql[found.end():].splitlines()]
        for row in rows:
            for name, value in row.items():
                if name not in columns:
                    raise ValueError(f"Unknown field found while parsing JSONEachRow format: {name}")
                kind = columns[name]
                if value is None and "Nullable" not in kind:
                    raise ValueError(f"NULL for {name}")
                if value is not None and "UUID" in kind:
                    uuid.UUID(value)
                if value is not None and "DateTime64(6" in kind and not re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{6}", value):
                    raise ValueError(f"{name} is no time: {value}")
        self.insert(found[1], *rows)

    def _translate(self, sql):
        found = re.fullmatch(r"(?s)(SELECT .*) FORMAT JSONEachRow", sql)
        if not found:
            raise ValueError("only SELECT ... FORMAT JSONEachRow")
        parts = re.split(r"('(?:[^'\\]|\\.)*')", found[1])
        for i, part in enumerate(parts):
            if i % 2:
                text = re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t", "0": "\0"}.get(m[1], m[1]), part[1:-1], flags=re.S)
                parts[i] = "'" + text.replace("'", "''") + "'"
            else:
                part = re.sub(r"\bsystem\.(\w+)", r"system_\1", part)
                part = re.sub(r"`(\w+)`\.`(\w+)` FINAL\b", r"`\1.\2__final`", part)
                part = re.sub(r"`(\w+)`\.`(\w+)`", r"`\1.\2`", part)
                part = re.sub(r"`?(\w+)`? FINAL\b", r"`\1__final`", part)
                parts[i] = part.replace("count()", "count(*)").replace("if(", "iif(")
        return "".join(parts)

    def _answer(self, http):
        query, sql = parse_qs(urlsplit(http.path).query), http.rfile.read(int(http.headers["Content-Length"])).decode()
        self.queries.append(sql)
        self.last_query_params = query

        def send(code, body):
            http.send_response(code)
            http.send_header("Content-Length", str(len(body)))
            http.end_headers()
            http.wfile.write(body)

        if self.fail_next:
            self.fail_next -= 1
            return send(503, b"busy")
        if self.password and http.headers.get("Authorization") != "Basic " + base64.b64encode(f"default:{self.password}".encode()).decode():
            return send(403, b"Code: 516. DB::Exception: Authentication failed")
        if sql.startswith("INSERT") and "readonly" not in query and query.get("database") == [self.database]:
            try:
                self._insert(query, sql)
            except (sqlite3.Error, ValueError) as exc:
                self.refused.append((sql, str(exc)))
                return send(400, f"Code: 117. DB::Exception: {exc}".encode())
            if self.lose_answers:
                self.lose_answers -= 1
                return http.connection.close()
            return send(200, b"")
        if query.get("readonly") != ["2"] or query.get("database") != [self.database]:
            return send(400, b"the migration must read with readonly=2 from its database")
        try:
            with self.lock:
                rows = self.db.execute(self._translate(sql)).fetchall()
        except (sqlite3.Error, ValueError) as exc:
            self.refused.append((sql, str(exc)))
            return send(400, f"Code: 62. DB::Exception: {exc}".encode())
        source = re.search(r"FROM ((?:`[^`]+`\.)?`?\w+`?)", sql)
        source_name = source[1].replace("`", "") if source else ""
        types = self.types.get(source_name, {})
        lines = [
            json.dumps({k: json.loads(row[k]) if types.get(k, "").startswith(STRUCTURED) else row[k] for k in row.keys()}) for row in rows
        ]
        if self.drop_mid_stream and self.drop_mid_stream in sql and self.drop_mid_stream_count > 0:
            self.drop_mid_stream_count -= 1
            mode = self.drop_mid_stream_mode
            if mode == "net_exception":
                half = lines[: max(len(lines) // 2, 1)] if lines else []
                body = ("".join(line + "\n" for line in half) + "Code: 209. DB::NetException: Timeout exceeded while reading from socket\n").encode()
                send(200, body)
                return None
            if mode == "truncated":
                half = lines[: max(len(lines) // 2, 1)] if lines else []
                body = ("".join(line + "\n" for line in half) + '{"trace_id": "trunc').encode()
                send(200, body)
                return None
            body = "".join(line + "\n" for line in lines).encode()
            half_lines = "".join(line + "\n" for line in lines[: max(len(lines) // 2, 1)]).encode() if lines else b""
            http.send_response(200)
            http.send_header("Content-Length", str(len(body) + 100))
            http.end_headers()
            if half_lines:
                http.wfile.write(half_lines)
                http.wfile.flush()
            http.close_connection = True
            return None
        if self.break_next and self.break_next in sql:
            self.break_next = ""
            lines = lines[: len(lines) // 2] + ["Code: 241. DB::Exception: Memory limit exceeded"]
        # ClickHouse gives a String's bytes as they are, UTF-8 or not.
        send(200, "".join(line + "\n" for line in lines).encode().replace(NOT_UTF8.encode(), b"\xff\xfe"))
        return None
