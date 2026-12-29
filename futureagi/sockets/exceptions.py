import errno
from contextvars import ContextVar

from uvicorn.protocols.utils import ClientDisconnected

live_update_send = ContextVar("live_update_send", default=False)
_UVICORN_SEND_AFTER_CLOSE_MESSAGES = (
    "Unexpected ASGI message 'websocket.send', after sending 'websocket.close'.",
    "Unexpected ASGI message 'websocket.send', after sending "
    "'websocket.close' or response already completed.",
)
# Granian reports a closed transport with either message, depending on where the
# send meets the close.
_GRANIAN_CLOSED_TRANSPORT = (
    "ASGI flow error: Transport not initialized or closed",
    "ASGI flow error: Transport closed",
)
_DISCONNECT_ERRORS = (
    ClientDisconnected,
    BrokenPipeError,
    ConnectionResetError,
    ConnectionAbortedError,
)


def is_transport_disconnect(
    exc: RuntimeError | OSError, *, accepted: bool, closed: bool
) -> bool:
    if isinstance(exc, OSError):
        if exc.errno is not None:
            return exc.errno in {
                errno.ECONNABORTED,
                errno.ECONNRESET,
                errno.ENOTCONN,
                errno.EPIPE,
                errno.ESHUTDOWN,
            }
        if isinstance(exc, _DISCONNECT_ERRORS):
            return True
    if isinstance(exc, RuntimeError):
        if str(exc) in _UVICORN_SEND_AFTER_CLOSE_MESSAGES:
            return True
        # After a successful accept, the transport is no longer uninitialized.
        if accepted and str(exc) in _GRANIAN_CLOSED_TRANSPORT:
            return True
    # Only a failure with no diagnostic of its own can inherit a known close.
    return (
        closed
        and type(exc) in (RuntimeError, OSError)
        and not exc.args
        and exc.__cause__ is None
        and exc.__context__ is None
    )


class WebsocketSendAfterClose(RuntimeError):
    """The ASGI transport refused a data frame on a closed socket."""
