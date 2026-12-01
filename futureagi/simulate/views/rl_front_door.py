"""The Open Reward Standard routes an outside trainer's stock client calls.

A stock client sends ``X-API-Key``, ``X-Session-ID`` and ``X-Deployment`` (the environment's
name), and calls environment routes bare (``/tasks``) or under the environment's name
(``/<env>/tasks``); both are served. Discovery is answered here from the lock; episode calls
go to the session's own sandbox. The bodies are the standard's, not this API's, so the routes
stay out of the generated API contract.
"""

from __future__ import annotations

import json

from django.http import HttpResponse, JsonResponse
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from simulate.authentication import TrainerApiKeyAuthentication
from simulate.models import RlSession
from simulate.services import rl_runs, rl_sessions
from simulate.services.harness_provider import _usage_limit_response
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.sandbox_relay import request_body


def _sid(request) -> str | None:
    return request.headers.get("X-Session-ID")


def _body(request) -> dict:
    return request.data if isinstance(request.data, dict) else {}


def _named(request, env_name: str | None) -> str | None:
    return env_name or request.headers.get("X-Deployment")


def _session_environment(request, session: RlSession, env_name: str | None) -> None:
    """A path or X-Deployment naming another environment than the session's is a 404."""
    named = _named(request, env_name)
    if named and named != session.locked_version.environment_release.name:
        raise HostedHarnessError(
            "environment_not_found", f"No environment named {named!r}.", status_code=404
        )


def _playable(request, env_name: str | None) -> rl_sessions.Playable:
    """The environment a discovery call is about: its session's, or the one it names."""
    if _sid(request):
        session = rl_sessions.live_session(request, _sid(request))
        _session_environment(request, session, env_name)
        return rl_sessions.Playable.of(session.locked_version)
    return rl_sessions.resolve_playable(request, _named(request, env_name))


class _TrainerView(APIView):
    authentication_classes = [TrainerApiKeyAuthentication]
    permission_classes = [IsAuthenticated]
    swagger_schema = None

    def handle_exception(self, exc):
        if isinstance(exc, HostedHarnessError):
            return Response(exc.as_dict(), status=exc.status_code)
        response = _usage_limit_response(exc)
        if response is not None:
            return response
        return super().handle_exception(exc)


class ListEnvironmentsView(_TrainerView):
    def get(self, request):
        return JsonResponse(rl_sessions.list_environments(request), safe=False)


class SplitsView(_TrainerView):
    def get(self, request, env_name=None):
        _playable(request, env_name)
        # The test split is held out, so it is not offered.
        return JsonResponse([{"name": "train", "type": "train"}], safe=False)


class TasksView(_TrainerView):
    def post(self, request, env_name=None):
        playable = _playable(request, env_name)
        rl_sessions.require_train_split(_body(request).get("split"))
        return JsonResponse(
            {"tasks": playable.train_tasks(), "env_name": playable.name}
        )


class CreateSessionView(_TrainerView):
    def post(self, request):
        session = rl_sessions.open_session(
            request, rl_sessions.resolve_playable(request, _named(request, None))
        )
        response = HttpResponse(
            f"event: task_id\ndata: {session.id}\n\nevent: end\ndata: \n\n",
            content_type="text/event-stream",
        )
        response["Cache-Control"] = "no-cache"
        return response


class PingView(_TrainerView):
    def post(self, request):
        rl_sessions.live_session(request, _sid(request))
        return JsonResponse({"status": "ok"})


class CreateView(_TrainerView):
    def post(self, request):
        session = rl_sessions.live_session(request, _sid(request))
        vetted = rl_sessions.check_create(
            _body(request), rl_sessions.Playable.of(session.locked_version)
        )
        if not rl_sessions.ensure_booting(session):
            return rl_sessions.starting_response()
        status, content, content_type = rl_sessions.relay_buffered(
            session, "POST", "create", json.dumps(vetted).encode()
        )
        if 200 <= status < 300:
            return JsonResponse({"sid": str(session.id)})
        return HttpResponse(content, status=status, content_type=content_type)


class DeleteView(_TrainerView):
    """Releases the episode; the sandbox stays until the session ends. Quietly 200 when
    there is nothing to release, as the stock client calls it on every teardown."""

    def post(self, request):
        session = rl_sessions.session_of(request, _sid(request))
        if session.state == RlSession.State.READY:
            status, content, content_type = rl_sessions.relay_buffered(
                session, "POST", "delete", b""
            )
            if not 200 <= status < 300:
                return HttpResponse(content, status=status, content_type=content_type)
        return JsonResponse({"sid": str(session.id)})


class DeleteSessionView(_TrainerView):
    def post(self, request):
        session = rl_sessions.session_of(request, _sid(request))
        rl_sessions.close_session(session)
        return JsonResponse({"sid": str(session.id)})


class EpisodeRelayView(_TrainerView):
    """Prompt, tools and tool calls: the session's sandbox answers, streamed back."""

    def _relay(self, request, route, env_name=None):
        session = rl_sessions.live_session(request, _sid(request))
        _session_environment(request, session, env_name)
        if session.state == RlSession.State.OPEN:
            raise HostedHarnessError(
                "episode_missing", "call /create first", status_code=400
            )
        if session.state != RlSession.State.READY:
            return rl_sessions.starting_response()
        name = session.locked_version.environment_release.name
        return rl_sessions.relay(
            session,
            request.method,
            f"{name}/{route}",
            request_body(request) if request.method == "POST" else b"",
            accept=request.headers.get("Accept", "*/*"),
        )

    def get(self, request, route, env_name=None):
        return self._relay(request, route, env_name)

    def post(self, request, route, env_name=None):
        return self._relay(request, route, env_name)


# --- RL path B: the agent runs here, only its model lives outside --------------------------


class RunsView(_TrainerView):
    """Start a train-split run whose agent calls the trainer's model; the split is not a field."""

    def post(self, request):
        run, created = rl_runs.start_run(
            request,
            _body(request),
            idempotency_key=request.headers.get("Idempotency-Key", "").strip() or None,
        )
        return JsonResponse(rl_runs.run_view(run), status=201 if created else 200)


class RunEpisodesView(_TrainerView):
    def get(self, request, run_id):
        run = rl_runs.run_of(request, run_id)
        return JsonResponse(
            {**rl_runs.run_view(run), "episodes": rl_runs.episodes(run)}
        )
