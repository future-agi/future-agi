import asyncio
from urllib.parse import parse_qs
from uuid import uuid4

import structlog
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from django.core.exceptions import ValidationError

from accounts.models import User, Workspace  # noqa: F401 — both re-exported for tests
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.utils.async_generate_prompt_runner import generate_prompt_async
from model_hub.utils.async_improve_prompt_runner import improve_prompt_async
from model_hub.utils.async_prompt_runner import run_template_async
from model_hub.utils.websocket_direct_manager import WebSocketDirectManager
from model_hub.views.prompt_template import replace_ids_with_column_name_async
from sockets.direct_prompt_job import DirectPromptJob
from sockets.membership import MEMBERSHIP_CLOSE_CODE, user_socket_group
from sockets.no_workspace import (
    mark_socket,
    refuse_marked_socket,
    workspace_organization_id,
)
from sockets.org_scope import (
    ORG_2FA_CLOSE_REASON,
    organization_2fa_allowed,
    refuse_org_2fa_socket,
    resolve_socket_organization,
)
from sockets.saml_guard import SamlSocketGuard
from sockets.workspace_access import (
    NOT_FOUND,
    ORG_2FA_REQUIRED,
    WorkspaceAccessGate,
)
from tfc.capabilities.optimization import uses_cloud_optimization_plan
from tfc.ee_gating import EEFeature, FeatureUnavailable, check_ee_feature

logger = structlog.get_logger(__name__)


# WebSocket close codes — cross-side contract with the FE.
# Mirrored in frontend/src/utils/constants.js (WS_CLOSE_CODES). The vitest
# snapshot in frontend/src/sections/workbench/createPrompt/__tests__/
# ws-close-codes.test.js pins these values so drift is caught in CI.
WS_CLOSE_CODE_UNAUTHENTICATED = 4001
WS_CLOSE_CODE_PERMISSION_DENIED = 4003
WS_CLOSE_CODE_NOT_FOUND = 4004
TEMPLATE_NOT_FOUND_MESSAGE = "Template not found."


class PromptStreamConsumer(AsyncJsonWebsocketConsumer):
    """Workbench WS consumer.

    Access model: the workspace (from ``?workspace_id=<uuid>`` query param) is
    the source of truth for what org the caller is acting on. Direct prompt
    jobs pin that workspace at admission and revalidate it until settled,
    including after disconnect. Their stop tokens belong to this socket;
    template execution and its stop protocol are independent.

    No per-consumer ``organization_id`` is mutated across concurrent async
    tasks; each frame derives ``org_id`` locally and passes it as an explicit
    kwarg to downstream code.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.session_uuid = None
        self.workspace_id = None
        self.user_group_name = None
        self._guard = SamlSocketGuard(self)
        self._tasks = set()
        self._active_runs: dict[tuple[str, ...], set[asyncio.Task]] = {}
        self._direct_jobs: dict[str, DirectPromptJob] = {}

    async def connect(self):
        self.user = self.scope.get("user")
        if not (self.user and self.user.is_authenticated):
            logger.warning("PromptStream connection rejected: user not authenticated.")
            await self.close(code=WS_CLOSE_CODE_UNAUTHENTICATED)
            return
        if not await self._guard.ensure_live(inbound=True):
            return

        self.session_uuid = str(uuid4())
        params = parse_qs(self.scope.get("query_string", b"").decode())
        self.workspace_id = params.get("workspace_id", [None])[0]

        organization_id = await self._socket_organization()
        await mark_socket(self.scope, self.user, organization_id)
        if await refuse_org_2fa_socket(self, organization_id):
            return
        if await refuse_marked_socket(self):
            return

        # The per-user group lets a logout, password reset, or membership change
        # close this socket or recheck live jobs promptly. An unavailable channel
        # layer must not disable local template/direct delivery; the watchdog and
        # frame checks re-read membership independently of notifications.
        if getattr(self, "channel_layer", None) is not None:
            try:
                group = user_socket_group(self.user.id)
                await self.channel_layer.group_add(group, self.channel_name)
                self.user_group_name = group
            except Exception as exc:  # noqa: BLE001 - frame checks still apply
                logger.warning(
                    "prompt_stream_user_group_join_failed",
                    error_type=type(exc).__name__,
                )

        logger.info(
            f"PromptStream connection established: user={self.user.id}, "
            f"session={self.session_uuid}, workspace_id={self.workspace_id}"
        )
        await self.accept()

    async def send_json(self, content, close=False):
        if not await self._guard.ensure_live(inbound=False):
            if (
                self._guard.pending
                and isinstance(content, dict)
                and (content.get("generation_id") or content.get("improve_id"))
                and (
                    content.get("status") in ("completed", "error", "stopped")
                    or content.get("type") == "error"
                )
            ):
                await self.close(code=1013)
            return
        # The session check can await. Recheck the local delivery decision
        # before handing an already-built prompt frame to the transport.
        job_id = (
            (content.get("generation_id") or content.get("improve_id"))
            if isinstance(content, dict)
            else None
        )
        job = self._direct_jobs.get(job_id) if isinstance(job_id, str) else None
        if (
            job
            and job.attached
            and not job.denied
            and not await job.ensure_live(count_frame=False)
        ):
            raise asyncio.CancelledError
        if job and (
            not job.attached
            or (job.denied and content.get("code") != "prompt_job_denied")
        ):
            return
        if (
            job
            and job.stop_requested
            and content.get("status") not in ("stopped", "error")
            and content.get("type") != "error"
        ):
            return
        try:
            await super().send_json(content, close=close)
        except Exception as e:
            logger.warning(
                f"Failed to send WebSocket message (connection likely closed): {e}"
            )

    async def disconnect(self, close_code):
        self._guard.stop()
        for job in tuple(self._direct_jobs.values()):
            job.attached = False
        if self._guard.revoked:
            await self._on_saml_revoked()
        logger.info(
            f"PromptStream connection closed: session={self.session_uuid}, code={close_code}"
        )
        if self.user_group_name and getattr(self, "channel_layer", None) is not None:
            try:
                await self.channel_layer.group_discard(
                    self.user_group_name, self.channel_name
                )
            except Exception as exc:  # noqa: BLE001 - the socket is gone either way
                logger.warning(
                    "prompt_stream_user_group_leave_failed",
                    error_type=type(exc).__name__,
                )
        # A dropped socket must not lose a paid-for run: the runner saves its
        # output after the loop and the UI polls for it. Only a revoked sign-in
        # (a refused SAML credential or a retired access token) stops its work.
        if self._guard.revoked:
            for task in tuple(self._tasks):
                task.cancel()

    async def _on_saml_revoked(self):
        for job in tuple(self._direct_jobs.values()):
            if not job.denied:
                job.denied = True
                if job.started and job.task and not (job.outcome or job.stop_requested):
                    job.task.cancel()

    async def membership_changed(self, event):
        """Recheck the sign-in and live direct jobs when membership or session state changes."""
        self._guard.expire()
        await self._guard.ensure_token_live()
        for job in tuple(self._direct_jobs.values()):
            org = event.get("organization_id")
            if org is None or str(org) == str(job.org_id):
                await job.ensure_live(force=True)

    async def receive_json(self, content):
        if not await self._guard.ensure_live(inbound=True):
            return
        message_type = content.get("type")
        handlers = {
            "run_template": self.handle_run_template,
            "improve_prompt": self.handle_improve_prompt,
            "generate_prompt": self.handle_generate_prompt,
            "stop_streaming": self.handle_stop_streaming,
            "stop_improve_prompt": self.handle_stop_improve_prompt,
            "stop_generate_prompt": self.handle_stop_generate_prompt,
        }
        handler = handlers.get(message_type)
        if handler is None:
            await self._send_ws_error(f"Unknown message type: {message_type}")
            return
        await handler(content)

    # ------------------------------------------------------------------
    # Access resolution — the single gate.
    # ------------------------------------------------------------------

    async def _socket_organization(self):
        """The organization this socket acts in: the requested workspace's, as
        every frame resolves it, else the one its credential selects."""
        organization_id = await database_sync_to_async(workspace_organization_id)(
            self.workspace_id
        )
        if organization_id is not None:
            return organization_id
        return await resolve_socket_organization(self.scope, self.user)

    def _access_gate(self):
        return WorkspaceAccessGate(
            user=self.user,
            workspace_id=self.workspace_id,
            auth_scope=self.scope.get("auth_scope"),
        )

    def _create_task(self, coroutine):
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _track_run(self, run_key: tuple[str, ...], coroutine):
        task = self._create_task(coroutine)
        if hasattr(task, "add_done_callback"):
            tasks = self._active_runs.setdefault(run_key, set())
            tasks.add(task)

            def _cleanup(done_task):
                bucket = self._active_runs.get(run_key)
                if bucket is not None:
                    bucket.discard(done_task)
                    if not bucket:
                        self._active_runs.pop(run_key, None)

            task.add_done_callback(_cleanup)
        return task

    def _has_active_run(self, run_key: tuple[str, ...]) -> bool:
        return bool(self._active_runs.get(run_key))

    async def _resolve_workspace_and_org(self, *, correlation=None):
        """Resolve the workspace + derive its org for execute paths.

        Delegates the actual access rules to :class:`WorkspaceAccessGate` —
        this method's job is purely the WS-specific part: turn a denied
        result into an error frame + the right WS_CLOSE_CODE_* and close the
        socket. Returns ``(None, None)`` on failure, ``(workspace, org_id)``
        on success.

        Every execute path saves shared rows or calls a model, so the user
        must be allowed to write in the workspace, as the REST endpoints for
        the same actions require. A Viewer gets the error frame and a
        WS_CLOSE_CODE_PERMISSION_DENIED close before anything is saved.
        """
        result = await self._access_gate().resolve(require_write=True)
        if not result.ok:
            await self._send_ws_error(result.message, correlation=correlation)
            close_code = (
                WS_CLOSE_CODE_NOT_FOUND
                if result.reason == NOT_FOUND
                else WS_CLOSE_CODE_PERMISSION_DENIED
            )
            if result.reason == ORG_2FA_REQUIRED:
                await self.close(code=close_code, reason=ORG_2FA_CLOSE_REASON)
            else:
                await self.close(code=close_code)
            return None, None

        return result.workspace, result.org_id

    async def _resolve_org_for_stop(self):
        """Best-effort org resolution for stop handlers.

        Stop is idempotent and best-effort — a failed resolve means we can't
        write the Redis stop flag, so return ``None`` and let the caller emit
        a soft error instead of tearing down the socket the way execute paths
        do on the same failure.
        """
        return await self._access_gate().resolve_org_for_stop()

    async def _send_ws_error(self, message, *, correlation=None):
        payload = {
            "type": "error",
            "message": message,
            "session_uuid": self.session_uuid,
        }
        if correlation:
            payload.update(correlation)
        await self.send_json(payload)

    def _make_ws_manager(self, org_id, *, with_send=True):
        """Single construction site for WebSocketDirectManager.

        Execute paths need the send callback so the runner can push frames;
        stop paths only write a Redis flag and don't need it.
        """
        kwargs = {
            "organization_id": org_id,
            "channel_name": self.channel_name,
            "session_uuid": self.session_uuid,
            "channel_layer": self.channel_layer,
        }
        if with_send:
            kwargs["consumer_send_json_func"] = self.send_json
        return WebSocketDirectManager(**kwargs)

    async def _handle_stop(
        self,
        *,
        action_name,
        apply_stop,
        correlation,
        run_key,
        authorize_target=None,
    ):
        """Legacy template stop: verify workspace/target access and active run before stopping."""
        gate = self._access_gate()
        if hasattr(gate, "resolve"):
            result = await gate.resolve(require_write=False)
            if not result.ok or result.workspace is None or result.org_id is None:
                await self._send_ws_error(
                    result.message or f"Cannot {action_name}: workspace access denied.",
                    correlation=correlation,
                )
                return
            workspace, org_id = result.workspace, result.org_id
        else:
            org_id = await gate.resolve_org_for_stop()
            if org_id is None:
                await self._send_ws_error(
                    f"Cannot {action_name}: workspace access denied.",
                    correlation=correlation,
                )
                return
            workspace = None
        if authorize_target is not None:
            allowed = await authorize_target(workspace, org_id)
            if not allowed:
                return
        if not self._has_active_run(run_key):
            await self._send_ws_error(
                f"Cannot {action_name}: no active run on this connection.",
                correlation=correlation,
            )
            return
        ws_manager = self._make_ws_manager(org_id, with_send=False)
        await apply_stop(ws_manager)
        await self.send_json(
            {
                "type": "stop_acknowledged",
                "session_uuid": self.session_uuid,
                **correlation,
            }
        )

    async def _execute_with_org(
        self, *, correlation, log_context, failure_message, run, resolved=None
    ):
        """Workspace-gated execution scaffold for legacy template runs.

        Resolves ``(workspace, org_id)`` via the single access gate, then
        awaits ``run(workspace, org_id)`` — a closure supplying the
        handler-specific validation (if any) and the actual runner call.
        Any exception raised out of ``run`` (or the resolve step) is logged
        and turned into a generic error frame, so each handler no longer
        repeats its own try/resolve/except block. ``run`` is expected to
        send its own error frames + close the socket for any handler-specific
        rejection (e.g. cross-workspace template access) rather than raising,
        so those cases don't get masked by ``failure_message``.
        """
        try:
            if resolved is not None:
                workspace, org_id = resolved
            else:
                workspace, org_id = await self._resolve_workspace_and_org(
                    correlation=correlation
                )
            if workspace is None:
                return
            await run(workspace, org_id)
        except Exception:
            logger.exception(log_context)
            await self._send_ws_error(failure_message, correlation=correlation)

    async def _refuse_template(self, correlation):
        await self._send_ws_error(TEMPLATE_NOT_FOUND_MESSAGE, correlation=correlation)
        await self.close(code=WS_CLOSE_CODE_NOT_FOUND)
        return None

    async def _fetch_template_for_run(
        self, template_id, workspace, org_id, correlation
    ):
        """Fetch + validate template access for a run.

        Sends one uniform error frame and close code for any missing or
        inaccessible template so callers cannot distinguish whether a template
        exists outside the selected workspace. Returns ``None`` on failure or
        the template on success.
        """
        try:
            template = await database_sync_to_async(PromptTemplate.objects.get)(
                id=template_id
            )
        except (PromptTemplate.DoesNotExist, ValueError, ValidationError):
            return await self._refuse_template(correlation)

        if template.organization_id != org_id:
            return await self._refuse_template(correlation)

        if template.workspace_id:
            if template.workspace_id != workspace.id:
                return await self._refuse_template(correlation)
        elif not getattr(workspace, "is_default", False):
            # A template with no workspace belongs to its organization's
            # default workspace: the REST views only show it there
            # (_default_workspace_q in tfc/utils/base_viewset.py).
            return await self._refuse_template(correlation)

        return template

    # ------------------------------------------------------------------
    # run_template
    # ------------------------------------------------------------------

    async def handle_run_template(self, content):
        template_id = content.get("template_id")
        version = content.get("version")
        if not template_id:
            await self._send_ws_error("template_id is required")
            return
        if not version:
            await self._send_ws_error("version is required")
            return

        workspace, org_id = await self._resolve_workspace_and_org(
            correlation={"template_id": template_id}
        )
        if workspace is None:
            return
        await self.send_json(
            {
                "type": "execution_started",
                "template_id": template_id,
                "session_uuid": self.session_uuid,
            }
        )
        self._track_run(
            ("stream", str(template_id), str(version)),
            self.execute_template_async(
                content, template_id, resolved=(workspace, org_id)
            ),
        )

    async def execute_template_async(self, content, template_id, *, resolved=None):
        correlation = {"template_id": template_id}

        async def run(workspace, org_id):
            template = await self._fetch_template_for_run(
                template_id, workspace, org_id, correlation
            )
            if template is None:
                return

            version_to_run = content.get("version")
            execution = await database_sync_to_async(PromptVersion.objects.get)(
                original_template=template, template_version=version_to_run
            )
            variable_names = content.get("variable_names")
            if variable_names:
                if not isinstance(variable_names, dict):
                    await self._send_ws_error(
                        "variable_names must be an object with a list of values "
                        "for each variable. Nothing was saved or run.",
                        correlation=correlation,
                    )
                    return
                execution.variable_names = variable_names
                await database_sync_to_async(execution.save)(
                    update_fields=["variable_names", "updated_at"]
                )

            await run_template_async(
                template=template,
                execution=execution,
                organization_id=org_id,
                version_to_run=version_to_run,
                is_run=content.get("is_run"),
                run_index=content.get("run_index"),
                workspace=workspace,
                ws_manager=self._make_ws_manager(org_id),
            )

        await self._execute_with_org(
            correlation=correlation,
            log_context="execute_template_async failed",
            failure_message="Execution failed. Please retry.",
            run=run,
            resolved=resolved,
        )

    async def _authorize_template_for_stop(
        self, template_id, workspace, org_id, correlation
    ) -> bool:
        """Verify that ``template_id`` is visible in ``workspace``/``org_id`` for stop."""
        if not template_id:
            await self._send_ws_error(
                TEMPLATE_NOT_FOUND_MESSAGE, correlation=correlation
            )
            return False
        try:
            template = await database_sync_to_async(PromptTemplate.objects.get)(
                id=template_id
            )
        except (PromptTemplate.DoesNotExist, ValueError, ValidationError):
            await self._send_ws_error(
                TEMPLATE_NOT_FOUND_MESSAGE, correlation=correlation
            )
            return False

        if template.organization_id != org_id:
            await self._send_ws_error(
                TEMPLATE_NOT_FOUND_MESSAGE, correlation=correlation
            )
            return False

        if template.workspace_id:
            if template.workspace_id != workspace.id:
                await self._send_ws_error(
                    TEMPLATE_NOT_FOUND_MESSAGE, correlation=correlation
                )
                return False
        elif not getattr(workspace, "is_default", False):
            await self._send_ws_error(
                TEMPLATE_NOT_FOUND_MESSAGE, correlation=correlation
            )
            return False

        return True

    async def handle_stop_streaming(self, content):
        template_id = content.get("template_id")
        version = content.get("version")
        correlation = {"template_id": template_id, "version": version}
        await self._handle_stop(
            action_name="stop stream",
            apply_stop=lambda mgr: mgr.set_stop_streaming(template_id, version),
            correlation=correlation,
            run_key=("stream", str(template_id), str(version)),
            authorize_target=lambda ws, org_id: self._authorize_template_for_stop(
                template_id, ws, org_id, correlation
            ),
        )

    @database_sync_to_async
    def _renew_workspace(self, user_id, workspace_id, org_id):
        # Re-read the principal as well as the pinned workspace. Never renew
        # against a newly selected workspace or a cached membership decision.
        user = User.objects.filter(id=user_id, is_active=True).first()
        workspace = (
            Workspace.objects.select_related("organization")
            .filter(id=workspace_id, organization_id=org_id, is_active=True)
            .first()
        )
        if not user or not workspace or not user.can_access_workspace(workspace):
            return False, None
        if not organization_2fa_allowed(user, org_id):
            return False, ORG_2FA_REQUIRED
        return True, None

    async def _start_direct(self, kind, payload, runner):
        key = "generation_id" if kind == "generate" else "improve_id"
        job_id = f"{kind}_{uuid4()}"
        correlation = {key: job_id}
        try:
            workspace, org = await self._resolve_workspace_and_org(
                correlation=correlation
            )
        except Exception:
            logger.exception("prompt_job_admission_failed")
            await self._send_ws_error("Prompt job unavailable", correlation=correlation)
            await self.close(code=1013)
            return
        if workspace is None:
            return
        if kind == "improve" and uses_cloud_optimization_plan():
            try:
                await database_sync_to_async(check_ee_feature)(
                    EEFeature.OPTIMIZATION,
                    org_id=str(org) if org is not None else None,
                )
            except FeatureUnavailable as exc:
                await self._send_ws_error(str(exc.detail), correlation=correlation)
                await self.close(code=WS_CLOSE_CODE_PERMISSION_DENIED)
                return
        if self.session_uuid is None:
            await self.close(code=1013)
            return
        ws_id = workspace.id
        user_id = self.user.id
        renewal_denial_reason = None

        async def denied():
            if job.attached:
                await self._send_ws_error(
                    "You no longer have access to this workspace.",
                    correlation={**correlation, "code": "prompt_job_denied"},
                )
                if renewal_denial_reason == ORG_2FA_REQUIRED:
                    await self.close(
                        code=WS_CLOSE_CODE_PERMISSION_DENIED,
                        reason=ORG_2FA_CLOSE_REASON,
                    )
                else:
                    await self.close(code=MEMBERSHIP_CLOSE_CODE)

        async def renew_grant():
            nonlocal renewal_denial_reason
            await self._guard.validate_job_credential()
            result = await self._renew_workspace(user_id, ws_id, org)
            if isinstance(result, tuple):
                allowed, renewal_denial_reason = result
            else:
                # Keep compatibility with test doubles and older callers that
                # provide the original boolean renewal result.
                allowed = result
                renewal_denial_reason = None
            return bool(allowed)

        job = DirectPromptJob(
            kind,
            job_id,
            ws_id,
            org,
            self.session_uuid,
            renew_grant,
            denied,
        )
        manager = self._make_ws_manager(org)
        manager.direct_job = job
        self._direct_jobs[job_id] = job

        async def run():
            watch = asyncio.create_task(job.watch())
            try:
                if not await job.ensure_live(force=True):
                    return
                if kind == "improve":
                    payload[
                        "original_prompt"
                    ] = await replace_ids_with_column_name_async(
                        payload["original_prompt"], workspace, org
                    )
                if job.denied:
                    return
                await runner(
                    **payload,
                    **correlation,
                    organization_id=org,
                    user_id=str(user_id),
                    uid=None,
                    workspace=workspace,
                    ws_manager=manager,
                )
            except Exception:
                logger.exception("prompt_job_runner_failed", job_id=job_id)
                if not (job.denied or job.outcome) and job.attached:
                    await self._send_ws_error(
                        "Prompt run failed. Please retry.", correlation=correlation
                    )
            finally:
                if job.denial_source is not watch:
                    watch.cancel()
                await asyncio.gather(watch, return_exceptions=True)

        job.task = asyncio.create_task(run())

        def forget(_):
            self._direct_jobs.pop(job_id, None)

        job.task.add_done_callback(forget)

    async def handle_improve_prompt(self, content):
        prompt = content.get("existing_prompt")
        requirements = content.get("improvement_requirements")
        if not isinstance(prompt, str) or not prompt.strip():
            await self._send_ws_error("Existing Prompt is required")
            return
        if not isinstance(requirements, str) or not requirements.strip():
            await self._send_ws_error("Improvement Requirements are required")
            return
        await self._start_direct(
            "improve",
            {
                "original_prompt": prompt,
                "improvement_suggestions": requirements,
                "examples": "",
            },
            improve_prompt_async,
        )

    async def handle_generate_prompt(self, content):
        statement = content.get("statement")
        if not isinstance(statement, str) or not statement.strip():
            await self._send_ws_error("Statement is required")
            return
        await self._start_direct(
            "generate", {"description": statement}, generate_prompt_async
        )

    async def _stop_direct(self, kind, job_id, field):
        if not isinstance(job_id, str) or not job_id:
            await self._send_ws_error(f"{field} is required")
            return
        job = self._direct_jobs.get(job_id)
        if job and job.kind == kind and job.attached:
            job.request_stop()

    async def handle_stop_generate_prompt(self, content):
        await self._stop_direct(
            "generate", content.get("generation_id"), "generation_id"
        )

    async def handle_stop_improve_prompt(self, content):
        await self._stop_direct("improve", content.get("improve_id"), "improve_id")
