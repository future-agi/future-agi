"""Retrying an Epoch whose source Run was deleted is refused like a missing source."""

from unittest.mock import patch

import pytest

from simulate.models import AgentFixRun
from simulate.tests.test_agent_fix_services import _fix_run
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixtures
    any_suite_may_launch as any_suite_may_launch,
)
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixtures
    environment as environment,
)
from simulate.tests.test_agent_fix_services import source_run as source_run
from simulate.tests.test_agent_fix_services import temporal as temporal
from simulate.tests.test_agent_fix_services import versioning_on as versioning_on
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)

pytestmark = pytest.mark.django_db

BASE = "/simulate/api/agent-fix-runs"


@pytest.fixture(autouse=True)
def entitled():
    with patch("simulate.views.agent_fix.check_ee_feature") as gate:
        yield gate


def test_retry_after_the_source_run_is_deleted_is_refused(
    auth_client,
    workspace,
    source_run,
    temporal,
    django_capture_on_commit_callbacks,
):
    failed = _fix_run(
        source_run,
        state=AgentFixRun.State.FAILED,
        failure={"code": "fix_engine_failed", "message": "m"},
    )
    assert auth_client.get(f"{BASE}/{failed.id}/").json()["retryable"] is True

    # The real delete is soft: the Epoch's link to the run stays in place.
    deleted = auth_client.delete(
        f"/simulate/test-executions/{source_run.test_execution_id}/delete/",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    assert deleted.status_code == 200, deleted.content
    failed.refresh_from_db()
    assert failed.source_run_id == source_run.id
    assert auth_client.get(f"{BASE}/{failed.id}/").json()["source_run_id"] is None

    with django_capture_on_commit_callbacks(execute=True):
        response = auth_client.post(f"{BASE}/{failed.id}/retry/", {}, format="json")

    assert (response.status_code, response.json()["error"]) == (
        409,
        "fix_source_deleted",
    )
    assert (
        AgentFixRun.no_workspace_objects.filter(environment=failed.environment).count()
        == 1
    )
    temporal.start.assert_not_called()
