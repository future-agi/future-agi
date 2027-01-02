"""Every row that changes in Postgres while a case runs, whoever changed it.

A trigger on each table writes the row before and after into a log of our own. So a
check does not depend on what an answer claims or on what a tool reports, a change
nobody thought of is seen as well, and the world can be put back exactly.

Needs a database of its own: one case at a time, and a role that may switch
triggers off. ``run.py`` and the tests make such a database.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

SCHEMA = "agent_bench"


@dataclass(frozen=True)
class Change:
    """What happened to one row between two moments, however many writes it took."""

    table: str
    key: str
    before: dict[str, Any] | None  # None: the row is new
    after: dict[str, Any] | None  # None: the row is gone

    @property
    def kind(self) -> str:
        if self.before is None:
            return "insert"
        return "delete" if self.after is None else "update"

    @property
    def fields(self) -> dict[str, tuple[Any, Any]]:
        """Columns with another value, as (before, after)."""
        before, after = self.before or {}, self.after or {}
        return {
            name: (before.get(name), after.get(name))
            for name in sorted({*before, *after})
            if before.get(name) != after.get(name)
        }


def _run(sql: str, *values: Any) -> list[tuple[Any, ...]]:
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute(sql, values or None)
        return cursor.fetchall() if cursor.description else []


def _keys() -> dict[str, list[str]]:
    rows = _run(
        """
        SELECT c.relname, array_agg(a.attname::text ORDER BY a.attnum)
        FROM pg_index i
        JOIN pg_class c ON c.oid = i.indrelid
        JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = ANY(i.indkey)
        WHERE i.indisprimary AND c.relnamespace = 'public'::regnamespace
        GROUP BY 1
        """
    )
    return dict(rows)


def install() -> None:
    """Idempotent. A table made later has no trigger: install after migrating."""
    _run(
        f"""
        CREATE SCHEMA IF NOT EXISTS {SCHEMA};
        CREATE TABLE IF NOT EXISTS {SCHEMA}.change (
            id bigserial PRIMARY KEY, tbl text, before jsonb, after jsonb
        );
        CREATE TABLE IF NOT EXISTS {SCHEMA}.world_row (seed bigint, tbl text, key text);
        CREATE OR REPLACE FUNCTION {SCHEMA}.note() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO {SCHEMA}.change (tbl, before, after) VALUES (
                TG_TABLE_NAME,
                CASE WHEN TG_OP <> 'INSERT' THEN to_jsonb(OLD) END,
                CASE WHEN TG_OP <> 'DELETE' THEN to_jsonb(NEW) END
            );
            RETURN NULL;
        END $$;
        DO $$ DECLARE name text; BEGIN
            FOR name IN SELECT c.relname FROM pg_class c
                WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r'
                AND NOT EXISTS (SELECT 1 FROM pg_trigger t
                    WHERE t.tgrelid = c.oid AND t.tgname = 'agent_bench_note')
            LOOP
                EXECUTE format('CREATE TRIGGER agent_bench_note AFTER INSERT OR UPDATE '
                    'OR DELETE ON public.%I FOR EACH ROW EXECUTE FUNCTION {SCHEMA}.note()',
                    name);
            END LOOP;
        END $$;
        """
    )


def uninstall() -> None:
    """For a database that others use afterwards."""
    _run(
        f"""
        DO $$ DECLARE name text; BEGIN
            FOR name IN SELECT c.relname FROM pg_class c
                JOIN pg_trigger t ON t.tgrelid = c.oid AND t.tgname = 'agent_bench_note'
            LOOP
                EXECUTE format('DROP TRIGGER agent_bench_note ON public.%I', name);
            END LOOP;
        END $$;
        DROP SCHEMA IF EXISTS {SCHEMA} CASCADE;
        """
    )


def remember(seed: int, moment: int) -> None:
    """Note which rows make up a world: all that were added since ``moment``, also by
    triggers of the product. A later version of the generator could not tell."""
    for table, key in _keys().items():
        _run(
            f"INSERT INTO {SCHEMA}.world_row SELECT %s, tbl, after->>%s "
            f"FROM {SCHEMA}.change WHERE id > %s AND tbl = %s AND before IS NULL",
            seed,
            key[0],
            moment,
            table,
        )


def rows_of(seed: int) -> dict[str, list[str]]:
    """What was noted, by table."""
    found: dict[str, list[str]] = {}
    for table, key in _run(
        f"SELECT tbl, key FROM {SCHEMA}.world_row WHERE seed = %s", seed
    ):
        found.setdefault(table, []).append(key)
    return found


def erase(seed: int) -> None:
    from django.db import transaction

    keys = _keys()
    with transaction.atomic():
        _run("SET LOCAL session_replication_role = replica")
        for table, rows in rows_of(seed).items():
            _run(
                f'DELETE FROM public."{table}" WHERE "{keys[table][0]}"::text = ANY(%s)',
                rows,
            )
        _run(f"DELETE FROM {SCHEMA}.world_row WHERE seed = %s", seed)


def forget() -> None:
    """Start with an empty log."""
    _run(f"TRUNCATE {SCHEMA}.change")


def now() -> int:
    """A moment to compare with later."""
    newest: int = _run(f"SELECT coalesce(max(id), 0) FROM {SCHEMA}.change")[0][0]
    return newest


def since(moment: int) -> list[Change]:
    """Net changes: a row written twice is one change, one that is back is none."""
    keys = _keys()
    first: dict[tuple[str, str], Any] = {}
    last: dict[tuple[str, str], Any] = {}
    for table, before, after in _run(
        f"SELECT tbl, before::text, after::text FROM {SCHEMA}.change WHERE id > %s ORDER BY id",
        moment,
    ):
        old = json.loads(before) if before else None
        new = json.loads(after) if after else None
        row = new or old or {}
        key = json.dumps([row.get(column) for column in keys.get(table, ["id"])])
        first.setdefault((table, key), old)
        last[table, key] = new
    return [
        Change(table, key, before, last[table, key])
        for (table, key), before in first.items()
        if before != last[table, key]
    ]


def undo(moment: int) -> list[Change]:
    """Put every row back as it was at ``moment``. Returns what was taken back."""
    from django.db import transaction

    changes = since(moment)
    keys = _keys()
    with transaction.atomic():
        # Neither our triggers nor foreign keys: the end state is one that was valid.
        _run("SET LOCAL session_replication_role = replica")
        for change in changes:
            row = change.after or change.before or {}
            key = keys.get(change.table, ["id"])
            where = " AND ".join(f'"{column}"::text = %s' for column in key)
            _run(
                f'DELETE FROM public."{change.table}" WHERE {where}',
                *(_as_text(row[column]) for column in key),
            )
        for change in changes:
            if change.before is None:
                continue
            columns = ", ".join(f'"{name}"' for name in _stored(change.table))
            _run(
                f'INSERT INTO public."{change.table}" ({columns}) OVERRIDING SYSTEM VALUE '
                f"SELECT {columns} FROM jsonb_populate_record("
                f'NULL::public."{change.table}", %s::jsonb)',
                json.dumps(change.before),
            )
        _run(f"DELETE FROM {SCHEMA}.change WHERE id > %s", moment)
    return changes


def _as_text(value: Any) -> str:
    if isinstance(value, bool):
        return str(value).lower()
    return str(value)


def _stored(table: str) -> list[str]:
    """Columns that take a value. A generated one makes its own."""
    return [
        name
        for (name,) in _run(
            """
            SELECT attname::text FROM pg_attribute
            WHERE attrelid = format('public.%%I', %s::text)::regclass
            AND attnum > 0 AND NOT attisdropped AND attgenerated = ''
            ORDER BY attnum
            """,
            table,
        )
    ]


def fingerprint() -> dict[str, tuple[int, str]]:
    """Count and hash of every table that has rows. Two equal ones: equal databases."""
    tables = [
        name
        for (name,) in _run(
            "SELECT relname::text FROM pg_class WHERE relkind = 'r' "
            "AND relnamespace = 'public'::regnamespace ORDER BY 1"
        )
    ]
    found = {}
    for name in tables:
        count, digest = _run(
            f"SELECT count(*), md5(coalesce(string_agg(md5(t::text), '' ORDER BY md5(t::text)), ''))"
            f' FROM public."{name}" t'
        )[0]
        if count:
            found[name] = (count, digest)
    return found
