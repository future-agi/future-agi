from collections.abc import Callable

import pytest
from temporalio.exceptions import ActivityError, ApplicationError

from tfc.capabilities.optimization import check_self_hosted_optimization
from tfc.capabilities.tests.optimization_fixtures import (
    optimization_license as optimization_license,
)
from tfc.temporal.common.evaluation_denials import evaluation_denial_message


def test_license_loss_preserves_the_optimization_denial(
    optimization_license: Callable[[bool], None],
) -> None:
    optimization_license(False)
    with pytest.raises(ApplicationError) as caught:
        check_self_hosted_optimization(activity=True)
    error = ActivityError(
        "Activity task failed",
        scheduled_event_id=1,
        started_event_id=2,
        identity="worker",
        activity_type="setup_run_activity",
        activity_id="setup",
        retry_state=None,
    )
    error.__cause__ = caught.value

    expected = "Optimization needs an Enterprise license that includes it."
    assert evaluation_denial_message(error) == expected
