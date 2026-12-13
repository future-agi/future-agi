"""Check a real environment-run submission without dispatching a workflow."""

import pytest

from simulate.tests.test_harness_versioning_picks import (
    NAMES,
    _environment,
    _key,
    _post_run,
    _proved,
)
from simulate.tests.test_harness_versioning_picks import (
    storage as storage,
)


@pytest.mark.django_db
def test_run_key_binds_the_literal_version_selectors(
    auth_client, user, workspace, storage, settings
):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    env = _environment(user, workspace, "environment-retry", storage)
    key = _key(NAMES[0])
    _proved(env, keys=[key])
    body = {"scenario_ids": [key], "trials": 1}
    before = env.simulation_runs.count()

    first = _post_run(auth_client, env, body, key="same")
    repeat = _post_run(auth_client, env, body, key="same")
    assert first.status_code == repeat.status_code == 202
    assert repeat.json()["job_id"] == first.json()["job_id"]
    assert repeat.json()["test_execution_id"] == first.json()["test_execution_id"]
    assert env.simulation_runs.count() == before + 1

    changed = _post_run(
        auth_client,
        env,
        {**body, "agent_version_id": str(env.agent_version_id)},
        key="same",
    )
    assert changed.status_code == 409
    assert changed.json() == {
        "error": "idempotency_key_reused",
        "message": "This idempotency key was used for a different request; use a fresh key.",
        "retryable": False,
    }
    assert env.simulation_runs.count() == before + 1
