"""The bodies the page's new ways into an explanation send, as the
explanation request takes them: "Why did the eval change?" on Evals vs
users, a release line's label on a topic's chart, and an Ask run's step."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from tracer.views.why import WhyExplanationRequestSerializer

END = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
START = END - timedelta(days=14)


def taken(body) -> tuple[bool, dict]:
    serializer = WhyExplanationRequestSerializer(data=body)
    ok = serializer.is_valid()
    return ok, serializer.errors


def test_an_eval_explained_by_its_id_alone_over_the_views_days():
    body = {
        "project_id": str(uuid4()),
        "metric": {"type": "eval_metric", "id": str(uuid4())},
        "start": START.isoformat(),
        "end": END.isoformat(),
        "bucket": "day",
    }
    assert taken(body) == (True, {})
    # Its name is the server's to give: a label is an Ask answer's field.
    named = {**body, "metric": {**body["metric"], "label": "Tone"}}
    assert taken(named)[0] is False


def test_a_topic_compared_before_and_after_a_release():
    body = {
        "project_id": str(uuid4()),
        "metric": {
            "type": "topic_measure",
            "id": "resolution_rate",
            "topic_id": str(uuid4()),
            "lens": "want",
        },
        "start": (END - timedelta(days=21)).isoformat(),
        "end": END.isoformat(),
        "bucket": "day",
        "compare": "before_marker",
        "marker_id": str(uuid4()),
    }
    assert taken(body) == (True, {})
    # The release is required for the comparison.
    assert taken({k: v for k, v in body.items() if k != "marker_id"})[0] is False


def test_an_ask_answers_share_explained_across_the_step_its_timeline_found():
    body = {
        "project_id": str(uuid4()),
        "metric": {
            "type": "ask_answer",
            "task_id": str(uuid4()),
            "config_id": str(uuid4()),
            "label": "No",
        },
        "start": START.isoformat(),
        "end": END.isoformat(),
        "bucket": "hour",
        "split_at": (START + timedelta(days=4)).isoformat(),
    }
    assert taken(body) == (True, {})
