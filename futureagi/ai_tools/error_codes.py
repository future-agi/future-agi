"""Standardized error codes for tool results."""

import re

NOT_FOUND = "NOT_FOUND"
PERMISSION_DENIED = "PERMISSION_DENIED"
VALIDATION_ERROR = "VALIDATION_ERROR"
RATE_LIMITED = "RATE_LIMITED"
INTERNAL_ERROR = "INTERNAL_ERROR"
EXTERNAL_SERVICE_ERROR = "EXTERNAL_SERVICE_ERROR"
CONFIGURATION_ERROR = "CONFIGURATION_ERROR"
TIMEOUT_ERROR = "TIMEOUT_ERROR"

EXCEPTION_TO_CODE = {
    "DoesNotExist": NOT_FOUND,
    "ObjectDoesNotExist": NOT_FOUND,
    "PermissionDenied": PERMISSION_DENIED,
    "ValidationError": VALIDATION_ERROR,
    "ValueError": VALIDATION_ERROR,
    "TypeError": VALIDATION_ERROR,
    "IntegrityError": INTERNAL_ERROR,
    "ImportError": CONFIGURATION_ERROR,
    "TimeoutError": TIMEOUT_ERROR,
    "ConnectionError": EXTERNAL_SERVICE_ERROR,
}

_INTERNAL_LEAK_RE = re.compile(
    r"(Traceback \(most recent call last\)|"
    r"\b(?:SELECT|INSERT\s+INTO|UPDATE\s+\S+\s+SET|DELETE\s+FROM)\b|"
    r"\bpsycopg\d?\b|\bOperationalError\b|\bProgrammingError\b|\bIntegrityError\b|"
    r"duplicate\s+key|unique\s+constraint|"
    r"LINE\s+\d+:|DETAIL:\s|relation\s+\"[^\"]+\")",
    re.IGNORECASE,
)


def code_from_exception(exc: Exception) -> str:
    """Derive an error code from an exception type."""
    exc_name = type(exc).__name__
    # Check exact match first
    if exc_name in EXCEPTION_TO_CODE:
        return EXCEPTION_TO_CODE[exc_name]
    # Check parent classes (e.g., SomeModel.DoesNotExist inherits ObjectDoesNotExist)
    for parent in type(exc).__mro__:
        if parent.__name__ in EXCEPTION_TO_CODE:
            return EXCEPTION_TO_CODE[parent.__name__]
    return INTERNAL_ERROR


def public_tool_error(exc: Exception) -> tuple[str, str]:
    """Return a safe ``(message, error_code)`` pair for an unhandled tool exception.

    Database errors and unexpected internal failures are mapped to a fixed coded
    message so constraint names, SQL fragments, and host details stay in server
    logs. Clean permission and validation errors remain actionable.
    """
    from django.core.exceptions import ObjectDoesNotExist
    from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
    from django.core.exceptions import ValidationError as DjangoValidationError
    from django.db import DatabaseError

    code = code_from_exception(exc)

    if isinstance(exc, DatabaseError):
        return (
            f"Tool execution failed ({code}); please try again or contact support.",
            code,
        )

    raw_message = str(exc).strip()
    has_leak = bool(raw_message and _INTERNAL_LEAK_RE.search(raw_message))

    permission_types: list[type[BaseException]] = [DjangoPermissionDenied]
    validation_types: list[type[BaseException]] = [DjangoValidationError, ValueError]
    try:
        from rest_framework.exceptions import PermissionDenied as DRFPermissionDenied
        from rest_framework.exceptions import ValidationError as DRFValidationError

        permission_types.append(DRFPermissionDenied)
        validation_types.append(DRFValidationError)
    except ImportError:
        pass
    try:
        from pydantic import ValidationError as PydanticValidationError

        validation_types.append(PydanticValidationError)
    except ImportError:
        pass

    if isinstance(exc, tuple(permission_types)):
        msg = raw_message if raw_message and not has_leak else "Permission denied."
        return msg, PERMISSION_DENIED

    if isinstance(exc, tuple(validation_types)) and raw_message and not has_leak:
        return raw_message, VALIDATION_ERROR

    if isinstance(exc, ObjectDoesNotExist):
        return "Requested resource was not found.", NOT_FOUND

    return (
        f"Tool execution failed ({code}); please try again or contact support.",
        code,
    )
