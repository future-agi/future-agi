"""Connection-owned prompt run. Off-mode runs have no deadline or Redis state."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from time import monotonic

import structlog

logger = structlog.get_logger(__name__)


@dataclass
class DirectPromptJob:
    kind: str
    job_id: str
    workspace_id: str
    org_id: str
    session_uuid: str
    renew: Callable[[], Awaitable[bool]]
    on_denied: Callable[[], Awaitable[None]]
    mode: str = "unbound"
    stop_requested: bool = False
    denied: bool = False
    started: bool = False
    outcome: str | None = None
    task: asyncio.Task | None = None
    denial_source: asyncio.Task | None = None
    attached: bool = True
    calls: list = field(default_factory=list)
    # Ephemeral interrupted-output metadata. Never part of the billing log.
    partial_text: str | None = None
    partial_activity: str | None = None
    partial_position: int | None = None
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _checked: float = field(default_factory=lambda: monotonic())
    _frames: int = 0
    _generation: int = 0
    _validated_generation: int = 0

    @property
    def id_field(self):
        return "generation_id" if self.kind == "generate" else "improve_id"

    def request_stop(self):
        if self.stop_requested or self.denied or self.outcome:
            return
        self.stop_requested = True
        if self.started and self.task:
            self.task.cancel()

    async def ensure_live(self, *, force=False, count_frame=True):
        """Serialize renewals, including signal-driven checks and detached work."""
        if force:
            # Invalidate before waiting: a lookup that began before the
            # membership notification cannot grant a frame after it.
            self._generation += 1
        async with self._lock:
            self._frames += int(count_frame)
            while True:
                if self.denied:
                    return False
                generation = self._generation
                now = monotonic()
                if (
                    self._validated_generation == generation
                    and self._frames < 64
                    and now - self._checked < 1
                ):
                    return True
                try:
                    allowed = await self.renew()
                except Exception:
                    logger.exception(
                        "direct_prompt_workspace_check_failed", job_id=self.job_id
                    )
                    allowed = False
                if not allowed:
                    break
                if generation != self._generation:
                    continue
                # A credential revocation can arrive while renew() is suspended.
                if bool(self.denied):
                    return False
                self._validated_generation = generation
                self._checked = now
                self._frames = 0
                return True
            if bool(self.denied):  # May have changed during the awaited renewal.
                return False
            self.denied = True
            self.denial_source = asyncio.current_task()
            if (
                self.started
                and self.task
                and self.task is not asyncio.current_task()
                and not (self.outcome or self.stop_requested)
            ):
                self.task.cancel()
            await self.on_denied()
            return False

    async def watch(self, wait=asyncio.sleep):
        while not self.denied:
            await wait(1)
            await self.ensure_live(force=True)
