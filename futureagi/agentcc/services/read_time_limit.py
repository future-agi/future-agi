"""A time limit on the database queries of the gateway's analytics and log pages.

A page that the user left keeps its query running, because the server does not
see that the browser is gone. The limit ends that query.
"""

from functools import partial, wraps

import structlog
from django.conf import settings
from django.db import OperationalError, connection, transaction
from psycopg.errors import QueryCanceled
from rest_framework import status

from model_hub.services.bounded_dataset_read import bounded_dataset_read
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

READ_TIMEOUT_CODE = "query_timeout"
READ_TIMEOUT_MESSAGE = "This took too long. Choose a shorter time range."


def _error_answer(status_code, code, message):
    return GeneralMethods().custom_error_response(status_code, message, code=code)


def limit_read_time(view=None, *, answer=_error_answer):
    """Hold each query of ``view``, a method that only reads, to the time limit.

    A query that reaches ``AGENTCC_READ_QUERY_TIMEOUT_SECONDS`` is stopped in
    the database and the answer is a 400 ``query_timeout``, also when the view
    has its own answer for a failed query. It is a 400 because the same request
    is slow again: clients retry a 5xx by themselves. ``answer(status, code,
    message)`` builds it, for a view with an error format of its own.
    """
    if view is None:
        return partial(limit_read_time, answer=answer)

    @wraps(view)
    def limited(self, request, *args, **kwargs):
        seconds = settings.AGENTCC_READ_QUERY_TIMEOUT_SECONDS
        if not seconds:
            return view(self, request, *args, **kwargs)
        failed = timed_out = False

        def watch(execute, sql, params, many, context):
            nonlocal failed, timed_out
            try:
                return execute(sql, params, many, context)
            except Exception as error:
                failed = True
                timed_out = timed_out or isinstance(error.__cause__, QueryCanceled)
                raise

        response = None
        try:
            with bounded_dataset_read():
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT set_config('statement_timeout', %s, true)",
                        [f"{seconds}s"],
                    )
                with connection.execute_wrapper(watch):
                    response = view(self, request, *args, **kwargs)
                if failed:
                    # The view answered for the failed query, but PostgreSQL
                    # accepts no more statements in this transaction.
                    transaction.set_rollback(True)
        except OperationalError:
            if not timed_out:
                raise
        if not timed_out:
            return response
        logger.warning("gateway_read_timed_out", view=view.__name__, seconds=seconds)
        return answer(
            status.HTTP_400_BAD_REQUEST, READ_TIMEOUT_CODE, READ_TIMEOUT_MESSAGE
        )

    return limited
