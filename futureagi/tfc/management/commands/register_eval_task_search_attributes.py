"""Register the eval-task Temporal Search Attributes on the namespace.

Deploy prerequisite (§13.7): run this once before the eval-task workflows start
upserting attributes — an unregistered upsert wedges the Workflow Task forever.
Idempotent, so it's safe to re-run on every deploy.
"""

import asyncio
import os

from django.core.management.base import BaseCommand, CommandError
from temporalio.service import RPCError, RPCStatusCode

from model_hub.apps import SEARCH_ATTRIBUTE_REGISTRAR_SERVICE_TYPE
from tfc.temporal import TEMPORAL_NAMESPACE
from tfc.temporal.common.client import get_client
from tfc.temporal.eval_tasks.registration import register_search_attributes
from tfc.temporal.eval_tasks.search_attributes import SEARCH_ATTRIBUTE_NAMES

MAX_ATTEMPTS = 12
ATTEMPT_TIMEOUT_SECONDS = 5
RETRY_DELAY_SECONDS = 5


class Command(BaseCommand):
    help = "Register eval-task Temporal search attributes (idempotent)."

    def handle(self, *args, **options):
        if os.getenv("SERVICE_TYPE") == SEARCH_ATTRIBUTE_REGISTRAR_SERVICE_TYPE:
            registered = asyncio.run(self._run_one_shot())
        else:
            registered = asyncio.run(self._run())
        names = ", ".join(SEARCH_ATTRIBUTE_NAMES)
        if registered:
            self.stdout.write(
                self.style.SUCCESS(f"Registered search attributes: {names}")
            )
        else:
            self.stdout.write(f"Search attributes already registered: {names}")

    async def _run_one_shot(self) -> bool:
        # A successful TCP probe doesn't mean the operator API is serving yet.
        attempt = 1
        while True:
            try:
                async with asyncio.timeout(ATTEMPT_TIMEOUT_SECONDS):
                    client = await get_client()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if attempt == MAX_ATTEMPTS:
                    raise CommandError(
                        f"Temporal search attribute registration did not complete after "
                        f"{MAX_ATTEMPTS} attempts ({type(exc).__name__}: {exc})."
                    ) from exc
            else:
                try:
                    async with asyncio.timeout(ATTEMPT_TIMEOUT_SECONDS):
                        return await register_search_attributes(
                            client, TEMPORAL_NAMESPACE
                        )
                except (TimeoutError, RPCError) as exc:
                    if isinstance(exc, RPCError) and exc.status not in (
                        RPCStatusCode.UNAVAILABLE,
                        RPCStatusCode.DEADLINE_EXCEEDED,
                    ):
                        raise
                    if attempt == MAX_ATTEMPTS:
                        raise CommandError(
                            f"Temporal search attribute registration did not complete after "
                            f"{MAX_ATTEMPTS} attempts ({type(exc).__name__}: {exc})."
                        ) from exc
            await asyncio.sleep(RETRY_DELAY_SECONDS)
            attempt += 1

    async def _run(self) -> bool:
        client = await get_client()
        return await register_search_attributes(client, TEMPORAL_NAMESPACE)
