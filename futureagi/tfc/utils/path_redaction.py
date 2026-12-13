"""Hide the token in capability-link paths before a request path is logged.

Some links carry their credential in the URL path:

- account activation, password reset and invitation links
  (``/accounts/<route>/<uidb64>/<token>/``);
- invite join links
  (``/accounts/organization/invite/join/<invite_id>/<token>/``);
- public shared trace links (``/tracer/shared/<token>/...``);
- hosted harness ingress (``/simulate/api/harness/ingress/<token>/...``);
- Falcon file downloads (``/falcon-ai/files/download/<token>/``).

Request logs record the path, so each place that logs one passes it through
``redact_token_path``. Only the logged text changes: views still receive the
original request. The uid segment and anything after the token are kept; they
name an account or a resource, not a credential.
"""

import logging
import re

TOKEN_PLACEHOLDER = "[token]"

# Group 1 is the route up to the token segment, which is then replaced. It
# matches inside a longer string too (a request line or a full URL). The token
# segment ends at a slash, query, fragment, whitespace or quote.
_TOKEN_PATH = re.compile(
    r"("
    r"/accounts/(?:activate|password-reset-confirm|accept-invitation)/"
    r"[^/?#\s\"']+/"
    r"|/accounts/organization/invite/join/[^/?#\s\"']+/"
    r"|/tracer/shared/"
    r"|/simulate/api/harness/ingress/"
    r"|/falcon-ai/files/download/"
    r")[^/?#\s\"']+"
)

# These log the request path: "Bad Request: <path>" and the like from
# django.request, the request line from runserver's django.server, and the
# access line from Granian's granian.access. Granian logs each request as
# ``access_logger.info(fmt, {"path": ..., ...})`` in the worker process that
# imported the application, so the path is a mapping argument the filter reads.
REQUEST_LOGGERS = ("django.request", "django.server", "granian.access")


def redact_token_path(text: str) -> str:
    """Return ``text`` with the token segment of these routes replaced.

    Every other path, and any text without one of these routes, is returned
    unchanged.
    """
    return _TOKEN_PATH.sub(r"\g<1>" + TOKEN_PLACEHOLDER, text)


def _redact_arg(value: object) -> object:
    return redact_token_path(value) if isinstance(value, str) else value


class TokenPathFilter(logging.Filter):
    """Redact token paths in a stdlib record's message and arguments."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_token_path(record.msg)
        args = record.args
        if isinstance(args, tuple):
            record.args = tuple(_redact_arg(arg) for arg in args)
        elif isinstance(args, dict):
            record.args = {key: _redact_arg(value) for key, value in args.items()}
        return True


TOKEN_PATH_FILTER = TokenPathFilter()


def install_request_log_filter() -> None:
    """Attach the filter to the request loggers: Django's and Granian's.

    Safe to call more than once: a logger holds a given filter only once.
    """
    for name in REQUEST_LOGGERS:
        logging.getLogger(name).addFilter(TOKEN_PATH_FILTER)
