"""The skill hint of page zero (``skill_links_exist``) is optional.

It is asked for with what is left of the request, and at most
``TRACE_LIST_SKILL_PROBE_WAIT_MS``. Without an answer the page is served without
the hint: no answer is not a "no".
"""

import json
from datetime import UTC, datetime, timedelta

import pytest
from django.db import OperationalError

from tracer.services.trajectdb.errors import (
    TrajectDbConnectionError,
    TrajectDbTimeoutError,
)
from tracer.services.trajectdb.query_builders.trace_view_helpers import (
    TraceViewQueryService,
)
from tracer.tests._tdb_seed import seed_spans
from tracer.views import trace

URL = "/tracer/trace/list_traces_of_session/"
START = datetime(2026, 11, 1, 12, tzinfo=UTC)
WINDOW = [
    {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [
                (START - timedelta(hours=1)).isoformat(),
                (START + timedelta(hours=1)).isoformat(),
            ],
        },
    }
]

pytestmark = pytest.mark.django_db


@pytest.fixture
def stored(observe_project):
    """Three traces, one of which loaded a skill."""
    pid = str(observe_project.id)
    seed_spans(
        [
            {
                "project_id": pid,
                "trace_id": f"{pid}-{name}",
                "id": f"{pid}-{name}",
                "name": "request",
                "observation_type": "agent",
                "status": "OK",
                "start_time": START,
                "end_time": START + timedelta(seconds=1),
            }
            for name in ("a", "b", "c")
        ]
    )
    return pid


def _load_a_skill(pid, **attributes):
    seed_spans(
        [
            {
                "project_id": pid,
                "trace_id": f"{pid}-a",
                "id": f"{pid}-a-load",
                "parent_span_id": f"{pid}-a",
                "name": "skill.load",
                "observation_type": "unknown",
                "status": "OK",
                "start_time": START,
                "end_time": START + timedelta(milliseconds=5),
                "span_attributes": {
                    "fi.skill.id": "22222222-2222-4222-8222-222222222222",
                    "fi.skill.version_id": "11111111-1111-4111-8111-111111111111",
                    "fi.skill.version": 3,
                    "fi.skill.name": "refund",
                    "fi.skill.digest": "sha256:" + "a" * 64,
                    **attributes,
                },
            }
        ]
    )


def _page(client, pid, **query):
    asked = {
        "project_id": pid,
        "filters": json.dumps(WINDOW),
        "page_number": 0,
        "page_size": 2,
        "include_skill_links": "true",
        **query,
    }
    return client.get(URL, asked)


def _result(response):
    assert response.status_code == 200, response.content
    return response.json()["result"]


@pytest.fixture
def probes(monkeypatch):
    """What each probe was given; with ``error`` it raises instead of asking."""
    asked, real = [], TraceViewQueryService.has_skill_load
    state = {"asked": asked, "error": None}

    def probe(self, project_id, filters, *, timeout_ms=None):
        asked.append(timeout_ms)
        if state["error"] is not None:
            raise state["error"]
        return real(self, project_id, filters, timeout_ms=timeout_ms)

    monkeypatch.setattr(TraceViewQueryService, "has_skill_load", probe)
    return state


def test_page_zero_says_whether_a_skill_was_loaded(auth_client, stored, probes):
    found = _result(_page(auth_client, stored))
    assert found["metadata"]["skill_links_exist"] is False
    _load_a_skill(stored)
    found = _result(_page(auth_client, stored))
    assert found["metadata"]["skill_links_exist"] is True
    assert len(found["table"]) == 2 and len(probes["asked"]) == 2


@pytest.mark.parametrize("query", [{"page_number": 1}, {"include_skill_links": "false"}])
def test_only_page_zero_that_asks_is_told(auth_client, stored, probes, query):
    found = _result(_page(auth_client, stored, **query))
    assert "skill_links_exist" not in found["metadata"]
    assert probes["asked"] == []


@pytest.mark.parametrize("wait_ms", [50, 700])
def test_the_probe_waits_no_longer_than_its_own_limit(
    auth_client, stored, probes, monkeypatch, wait_ms
):
    monkeypatch.setattr(trace, "TRACE_LIST_SKILL_PROBE_WAIT_MS", wait_ms)
    _result(_page(auth_client, stored))
    [given] = probes["asked"]
    assert 0 < given <= wait_ms


@pytest.mark.parametrize(
    "error",
    [
        TrajectDbTimeoutError("private"),
        TrajectDbConnectionError("private"),
        OperationalError("private"),
    ],
)
def test_a_probe_without_an_answer_keeps_the_page_and_gives_no_verdict(
    auth_client, stored, probes, error
):
    probes["error"] = error
    response = _page(auth_client, stored)
    found = _result(response)
    assert len(found["table"]) == 2
    assert "skill_links_exist" not in found["metadata"]
    assert b"private" not in response.content


def test_a_fault_of_ours_is_not_hidden_as_no_answer(auth_client, stored, probes):
    probes["error"] = KeyError("a defect")
    response = _page(auth_client, stored)
    assert response.status_code == 500
    assert b"a defect" not in response.content


def test_a_denied_way_of_loading_is_no_load(auth_client, stored, settings):
    _load_a_skill(stored, **{"fi.skill.load.via": "host.codex"})
    assert _result(_page(auth_client, stored))["metadata"]["skill_links_exist"] is True
    settings.SKILLS_LOAD_VIA_DENYLIST = {"*": ["host.codex"]}
    assert _result(_page(auth_client, stored))["metadata"]["skill_links_exist"] is False
