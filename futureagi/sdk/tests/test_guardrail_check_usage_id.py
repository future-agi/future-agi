"""One check of a guardrail is one use, however often it is sent.

The gateway repeats a check when no answer comes in time and sends the same
``X-Guardrail-Check-Id`` each time. The consumer counts an event once per event
id. Only the evaluator is replaced: the view, the API key and the template
lookup are real.
"""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from sdk.tests.test_standalone_eval_multi import (  # noqa: F401 - fixtures
    EVAL_ID_A,
    EVAL_ID_B,
    URL,
    _make_template,
    api_key,
    sdk_client,
)

pytestmark = pytest.mark.requires_ee

CHECK = "3f1c7c1e-2c55-4b0c-9d57-5d1e6f0a8b11"


@pytest.fixture
def send(sdk_client, monkeypatch):  # noqa: F811
    """Sends a check and returns the usage events that it reports."""
    # Rules that Protect has a model for, so that they have a price.
    _make_template("toxicity", EVAL_ID_A)
    _make_template("prompt_injection", EVAL_ID_B)
    seen: list = []
    monkeypatch.setattr("ee.usage.services.emitter.emit", seen.append)
    result = SimpleNamespace(
        value="Passed",
        reason="ok",
        runtime=1,
        output_type="Pass/Fail",
        data={},
        metadata={"token_usage": {"prompt_tokens": 100, "completion_tokens": 20}},
    )

    def one(check_id=CHECK, text="Hello there.", evals=(EVAL_ID_A,), **body):
        seen.clear()
        headers = {} if check_id is None else {"HTTP_X_GUARDRAIL_CHECK_ID": check_id}
        with patch("evaluations.engine.run_eval", return_value=result):
            response = sdk_client.post(
                URL,
                json.dumps(
                    {
                        "inputs": [{"input": text, "call_type": "protect"}],
                        "config": {str(eval_id): {} for eval_id in evals},
                        **body,
                    }
                ),
                content_type="application/json",
                **headers,
            )
        assert response.status_code == 200, response.content
        assert len(seen) == len(evals)
        return list(seen)

    return one


def _given(events):
    """The ids that the place gave its events; None for an event without one."""
    return [e.event_id if "event_id" in e.model_fields_set else None for e in events]


def test_a_check_that_is_sent_again_keeps_its_ids(send):
    first = _given(send(evals=(EVAL_ID_A, EVAL_ID_B)))
    assert None not in first and len(set(first)) == 2
    assert _given(send(evals=(EVAL_ID_A, EVAL_ID_B))) == first
    assert _given(send(check_id=CHECK.upper(), evals=(EVAL_ID_A, EVAL_ID_B))) == first


@pytest.mark.parametrize(
    "other",
    [
        {"check_id": str(uuid.UUID(int=1))},
        {"text": "Something else."},
        {"evals": (EVAL_ID_B,)},
        {"protect_flash": True},
    ],
    ids=["another check", "other content", "another evaluation", "the flash model"],
)
def test_another_check_has_another_id(send, other):
    (first,), (second,) = _given(send()), _given(send(**other))
    assert second not in (None, first)


def test_the_same_check_of_another_organization_has_another_id():
    from sdk.utils.evaluations import _protect_event_id

    one, other = SimpleNamespace(id="org-1"), SimpleNamespace(id="org-2")
    ids = {_protect_event_id(o, (CHECK, "digest"), "protect", 1) for o in (one, other)}
    assert None not in ids and len(ids) == 2


def test_content_without_a_digest_is_checked_all_the_same(send):
    half_a_character = {str(EVAL_ID_A): {"note": "\ud800"}}
    assert _given(send(config=half_a_character)) == [None]


def test_a_failure_to_read_the_check_does_not_stop_it(send):
    with patch("sdk.views.evaluations.request_body_hash", side_effect=TypeError):
        assert _given(send()) == [None]


@pytest.mark.parametrize("check_id", [None, "", "check-1", "x" * 5_000])
def test_without_a_valid_check_id_the_event_is_as_before(send, check_id):
    """Then nothing says whether it is the same check, so it is billed as new."""
    events = send(check_id=check_id) + send(check_id=check_id)
    assert _given(events) == [None, None]
    assert events[0].event_id != events[1].event_id
