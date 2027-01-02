from typing import Any

from rest_framework import serializers

CURSOR_HELP_TEXT = (
    "Opaque continuation token returned by the previous page. When supplied, "
    "do not also send the numbered-page parameter."
)


def _repeats_first_page(
    serializer: serializers.Serializer, page_field: str, first_page: int
) -> bool:
    """True when an agent sent a cursor and only the default page number with it.

    Models fill in schema defaults, and the default next to a cursor asks for
    nothing else than the cursor alone. The web app and the SDKs keep the strict
    check. Every sent value is compared, not only the last one that DRF reads.
    """
    if serializer.context.get("for_agent") is not True:
        return False
    sent = serializer.initial_data
    values = (
        sent.getlist(page_field) if hasattr(sent, "getlist") else [sent[page_field]]
    )
    return all(str(value) == str(first_page) for value in values)


def validate_cursor_exclusivity(
    serializer: serializers.Serializer,
    attrs: dict[str, Any],
    *,
    page_field: str,
    first_page: int = 0,
) -> dict[str, Any]:
    """Reject ambiguous cursor + numbered-page requests at the API boundary."""

    if (
        attrs.get("cursor")
        and page_field in getattr(serializer, "initial_data", {})
        and not _repeats_first_page(serializer, page_field, first_page)
    ):
        raise serializers.ValidationError(
            {"cursor": f"cursor and {page_field} cannot be used together"}
        )
    if (
        attrs.get("cursor_mode")
        and not attrs.get("cursor")
        and int(attrs.get(page_field, first_page)) != first_page
    ):
        raise serializers.ValidationError(
            {
                "cursor_mode": (
                    f"cursor_mode can start only at {page_field}={first_page}"
                )
            }
        )
    return attrs


__all__ = ["CURSOR_HELP_TEXT", "validate_cursor_exclusivity"]
