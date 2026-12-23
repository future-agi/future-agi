"""My submissions and the review queue read the checks and the history of all rows at once: the
answer is the one each submission gives alone, and a longer list needs no more queries."""

from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from omega_hub.models import CheckJob
from omega_hub.tests.flows import publish
from omega_hub.tests.helpers import entry_files, run_checks, submit, token_client

pytestmark = pytest.mark.django_db
MINE = "/omega-hub/v1/submissions"
QUEUE = "/omega-hub/v1/review/queue"


def _in_review(world, name, **report_options):
    files = entry_files("first-agent", manifest={"id": name})
    sent = submit(
        token_client(world.token_a), "future-agi", files, name=name, version="1.0.0"
    )
    assert sent.status_code == 201, sent.content
    run_checks(files, **report_options)
    return sent.json()["id"]


def _published(world, name):
    return publish(world, "first-agent", manifest={"id": name})


def _add(world, names):
    for name in names:
        _published(world, f"{name}-out")
        # Checked twice: the page shows the newer check only.
        job = CheckJob.objects.get(submission=_in_review(world, name))
        older = CheckJob.objects.create(submission=job.submission, status="errored")
        CheckJob.objects.filter(pk=older.pk).update(
            created_at=job.created_at - timedelta(minutes=5)
        )


def _get(client, url):
    with CaptureQueriesContext(connection) as captured:
        answer = client.get(url)
    assert answer.status_code == 200, answer.content
    return answer.json(), len(captured)


def test_every_row_of_my_submissions_is_the_submission_itself(world):
    _add(world, ["one", "two"])
    rows, _ = _get(world.a, MINE)
    assert len(rows) == 4
    for row in rows:
        assert row == _get(world.a, f"{MINE}/{row['id']}")[0]
        assert row["checkSummary"] and row["timeline"]
    published = {row["published"] for row in rows}
    assert published == {None, "future-agi/one-out@1.0.0", "future-agi/two-out@1.0.0"}


@pytest.mark.parametrize("url", [MINE, QUEUE])
def test_a_longer_list_needs_no_more_queries(world, url):
    _add(world, ["one"])
    _get(world.a, url)  # the first request of a session also looks up who is asking
    short, before = _get(world.a, url)
    _add(world, ["two", "three", "four"])
    long, after = _get(world.a, url)
    assert len(long) == 8 if url == MINE else long["count"] == short["count"] + 3
    assert after == before
