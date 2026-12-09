"""ClickHouse analysis/execution checks for the users/voice eval readers.

The queries route through the eval-quality projection (late span => not
assessed). These run the generated SQL against a real ClickHouse so a column or
alias error in the projection fails here. They need the integration ClickHouse
and skip when it is unreachable. Seeded late/non-late value assertions are a
follow-up once the shared eval/spans seed lands.
"""

import uuid

import pytest

from tracer.services.clickhouse.query_builders.user_list import UserListQueryBuilder
from tracer.services.clickhouse.query_builders.voice_call_list import (
    VoiceCallListQueryBuilder,
)

pytestmark = [pytest.mark.integration, pytest.mark.slow]

PROJECT = str(uuid.UUID(int=11))
CONFIG = str(uuid.UUID(int=1))
USER = str(uuid.UUID(int=31))


def _run(ch_client, sql, params):
    return ch_client._client.execute(sql, params)


@pytest.mark.parametrize("count_mode", [False, True])
def test_voice_eval_query_executes_with_not_assessed(
    ch_client, ch_schema, settings, count_mode
):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger_v2"
    sql, params = VoiceCallListQueryBuilder(
        project_id=PROJECT, eval_config_ids=[CONFIG]
    ).build_eval_query([str(uuid.uuid4())], count_mode=count_mode)
    assert _run(ch_client, sql, params) == []


def test_users_eval_query_executes_with_not_assessed(ch_client, ch_schema, settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger_v2"
    builder = UserListQueryBuilder(
        organization_id=str(uuid.uuid4()), project_ids=[PROJECT]
    )
    sql, params = builder.build_eval_query(
        [USER], allowed_eval_config_ids_by_project={PROJECT: [CONFIG]}
    )
    assert _run(ch_client, sql, params) == []
