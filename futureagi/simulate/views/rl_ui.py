"""Views for the RL training UI read endpoints (support, scenarios, pass rules, attempts, logs)."""

from __future__ import annotations

from rest_framework.response import Response

from simulate.services import rl_ui
from simulate.views.rl_front_door import _RlAccessScreenView


class RlUiSupportView(_RlAccessScreenView):
    """Training support, active lock summary, unserved scenarios, and held-out availability."""

    def get(self, request, environment_id=None, suite_release_id=None):
        return Response(
            rl_ui.support(
                request,
                environment_id=environment_id,
                suite_release_id=suite_release_id,
            )
        )


class RlUiScenariosView(_RlAccessScreenView):
    """Per-scenario pass rates, last-20 outcomes, and most common failure."""

    def get(self, request, environment_id=None, suite_release_id=None):
        return Response(
            rl_ui.scenarios(
                request,
                environment_id=environment_id,
                suite_release_id=suite_release_id,
            )
        )


class RlUiPassRulesView(_RlAccessScreenView):
    """Per-rule pass rates and common failure sentences across scored train attempts."""

    def get(self, request, environment_id=None, suite_release_id=None):
        return Response(
            rl_ui.pass_rules(
                request,
                environment_id=environment_id,
                suite_release_id=suite_release_id,
            )
        )


class RlUiAttemptsView(_RlAccessScreenView):
    """Paginated attempts list across outside-agent and hosted-agent runs."""

    def get(self, request, environment_id=None, suite_release_id=None):
        return Response(
            rl_ui.attempts(
                request,
                environment_id=environment_id,
                suite_release_id=suite_release_id,
            )
        )


class RlUiAttemptDetailView(_RlAccessScreenView):
    """Attempt detail, pass rules, failure sentences, and replay."""

    def get(self, request, attempt_ref, environment_id=None, suite_release_id=None):
        return Response(
            rl_ui.attempt_detail(
                request,
                attempt_ref,
                environment_id=environment_id,
                suite_release_id=suite_release_id,
            )
        )


class RlUiAttemptLogView(_RlAccessScreenView):
    """Stored sandbox or call log for one attempt."""

    def get(self, request, attempt_ref, environment_id=None, suite_release_id=None):
        return Response(
            rl_ui.attempt_log(
                request,
                attempt_ref,
                environment_id=environment_id,
                suite_release_id=suite_release_id,
            )
        )


class RlUiRunLogsView(_RlAccessScreenView):
    """Paginated list of attempts in a run that have a stored log."""

    def get(self, request, run_ref, environment_id=None, suite_release_id=None):
        return Response(
            rl_ui.run_logs(
                request,
                run_ref,
                environment_id=environment_id,
                suite_release_id=suite_release_id,
            )
        )
