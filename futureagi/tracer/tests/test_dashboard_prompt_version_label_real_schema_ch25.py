"""Live ClickHouse 25 on the deployed schema: the Prompt Version label.

Seeds one prompt version through the CDC tables ``prompt_dict`` reads, reloads
the dictionary, then runs the exact label expression the picker, the filter
and the breakdown share over a ``prompt_version_id`` column.
"""

from __future__ import annotations

import uuid
from datetime import datetime

import pytest

from tracer.services.clickhouse.query_builders.dashboard import DashboardQueryBuilder
from tracer.services.clickhouse.query_builders.expressions import (
    prompt_version_label_expr,
)
from tracer.tests._users_live_ch import lane_client

pytestmark = pytest.mark.integration

TEMPLATE = str(uuid.uuid4())
VERSION = str(uuid.uuid4())
UNKNOWN = str(uuid.uuid4())
NIL = "00000000-0000-0000-0000-000000000000"
CREATED = datetime(2026, 8, 1)
LABEL = prompt_version_label_expr("prompt_version_id")
ROWS = "SELECT CAST(arrayJoin(%(ids)s) AS Nullable(UUID)) AS prompt_version_id"


@pytest.fixture(scope="module")
def ch_client():
    with lane_client() as client:
        client.execute(
            "INSERT INTO model_hub_prompttemplate (id, name, created_at, "
            "updated_at, _peerdb_is_deleted, _peerdb_version) VALUES",
            [(uuid.UUID(TEMPLATE), "Support Bot", CREATED, CREATED, 0, 1)],
        )
        client.execute(
            "INSERT INTO model_hub_promptversion (id, original_template_id, "
            "template_version, created_at, updated_at, _peerdb_is_deleted, "
            "_peerdb_version) VALUES",
            [(uuid.UUID(VERSION), uuid.UUID(TEMPLATE), "v1", CREATED, CREATED, 0, 1)],
        )
        client.execute(f"SYSTEM RELOAD DICTIONARY {client.database_name}.prompt_dict")
        yield client


def test_label_names_a_known_version_and_blanks_the_rest(ch_client):
    rows = ch_client.execute(
        f"SELECT toString(prompt_version_id), {LABEL} FROM ({ROWS})",
        {"ids": [VERSION, UNKNOWN, NIL, None]},
    )

    assert dict(rows) == {
        VERSION: "Support Bot v1",
        UNKNOWN: "",
        NIL: "",
        None: "",
    }


def test_the_picked_label_matches_only_its_version_in_the_filter(ch_client):
    picked = ch_client.execute(
        f"SELECT DISTINCT {LABEL} AS val FROM ({ROWS}) WHERE val != ''",
        {"ids": [VERSION, UNKNOWN, NIL, None]},
    )
    assert picked == [("Support Bot v1",)]

    filter_expr = DashboardQueryBuilder._STRING_FILTER_COL["prompt_version"]
    matched = ch_client.execute(
        f"SELECT toString(prompt_version_id) FROM ({ROWS}) "
        f"WHERE {filter_expr} IN %(picked)s",
        {"ids": [VERSION, UNKNOWN, NIL, None], "picked": (picked[0][0],)},
    )
    assert matched == [(VERSION,)]
