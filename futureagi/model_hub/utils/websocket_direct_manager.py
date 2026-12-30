import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

import structlog
from channels.db import database_sync_to_async
from django.core.cache import cache

from model_hub.utils.websocket_constants import CacheKeyPatterns
from sockets.direct_prompt_job import DirectPromptJob

logger = structlog.get_logger(__name__)


class WebSocketDirectManager:
    def __init__(
        self,
        organization_id: int,
        channel_name: str,
        session_uuid: str,
        channel_layer: Any,
        consumer_send_json_func: Callable[[dict], Awaitable[None]] | None = None,
    ):
        self.organization_id = organization_id
        self.channel_name = channel_name
        self.session_uuid = session_uuid
        self.channel_layer = channel_layer
        self.consumer_send_json_func = consumer_send_json_func
        self.direct_job: DirectPromptJob | None = None
        self._final_activity: dict | None = None
        self._error: str | None = None
        self._published = False
        # Stays True once a check of this run found a stop flag, also after
        # cleanup_streaming_data deletes that flag.
        self.stop_seen = False
        logger.info(
            f"WebSocketDirectManager initialized: channel={self.channel_name}, session={self.session_uuid}"
        )

    async def _send_to_channel(self, data: dict[str, Any]):
        job = self.direct_job
        if job is not None:
            if job.outcome or self._published:
                return
            if not await job.ensure_live() or job.stop_requested:
                raise asyncio.CancelledError
            if job.outcome:
                return
            status = data.get("status")
            if status == "completed":
                activity = data.get("current_activity")
                if not activity:
                    return  # Only the settled runner may announce completion.
                if activity in ("generate_initial_prompt", "generate_refined_prompt"):
                    self._final_activity = data
                    return
            if status == "stopped":
                return
            if status == "error":
                self._error = data.get("error")
                return
            if not job.attached:
                return
        await self._deliver(data)

    async def announce_started(self):
        job = self.direct_job
        if job is None:
            raise RuntimeError("Prompt run has not been admitted")
        if not await job.ensure_live(force=True) or job.stop_requested:
            raise asyncio.CancelledError
        job.started = True
        if job.attached:
            await self._deliver(
                {
                    "type": "execution_started",
                    job.id_field: job.job_id,
                    "session_uuid": self.session_uuid,
                }
            )

    async def publish_terminal(self, outcome, prompt=None):
        """Release terminal payloads only after the runner settles its log.

        Future V1-bound direct expiry (never possible in unbound mode):
        {"type":"error","code":"prompt_job_expired","message":"Prompt run expired",
         "session_uuid":"<session>","generation_id":"<id>"}.
        Improve substitutes "improve_id" for "generation_id". No text or close.
        """
        job = self.direct_job
        if (
            job is None
            or self._published
            or job.outcome != outcome
            or job.denied
            or not job.attached
        ):
            return
        self._published = True
        if not await job.ensure_live(force=True) or not job.attached:
            return
        frame: dict[str, Any] = {
            "type": f"{job.kind}_prompt",
            job.id_field: job.job_id,
            "session_uuid": self.session_uuid,
        }
        if outcome == "done" and isinstance(prompt, str) and prompt.strip():
            final = self._final_activity or {
                **frame,
                "status": "completed",
                "chunk_pos": 0,
                "current_activity": "generate_initial_prompt"
                if job.kind == "generate"
                else "generate_refined_prompt",
            }
            await self._deliver({**final, "chunk": prompt})
            frame.update(status="completed", prompt=prompt)
        elif outcome in ("stopped", "stopped_unresolved"):
            # Cached drawers settle on a top-level error before filtering by kind.
            frame.update(
                type="error",
                status="stopped",
                code="prompt_job_stopped",
                message="Prompt run stopped",
            )
            if outcome == "stopped" and isinstance(prompt, str) and prompt:
                frame["chunk"] = prompt
                if (
                    job.partial_activity is not None
                    and job.partial_position is not None
                ):
                    frame.update(
                        current_activity=job.partial_activity,
                        chunk_pos=job.partial_position,
                    )
        elif outcome == "failed":
            reason = self._error or "Prompt run failed. Please retry."
            frame.update(type="error", status="error", message=reason)
        else:
            return
        if job.attached and not job.denied:
            await self._deliver(frame)

    async def notify_outcome_unavailable(self):
        job = self.direct_job
        if job is not None and job.attached and not job.denied:
            await self._deliver(
                {
                    "type": "error",
                    "code": "prompt_job_unavailable",
                    "message": "Prompt outcome unavailable",
                    job.id_field: job.job_id,
                    "session_uuid": self.session_uuid,
                }
            )

    async def _deliver(self, data):
        if self.consumer_send_json_func:
            try:
                await self.consumer_send_json_func(data)
            except Exception as e:
                logger.warning(
                    f"Failed to send to consumer (connection likely closed): {e}"
                )
            return

        try:
            await self.channel_layer.send(
                self.channel_name, {"type": "stream_message", "data": data}
            )
        except Exception as e:
            logger.error(f"Failed to send to channel layer: {e}")

    async def notify_process_started(
        self,
        template_id: str,
        version: str,
        execution_id: str,
        process_type: str,
        total_iterations: int,
        output_format: str = "string",
    ):
        message = {
            "type": "run_prompt",
            "session_uuid": self.session_uuid,
            "template_id": template_id,
            "version": version,
            "status": "process_started",
            "streaming_status": "started",
            "timestamp": time.time(),
            "execution_id": execution_id,
            "process_type": process_type,
            "total_iterations": total_iterations,
            "output_format": output_format,
        }
        await self._send_to_channel(message)

    async def send_started_message(
        self,
        template_id: str,
        version: str,
        result_index: int,
        num_results: int,
        output_format: str = "string",
    ):
        message = {
            "type": "run_prompt",
            "streaming_status": "started",
            "template_id": template_id,
            "version": version,
            "session_uuid": self.session_uuid,
            "result_index": result_index,
            "num_results": num_results,
            "output_format": output_format,
        }
        await self._send_to_channel(message)

    async def send_running_message(
        self,
        template_id: str,
        version: str,
        chunk: str,
        chunk_pos: int,
        result_index: int,
        num_results: int,
    ):
        message = {
            "type": "run_prompt",
            "streaming_status": "running",
            "template_id": template_id,
            "version": version,
            "session_uuid": self.session_uuid,
            "chunk": chunk,
            "chunk_pos": chunk_pos,
            "result_index": result_index,
            "num_results": num_results,
        }
        await self._send_to_channel(message)

    async def send_completed_message(
        self,
        template_id: str,
        version: str,
        result_index: int,
        num_results: int,
        metadata: dict,
        output_format: str = "string",
    ):
        message = {
            "type": "run_prompt",
            "streaming_status": "completed",
            "template_id": template_id,
            "version": version,
            "session_uuid": self.session_uuid,
            "result_index": result_index,
            "num_results": num_results,
            "metadata": metadata,
            "output_format": output_format,
        }
        await self._send_to_channel(message)

    async def send_all_completed_message(self, template_id: str, version: str):
        message = {
            "type": "run_prompt",
            "streaming_status": "all_completed",
            "template_id": template_id,
            "version": version,
            "session_uuid": self.session_uuid,
        }
        await self._send_to_channel(message)

    async def send_error_message(
        self,
        template_id: str,
        version: str,
        error: str,
        result_index: int,
        num_results: int,
        output_format: str = "string",
    ):
        message = {
            "type": "run_prompt",
            "streaming_status": "error",
            "template_id": template_id,
            "version": version,
            "session_uuid": self.session_uuid,
            "error": error,
            "result_index": result_index,
            "num_results": num_results,
            "output_format": output_format,
        }
        await self._send_to_channel(message)

    async def send_stopped_message(
        self,
        template_id: str,
        version: str,
        partial_response: str,
        result_index: int,
        num_results: int,
        output_format: str = "string",
    ):
        message = {
            "type": "run_prompt",
            "streaming_status": "stopped",
            "template_id": template_id,
            "version": version,
            "session_uuid": self.session_uuid,
            "partial_response": partial_response,
            "result_index": result_index,
            "num_results": num_results,
            "output_format": output_format,
        }
        await self._send_to_channel(message)

    def _streaming_status_key(self, template_id: str, version: str) -> str:
        return (
            f"streaming_status_{self.organization_id}_{self.session_uuid}"
            f"_{template_id}_{version}"
        )

    def _improve_prompt_status_key(self, improve_id: str) -> str:
        return (
            f"improve_prompt_status_{self.organization_id}_{self.session_uuid}"
            f"_{improve_id}"
        )

    def _generate_prompt_status_key(self, generation_id: str) -> str:
        return (
            f"generate_prompt_status_{self.organization_id}_{self.session_uuid}"
            f"_{generation_id}"
        )

    @database_sync_to_async
    def is_streaming_stopped(self, template_id: str, version: str) -> bool:
        """Whether this run was stopped by a socket frame or by its session.

        The stop-streaming endpoint names only the session, so it sets the
        session flag. The flag belongs to one connection: it stops the runs of
        this session and of no other.
        """
        status_key = self._streaming_status_key(template_id, version)
        session_key = CacheKeyPatterns.STOP_SESSION_UUID.format(
            session_uuid=self.session_uuid
        )
        stopped = bool(cache.get(status_key) == "stopped" or cache.get(session_key))
        if stopped:
            self.stop_seen = True
        return stopped

    @database_sync_to_async
    def set_stop_streaming(self, template_id: str, version: str):
        """Set stop streaming flag for a specific template/version"""
        key = self._streaming_status_key(template_id, version)
        cache.set(key, "stopped", timeout=60)
        logger.info(
            f"Stop streaming flag set for template {template_id}, version {version}, session UUID: {self.session_uuid}"
        )

    @database_sync_to_async
    def set_cached_response(
        self, template_id: str, version: str, index: int, response_data: dict[str, Any]
    ):
        key = (
            f"streaming_response_{self.organization_id}_{template_id}_{version}_{index}"
        )
        cache.set(key, response_data, timeout=60 * 5)

    @database_sync_to_async
    def cleanup_streaming_data(self, template_id: str, version: str):
        status_key = self._streaming_status_key(template_id, version)
        cache.delete(status_key)

    @database_sync_to_async
    def cleanup_streaming_data_for_indices(self, template_id, version, max_len):
        for i in range(max_len):
            key = (
                f"streaming_response_{self.organization_id}_{template_id}_{version}_{i}"
            )
            cache.delete(key)

    # Methods for improve_prompt
    async def send_improve_prompt_activity_message(
        self,
        improve_id: str,
        current_activity: str,
        status: str = "running",
        chunk: str = "",
        chunk_pos: int = 0,
    ):
        """Send activity update message for improve_prompt"""
        message = {
            "type": "improve_prompt",
            "improve_id": improve_id,
            "current_activity": current_activity,
            "status": status,
            "session_uuid": self.session_uuid,
            "chunk": chunk,
            "chunk_pos": chunk_pos,
        }
        await self._send_to_channel(message)

    async def send_improve_prompt_completed_message(self, improve_id: str, prompt: str):
        """Send completion message for improve_prompt"""
        message = {
            "type": "improve_prompt",
            "improve_id": improve_id,
            "status": "completed",
            "prompt": prompt,
            "session_uuid": self.session_uuid,
        }
        await self._send_to_channel(message)

    async def send_improve_prompt_error_message(self, improve_id: str, error: str):
        """Send error message for improve_prompt"""
        message = {
            "type": "improve_prompt",
            "improve_id": improve_id,
            "status": "error",
            "error": error,
            "session_uuid": self.session_uuid,
        }
        await self._send_to_channel(message)

    async def is_improve_prompt_stopped(self, improve_id: str):
        """Check if improve_prompt streaming is stopped."""
        job = self.direct_job
        if job is not None:
            return bool(job.job_id == improve_id and job.stop_requested)
        key = self._improve_prompt_status_key(improve_id)
        return await database_sync_to_async(cache.get)(key) == "stopped"

    @database_sync_to_async
    def set_stop_improve_prompt(self, improve_id: str):
        """Set stop flag for legacy non-direct improve_prompt callers."""
        key = self._improve_prompt_status_key(improve_id)
        cache.set(key, "stopped", timeout=60)
        logger.info(
            f"Stop improve_prompt flag set for improve_id {improve_id}, session UUID: {self.session_uuid}"
        )

    # Methods for generate_prompt
    async def send_generate_prompt_activity_message(
        self,
        generation_id: str,
        current_activity: str,
        status: str = "running",
        chunk: str = "",
        chunk_pos: int = 0,
    ):
        """Send activity update message for generate_prompt"""
        message = {
            "type": "generate_prompt",
            "generation_id": generation_id,
            "current_activity": current_activity,
            "status": status,
            "session_uuid": self.session_uuid,
            "chunk": chunk,
            "chunk_pos": chunk_pos,
        }
        await self._send_to_channel(message)

    async def send_generate_prompt_completed_message(
        self, generation_id: str, prompt: str
    ):
        """Send completion message for generate_prompt"""
        message = {
            "type": "generate_prompt",
            "generation_id": generation_id,
            "status": "completed",
            "prompt": prompt,
            "session_uuid": self.session_uuid,
        }
        await self._send_to_channel(message)

    async def send_generate_prompt_error_message(self, generation_id: str, error: str):
        """Send error message for generate_prompt"""
        message = {
            "type": "generate_prompt",
            "generation_id": generation_id,
            "status": "error",
            "error": error,
            "session_uuid": self.session_uuid,
        }
        await self._send_to_channel(message)

    async def is_generate_prompt_stopped(self, generation_id: str):
        """Check if generate_prompt streaming is stopped."""
        job = self.direct_job
        if job is not None:
            return bool(job.job_id == generation_id and job.stop_requested)
        key = self._generate_prompt_status_key(generation_id)
        return await database_sync_to_async(cache.get)(key) == "stopped"

    @database_sync_to_async
    def set_stop_generate_prompt(self, generation_id: str):
        """Set stop flag for legacy non-direct generate_prompt callers."""
        key = self._generate_prompt_status_key(generation_id)
        cache.set(key, "stopped", timeout=60)
        logger.info(
            f"Stop generate_prompt flag set for generation_id {generation_id}, session UUID: {self.session_uuid}"
        )
