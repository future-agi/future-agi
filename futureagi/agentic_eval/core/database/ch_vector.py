"""Deprecated compatibility surface for the TrajectDB vector adapter.

New code must import :class:`TrajectDBVectorDB` from ``tdb_vector``.  These
small helper exports keep older non-vector modules importable during the
migration window.  They do not create or access ClickHouse connections.
"""
from .tdb_vector import TrajectDBVectorDB, get_trajectdb_config

ClickHouseVectorDB = TrajectDBVectorDB


def get_clickhouse_client_kwargs():
    """Legacy name returning the configured TrajectDB endpoint fields."""
    cfg = get_trajectdb_config()
    return {"host": cfg["url"], "database": cfg["database"]}


def get_clickhouse_cluster_name() -> str:
    return "trajectdb"


def build_replicated_engine(base_engine: str, table_name: str, *, clustered: bool, database: str | None = None, cluster: str | None = None):
    # TrajectDB custom tables are standalone.  Keep the old return shape for
    # modules that are being retired by the CDC/vector cutover.
    return base_engine, ""


def sanitize_sql_value(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace("'", "''").replace("\x00", "")


__all__ = [
    "ClickHouseVectorDB", "TrajectDBVectorDB", "build_replicated_engine",
    "get_clickhouse_client_kwargs", "get_clickhouse_cluster_name",
    "sanitize_sql_value",
]
