"""RL-only root URLconf served when a request arrives on an RL_API_HOSTS host."""

from django.urls import URLPattern, re_path

from simulate.views.rl_front_door import (
    CheckKeyView,
    CreateSessionView,
    CreateView,
    DeleteSessionView,
    DeleteView,
    EpisodeRelayView,
    HealthView,
    ListEnvironmentsView,
    NumTasksView,
    PingView,
    RlEvaluationsView,
    RlEvaluationView,
    RunCancelView,
    RunEpisodesView,
    RunsView,
    SessionsView,
    SessionView,
    SplitsView,
    TaskGroupsView,
    TaskRangeView,
    TasksView,
    TaskView,
    ToolsView,
    TrainingRunFinishView,
)

_RL_ENV = r"(?:(?P<env_name>[^/]+)/)?"


def build_rl_urlpatterns(prefix: str) -> list[URLPattern]:
    """Build the RL front-door URL patterns under ``prefix``."""
    return [
        re_path(prefix + r"health/?$", HealthView.as_view(), name="rl-health"),
        re_path(
            prefix + r"list_environments/?$",
            ListEnvironmentsView.as_view(),
            name="rl-list-environments",
        ),
        re_path(
            prefix + r"create_session/?$",
            CreateSessionView.as_view(),
            name="rl-create-session",
        ),
        re_path(prefix + r"ping/?$", PingView.as_view(), name="rl-ping"),
        re_path(prefix + r"check_key/?$", CheckKeyView.as_view(), name="rl-check-key"),
        re_path(prefix + r"runs/?$", RunsView.as_view(), name="rl-runs"),
        re_path(
            prefix + r"evaluations/?$",
            RlEvaluationsView.as_view(),
            name="rl-evaluations",
        ),
        re_path(
            prefix + r"evaluations/(?P<evaluation_id>[^/]+)/?$",
            RlEvaluationView.as_view(),
            name="rl-evaluation",
        ),
        re_path(
            prefix + r"training_runs/finish/?$",
            TrainingRunFinishView.as_view(),
            name="rl-training-run-finish",
        ),
        re_path(
            prefix + r"runs/(?P<run_id>[^/]+)/cancel/?$",
            RunCancelView.as_view(),
            name="rl-run-cancel",
        ),
        re_path(
            prefix + r"runs/(?P<run_id>[^/]+)/episodes/?$",
            RunEpisodesView.as_view(),
            name="rl-run-episodes",
        ),
        re_path(prefix + r"sessions/?$", SessionsView.as_view(), name="rl-sessions"),
        re_path(
            prefix + r"sessions/(?P<session_id>[^/]+)/?$",
            SessionView.as_view(),
            name="rl-session",
        ),
        re_path(prefix + r"create/?$", CreateView.as_view(), name="rl-create"),
        re_path(prefix + r"delete/?$", DeleteView.as_view(), name="rl-delete"),
        re_path(
            prefix + r"delete_session/?$",
            DeleteSessionView.as_view(),
            name="rl-delete-session",
        ),
        re_path(
            prefix + _RL_ENV + r"splits/?$", SplitsView.as_view(), name="rl-splits"
        ),
        re_path(prefix + _RL_ENV + r"tasks/?$", TasksView.as_view(), name="rl-tasks"),
        re_path(
            prefix + _RL_ENV + r"num_tasks/?$",
            NumTasksView.as_view(),
            name="rl-num-tasks",
        ),
        re_path(prefix + _RL_ENV + r"task/?$", TaskView.as_view(), name="rl-task"),
        re_path(
            prefix + _RL_ENV + r"task_range/?$",
            TaskRangeView.as_view(),
            name="rl-task-range",
        ),
        re_path(
            prefix + _RL_ENV + r"task_groups/?$",
            TaskGroupsView.as_view(),
            name="rl-task-groups",
        ),
        re_path(prefix + _RL_ENV + r"tools/?$", ToolsView.as_view(), name="rl-tools"),
        re_path(
            prefix
            + _RL_ENV
            + r"(?P<route>task_tools|prompt|call|checkpoint|trajectory)/?$",
            EpisodeRelayView.as_view(),
            name="rl-episode",
        ),
    ]


urlpatterns = build_rl_urlpatterns(r"^")
