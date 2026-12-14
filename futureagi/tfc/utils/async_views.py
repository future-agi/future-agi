"""Async-aware DRF APIView base class."""

from __future__ import annotations

import inspect

from channels.db import database_sync_to_async
from rest_framework.request import Request
from rest_framework.views import APIView


class AsyncAPIView(APIView):
    """APIView subclass that awaits async handlers and runs auth off the loop.

    DRF's ``APIView.dispatch()`` does not await async handlers, causing them to
    return coroutine objects instead of responses, and its ``initial()`` runs
    sync authenticators/permissions that can query the ORM. Offloading
    ``initial()`` via ``database_sync_to_async(..., thread_sensitive=False)``
    avoids ``SynchronousOnlyOperation`` without funneling requests through one
    thread and cleans up old DB connections on the worker thread on exit.
    """

    async def dispatch(self, request, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        drf_request = self.initialize_request(request, *args, **kwargs)
        self.request = drf_request
        self.headers = self.default_response_headers

        try:
            await database_sync_to_async(self.initial, thread_sensitive=False)(
                drf_request, *args, **kwargs
            )
            await self.initial_async(drf_request, *args, **kwargs)

            method_name = (drf_request.method or "").lower()
            if method_name in self.http_method_names:
                handler = getattr(self, method_name, self.http_method_not_allowed)
            else:
                handler = self.http_method_not_allowed

            response = handler(drf_request, *args, **kwargs)
            if inspect.isawaitable(response):
                response = await response
        except Exception as exc:  # noqa: BLE001 - DRF APIView.dispatch top-of-request boundary
            response = self.handle_exception(exc)

        self.response = self.finalize_response(drf_request, response, *args, **kwargs)
        return self.response

    async def initial_async(self, request: Request, *args, **kwargs) -> None:
        """Checks that need async I/O, run after ``initial()``."""
        return None
