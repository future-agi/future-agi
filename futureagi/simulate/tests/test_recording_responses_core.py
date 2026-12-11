"""Recording responses of the core read helpers, the eval playground's final
call context and the session comparison.

A run that cannot be resolved keeps no recordings: a call whose test
execution is not found, a test execution a read names that is not in the
organization, and a span whose call id names no call of the organization are
served without them. No run test at all, an id that is not a call id, and a
run no environment owns keep them, as before. Every lookup runs read-only
under a statement timeout of its own, installed for the lookup alone and put
back after it; a lookup that runs past it raises, the transaction around it
stays usable, and the read that asked serves none of the recordings.

The eval playground's span and trace contexts and its session mapping serve a
withheld trace with no URL at all, also where the organization is known and
the span names a call of it; those of a run that keeps its recordings are
served as they are. A trace context linked only by its own metadata, its
trace row's, is withheld too.

An export cell of JSON text loses a recording quoted in a sentence inside
it, also where the JSON pass took another recording out of it.

The eval playground hands the judge a call context with no URL in it where
the named call's run keeps no recordings: the context of a hosted harness
call, built after the playground's own, and that of any other call, on the
single run and on both composite routes. A run that keeps its recordings is
handed the context as before. The session comparison serves the simulated
call's recordings only where the call's run keeps them.
"""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.db import OperationalError, connection
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from common.utils.data_injection import HostedCallContext
from model_hub.models.choices import DatasetSourceChoices, OwnerChoices
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.models.evals_metric import CompositeEvalChild, EvalTemplate
from model_hub.tests.test_eval_playground_call_recording_gate import (
    RECORDING_URL,
    STEREO_URL,
    _create_call,
)
from model_hub.utils.composite_execution import CompositeRunOutcome
from model_hub.utils.eval_playground_span_context import (
    span_for_run,
    trace_context_for_run,
)
from model_hub.views import separate_evals as playground
from simulate.models.test_execution import CallExecution
from simulate.services.harness_call_context import call_context_for
from simulate.tests.test_call_recording_read_paths import _own, _voice_run
from simulate.tests.test_harness_call_context import AGENT, ON, _hosted
from simulate.utils import recording_visibility
from simulate.utils.session_comparison import (
    RECORDING_ATTR_KEYS,
    fetch_comparison_recordings,
)
from tracer.services.simulation_recordings import PageRecordingGate
from tracer.services.simulation_visibility import SIMULATION_MARK_KEY

pytestmark = pytest.mark.django_db

# URLs a call holds that are not recordings.
SCENARIO_URL = "https://shop.example.test/orders/1044"
TICKET_URL = "https://crm.example.test/tickets/77"
NOTES_URL = "https://notes.example.test/call-review"
POLICY_URL = "https://docs.example.test/booking-policy"
# The baseline trace's own recording, in the session comparison.
BASELINE_URL = "https://baseline.example.test/replay-stereo.wav"
# Audio a span holds under a key that names no recording; no call holds it.
AUDIO_URL = "https://audio.example.test/tts-reply.wav"


def _other_org_call(user):
    """A call of another organization, of a run that keeps its recordings."""
    suffix = uuid.uuid4().hex[:8]
    other_org = Organization.objects.create(name=f"Other Org {suffix}")
    other_workspace = Workspace.objects.create(
        name=f"Other Workspace {suffix}",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    run_test, _, (call,) = _voice_run(other_org, other_workspace)
    _own(run_test, "full", other_org, other_workspace)
    return call


def _span(call_id):
    """A pulled voice span's attributes, naming ``call_id`` as its call when
    given; its recording is held under a key that names none too."""
    attributes = {
        "recording_url": RECORDING_URL,
        "gen_ai.audio.url": RECORDING_URL,
        "call.status": "ended",
    }
    if call_id is not None:
        attributes[SIMULATION_MARK_KEY] = str(call_id)
    return attributes


# --- A run that cannot be resolved ---------------------------------------------


def test_an_unresolved_run_keeps_no_recordings_and_no_run_test_keeps_them():
    unresolved = recording_visibility.UNRESOLVED_RUN_TEST

    assert recording_visibility.run_test_recordings_kept(unresolved) is False
    # No run test to ask about is not unresolved: served as before.
    assert recording_visibility.run_test_recordings_kept(None) is True
    assert recording_visibility.run_test_recordings_kept("") is True
    assert recording_visibility.call_recordings_kept(None) is True
    assert recording_visibility.call_recordings_kept({}) is True
    no_execution = SimpleNamespace(id=uuid.uuid4())
    assert recording_visibility.call_recordings_kept(no_execution) is True


def test_a_call_whose_test_execution_is_not_found_keeps_no_recordings(
    organization, workspace
):
    _, _, (kept,) = _voice_run(organization, workspace)
    missing = {"test_execution_id": str(uuid.uuid4())}

    memo = recording_visibility.prime_recordings_kept([missing, kept])

    assert recording_visibility.call_recordings_kept(missing, memo) is False
    assert recording_visibility.call_recordings_kept(missing) is False
    # A call whose run resolves, and no environment owns, keeps them.
    assert recording_visibility.call_recordings_kept(kept, memo) is True


@pytest.mark.parametrize("link", ["random", "other-org"])
def test_a_span_whose_call_id_names_no_call_of_the_organization_is_withheld(
    organization, workspace, user, link
):
    call_id = str(uuid.uuid4()) if link == "random" else str(_other_org_call(user).id)
    _, _, (kept_call,) = _voice_run(organization, workspace)
    unresolved = _span(call_id)
    # A span that names no call, one whose id is not a call id, and one linked
    # to a call whose run keeps its recordings.
    controls = [_span(None), _span("not-a-call-id"), _span(kept_call.id)]

    gate = PageRecordingGate(organization, [unresolved, *controls])

    assert gate.withholds(unresolved)
    served = gate.attributes(unresolved)
    assert RECORDING_URL not in json.dumps(served)
    assert served["call.status"] == "ended"
    for attributes in controls:
        assert not gate.withholds(attributes)
        assert gate.attributes(attributes) is attributes
    kept = recording_visibility.linked_call_recordings_kept
    assert kept(call_id, organization) is False
    assert kept("not-a-call-id", organization) is True
    assert kept(None, organization) is True


def _audio_span(call_id):
    """A pulled voice span's attributes, naming ``call_id`` as its call, that
    holds a URL only under keys that name no recording."""
    return {
        SIMULATION_MARK_KEY: str(call_id),
        "tts.audio": AUDIO_URL,
        "note": f"Replay at {POLICY_URL} today",
        "call.status": "ended",
    }


@pytest.mark.parametrize("link", ["random", "other-org"])
def test_a_span_whose_call_id_names_no_call_is_served_with_no_url_at_all(
    organization, workspace, user, link
):
    call_id = str(uuid.uuid4()) if link == "random" else str(_other_org_call(user).id)
    withheld_run, _, (withheld_call,) = _voice_run(organization, workspace)
    _own(withheld_run, "traces", organization, workspace)
    _, _, (kept_call,) = _voice_run(organization, workspace)
    unresolved = _audio_span(call_id)
    # A span linked to a call of the organization whose run keeps no
    # recordings: its call's own URLs can be read, so only those go.
    withheld = {**_audio_span(withheld_call.id), "recording_url": RECORDING_URL}
    controls = [_audio_span("not-a-call-id"), _audio_span(kept_call.id)]

    gate = PageRecordingGate(organization, [unresolved, withheld, *controls])

    assert gate.withholds(unresolved)
    served = gate.attributes(unresolved)
    assert "://" not in json.dumps(served)
    assert served["call.status"] == "ended"
    assert served["note"].startswith("Replay at")
    payload = gate.payload(
        {"input": f"Audio at {AUDIO_URL}", "audio": AUDIO_URL, "status": "ended"},
        unresolved,
    )
    assert "://" not in json.dumps(payload)
    assert payload["status"] == "ended"
    served_withheld = gate.attributes(withheld)
    assert "recording_url" not in served_withheld
    assert served_withheld["tts.audio"] == AUDIO_URL
    assert served_withheld["note"] == f"Replay at {POLICY_URL} today"
    for attributes in controls:
        assert gate.attributes(attributes) is attributes


@pytest.mark.parametrize("link", ["random", "other-org"])
def test_the_playground_serves_a_span_whose_call_id_names_no_call_with_no_url(
    organization, user, link
):
    call_id = str(uuid.uuid4()) if link == "random" else str(_other_org_call(user).id)
    span = {
        "id": "span-1",
        "span_attributes": _audio_span(call_id),
        "metadata": {},
        "input": f"Listen at {AUDIO_URL}",
        "output": "Done",
    }
    control = {**span, "span_attributes": _audio_span("not-a-call-id")}

    served = span_for_run(span, organization)

    assert "://" not in json.dumps(served)
    assert served["output"] == "Done"
    assert served["span_attributes"]["call.status"] == "ended"
    assert span_for_run(control, organization) is control


def _trace_context():
    """A trace context that quotes a URL that is not a recording."""
    return {
        "id": "trace-1",
        "input": f"Listen at {AUDIO_URL}",
        "output": "Done",
        "metadata": {"help": POLICY_URL},
    }


def _trace_span(call_id):
    """A span of the trace, as ``trace_context_for_run`` reads it."""
    return SimpleNamespace(span_attributes=_audio_span(call_id), metadata={})


@pytest.mark.parametrize("link", ["random", "other-org"])
def test_the_playground_trace_context_naming_no_call_is_served_with_no_url(
    organization, user, link
):
    call_id = str(uuid.uuid4()) if link == "random" else str(_other_org_call(user).id)

    served = trace_context_for_run(
        _trace_context(), [_trace_span(call_id)], organization
    )

    assert "://" not in json.dumps(served)
    assert served["id"] == "trace-1"
    assert served["output"] == "Done"
    assert served["input"].startswith("Listen at")
    # A trace whose span names an id that is not a call id is served as it is.
    control = trace_context_for_run(
        _trace_context(), [_trace_span("not-a-call-id")], organization
    )
    assert control == _trace_context()


def _withheld_and_kept_calls(organization, workspace):
    """A call of the organization whose run keeps no recordings, and one whose
    run keeps them."""
    withheld_run, _, (withheld,) = _voice_run(organization, workspace)
    _own(withheld_run, "traces", organization, workspace)
    kept_run, _, (kept,) = _voice_run(organization, workspace)
    _own(kept_run, "full", organization, workspace)
    return withheld, kept


def _playground_span(call_id):
    """A span naming ``call_id`` as its call, whose input, output and metadata
    quote URLs that are not recordings."""
    return {
        "id": "span-1",
        "span_attributes": _audio_span(call_id),
        "metadata": {"help": POLICY_URL},
        "input": f"Listen at {AUDIO_URL}",
        "output": f"Done, see {POLICY_URL}",
    }


def test_the_playground_serves_a_withheld_span_with_no_url_at_all(
    organization, workspace
):
    # The organization is known and the span names a call of it: every URL
    # is left out all the same, not only the recordings.
    withheld, kept = _withheld_and_kept_calls(organization, workspace)

    served = span_for_run(_playground_span(withheld.id), organization)

    assert "://" not in json.dumps(served)
    assert served["id"] == "span-1"
    assert served["input"].startswith("Listen at")
    assert served["output"].startswith("Done, see")
    assert served["span_attributes"]["call.status"] == "ended"
    assert served["span_attributes"]["note"].startswith("Replay at")
    # A span whose run keeps its recordings is served as it is.
    control = _playground_span(kept.id)
    assert span_for_run(control, organization) is control
    assert control == _playground_span(kept.id)


def test_the_playground_serves_a_withheld_trace_context_with_no_url_at_all(
    organization, workspace
):
    # The organization is known and the trace's span names a call of it:
    # every URL is left out all the same, not only the recordings.
    withheld, kept = _withheld_and_kept_calls(organization, workspace)

    served = trace_context_for_run(
        _trace_context(), [_trace_span(withheld.id)], organization
    )

    assert "://" not in json.dumps(served)
    assert served["id"] == "trace-1"
    assert served["output"] == "Done"
    assert served["input"].startswith("Listen at")
    # A trace whose run keeps its recordings is served as it is.
    control = trace_context_for_run(
        _trace_context(), [_trace_span(kept.id)], organization
    )
    assert control == _trace_context()


def _row_linked_trace_context(call_id):
    """``_trace_context`` whose own metadata, its trace row's, links
    ``call_id``."""
    context = _trace_context()
    context["metadata"] = {**context["metadata"], "call_execution_id": str(call_id)}
    return context


def test_the_playground_withholds_a_trace_context_linked_in_its_own_metadata_only(
    organization, workspace
):
    # No span of the trace links a call: only the trace row's metadata does.
    withheld, kept = _withheld_and_kept_calls(organization, workspace)
    unlinked = SimpleNamespace(
        span_attributes={"tts.audio": AUDIO_URL, "call.status": "ended"},
        metadata={},
    )

    served = trace_context_for_run(
        _row_linked_trace_context(withheld.id), [unlinked], organization
    )

    assert "://" not in json.dumps(served)
    assert served["id"] == "trace-1"
    assert served["output"] == "Done"
    assert served["input"].startswith("Listen at")
    assert served["metadata"]["call_execution_id"] == str(withheld.id)
    # A trace whose run keeps its recordings is served as it is.
    control = trace_context_for_run(
        _row_linked_trace_context(kept.id), [unlinked], organization
    )
    assert control == _row_linked_trace_context(kept.id)


def test_the_session_mapping_serves_a_withheld_span_with_no_url_at_all(
    organization, workspace
):
    from model_hub.utils.eval_playground_span_context import _RunRecordingGate

    # The organization is known and the span names a call of it: every URL
    # is left out all the same, as the span id path hands a span over.
    withheld, kept = _withheld_and_kept_calls(organization, workspace)
    linked = _audio_span(withheld.id)
    control = _audio_span(kept.id)
    gate = _RunRecordingGate(organization)
    gate.prime([linked, control], [None, None], ["trace-1", "trace-2"])

    # Read with its trace, and on its own.
    for trace_id in ("trace-1", None):
        served = gate(linked, None, trace_id)
        assert "://" not in json.dumps(served)
        assert served["call.status"] == "ended"
        assert served["note"].startswith("Replay at")
    # A span whose run keeps its recordings is served as it is.
    assert gate(control, None, "trace-2") is control
    assert gate(control, None, None) is control


@pytest.mark.parametrize("link", ["random", "other-org"])
def test_the_session_mapping_serves_a_span_whose_call_id_names_no_call_with_no_url(
    organization, user, link
):
    from model_hub.utils.eval_playground_span_context import _RunRecordingGate

    call_id = str(uuid.uuid4()) if link == "random" else str(_other_org_call(user).id)
    unresolved = _audio_span(call_id)
    control = _audio_span("not-a-call-id")
    gate = _RunRecordingGate(organization)
    gate.prime([unresolved, control], [None, None], ["trace-1", "trace-2"])

    # Read with its trace, and on its own.
    for trace_id in ("trace-1", None):
        served = gate(unresolved, None, trace_id)
        assert "://" not in json.dumps(served)
        assert served["call.status"] == "ended"
        assert served["note"].startswith("Replay at")
    # A span whose id is not a call id is served as it is.
    assert gate(control, None, "trace-2") is control


def test_a_call_id_that_names_no_call_stands_for_every_url(organization, workspace):
    unresolved = str(uuid.uuid4())
    _, _, (call, silent_call) = _voice_run(organization, workspace, calls=2)
    CallExecution._base_manager.filter(id=silent_call.id).update(
        recording_url=None,
        stereo_recording_url=None,
        provider_call_data=None,
        call_metadata={},
    )
    every_url = recording_visibility.EVERY_URL_KEYS

    urls = recording_visibility.linked_call_recording_urls(
        [unresolved, call.id, silent_call.id], organization
    )

    assert urls[unresolved] == every_url
    # A call found keeps its own URL keys; one that holds none, none.
    assert urls[str(call.id)]
    assert recording_visibility.EVERY_URL_KEY not in urls[str(call.id)]
    assert urls[str(silent_call.id)] == frozenset()
    text = f"See {POLICY_URL} now"
    assert recording_visibility.text_without_recordings(text, every_url) == "See  now"
    assert recording_visibility.without_recordings(
        {"help": POLICY_URL, "turns": 3}, every_url
    ) == {"help": "", "turns": 3}
    # Without it, a URL that is not a recording is kept.
    assert recording_visibility.text_without_recordings(text, frozenset()) == text
    assert recording_visibility.without_recordings({"help": POLICY_URL}) == {
        "help": POLICY_URL
    }


def test_a_test_execution_a_read_names_is_withheld_where_it_is_not_found(
    organization, workspace, user
):
    _, test_execution, _ = _voice_run(organization, workspace)
    other_call = _other_org_call(user)
    kept = recording_visibility.execution_recordings_kept

    assert kept(str(uuid.uuid4()), organization) is False
    assert kept(other_call.test_execution_id, organization) is False
    # One found in the organization, of a run no environment owns, and no id
    # or an id that is not one, are served as before.
    assert kept(test_execution.id, organization) is True
    assert kept(None, organization) is True
    assert kept("not-a-test-execution", organization) is True


# --- Lookups under their own statement timeout ----------------------------------


@pytest.fixture
def postgres():
    if connection.vendor != "postgresql":
        pytest.skip("the statement timeout is PostgreSQL's")


def _lookup_timeout(monkeypatch, timeout_ms):
    """Cap every recording lookup at ``timeout_ms``. Set even where no such
    cap is read, so a read without one fails on what it serves."""
    monkeypatch.setattr(
        recording_visibility, "RECORDING_LOOKUP_TIMEOUT_MS", timeout_ms, raising=False
    )


def _statement_timeout():
    with connection.cursor() as cursor:
        cursor.execute("SHOW statement_timeout")
        return cursor.fetchone()[0]


def _slow_level(level):
    """A stand-in for the level lookup whose query outlasts a short
    statement timeout."""

    def lookup(run_test_id):
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_sleep(1)")
        return level

    return lookup


def test_a_level_lookup_runs_under_its_own_statement_timeout(
    postgres, organization, workspace, monkeypatch
):
    from simulate.services import harness_evals

    run_test, _, _ = _voice_run(organization, workspace)
    _own(run_test, "traces", organization, workspace)
    _lookup_timeout(monkeypatch, 1234)
    real_lookup = harness_evals.harness_artifact_level
    seen = []

    def lookup(run_test_id):
        seen.append(_statement_timeout())
        return real_lookup(run_test_id)

    monkeypatch.setattr(harness_evals, "harness_artifact_level", lookup)
    before = _statement_timeout()

    kept = recording_visibility.run_test_recordings_kept(run_test.id)

    assert kept is False
    assert before != "1234ms"
    assert seen == ["1234ms"]
    # Put back once the lookup is done.
    assert _statement_timeout() == before


def test_a_lookup_past_its_statement_timeout_raises_and_the_transaction_lives_on(
    postgres, organization, workspace, monkeypatch
):
    from simulate.services import harness_evals

    run_test, _, (call,) = _voice_run(organization, workspace)
    _lookup_timeout(monkeypatch, 50)
    monkeypatch.setattr(harness_evals, "harness_artifact_level", _slow_level("full"))

    with pytest.raises(OperationalError):
        recording_visibility.run_test_recordings_kept(run_test.id)

    # Only the lookup was rolled back: the transaction around it reads on.
    assert CallExecution.objects.filter(id=call.id).exists()


# --- A recording quoted in JSON text --------------------------------------------


def test_a_recording_quoted_in_a_sentence_inside_json_text_is_cut():
    urls = recording_visibility.recording_urls_in(
        {"recording_url": RECORDING_URL, "stereo_recording_url": STEREO_URL}
    )
    text = json.dumps(
        {
            "recording_url": RECORDING_URL,
            "note": f"Listen to {STEREO_URL}.",
            "nested": json.dumps({"summary": f"Heard at {RECORDING_URL} today"}),
            "policy": POLICY_URL,
        }
    )
    plain = json.dumps({"note": "Nothing recorded", "policy": POLICY_URL})

    served = recording_visibility.text_without_recordings(text, urls)

    assert RECORDING_URL not in served
    assert STEREO_URL not in served
    assert json.loads(served) == {
        "note": "Listen to .",
        "nested": json.dumps({"summary": "Heard at  today"}),
        "policy": POLICY_URL,
    }
    # Text that quotes no recording is served as it is.
    assert recording_visibility.text_without_recordings(plain, urls) == plain


def _json_tool_output(call):
    """A tool output column of JSON text that holds the call's recording under
    a recording key, and quotes another in a sentence."""
    CallExecution.objects.filter(id=call.id).update(
        tool_outputs={
            "lookup": {
                "name": "Lookup",
                "value": json.dumps(
                    {"recording_url": RECORDING_URL, "note": f"Listen to {STEREO_URL}."}
                ),
                "reason": "",
            }
        }
    )


def _export(auth_client, test_execution):
    response = auth_client.get(
        f"/simulate/export/{test_execution.id}/?type=testexecution"
    )
    assert response.status_code == status.HTTP_200_OK
    return response.content.decode()


def test_the_csv_export_cuts_a_recording_quoted_inside_json_text(
    auth_client, organization, workspace
):
    withheld_run, withheld_execution, (withheld,) = _voice_run(organization, workspace)
    _own(withheld_run, "traces", organization, workspace)
    _json_tool_output(withheld)
    kept_run, kept_execution, (kept,) = _voice_run(organization, workspace)
    _own(kept_run, "full", organization, workspace)
    _json_tool_output(kept)

    body = _export(auth_client, withheld_execution)

    assert RECORDING_URL not in body
    assert STEREO_URL not in body
    assert "Listen to" in body
    # A run that keeps its recordings exports the cell as before.
    kept_body = _export(auth_client, kept_execution)
    assert RECORDING_URL in kept_body
    assert f"Listen to {STEREO_URL}." in kept_body


# --- The eval playground's final call context -----------------------------------


@pytest.fixture
def judge(auth_client, monkeypatch):
    """Run the eval playground on a named call with ``template`` and
    ``config``; returns the call context handed to the judge."""
    run_eval = Mock(
        return_value={
            "output": "Passed",
            "reason": "model-free capture",
            "model": "",
            "metadata": {},
            "output_type": "Pass/Fail",
            "log_id": None,
        }
    )
    monkeypatch.setattr(playground, "run_eval_func", run_eval)
    monkeypatch.setattr("tfc.ee_gates.turing_oss_gate_for_template", lambda *_: None)

    def run(call, template, config):
        monkeypatch.setattr(
            playground,
            "_get_accessible_eval_template_for_request",
            lambda *a, **k: template,
        )
        run_eval.reset_mock()
        response = auth_client.post(
            "/model-hub/eval-playground/",
            {
                "template_id": str(uuid.uuid4()),
                "call_id": str(call.id),
                "run_test_id": str(call.test_execution.run_test_id),
                "model": "",
                "config": config,
            },
            format="json",
        )
        assert response.status_code == 200, response.data
        run_eval.assert_called_once()
        return run_eval.call_args.kwargs["call_context"]

    return run


def _hosted_harness_call(organization, workspace, level):
    """A hosted harness call whose scenario and tool call each quote a URL, of
    a run its environment owns at ``level``."""
    call = _create_call(organization, workspace)
    _own(call.test_execution.run_test, level, organization, workspace)
    metadata = {**call.call_metadata, **_hosted()}
    metadata["row_data"] = {
        **metadata["row_data"],
        "situation": f"Return the order at {SCENARIO_URL} today",
    }
    call.call_metadata = metadata
    call.provider_call_data = {
        **call.provider_call_data,
        "livekit": {
            "tool_calls": [
                {
                    "name": "lookup_ticket",
                    "arguments": {"ticket": 77},
                    "result": f"Ticket at {TICKET_URL} is open",
                    "ok": True,
                }
            ]
        },
    }
    call.save(update_fields=["call_metadata", "provider_call_data"])
    return call


def _call_with_notes(organization, workspace, level):
    """A call whose summary and analysis quote a URL, of a run its
    environment owns at ``level``."""
    call = _create_call(organization, workspace)
    _own(call.test_execution.run_test, level, organization, workspace)
    CallExecution.objects.filter(id=call.id).update(
        call_summary=f"Caller asked about the review at {NOTES_URL}",
        analysis_data={"links": [NOTES_URL]},
    )
    call.refresh_from_db()
    return call


def test_a_hosted_harness_call_context_holds_no_url_where_no_recording_is_kept(
    judge, organization, workspace
):
    withheld = _hosted_harness_call(organization, workspace, "traces")
    kept = _hosted_harness_call(organization, workspace, "full")

    sent = judge(withheld, AGENT, ON)

    assert isinstance(sent, HostedCallContext)
    assert "://" not in json.dumps(sent, default=str)
    harness = sent["harness"]
    assert harness["scenario"]["situation"].startswith("Return the order at")
    assert harness["tool_calls"][0]["name"] == "lookup_ticket"
    # A run that keeps its recordings is handed the hosted context as before.
    kept_sent = judge(kept, AGENT, ON)
    assert isinstance(kept_sent, HostedCallContext)
    assert kept_sent == call_context_for(kept, ON, AGENT)
    assert SCENARIO_URL in json.dumps(kept_sent, default=str)
    assert TICKET_URL in json.dumps(kept_sent, default=str)


def test_a_call_context_holds_no_url_where_no_recording_is_kept(
    judge, organization, workspace
):
    template = SimpleNamespace(config={}, model=None)
    config = {"data_injection": {"call_context": True}}
    withheld = _call_with_notes(organization, workspace, "traces")
    kept = _call_with_notes(organization, workspace, "full")

    sent = judge(withheld, template, config)

    assert type(sent) is dict
    assert sent["id"] == str(withheld.id)
    assert "://" not in json.dumps(sent, default=str)
    assert sent["call_summary"].startswith("Caller asked about the review")
    # A run that keeps its recordings is handed its context as before.
    kept_sent = judge(kept, template, config)
    assert kept_sent["call_summary"] == f"Caller asked about the review at {NOTES_URL}"
    assert kept_sent["analysis_data"] == {"links": [NOTES_URL]}
    assert kept_sent["recording_url"] == RECORDING_URL


@pytest.fixture
def composite(auth_client, monkeypatch, organization, workspace):
    """Run a composite eval, saved or ad hoc, on a call; returns the call
    context its children are run with."""
    suffix = uuid.uuid4().hex[:8]
    child = EvalTemplate.no_workspace_objects.create(
        name=f"core-gate-child-{suffix}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "Pass/Fail"},
        visible_ui=True,
    )
    parent = EvalTemplate.no_workspace_objects.create(
        name=f"core-gate-composite-{suffix}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={},
        visible_ui=True,
        template_type="composite",
        aggregation_enabled=True,
        aggregation_function="weighted_avg",
    )
    CompositeEvalChild.objects.create(parent=parent, child=child, order=0, weight=1.0)
    execute = Mock(
        return_value=CompositeRunOutcome(
            child_results=[],
            aggregate_score=None,
            aggregate_pass=None,
            summary=None,
            error_localizer_results=None,
        )
    )
    monkeypatch.setattr(
        "model_hub.utils.composite_execution.execute_composite_children_sync",
        execute,
    )

    def run(route, call):
        execute.reset_mock()
        body = {
            "mapping": {},
            "model": "",
            "config": {},
            "call_context": {"id": str(call.id)},
        }
        if route == "saved":
            url = f"/model-hub/eval-templates/{parent.id}/composite/execute/"
        else:
            url = "/model-hub/eval-templates/composite/execute-adhoc/"
            body["child_template_ids"] = [str(child.id)]
        response = auth_client.post(url, body, format="json")
        assert response.status_code == 200, response.data
        execute.assert_called_once()
        return execute.call_args.kwargs["call_context"]

    return run


@pytest.mark.parametrize("route", ["saved", "adhoc"])
def test_a_composite_run_hands_on_no_url_where_no_recording_is_kept(
    composite, organization, workspace, route
):
    withheld = _call_with_notes(organization, workspace, "traces")
    kept = _call_with_notes(organization, workspace, "full")

    sent = composite(route, withheld)

    assert sent["id"] == str(withheld.id)
    assert "://" not in json.dumps(sent, default=str)
    # A run that keeps its recordings hands its context on as before.
    kept_sent = composite(route, kept)
    assert kept_sent["call_summary"] == f"Caller asked about the review at {NOTES_URL}"
    assert kept_sent["recording_url"] == RECORDING_URL


# --- The session comparison -----------------------------------------------------

COMPARISON_VIEW = "simulate.views.session_comparison_chat_sim"
BASELINE_SPAN = {"span_attributes": {RECORDING_ATTR_KEYS["stereo"]: BASELINE_URL}}


def _replayed_voice_call(organization, workspace, user, level):
    """A completed voice call replaying a baseline trace, of a run its
    environment owns at ``level``."""
    run_test, _, (call,) = _voice_run(organization, workspace)
    _own(run_test, level, organization, workspace)
    dataset = Dataset.no_workspace_objects.create(
        name=f"Replay Dataset {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )
    row = Row.objects.create(
        dataset=dataset, order=0, metadata={"trace_id": "baseline-trace"}
    )
    CallExecution.objects.filter(id=call.id).update(row_id=row.id)
    call.refresh_from_db()
    return call


@pytest.fixture
def comparison(auth_client):
    """GET the session comparison of a call, the trace store's reads of its
    baseline stood in for."""

    def get(call):
        with (
            patch(
                f"{COMPARISON_VIEW}.fetch_voice_conversation_span",
                return_value=BASELINE_SPAN,
            ),
            patch(
                f"{COMPARISON_VIEW}.fetch_voice_trace_comparison_metrics",
                return_value=[],
            ),
            patch(
                f"{COMPARISON_VIEW}.fetch_voice_trace_comparison_transcripts",
                return_value={
                    "base_session_transcripts": [],
                    "comparison_call_transcripts": [],
                },
            ),
        ):
            return auth_client.get(
                f"/simulate/call-executions/{call.id}/session-comparison/"
            )

    return get


def test_the_session_comparison_serves_the_simulated_recordings_only_where_kept(
    comparison, organization, workspace, user
):
    withheld = _replayed_voice_call(organization, workspace, user, "traces")
    kept = _replayed_voice_call(organization, workspace, user, "full")

    response = comparison(withheld)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["comparison_recordings"] == {
        "baseline": {"stereo": BASELINE_URL},
        "simulated": {},
    }
    served = response.content.decode()
    assert RECORDING_URL not in served
    assert STEREO_URL not in served
    # A run that keeps its recordings is served them as before.
    kept_response = comparison(kept)
    assert kept_response.status_code == status.HTTP_200_OK, kept_response.content
    recordings = kept_response.json()["result"]["comparison_recordings"]
    assert recordings == fetch_comparison_recordings(
        kept, "baseline-trace", _span=BASELINE_SPAN
    )
    assert recordings["simulated"]["stereo"] == STEREO_URL


def test_the_session_comparison_serves_no_recording_where_the_verdict_times_out(
    postgres, comparison, organization, workspace, user, monkeypatch
):
    from simulate.services import harness_evals

    call = _replayed_voice_call(organization, workspace, user, "full")
    _lookup_timeout(monkeypatch, 50)
    monkeypatch.setattr(harness_evals, "harness_artifact_level", _slow_level("full"))

    response = comparison(call)

    assert response.status_code in (
        status.HTTP_500_INTERNAL_SERVER_ERROR,
        status.HTTP_503_SERVICE_UNAVAILABLE,
    )
    served = response.content.decode()
    for url in (RECORDING_URL, STEREO_URL, BASELINE_URL):
        assert url not in served
