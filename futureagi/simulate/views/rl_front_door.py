"""The Open Reward Standard routes an outside trainer's stock client calls.

A stock client sends ``X-API-Key``, ``X-Session-ID`` and ``X-Deployment`` (the environment's
name), and calls environment routes bare (``/tasks``) or under the environment's name
(``/<env>/tasks``); both are served. Discovery is answered here from the lock; episode calls
go to the session's own sandbox. The bodies are the standard's, not this API's, so those routes
stay out of the generated API contract; path B's runs routes are this API's own and are in it.
"""

from __future__ import annotations

import base64
import json
from urllib.parse import urlencode

import structlog
from django.http import HttpResponse, JsonResponse
from rest_framework.exceptions import AuthenticationFailed, NotAuthenticated
from rest_framework.negotiation import BaseContentNegotiation
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from simulate.authentication import TrainerApiKeyAuthentication
from simulate.models import RlSession
from simulate.models.harness_versioning import TaskSplit
from simulate.selectors import rl_ready
from simulate.serializers.rl_access import (
    RlAccessErrorSerializer,
    RlAccessResponseSerializer,
)
from simulate.serializers.rl_corpora import (
    HarnessCorpusRegisterRequestSerializer,
    HarnessCorpusRegisterResponseSerializer,
)
from simulate.serializers.rl_evaluations import (
    RlEvaluationRequestSerializer,
    RlEvaluationSerializer,
    RlTrainingRunFinishRequestSerializer,
    RlTrainingRunFinishSerializer,
)
from simulate.serializers.rl_runs import (
    RlRunEpisodesQuerySerializer,
    RlRunEpisodesSerializer,
    RlRunRequestSerializer,
    RlRunSerializer,
    RlRunsQuerySerializer,
    RlRunsSerializer,
)
from simulate.services import (
    rl_corpora,
    rl_evaluations,
    rl_runs,
    rl_sessions,
    rl_training_runs,
)
from simulate.services.harness_provider import _usage_limit_response
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.sandbox_relay import request_body
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import EmptyRequestSerializer
from tfc.utils.drf_hardening import SafeJSONParser
from tfc.utils.errors import format_validation_error

logger = structlog.get_logger(__name__)


def _sid(request) -> str | None:
    sid: str | None = request.headers.get("X-Session-ID")
    return sid


def _body(request) -> dict:
    return request.data if isinstance(request.data, dict) else {}


def _named(request, env_name: str | None) -> str | None:
    return env_name or request.headers.get("X-Deployment")


def _session_environment(request, session: RlSession, env_name: str | None) -> None:
    """A path or X-Deployment naming another environment than the session's is a 404."""
    rl_sessions.verify_session_environment(
        rl_sessions.Playable.of_session(session), _named(request, env_name)
    )


def _playable(request, env_name: str | None) -> rl_sessions.Playable:
    """The environment a discovery call is about: its session's, the one it names, or the
    caller's sole available environment when none is named."""
    if _sid(request):
        session = rl_sessions.live_session(request, _sid(request))
        _session_environment(request, session, env_name)
        playable = rl_sessions.Playable.of_session(session)
        rl_sessions.verify_request_pin(request, playable)
        return playable
    named = _named(request, env_name)
    if not named:
        available = rl_sessions.list_environments(request)
        if len(available) == 1:
            named = available[0]
    return rl_sessions.resolve_playable(request, named)


class _ProtocolReply(BaseContentNegotiation):
    """A trainer's stock client asks for an event stream, and the answer is the protocol's own
    bytes, so its Accept header is not negotiated: a refusal comes back as its error, not a 406."""

    def select_parser(self, request, parsers):
        return parsers[0]

    def select_renderer(self, request, renderers, format_suffix=None):
        return renderers[0], renderers[0].media_type


class _HasOrgApiKey(BasePermission):
    message = (
        "RL endpoints require API key authentication; "
        "OAuth and browser-session bearer tokens are not accepted."
    )

    def has_permission(self, request, view):
        return getattr(request, "org_api_key", None) is not None


class _TrainerView(APIView):
    authentication_classes = [TrainerApiKeyAuthentication]
    permission_classes = [IsAuthenticated, _HasOrgApiKey]
    content_negotiation_class = _ProtocolReply

    def handle_exception(self, exc):
        if isinstance(exc, HostedHarnessError):
            response = Response(exc.as_dict(), status=exc.status_code)
            if exc.status_code == 429:
                response["Retry-After"] = str(rl_sessions.CAPACITY_RETRY_SECONDS)
            return response
        limited = _usage_limit_response(exc)
        if limited is not None:
            return limited
        response = super().handle_exception(exc)
        if isinstance(exc, (NotAuthenticated, AuthenticationFailed)):
            # Same body as every other refusal here; status and WWW-Authenticate stay DRF's.
            missing = isinstance(exc, NotAuthenticated)
            expired = (
                not missing
                and getattr(exc, "get_codes", lambda: None)() == "api_key_expired"
            )
            body = HostedHarnessError(
                "not_authenticated"
                if missing
                else ("api_key_expired" if expired else "authentication_failed"),
                "Send your trainer key in the X-Api-Key and X-Secret-Key headers."
                if missing
                else str(exc.detail),
                status_code=response.status_code,
            ).as_dict()
            if expired:
                body["code"] = "api_key_expired"
            response.data = body
        return response


class _OrsView(_TrainerView):
    """A route of the Open Reward Standard, whose bodies are not this API's."""

    swagger_schema = None


class HealthView(APIView):
    """Unauthenticated liveness probe for ORS clients and orchestrators."""

    authentication_classes = []
    permission_classes = []
    swagger_schema = None

    def get(self, request):
        return JsonResponse({"status": "ok"})


class ListEnvironmentsView(_OrsView):
    def get(self, request):
        return JsonResponse(rl_sessions.list_environments(request), safe=False)


class SplitsView(_OrsView):
    def get(self, request, env_name=None):
        _playable(request, env_name)
        # The test split is held out, so it is not offered.
        return JsonResponse([{"name": "train", "type": "train"}], safe=False)


class TasksView(_OrsView):
    def post(self, request, env_name=None):
        playable = _playable(request, env_name)
        rl_sessions.require_train_split(_body(request).get("split"))
        train = playable.train_tasks()
        if len(train) > rl_corpora.MAX_TASK_LIST_HANDLES:
            raise HostedHarnessError(
                "split_too_large",
                f"Split has {len(train)} tasks (limit {rl_corpora.MAX_TASK_LIST_HANDLES}); "
                "use /task_groups and /task or /task_range instead.",
                status_code=400,
            )
        return JsonResponse({"tasks": list(train), "env_name": playable.public_name})


class NumTasksView(_OrsView):
    def _answer(self, request, env_name, split):
        playable = _playable(request, env_name)
        rl_sessions.require_train_split(split)
        return JsonResponse(
            {
                "num_tasks": len(playable.train_tasks()),
                "env_name": playable.public_name,
            }
        )

    def get(self, request, env_name=None):
        split = request.query_params.get("split")
        return self._answer(request, env_name, "train" if split is None else split)

    def post(self, request, env_name=None):
        split = _body(request).get("split")
        return self._answer(request, env_name, "train" if split is None else split)


class TaskView(_OrsView):
    def post(self, request, env_name=None):
        playable = _playable(request, env_name)
        body = _body(request)
        rl_sessions.require_train_split(body.get("split"))
        train = playable.train_tasks()
        index = body.get("index")
        if type(index) is not int or not 0 <= index < len(train):
            raise HostedHarnessError("invalid_index", "Invalid index", status_code=400)
        return JsonResponse({"task": train[index], "env_name": playable.public_name})


class TaskRangeView(_OrsView):
    def post(self, request, env_name=None):
        playable = _playable(request, env_name)
        body = _body(request)
        rl_sessions.require_train_split(body.get("split"))
        train = playable.train_tasks()
        start = body.get("start", 0)
        # OpenReward SDK sends ``stop`` while ALK's ORS server accepts ``end``; honor either.
        has_stop = "stop" in body
        has_end = "end" in body
        if has_stop and has_end and body["stop"] != body["end"]:
            raise HostedHarnessError(
                "invalid_range",
                "stop and end must match when both are provided",
                status_code=400,
            )
        if has_stop:
            stop = body["stop"]
        elif has_end:
            stop = body["end"]
        else:
            stop = len(train)
        if (
            type(start) is not int
            or start < 0
            or (stop is not None and (type(stop) is not int or stop < 0))
        ):
            raise HostedHarnessError(
                "invalid_range",
                "start and stop/end must be non-negative integers",
                status_code=400,
            )
        effective_stop = len(train) if stop is None else min(stop, len(train))
        count = max(0, effective_stop - start)
        if count > rl_corpora.MAX_TASK_LIST_HANDLES:
            raise HostedHarnessError(
                "split_too_large",
                f"Requested range spans {count} tasks (limit {rl_corpora.MAX_TASK_LIST_HANDLES}).",
                status_code=400,
            )
        return JsonResponse(
            {"tasks": list(train[start:stop]), "env_name": playable.public_name}
        )


class TaskGroupsView(_OrsView):
    """Public task groups for the train split (never enumerates handles or leaks test tasks)."""

    def _answer(self, request, env_name, split):
        playable = _playable(request, env_name)
        rl_sessions.require_train_split(split)
        return JsonResponse(
            {
                "groups": playable.task_groups(TaskSplit.TRAIN),
                "env_name": playable.public_name,
            }
        )

    def get(self, request, env_name=None):
        split = request.query_params.get("split")
        return self._answer(request, env_name, "train" if split is None else split)

    def post(self, request, env_name=None):
        split = _body(request).get("split")
        return self._answer(request, env_name, "train" if split is None else split)


class ToolsView(_OrsView):
    """ORS tool discovery + built-lock cached tools: certified built locks answer from
    Platform before READY; otherwise ensures ``X-Session-ID`` sessions boot and relays
    once ``READY``, or serves the sandbox's cached/discovered ``ListToolsOutput``."""

    def get(self, request, env_name=None):
        fmt = request.GET.get("format")
        if _sid(request):
            session = rl_sessions.live_session(request, _sid(request))
            _session_environment(request, session, env_name)
            playable = rl_sessions.Playable.of_session(session)
            rl_sessions.verify_request_pin(request, playable)
            if session.state == rl_sessions.RlSession.State.READY:
                return rl_sessions.relay(
                    session,
                    "GET",
                    f"{playable.name}/tools",
                    b"",
                    accept=request.headers.get("Accept", "*/*"),
                    query=urlencode({"format": fmt}) if fmt else "",
                    request=request,
                )
            if playable.built_lock is not None:
                try:
                    return JsonResponse(rl_sessions.tools_listing(playable, fmt))
                except HostedHarnessError as exc:
                    if exc.code != "tools_not_cached":
                        raise
            if not rl_sessions.ensure_booting(session):
                return rl_sessions.starting_response()
            return rl_sessions.relay(
                session,
                "GET",
                f"{playable.name}/tools",
                b"",
                accept=request.headers.get("Accept", "*/*"),
                query=urlencode({"format": fmt}) if fmt else "",
                request=request,
            )
        playable = _playable(request, env_name)
        if playable.built_lock is not None:
            try:
                return JsonResponse(rl_sessions.tools_listing(playable, fmt))
            except HostedHarnessError as exc:
                if exc.code != "tools_not_cached":
                    raise
        status, content, content_type = rl_sessions.discover_tools(
            request, playable, fmt
        )
        return rl_sessions.tools_http_response(status, content, content_type)


class CreateSessionView(_OrsView):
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


class CheckKeyView(_TrainerView):
    """Whether this key can train, and on what: no session, no sandbox, no credits. The RL
    access drawer's "Try one task" and a trainer's first call both use it."""

    swagger_schema = None

    def get(self, request):
        return JsonResponse(
            rl_sessions.check_key(
                request, _named(request, request.query_params.get("env_name"))
            )
        )


class PingView(_OrsView):
    """The stock client's keepalive. Platform's own deadline moves with any live call; the
    sandbox's moves only when it is pinged, as it expires an idle session too, so a ping
    reaches it once it serves."""

    def post(self, request):
        session = rl_sessions.live_session(request, _sid(request))
        rl_sessions.verify_request_pin(
            request, rl_sessions.Playable.of_session(session)
        )
        if session.state != RlSession.State.READY:
            # No sandbox yet, so nothing there to keep alive.
            return JsonResponse({"status": "ok"})
        status, content, content_type = rl_sessions.relay_buffered(
            session, "POST", "ping", b""
        )
        return rl_sessions.buffered_http_response(status, content, content_type)


class CreateView(_OrsView):
    def post(self, request):
        session = rl_sessions.live_session(request, _sid(request))
        playable = rl_sessions.Playable.of_session(session)
        rl_sessions.verify_request_pin(request, playable)
        raw_body = _body(request)
        rl_sessions.check_create_weighted_reward(session, raw_body)
        vetted = rl_sessions.check_create(raw_body, playable)
        if not rl_sessions.ensure_booting(session):
            return rl_sessions.starting_response()
        status, content, content_type = rl_sessions.relay_buffered(
            session,
            "POST",
            "create",
            json.dumps(rl_sessions.create_body(session, vetted)).encode(),
        )
        # A `/create` repeated for the episode the session already holds answers as the first did.
        if 200 <= status < 300 or rl_sessions.episode_already_created(
            session, status, content, vetted, playable
        ):
            rl_sessions.record_start(session, vetted, playable)
            return JsonResponse({"sid": str(session.id)})
        return rl_sessions.buffered_http_response(status, content, content_type)


class DeleteView(_OrsView):
    """Releases the episode; the sandbox stays until the session ends. Quietly 200 when
    there is nothing to release, as the stock client calls it on every teardown."""

    def post(self, request):
        session = rl_sessions.session_of(request, _sid(request))
        if session.state == RlSession.State.READY:
            if (
                not session.log_key
                and session.sandbox_session_id
                and session.test_evaluation_id is None
            ):
                try:
                    rl_sessions.fetch_episode_log(session.id)
                except Exception:  # noqa: BLE001 - a failed log fetch never blocks episode release
                    logger.warning(
                        "rl_episode_log_pre_delete_failed",
                        session_id=str(session.id),
                        exc_info=True,
                    )
            status, content, content_type = rl_sessions.relay_buffered(
                session, "POST", "delete", b""
            )
            if not 200 <= status < 300:
                return rl_sessions.buffered_http_response(status, content, content_type)
        return JsonResponse({"sid": str(session.id)})


class DeleteSessionView(_OrsView):
    def post(self, request):
        session = rl_sessions.session_of(request, _sid(request))
        rl_sessions.close_session(session)
        return JsonResponse({"sid": str(session.id)})


class EpisodeRelayView(_OrsView):
    """Prompt, tools and tool calls: the session's sandbox answers, streamed back."""

    def _relay(self, request, route, env_name=None):
        session = rl_sessions.live_session(request, _sid(request))
        _session_environment(request, session, env_name)
        playable = rl_sessions.Playable.of_session(session)
        rl_sessions.verify_request_pin(request, playable)
        if session.state == RlSession.State.OPEN:
            raise HostedHarnessError(
                "episode_missing", "call /create first", status_code=400
            )
        if session.state != RlSession.State.READY:
            return rl_sessions.starting_response()
        name = playable.name
        # Only the tools listing takes a query, and only its format; nothing else reaches the sandbox.
        fmt = request.GET.get("format") if route in ("tools", "task_tools") else None
        return rl_sessions.relay(
            session,
            request.method,
            f"{name}/{route}",
            request_body(request) if request.method == "POST" else b"",
            accept=request.headers.get("Accept", "*/*"),
            query=urlencode({"format": fmt}) if fmt else "",
            request=request,
        )

    def get(self, request, route, env_name=None):
        return self._relay(request, route, env_name)

    def post(self, request, route, env_name=None):
        return self._relay(request, route, env_name)


# --- RL path B: the agent runs here, only its model lives outside --------------------------


def _run_refused(errors: dict) -> Response:
    """A runs request its serializer refuses, in the service's refusal shape."""
    unknown = any(problems == ["Unknown field."] for problems in errors.values())
    first_field = next(iter(errors))
    code = (
        "unknown_field"
        if unknown
        else (
            "label_invalid"
            if first_field in ("training_run", "round", "checkpoint")
            else f"{first_field}_invalid"
        )
    )
    refused = HostedHarnessError(code, format_validation_error(errors))
    return Response(refused.as_dict(), status=refused.status_code)


class RunsView(_TrainerView):
    """List or start train-split runs whose agent calls the trainer's model; the split is not a field."""

    @validated_request(
        query_serializer=RlRunsQuerySerializer,
        responses={200: RlRunsSerializer},
        validation_error_response=_run_refused,
    )
    def get(self, request):
        env_name = request.validated_query_data.get("env_name") or None
        return Response({"runs": rl_runs.runs_of(request, env_name)})

    @validated_request(
        RlRunRequestSerializer,
        responses={200: RlRunSerializer, 201: RlRunSerializer},
        reject_unknown_fields=True,
        validation_error_response=_run_refused,
    )
    def post(self, request):
        run, created = rl_runs.start_run(
            request,
            request.validated_data,
            idempotency_key=request.headers.get("Idempotency-Key", "").strip() or None,
        )
        return Response(rl_runs.run_view(run), status=201 if created else 200)


class RunCancelView(_TrainerView):
    """Cancel a live path-B run; idempotent if already cancelling or terminal."""

    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={200: RlRunSerializer},
    )
    def post(self, request, run_id):
        run = rl_runs.cancel_run(rl_runs.run_of(request, run_id))
        return Response(rl_runs.run_view(run))


class RunEpisodesView(_TrainerView):
    @validated_request(
        query_serializer=RlRunEpisodesQuerySerializer,
        responses={200: RlRunEpisodesSerializer},
        validation_error_response=_run_refused,
    )
    def get(self, request, run_id):
        run = rl_runs.run_of(request, run_id)
        query = request.validated_query_data
        page = rl_runs.episodes_page(
            run,
            finished=query.get("finished"),
            limit=query.get("limit"),
            offset=query.get("offset", 0),
            include_tool_calls=query.get("include_tool_calls", False),
        )
        return Response(
            {
                **rl_runs.run_view(run),
                **page,
            }
        )


# --- score a checkpoint on the test split, blind ------------------------------------------


# Every way a request might pick what is scored: the test split is always scored whole.
_TASK_FIELDS = ("task_specs", "tasks", "task_ids", "task", "split", "splits")


def _evaluation_refused(errors: dict) -> Response:
    """A request naming tasks or a split is refused as one: the whole test split is always
    scored. Anything else its serializer refuses is answered as a runs request is."""
    named = [
        name
        for name in _TASK_FIELDS
        if name in errors and errors[name] == ["Unknown field."]
    ]
    if named:
        refused = HostedHarnessError(
            "evaluation_tasks_fixed",
            f"An evaluation always scores the whole test split, so {named[0]!r} is not a"
            " field: remove it.",
        )
        return Response(refused.as_dict(), status=refused.status_code)
    return _run_refused(errors)


class _EvaluationView(_TrainerView):
    def handle_exception(self, exc):
        response = super().handle_exception(exc)
        if isinstance(exc, HostedHarnessError):
            # A daily cap names when a place frees up; a target's lifetime cap never frees, so
            # the default Retry-After _TrainerView puts on every 429 is taken off it.
            for name, value in exc.headers().items():
                response[name] = value
            if exc.code == "evaluation_target_cap" and response.has_header(
                "Retry-After"
            ):
                del response["Retry-After"]
        return response


class RlEvaluationsView(_EvaluationView):
    """Start a blind evaluation of a checkpoint on the environment's whole test split."""

    @validated_request(
        RlEvaluationRequestSerializer,
        responses={200: RlEvaluationSerializer, 202: RlEvaluationSerializer},
        reject_unknown_fields=True,
        validation_error_response=_evaluation_refused,
    )
    def post(self, request):
        organization = rl_sessions.request_organization(request)
        api_key = getattr(request, "org_api_key", None)
        workspace = rl_training_runs.resolve_key_workspace(
            api_key, organization=organization
        )
        env_name = request.validated_data.get("env_name") or request.headers.get(
            "X-Deployment"
        )
        evaluation, created = rl_evaluations.start_evaluation(
            request.validated_data,
            organization=organization,
            workspace=workspace,
            api_key=api_key,
            idempotency_key=request.headers.get("Idempotency-Key", "").strip() or None,
            env_name=env_name,
            request=request,
        )
        return Response(
            rl_evaluations.evaluation_view(evaluation), status=202 if created else 200
        )


class RlEvaluationView(_EvaluationView):
    """An evaluation's counts and range; never a task."""

    @validated_request(responses={200: RlEvaluationSerializer})
    def get(self, request, evaluation_id):
        return Response(
            rl_evaluations.evaluation_view(
                rl_evaluations.evaluation_of(request, evaluation_id)
            )
        )


class TrainingRunFinishView(_EvaluationView):
    """Mark a labelled training run finished and optionally start its held-out evaluation."""

    @validated_request(
        RlTrainingRunFinishRequestSerializer,
        responses={200: RlTrainingRunFinishSerializer},
        reject_unknown_fields=True,
        validation_error_response=_evaluation_refused,
    )
    def post(self, request):
        return Response(
            rl_training_runs.finish_training_run(request, request.validated_data)
        )


# --- the record of each session -------------------------------------------------------------


class SessionView(_TrainerView):
    """One session's record: task, split, release, reward version, status, reward, moves.
    Readable after the session ended and its sandbox is gone."""

    swagger_schema = None

    def get(self, request, session_id):
        return JsonResponse(
            rl_sessions.session_view(rl_sessions.session_of(request, session_id))
        )


class SessionsView(_TrainerView):
    """The caller's sessions, newest first; ``?env_name=`` limits them to one environment."""

    swagger_schema = None

    def get(self, request):
        return JsonResponse(
            {
                "sessions": rl_sessions.sessions_of(
                    request, request.query_params.get("env_name")
                )
            }
        )


# --- the RL access screen (a signed-in user, not a trainer key) --------------------------------


class _RlAccessScreenView(APIView):
    """A read for the RL access screen, for a signed-in person or their own API key; a trainer
    key is refused by the default authentication. Its refusals use the API's error body, as the
    trainer routes do."""

    permission_classes = [IsAuthenticated]

    def handle_exception(self, exc):
        if isinstance(exc, HostedHarnessError):
            return Response(exc.as_dict(), status=exc.status_code)
        return super().handle_exception(exc)


def _environment_not_found() -> HostedHarnessError:
    return HostedHarnessError(
        "environment_not_found", "No such environment.", status_code=404
    )


class RlAccessView(_RlAccessScreenView):
    """What the RL access tab shows for one environment: whether it can be trained on, its
    lock, train and test task counts, the address and name a trainer uses, and its sessions."""

    @validated_request(
        responses={
            200: RlAccessResponseSerializer,
            404: RlAccessErrorSerializer,
        },
    )
    def get(self, request, environment_id):
        # "Train my model" episodes on this environment sit in the same attempts list.
        body = rl_sessions.rl_access(
            request, environment_id, extra_attempts=rl_runs.attempt_rows
        )
        if body is None:
            raise _environment_not_found()
        return Response(body)


class ReadyRlAccessView(_RlAccessScreenView):
    """The RL access tab of a ready environment in the catalogue: trainable straight away,
    without a copy or a lock of the organization's own. Its release's own split, the name a
    trainer uses, and this organization's sessions on it."""

    swagger_schema = None

    def get(self, request, suite_release_id):
        found = rl_ready.ready_access_release(request, suite_release_id)
        if found is None:
            raise _environment_not_found()
        suite, sessions = found
        playable = rl_sessions.Playable.of_release(suite)
        counts = rl_ready.ready_suite_split_counts(suite, playable)
        rows = []
        for session in sessions.order_by("-created_at")[:50]:
            row = rl_sessions.session_view(session)
            row.pop("moves")
            rows.append(
                {"kind": "whole_agent", "run_id": None, "episode_id": None, **row}
            )
        return Response(
            {
                "suite_release_id": str(suite.id),
                "ready": True,
                "release": {
                    "environment": {
                        "name": suite.environment.name,
                        "digest": suite.environment.digest,
                    },
                    "suite": {"name": suite.name, "digest": suite.digest},
                },
                "train_tasks": counts.get(TaskSplit.TRAIN, 0),
                "test_tasks": counts.get(TaskSplit.TEST, 0),
                "env_name": playable.public_name,
                "base_url": rl_sessions.rl_api_base_url(request),
                "reward_version": rl_sessions.REWARD_VERSION,
                "sessions": rows,
            }
        )


class HarnessCorporaView(_RlAccessScreenView):
    """Register a customer's BYO corpus release + bucket source (gated on RL_BYO_CORPORA).

    Requires a signed-in user (never an API key alone) so license acknowledgements are
    attributable to a person.
    """

    parser_classes = [MultiPartParser, SafeJSONParser]

    def check_permissions(self, request):
        super().check_permissions(request)
        rl_corpora.require_byo_registration_allowed(
            user=request.user,
            api_key=getattr(request, "org_api_key", None),
        )

    @validated_request(
        request_serializer=HarnessCorpusRegisterRequestSerializer,
        responses={
            201: HarnessCorpusRegisterResponseSerializer,
            400: RlAccessErrorSerializer,
            403: RlAccessErrorSerializer,
            404: RlAccessErrorSerializer,
            409: RlAccessErrorSerializer,
        },
        validation_error_response=_run_refused,
    )
    def post(self, request):
        data = request.validated_data
        uploaded = data.get("archive") or request.FILES.get("archive")
        max_bytes = rl_corpora.MAX_BYO_ARCHIVE_BYTES
        if uploaded is not None:
            uploaded_size = getattr(uploaded, "size", None)
            if uploaded_size is not None and uploaded_size > max_bytes:
                raise HostedHarnessError(
                    "release_invalid",
                    f"corpus archive exceeds {max_bytes} bytes",
                    status_code=400,
                )
            archive_bytes = uploaded.read(max_bytes + 1)
            if len(archive_bytes) > max_bytes:
                raise HostedHarnessError(
                    "release_invalid",
                    f"corpus archive exceeds {max_bytes} bytes",
                    status_code=400,
                )
        else:
            raw_b64 = data.get("archive_b64") or ""
            if not isinstance(raw_b64, str) or not raw_b64:
                raise HostedHarnessError(
                    "archive_missing",
                    "Upload a sealed corpus archive file ('archive') or base64 'archive_b64'.",
                    status_code=400,
                )
            max_b64_len = ((max_bytes + 2) // 3) * 4 + 4
            if len(raw_b64) > max_b64_len:
                raise HostedHarnessError(
                    "release_invalid",
                    f"corpus archive exceeds {max_bytes} bytes",
                    status_code=400,
                )
            try:
                archive_bytes = base64.b64decode(raw_b64, validate=True)
            except (ValueError, TypeError) as exc:
                raise HostedHarnessError(
                    "archive_invalid",
                    "archive_b64 is not valid base64.",
                    status_code=400,
                ) from exc

        organization = rl_sessions.request_organization(request)
        environment, suite, source = rl_corpora.register_byo_corpus(
            organization=organization,
            user=request.user,
            api_key=getattr(request, "org_api_key", None),
            archive_bytes=archive_bytes,
            provider=data["provider"],
            bucket=data["bucket"],
            endpoint=data.get("endpoint") or "",
            region=data.get("region") or "",
            prefix=data.get("prefix") or "",
            credentials=data.get("credentials"),
            license_acknowledgement=data.get("license_acknowledgement"),
        )
        return Response(
            {
                "environment": {
                    "id": str(environment.id),
                    "name": environment.name,
                    "digest": environment.digest,
                },
                "suite": {
                    "id": str(suite.id),
                    "name": suite.name,
                    "digest": suite.digest,
                },
                "source": {
                    "id": str(source.id),
                    "provider": source.provider,
                    "bucket": source.bucket,
                    "license_spdx": source.license_spdx,
                    "commercial_use": source.commercial_use,
                    "acknowledged_at": (
                        source.acknowledged_at.isoformat()
                        if source.acknowledged_at is not None
                        else None
                    ),
                },
                "env_name": rl_sessions.ready_name(suite),
            },
            status=201,
        )
