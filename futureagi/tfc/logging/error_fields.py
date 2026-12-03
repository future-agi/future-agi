"""Message-free fields that say where an error was raised.

A catch-all handler logs these instead of the exception text or traceback:
the error text can carry personal data (an address in a database or mail
error) while the class names, SQLSTATE and the raising frame cannot. No
Django import, so any layer can use it.
"""

import re
import traceback

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*|<[A-Za-z_]+>")
_SQLSTATE = re.compile(r"[A-Z0-9]{5}")


def _bounded_name(value: object) -> str | None:
    if isinstance(value, str) and _NAME.fullmatch(value):
        return value[:128]
    return None


def _cause(exc: BaseException) -> BaseException | None:
    if exc.__cause__ is not None:
        return exc.__cause__
    return None if exc.__suppress_context__ else exc.__context__


def error_location_fields(exc: BaseException) -> dict:
    """Error and cause class, SQLSTATE and the raising frame of ``exc``.

    Never renders the exception or reads frame locals. The frame is the last
    one of the traceback, where the error was raised.
    """
    cause = _cause(exc)
    fields: dict[str, str | int | None] = {
        "error_type": _bounded_name(type(exc).__name__),
        "cause_type": _bounded_name(type(cause).__name__)
        if cause is not None
        else None,
        "sqlstate": None,
        "source_module": None,
        "source_function": None,
        "source_line": None,
    }
    for error in (cause, exc):
        for attribute in ("sqlstate", "pgcode"):
            value = getattr(error, attribute, None)
            if isinstance(value, str) and _SQLSTATE.fullmatch(value):
                fields["sqlstate"] = value
                break
        if fields["sqlstate"] is not None:
            break

    tb = exc.__traceback__
    if tb is not None:
        while tb.tb_next is not None:
            tb = tb.tb_next
        fields.update(
            source_module=_bounded_name(tb.tb_frame.f_globals.get("__name__")),
            source_function=_bounded_name(tb.tb_frame.f_code.co_name),
            source_line=tb.tb_lineno,
        )
    return fields


def _exception_chain(exc: BaseException) -> list[BaseException]:
    """``exc`` and the errors it was raised from, oldest first."""
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        current = _cause(current)
    return list(reversed(chain))


def format_exception_without_messages(exc_info) -> str:
    """A traceback with frames and exception class names, but no messages.

    Laid out like the standard traceback, so it reads the same in a log line,
    except that each exception line is the class name only: the error text
    can repeat an address or a statement's values.
    """
    exc = exc_info[1] if isinstance(exc_info, tuple) else exc_info
    if not isinstance(exc, BaseException):
        return ""
    parts: list[str] = []
    for position, error in enumerate(_exception_chain(exc)):
        if position:
            parts.append("\nThe above exception led to the following exception:\n\n")
        if error.__traceback__ is not None:
            parts.append("Traceback (most recent call last):\n")
            parts.extend(traceback.format_tb(error.__traceback__))
        error_type = type(error)
        name = error_type.__qualname__
        if error_type.__module__ not in ("builtins", "__main__"):
            name = f"{error_type.__module__}.{name}"
        parts.append(f"{name}\n")
    return "".join(parts).rstrip("\n")
