"""Page-scoped attribute hydration cannot silently discard physical roots."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from tracer.services.trajectdb.writers.deletes import delete_spans
from tracer.tests._tdb_seed import seed_spans

pytestmark = pytest.mark.django_db
START = datetime(2026, 12, 1, 9, tzinfo=UTC)


@pytest.mark.parametrize("days", [7, 30, 365])
def test_all_session_root_attributes_beyond_old_500_row_cutoff(
    auth_client, observe_project, days
):
    project = str(observe_project.id)
    session, other = str(uuid.uuid4()), str(uuid.uuid4())

    def root(name, of=session, at=START, **attributes):
        return {
            "project_id": project,
            "trace_id": f"{session}-trace-{name}",
            "id": f"{session}-root-{name}",
            "trace_session_id": of,
            "name": "root",
            "observation_type": "chain",
            "status": "OK",
            "start_time": at,
            "end_time": at,
            "span_attributes": attributes,
        }

    seed_spans(
        [
            *(
                root(n, **{f"key_{n}": "value", "amount": n, "flag": n % 2 == 1})
                for n in range(502)
            ),
            root("other", of=other, other_session="excluded"),
            root("late", at=START + timedelta(days=days), outside_window="excluded"),
        ]
    )
    # A deleted root gives nothing; the other 501 all contribute their keys.
    delete_spans([(project, f"{session}-trace-0", f"{session}-root-0")])

    response = auth_client.post(
        "/tracer/trace-session/list_sessions/",
        {
            "project_id": project,
            "filters": [
                {
                    "column_id": "created_at",
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": "datetime",
                        "filter_op": "between",
                        "filter_value": [
                            START.isoformat(),
                            (START + timedelta(days=days)).isoformat(),
                        ],
                    },
                }
            ],
            "page_number": 0,
            "page_size": 25,
        },
        format="json",
    )
    assert response.status_code == 200, response.content
    rows = {row["session_id"]: row for row in response.json()["result"]["table"]}

    assert set(rows) == {session, other}
    row = rows[session]
    assert {key for key in row if key.startswith("key_")} == {
        f"key_{n}" for n in range(1, 502)
    }
    assert set(row["amount"]) == set(range(1, 502))
    assert "other_session" not in row and "outside_window" not in row
    assert rows[other]["other_session"] == "excluded"
