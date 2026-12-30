"""A Protect check that the gateway sends again is billed once.

The gateway sends the same ``X-Guardrail-Check-Id`` with every attempt of one check.
Only the evaluator is a stand-in: the route, the API key, the rules and, with ee, the
counting job and its ledger are real.
"""

import uuid
from unittest.mock import patch

import pytest

from sdk.tests import test_retried_background_evaluation as retried
from sdk.tests import test_standalone_eval_multi as multi

pytest.importorskip("ee.usage.models.usage")
pytest.importorskip("ee.usage.services.emitter")

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

api_key = multi.api_key
sdk_client = multi.sdk_client
guardrail_templates = multi.guardrail_templates
cost_rows = retried.cost_rows
ledger = retried.ledger

ONE_RULE = {str(multi.EVAL_ID_A): {"call_type": "protect"}}
TWO_RULES = {**ONE_RULE, str(multi.EVAL_ID_B): {"call_type": "protect"}}


@pytest.fixture
def emitted(monkeypatch):
    """The usage events that are sent. Everything else of billing stays real."""
    events = []
    monkeypatch.setattr("ee.usage.services.emitter.emit", events.append)
    return events


@pytest.fixture
def check(sdk_client, guardrail_templates, cost_rows):
    """One attempt of a check, as the gateway sends it."""
    verdicts = {t.name: "Passed" for t in guardrail_templates.values()}

    def send(check_id=None, config=ONE_RULE, text="hello"):
        headers = {} if check_id is None else {"HTTP_X_GUARDRAIL_CHECK_ID": check_id}
        with patch(
            "evaluations.engine.run_eval", side_effect=multi._FakeRunEval(verdicts)
        ):
            reply = sdk_client.post(
                multi.URL,
                {
                    "inputs": [{"input": text, "call_type": "protect"}],
                    "config": config,
                },
                format="json",
                **headers,
            )
        assert reply.status_code == 200, reply.json()

    return send


def _ids(events):
    return [event.event_id for event in events]


def test_a_second_attempt_has_the_ids_of_the_first(check, emitted):
    check_id = str(uuid.uuid4())
    check(check_id, TWO_RULES)
    check(check_id, TWO_RULES)

    first, second = _ids(emitted)[:2], _ids(emitted)[2:]
    assert first == second
    # Each rule of the check is charged.
    assert len(set(first)) == 2


def test_what_is_not_the_same_check_has_an_id_of_its_own(check, emitted):
    check_id = str(uuid.uuid4())
    check(check_id)
    check(str(uuid.uuid4()))
    # The caller can send any id: another text is another check.
    check(check_id, text="something else")

    assert len(set(_ids(emitted))) == 3


@pytest.mark.parametrize("check_id", [None, "", "not-an-id"])
def test_without_a_readable_check_id_every_call_is_charged(check, emitted, check_id):
    check(check_id)
    check(check_id)

    assert len(set(_ids(emitted))) == 2


def test_another_organization_does_not_share_the_id():
    from types import SimpleNamespace

    from sdk.utils.evaluations import _guardrail_check_event_id

    def event_id(organization):
        return _guardrail_check_event_id(
            "9b0c3c0e-3f0f-4d8c-9d55-0d8f4a3a1f10",
            organization=SimpleNamespace(id=organization),
            workspace=None,
            eval_template=SimpleNamespace(id="rule"),
            api_call_type="protect_evaluator",
            inputs={"input": "hello"},
            config={},
        )

    assert event_id("one") == event_id("one") != event_id("two")


@pytest.mark.requires_ee
def test_the_ledger_holds_a_check_once(check, ledger):
    check_id = str(uuid.uuid4())
    check(check_id, TWO_RULES)
    assert ledger() == 2
    check(check_id, TWO_RULES)
    assert ledger() == 2
    check(str(uuid.uuid4()), TWO_RULES)
    assert ledger() == 4
