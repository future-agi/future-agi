"""RL training page: filters on the workspace runs, compare on one lock, the run to
compare with, and deleting a run."""

import json
import uuid
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.tests.test_rbac_regressions import _viewer_client
from simulate.models import (
    HarnessLockedVersion,
    HostedHarnessJob,
    RlEvaluation,
    RlSession,
    RlTrainingRun,
)
from simulate.services import (
    rl_evaluations,
    rl_sessions,
    rl_training_runs,
    rl_ui_runs,
)
from simulate.tests.test_rl_front_door import _key
from simulate.tests.test_rl_path_b import _start, chat_agent, started
from simulate.tests.test_rl_ui_endpoints import (
    WORKSPACE_RUNS,
    _held_out_result,
    _locked_environment,
    _make_session,
    _other_organization,
    _other_workspace,
    _ready_entry,
    _ready_suite,
    _relock,
    _training_run,
    _ui_url,
)
from tfc.tests.sign_in import password_sign_in

__all__ = ["chat_agent", "started"]

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True


def _run(
    lock, key, name, *, hours_ago, trains="model", state="finished", task="task-1"
):
    """A named run of the lock's environment with one attempt, started ``hours_ago``."""
    at = timezone.now() - timedelta(hours=hours_ago)
    run = _training_run(lock.environment, key, name)
    RlTrainingRun.no_workspace_objects.filter(id=run.id).update(
        created_at=at, trains=trains, state=state
    )
    run.refresh_from_db()
    _make_session(lock, api_key=key, training_run=run, task=task, created_at=at)
    return run


def _refs(body):
    return {row["run"]["run_ref"] for row in body["results"] if row["run"]}


@pytest.fixture
def rows_read(monkeypatch):
    """The attempts and held-out results the run lists are built from, as they are read."""
    read: list = []
    entries_from = rl_ui_runs._entries_from

    def spy(target, inputs, lock):
        read.extend([*inputs.sessions, *inputs.evals])
        return entries_from(target, inputs, lock)

    monkeypatch.setattr(rl_ui_runs, "_entries_from", spy)
    return read


def _outsiders(user, organization):
    """A client of another workspace of the organization, and one of another organization."""
    other_user, foreign_ws = _other_organization()
    return (
        password_sign_in(user, _other_workspace(user, organization)),
        password_sign_in(other_user, foreign_ws),
    )


def test_workspace_runs_filters_paging_and_environment_list(
    signed_in_client, user, workspace, lock, storage
):
    env = lock.environment
    key = _key(env.organization, workspace, user, kind="rl_trainer")
    alpha = _run(lock, key, "alpha-ckpt", hours_ago=3)
    beta = _run(lock, key, "beta", hours_ago=2, state="running")
    gamma = _run(lock, key, "gamma", hours_ago=1, trains="agent", state="cancelled")
    second = _locked_environment(user, workspace, storage, "second")
    delta = _run(second, key, "delta", hours_ago=4)
    waiting = _locked_environment(user, workspace, storage, "waiting")
    retail = _ready_suite("zebra", "Zebra Bank", "1")
    ready = _ready_entry(
        retail, workspace, key, "omega", at=timezone.now() - timedelta(hours=5)
    )
    ref = {run.name: f"tr_{run.id}" for run in (alpha, beta, gamma, delta, ready)}

    def read(client=signed_in_client, **params):
        resp = client.get(WORKSPACE_RUNS, params)
        assert resp.status_code == 200, resp.content
        return resp.json()

    everything = read()
    assert everything["count"] == 6  # Five runs and the environment with none.
    assert _refs(everything) == set(ref.values())
    environments = everything["environments"]
    # Each environment once, by name, the one with no run included.
    assert sorted(
        (one["environment_id"] or one["suite_release_id"]) for one in environments
    ) == sorted(
        str(one)
        for one in (env.id, second.environment_id, waiting.environment_id, retail.id)
    )
    listed = [one["name"].casefold() for one in environments]
    assert listed == sorted(listed) and "zebra bank" in listed

    at_beta = beta.created_at.isoformat()
    # Each filter alone, then together with AND; after is inclusive, before is exclusive.
    for params, names in (
        ({"search": "ALPHA"}, ["alpha-ckpt"]),
        ({"search": "zebra bank"}, ["omega"]),  # The environment's name.
        ({"status": "running"}, ["beta"]),
        ({"trains": "agent"}, ["gamma"]),
        ({"environment_id": str(second.environment_id)}, ["delta"]),
        ({"suite_release_id": str(retail.id)}, ["omega"]),
        ({"suite_release_id": str(uuid.uuid4())}, []),
        ({"started_after": at_beta}, ["beta", "gamma"]),
        ({"started_before": at_beta}, ["alpha-ckpt", "delta", "omega"]),
        ({"status": "finished", "trains": "model"}, ["alpha-ckpt", "delta", "omega"]),
        ({"status": "finished", "environment_id": str(env.id)}, ["alpha-ckpt"]),
        ({"search": "alpha", "status": "running"}, []),
    ):
        body = read(**params)
        assert _refs(body) == {ref[name] for name in names}, params
        assert body["count"] == len(names), params
        assert body["environments"] == environments, params
    assert read(search="  ")["count"] == 6  # A blank search is no filter.

    waiting_id = str(waiting.environment_id)
    waiting_name = next(
        one["name"] for one in environments if one["environment_id"] == waiting_id
    )

    def finds_waiting(**params):
        rows = read(**params)["results"]
        return (waiting_id, None) in [
            (row["environment_id"], row["run"]) for row in rows
        ]

    for params in ({"search": waiting_name.upper()}, {"environment_id": waiting_id}):
        assert finds_waiting(**params), params
        assert not finds_waiting(**params, status="finished"), params
    assert not finds_waiting(search="alpha")

    # Count and paging follow the filters; the environment list stays whole.
    paged = read(trains="model", page=2, page_size=3)
    assert (paged["count"], paged["page"], len(paged["results"])) == (4, 2, 1)
    assert paged["environments"] == environments

    for bad in (
        {"status": "done"},
        {"trains": "robot"},
        {"environment_id": "phone-agent"},
        {"suite_release_id": "x"},
        {"started_after": "yesterday"},
        {"started_before": "soon"},
        {"search": "a" * 256},
        {"environment_id": str(env.id), "suite_release_id": str(retail.id)},
    ):
        assert signed_in_client.get(WORKSPACE_RUNS, bad).status_code == 400, bad

    # Filters cost no query.
    with CaptureQueriesContext(connection) as plain:
        read()
    with CaptureQueriesContext(connection) as filtered:
        read(search="a", status="finished", trains="model", started_after=at_beta)
    assert len(filtered.captured_queries) == len(plain.captured_queries)

    # Another workspace and another organization reach nothing with any param.
    for outsider in _outsiders(user, env.organization):
        for params in (
            {"environment_id": str(env.id)},
            {"search": "alpha"},
            {"status": "finished"},
            {"trains": "model"},
            {"started_before": timezone.now().isoformat()},
        ):
            body = read(outsider, **params)
            assert body["count"] == 0 and body["results"] == [], params
            shown = json.dumps(body)
            assert str(env.id) not in shown and str(alpha.id) not in shown


def test_each_run_names_the_run_to_compare_with(
    signed_in_client, user, workspace, lock
):
    env = lock.environment
    key = _key(env.organization, workspace, user, kind="rl_trainer")
    m1 = _run(lock, key, "m1", hours_ago=6)
    m2 = _run(lock, key, "m2", hours_ago=5)
    _run(lock, key, "a1", hours_ago=4, trains="agent")
    _run(lock, key, "m3", hours_ago=3)
    _make_session(lock, api_key=key)  # Untagged.
    _training_run(env, key, "no-attempts")
    newer = _relock(lock, user)
    m4 = _run(newer, key, "m4", hours_ago=1)

    def by_name(body):
        return {
            row["run"]["name"]: row["run"]["compare_with"]
            for row in body["results"]
            if row["run"]
        }

    def previous(run, on=lock):
        return {
            "run_ref": f"tr_{run.id}",
            "name": run.name,
            "basis": "previous",
            "lock_id": str(on.id),
        }

    expected = {
        "m1": None,  # The first run.
        "m2": previous(m1),
        "a1": None,  # Trains an agent; the others train a model.
        "m3": previous(m2),  # The agent run between them is skipped.
        "m4": None,  # On another lock.
        "no-attempts": None,
        "Untagged attempts": None,
    }
    assert by_name(signed_in_client.get(WORKSPACE_RUNS).json()) == expected
    own = signed_in_client.get(_ui_url(env.id, "runs/")).json()["results"]
    assert {row["name"]: row["compare_with"] for row in own} == expected

    # It ignores the page and the filters: m2 is on neither.
    alone = signed_in_client.get(WORKSPACE_RUNS, {"search": "m3"}).json()
    assert by_name(alone) == {"m3": previous(m2)}
    pages = [
        signed_in_client.get(WORKSPACE_RUNS, {"page": page, "page_size": 1}).json()
        for page in range(1, 8)
    ]
    assert all(len(page["results"]) == 1 for page in pages)
    assert {k: v for page in pages for k, v in by_name(page).items()} == expected

    # Its lock opens Compare for runs on a lock that is no longer active.
    asked = {"runs": f"tr_{m1.id},tr_{m2.id}", "lock": expected["m2"]["lock_id"]}
    compared = signed_in_client.get(_ui_url(env.id, "compare/"), asked)
    assert compared.status_code == 200, compared.content
    assert [one["name"] for one in compared.json()["runs"]] == ["m1", "m2"]

    # A second run on the newer lock compares with the first one there.
    _run(newer, key, "m5", hours_ago=0)
    after = by_name(signed_in_client.get(WORKSPACE_RUNS).json())
    assert after["m5"] == previous(m4, newer) and after["m4"] is None

    # Another workspace and another organization see none of it.
    for outsider in _outsiders(user, env.organization):
        assert outsider.get(WORKSPACE_RUNS).json()["results"] == []


def test_compare_on_one_lock_active_unlocked_and_locked_again(
    signed_in_client, user, workspace, lock, storage
):
    env = lock.environment
    key = _key(env.organization, workspace, user, kind="rl_trainer")
    a = _training_run(env, key, "a")
    b = _training_run(env, key, "b")
    for _ in range(3):
        _make_session(lock, api_key=key, training_run=a, reward=0.0)
        _make_session(lock, api_key=key, training_run=b, reward=1.0)
    _held_out_result(lock, key, a, [1.0, 0.0, 0.0, 0.0], "futureagi.reward.v3")
    _held_out_result(lock, key, b, [1.0, 1.0, 1.0, 1.0], "futureagi.reward.v3")
    runs = f"tr_{a.id},tr_{b.id}"

    def compare(client=signed_in_client, **params):
        return client.get(_ui_url(env.id, "compare/"), {"runs": runs, **params})

    def scores(body):
        return [
            (one["name"], one["training_pass_rate"], one["held_out"]["pass_rate"])
            for one in body["runs"]
        ]

    # Active lock: the same answer with and without the param.
    active = compare(lock=str(lock.id))
    assert active.status_code == 200, active.content
    active = active.json()
    assert active == compare().json()
    assert scores(active) == [("a", 0.0, 0.25), ("b", 1.0, 1.0)]
    scenarios = [one["scenario"] for one in active["scenarios"]]
    assert len(scenarios) > 1  # The lock's train scenarios, not only the one played.

    # Unlocked: refused without the lock, unchanged with it, scenario list included.
    HarnessLockedVersion.no_workspace_objects.filter(id=lock.id).update(
        unlocked_at=timezone.now()
    )
    refused = compare()
    assert (refused.status_code, refused.json()["error"]) == (409, "not_locked")
    assert compare(lock=str(lock.id)).json() == active

    # Locked again: still the old lock's scores and scenarios.
    newer = _relock(lock, user)
    assert compare(lock=str(lock.id)).json() == active

    # A run that continues on the newer lock keeps its old lock's score there.
    for _ in range(3):
        _make_session(newer, api_key=key, training_run=b, reward=0.0)
    assert scores(compare(lock=str(lock.id)).json()) == scores(active)
    # A run with no attempt on the asked lock is not found.
    missing = compare(lock=str(newer.id))
    assert (missing.status_code, missing.json()["error"]) == (404, "run_not_found")

    # Runs first played on different locks share none: refused, locked or not.
    c = _training_run(env, key, "c")
    _make_session(newer, api_key=key, training_run=c)
    mixed = {"runs": f"tr_{a.id},tr_{c.id}"}
    refused = signed_in_client.get(_ui_url(env.id, "compare/"), mixed)
    assert (refused.status_code, refused.json()["error"]) == (
        400,
        "runs_on_different_locks",
    )
    HarnessLockedVersion.no_workspace_objects.filter(id=newer.id).update(
        unlocked_at=timezone.now()
    )
    refused = signed_in_client.get(_ui_url(env.id, "compare/"), mixed)
    assert refused.json()["error"] == "runs_on_different_locks"

    # Another environment's lock, an unknown one, a malformed one.
    elsewhere = _locked_environment(user, workspace, storage, "elsewhere")
    for unknown in (elsewhere.id, uuid.uuid4()):
        resp = compare(lock=str(unknown))
        assert (resp.status_code, resp.json()["error"]) == (404, "lock_not_found")
    assert compare(lock="v1").status_code == 400

    # Another workspace and another organization.
    for outsider in _outsiders(user, env.organization):
        resp = compare(outsider, lock=str(lock.id))
        assert (resp.status_code, resp.json()["error"]) == (
            404,
            "environment_not_found",
        )


def test_delete_hides_a_run_and_its_attempts_everywhere(
    signed_in_client,
    user,
    workspace,
    lock,
    chat_agent,
    trainer,
    started,
    rows_read,
    monkeypatch,
    settings,
):
    env = lock.environment
    key = _key(env.organization, workspace, user, kind="rl_trainer")
    task = rl_sessions.Playable.of(lock).train_tasks()[0]
    done = _run(lock, key, "done", hours_ago=3, task=task)
    _make_session(lock, api_key=key, training_run=done, task=task, reward=0.0)
    evaluation = _held_out_result(lock, key, done, [1.0, 0.0], "futureagi.reward.v3")
    live = _run(lock, key, "live", hours_ago=2, state="running", task=task)
    _make_session(lock, api_key=key, task=task)  # Untagged.
    # Each train attempt was checked against one rule, met when it passed.
    for session in RlSession.no_workspace_objects.filter(split="train"):
        met = {"sub_goals": {"greets": session.reward == 1.0}}
        RlSession.no_workspace_objects.filter(id=session.id).update(
            grading={**(session.grading or {}), "observations": met}
        )
    started_run = _start(trainer, {"checkpoint": "ckpt-a"})
    assert started_run.status_code == 201
    hosted = HostedHarnessJob.no_workspace_objects.get(id=started_run.json()["run_id"])
    done_sessions = {
        f"s_{sid}"
        for sid in RlSession.no_workspace_objects.filter(
            training_run=done, split="train"
        ).values_list("id", flat=True)
    }

    def url(run_ref):
        return _ui_url(env.id, f"runs/{run_ref}/")

    def get(subpath):
        resp = signed_in_client.get(_ui_url(env.id, subpath))
        assert resp.status_code == 200, (subpath, resp.content)
        return resp.json()

    def refused(resp, status, error):
        assert (resp.status_code, resp.json().get("error")) == (status, error)

    refused(signed_in_client.delete(url(f"tr_{live.id}")), 409, "run_running")
    refused(signed_in_client.delete(url("untagged")), 400, "run_not_deletable")
    refused(signed_in_client.delete(url(f"hr_{hosted.id}")), 400, "run_not_deletable")
    refused(signed_in_client.delete(url(f"tr_{uuid.uuid4()}")), 404, "run_not_found")
    # A Viewer, another workspace and another organization cannot delete it.
    viewer = _viewer_client(env.organization, workspace)
    assert viewer.get(url(f"tr_{done.id}")).status_code == 200
    assert viewer.delete(url(f"tr_{done.id}")).status_code == 403
    for outsider in _outsiders(user, env.organization):
        refused(outsider.delete(url(f"tr_{done.id}")), 404, "environment_not_found")
    tested = RlEvaluation.no_workspace_objects.filter(id=evaluation.id)
    tested.update(state=RlEvaluation.State.RUNNING)
    refused(signed_in_client.delete(url(f"tr_{done.id}")), 409, "held_out_running")
    assert signed_in_client.get(WORKSPACE_RUNS).json()["deletable_count"] == 0
    skipped = signed_in_client.post(
        f"{WORKSPACE_RUNS}delete/", {"run_refs": [f"tr_{done.id}"]}, format="json"
    )
    assert skipped.json() == {"deleted": 0, "skipped": 1}
    tested.update(state=RlEvaluation.State.COMPLETED)
    assert not RlTrainingRun.all_objects.filter(deleted=True).exists()

    # The hosted run now belongs to the run, so it is hidden with it.
    payload = dict(hosted.payload or {})
    payload["metadata"] = {
        **(payload.get("metadata") or {}),
        "training_run_id": str(done.id),
    }
    HostedHarnessJob.no_workspace_objects.filter(id=hosted.id).update(payload=payload)
    assert get(f"attempts/?run=hr_{hosted.id}") is not None
    before = get("attempts/?page_size=200")
    shown_before = {row["attempt_ref"] for row in before["results"]}
    assert done_sessions <= shown_before
    played_before = sum(
        row["attempts"] for row in get("scenarios/?page_size=200")["results"]
    )
    assert get("held-out/")["count"] == 1

    def greets():
        rules = {row["rule"]: row for row in get("pass-rules/")["results"]}
        return rules["greets"]["checked"], rules["greets"]["passed"]

    assert greets() == (4, 3)  # The run's two attempts, one of them failed.

    deleted = signed_in_client.delete(url(f"tr_{done.id}"))
    assert deleted.status_code == 204 and not deleted.content

    # Gone from both lists and its own page; deleting it again finds nothing.
    assert {row["name"] for row in get("runs/")["results"]} == {
        "live",
        "Untagged attempts",
    }
    rows_read.clear()
    listed = signed_in_client.get(WORKSPACE_RUNS).json()
    # The list does not even read the deleted run's attempts or held-out results.
    assert rows_read and all(row.training_run_id != done.id for row in rows_read)
    assert f"tr_{done.id}" not in _refs(listed)
    assert str(done.id) not in json.dumps(listed)
    refused(signed_in_client.get(url(f"tr_{done.id}")), 404, "run_not_found")
    refused(signed_in_client.delete(url(f"tr_{done.id}")), 404, "run_not_found")
    # Its attempts leave attempts, scenarios, pass rules and held-out, and do not move
    # into the untagged bucket.
    after = get("attempts/?page_size=200")
    shown_after = {row["attempt_ref"] for row in after["results"]}
    assert shown_after == shown_before - done_sessions - {
        ref for ref in shown_before if ref.startswith("e_")
    }
    assert after["count"] == 2  # The running run's and the untagged one.
    assert get("attempts/?run=untagged")["count"] == 1
    played_after = sum(
        row["attempts"] for row in get("scenarios/?page_size=200")["results"]
    )
    assert played_after == played_before - (len(shown_before) - len(shown_after))
    for subpath in ("attempts/", "scenarios/", "pass-rules/", "held-out/"):
        missing = signed_in_client.get(_ui_url(env.id, f"{subpath}?run=tr_{done.id}"))
        refused(missing, 404, "run_not_found")
    hidden = signed_in_client.get(_ui_url(env.id, f"attempts/?run=hr_{hosted.id}"))
    refused(hidden, 404, "run_not_found")
    assert greets() == (2, 2)  # Only the other two attempts are counted.
    assert get("held-out/")["count"] == 0
    refused(
        signed_in_client.get(_ui_url(env.id, f"held-out/{evaluation.id}/")),
        404,
        "evaluation_not_found",
    )
    for ref in done_sessions:
        refused(
            signed_in_client.get(_ui_url(env.id, f"attempts/{ref}/")),
            404,
            "attempt_not_found",
        )

    # Hidden, not removed: the row and its attempts are kept.
    kept = RlTrainingRun.all_objects.get(id=done.id)
    assert kept.deleted and kept.deleted_at is not None
    assert RlSession.no_workspace_objects.filter(training_run_id=done.id).count() == 4
    # Its hosted run, finishing later, starts no held-out result: it would belong to no run.
    settings.RL_TEST_EVALUATION_HOSTED_AGENT = True
    monkeypatch.setattr(rl_evaluations, "_launch_hosted", lambda *a, **k: None)
    HostedHarnessJob.no_workspace_objects.filter(id=hosted.id).update(
        state=HostedHarnessJob.State.COMPLETED, terminal_at=timezone.now()
    )
    hosted.refresh_from_db()
    assert rl_evaluations.start_hosted_auto_evaluation(hosted) is None
    hosted.refresh_from_db()
    assert hosted.payload["metadata"]["auto_held_out_error"] == (
        "The training run was deleted."
    )
    assert not RlEvaluation.no_workspace_objects.filter(source_run=hosted).exists()
    # The trainer's next attempt under the same name starts a new run.
    again = rl_training_runs.join_or_create_training_run(
        organization=env.organization,
        workspace=workspace,
        environment=env,
        name="done",
        trains="model",
        api_key=key,
    )
    assert again.id != done.id


def test_delete_a_ready_environments_run(signed_in_client, user, workspace, rows_read):
    retail = _ready_suite("retail", "Retail", "1")
    key = _key(workspace.organization, workspace, user, kind="rl_trainer")
    run = _ready_entry(retail, workspace, key, "ready-run")
    base = f"/simulate/api/rl-ui/ready/{retail.id}"
    assert signed_in_client.get(f"{base}/attempts/").json()["count"] == 1
    assert signed_in_client.delete(f"{base}/runs/tr_{run.id}/").status_code == 204
    assert signed_in_client.get(f"{base}/runs/tr_{run.id}/").status_code == 404
    assert signed_in_client.get(f"{base}/attempts/").json()["count"] == 0
    rows_read.clear()
    assert signed_in_client.get(WORKSPACE_RUNS).json()["results"] == []
    assert rows_read == []  # Its attempt is not read for the list either.


def test_workspace_runs_ordering_and_counts(
    signed_in_client, user, workspace, lock, storage
):
    env = lock.environment
    key = _key(env.organization, workspace, user, kind="rl_trainer")
    apple = _run(lock, key, "apple", hours_ago=4)
    banana = _run(lock, key, "Banana", hours_ago=3, state="running")
    _make_session(lock, api_key=key, training_run=banana, reward=0.0)
    cherry = _run(lock, key, "cherry", hours_ago=2, state="cancelled")
    _training_run(env, key, "no-attempts")
    _held_out_result(lock, key, apple, [1.0, 0.0], "futureagi.reward.v3")
    _held_out_result(lock, key, banana, [1.0, 1.0], "futureagi.reward.v3")
    uncovered = _held_out_result(lock, key, cherry, [1.0], "futureagi.reward.v3")
    RlEvaluation.no_workspace_objects.filter(id=uncovered.id).update(total=10)
    by_harness = _held_out_result(
        lock, key, _run(lock, key, "date", hours_ago=1), [1.0], "futureagi.reward.v3"
    )
    RlEvaluation.no_workspace_objects.filter(id=by_harness.id).update(
        harnesses=["harness-with-no-trials"]
    )
    second = _locked_environment(user, workspace, storage, "second")
    _run(second, key, "elder", hours_ago=5)
    _locked_environment(user, workspace, storage, "waiting")

    def read(**params):
        resp = signed_in_client.get(WORKSPACE_RUNS, params)
        assert resp.status_code == 200, resp.content
        return resp.json()

    shown_value = {
        "name": lambda run: run["name"].casefold(),
        "started_at": lambda run: run["started_at"],
        "attempts": lambda run: run["attempts"],
        "training_pass_rate": lambda run: run["training_pass_rate"],
        "held_out": lambda run: (run["held_out"] or {}).get("pass_rate"),
        "status": lambda run: run["state"],
    }
    for field, value_of in shown_value.items():
        for ordering in (field, f"-{field}"):
            rows = read(ordering=ordering)["results"]
            assert [bool(row["run"]) for row in rows] == [True] * 6 + [False], ordering
            values = [value_of(row["run"]) for row in rows[:-1]]
            scored = [value for value in values if value is not None]
            assert values == sorted(scored, reverse=ordering.startswith("-")) + [
                None
            ] * (6 - len(scored)), ordering
    assert read(ordering="-held_out", page_size=1)["results"][0]["run"]["name"] == (
        "Banana"
    )
    refused = signed_in_client.get(WORKSPACE_RUNS, {"ordering": "credits"})
    assert refused.status_code == 400

    _make_session(lock, api_key=key)
    everything, finished = read(), read(status="finished", page_size=1)
    assert (everything["count"], everything["named_count"]) == (8, 6)
    for body in (everything, finished):
        assert {
            one["environment_id"]: one["run_count"] for one in body["environments"]
        } == {
            row["environment_id"]: row["environment_run_count"]
            for row in everything["results"]
        }
        assert sum(body["status_counts"].values()) == 6
        assert body["status_counts"]["cancelled"] == 1
    states = [
        row["run"]["state"]
        for row in everything["results"]
        if row["run"] and row["run"]["kind"] != "untagged"
    ]
    assert everything["status_counts"] == {
        state: states.count(state)
        for state in ("running", "finished", "failed", "cancelled")
    }
    assert everything["deletable_count"] == 6 - states.count("running")
    assert (
        finished["named_count"]
        == finished["deletable_count"]
        == states.count("finished")
    )
    in_env = read(status="finished", environment_id=str(env.id), page_size=1)
    assert in_env["results"][0]["environment_run_count"] == in_env["named_count"]


def test_delete_many_runs(
    signed_in_client, user, workspace, lock, storage, chat_agent, trainer, started
):
    env = lock.environment
    key = _key(env.organization, workspace, user, kind="rl_trainer")
    kept, first, second = (
        _run(lock, key, name, hours_ago=3) for name in ("kept", "first", "second")
    )
    live = _run(lock, key, "live", hours_ago=2, state="running")
    agent = _run(lock, key, "agent", hours_ago=1, trains="agent")
    _make_session(lock, api_key=key)
    other = _locked_environment(user, workspace, storage, "other")
    elsewhere = _run(other, key, "elsewhere", hours_ago=4)
    hosted = _start(trainer, {"checkpoint": "ckpt-a"}).json()["run_id"]

    def delete(client=signed_in_client, **body):
        return client.post(f"{WORKSPACE_RUNS}delete/", body, format="json")

    def gone():
        return set(
            RlTrainingRun.all_objects.filter(deleted=True).values_list(
                "name", flat=True
            )
        )

    refs = [f"tr_{run.id}" for run in (first, second)]
    for bad in (
        {},
        {"select_all": False, "run_refs": []},
        {"select_all": True},
        {"select_all": True, "expected_count": 0, "states": "finished"},
        {"select_all": True, "expected_count": 0, "status": "done"},
    ):
        assert delete(**bad).status_code == 400, bad
    assert (
        delete(_viewer_client(env.organization, workspace), run_refs=refs).status_code
        == 403
    )
    for outsider in _outsiders(user, env.organization):
        assert delete(outsider, run_refs=refs).json() == {"deleted": 0, "skipped": 2}
        everything = delete(outsider, select_all=True, expected_count=0)
        assert everything.json() == {"deleted": 0, "skipped": 0}
    assert gone() == set()

    asked = [refs[0], f"tr_{live.id}", f"hr_{hosted}", "untagged", "tr_nothing"]
    assert delete(run_refs=asked).json() == {"deleted": 1, "skipped": 4}
    assert gone() == {"first"}

    everything_but = {
        "select_all": True,
        "run_refs": [f"tr_{kept.id}"],
        "environment_id": str(env.id),
        "trains": "model",
    }
    listed = signed_in_client.get(
        WORKSPACE_RUNS, {"environment_id": str(env.id), "trains": "model"}
    ).json()
    assert listed["deletable_count"] == 2
    for outdated in (0, 2):
        refused = delete(**everything_but, expected_count=outdated)
        assert (refused.status_code, refused.json()["error"]) == (409, "runs_changed")
    assert gone() == {"first"}
    done = delete(**everything_but, expected_count=1)
    assert done.json() == {"deleted": 1, "skipped": 2}
    assert gone() == {"first", "second"}
    assert {f"tr_{run.id}" for run in (kept, live, agent, elsewhere)} <= _refs(
        signed_in_client.get(WORKSPACE_RUNS).json()
    )
    assert RlSession.no_workspace_objects.filter(training_run=second).count() == 1


def test_workspace_runs_filter_and_counts_include_failed_state(
    signed_in_client, user, workspace, lock
):
    from simulate.serializers.rl_ui import RlUiWorkspaceRunListSerializer

    env = lock.environment
    key = _key(env.organization, workspace, user, kind="rl_trainer")
    failed_run = _run(lock, key, "failed-run", hours_ago=2, state="failed")
    _run(lock, key, "finished-run", hours_ago=1, state="finished")

    resp = signed_in_client.get(WORKSPACE_RUNS, {"status": "failed"})
    assert resp.status_code == 200, resp.content
    body = resp.json()
    serializer = RlUiWorkspaceRunListSerializer(data=body)
    assert serializer.is_valid(), serializer.errors
    assert body["status_counts"]["failed"] == 1
    assert body["status_counts"]["finished"] == 1
    assert [row["run"]["run_ref"] for row in body["results"]] == [f"tr_{failed_run.id}"]
    assert body["results"][0]["run"]["state"] == "failed"
    assert body["deletable_count"] == 1
