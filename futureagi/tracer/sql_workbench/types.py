"""Domain snapshots before transport serialization (REST and MCP share these)."""

from datetime import datetime
from typing import NotRequired, TypedDict
from typing import Literal

SQLCell = str | int | float | bool | None
Dialect = Literal["sql", "atql"]


class SQLColumn(TypedDict):
    name: str
    type: str


class SQLResult(TypedDict, total=False):
    columns: list[SQLColumn]
    rows: list[list[SQLCell]]
    truncated: bool
    row_count: int
    result_bytes: int
    elapsed_ms: int
    offset: int
    next_offset: int | None
    has_more: bool
    page_row_count: int
    previewed: bool
    retrieval_note: str
    text: str | None
    detail: object
    dialect: Dialect


class ExecutionSnapshot(TypedDict):
    id: str
    project_id: str
    sql: str
    state: str
    created_at: datetime
    finished_at: datetime | None
    expires_at: datetime
    error: str
    result: SQLResult
    expired: bool
    dialect: Dialect
    reused: NotRequired[bool]
