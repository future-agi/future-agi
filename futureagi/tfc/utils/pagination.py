from base64 import b64decode
from typing import Any, cast
from urllib.parse import parse_qs, urlparse

from rest_framework.exceptions import APIException, ValidationError
from rest_framework.pagination import (
    Cursor,
    CursorPagination,
    PageNumberPagination,
    _positive_int,
)
from rest_framework.response import Response
from rest_framework.utils.urls import replace_query_param

from common.utils.page_limits import API_MAX_PAGE_SIZE

# First-party pages top out at 1,000 rows; keep at least four times that
# headroom while bounding a shared worker's per-request row materialization.
MAX_PAGE_SIZE = 5000


class PageSizeTooLarge(APIException):
    status_code = 400
    default_code = "page_size_too_large"
    default_detail = (
        f"The maximum page size is {MAX_PAGE_SIZE}. "
        "Fetch more pages to retrieve additional results."
    )


class ExtendedPageNumberPagination(PageNumberPagination):
    page_size = 10  # Default page size
    page_size_query_param = "limit"
    # A larger ``limit`` is clamped to this cap, not refused. A subclass, or a
    # view for its own paginator, may set a different cap explicitly.
    max_page_size = API_MAX_PAGE_SIZE

    def get_paginated_response(self, data, total_queries=None) -> Response:
        response = super().get_paginated_response(data)
        total_pages = self.page.paginator.num_pages
        current_page = self.page.number
        response.data["total_pages"] = total_pages
        response.data["current_page"] = current_page
        if total_queries:
            response.data["total_queries"] = total_queries

        return response


HEAVY_LIST_MAX_PAGE_SIZE = 1_000


class HeavyListPagination(ExtendedPageNumberPagination):
    """Keep high-volume collection endpoints bounded to one thousand rows."""

    max_page_size = HEAVY_LIST_MAX_PAGE_SIZE


class StableCursorPagination(CursorPagination):
    """Opt-in cursor pagination ordered by ``created_at`` with direction-tagged tokens.

    DRF positions on ``created_at`` and uses an offset for rows sharing the same
    timestamp, with ``id`` as a deterministic secondary sort key. Each opaque
    ``next_cursor`` / ``previous_cursor`` token encodes its sort direction
    (``asc.<token>`` or ``desc.<token>``) so bare-token callers can page without
    resending ``ordering=``.
    """

    page_size = 10
    page_size_query_param = "limit"
    max_page_size = min(200, API_MAX_PAGE_SIZE)
    cursor_query_param = "cursor"
    ordering: tuple[str, ...] = ("-created_at", "-id")

    _ORDERING_BY_DIRECTION: dict[str, tuple[str, ...]] = {
        "desc": ("-created_at", "-id"),
        "asc": ("created_at", "id"),
    }
    _DIRECTION_BY_ORDERING: dict[str, str] = {
        "-created_at": "desc",
        "created_at": "asc",
    }

    @classmethod
    def _parse_cursor_token(cls, raw_cursor: str) -> tuple[str | None, str]:
        if not raw_cursor:
            return None, ""
        direction, sep, payload = raw_cursor.partition(".")
        if not sep or direction not in cls._ORDERING_BY_DIRECTION or not payload:
            raise ValidationError({"cursor": "Invalid cursor."})
        return direction, payload

    def get_ordering(self, request, queryset, view):
        raw_cursor = (request.query_params.get(self.cursor_query_param) or "").strip()
        cursor_direction, _ = self._parse_cursor_token(raw_cursor)

        requested = (request.query_params.get("ordering") or "").strip()
        if requested:
            requested_direction = self._DIRECTION_BY_ORDERING.get(requested)
            if requested_direction is None:
                raise ValidationError(
                    {
                        "ordering": (
                            "Unsupported ordering for cursor pagination. "
                            "Use 'created_at' or '-created_at'."
                        )
                    }
                )
            if cursor_direction is not None and cursor_direction != requested_direction:
                raise ValidationError(
                    {"ordering": "Ordering does not match cursor direction."}
                )
            return self._ORDERING_BY_DIRECTION[requested_direction]

        if cursor_direction is not None:
            return self._ORDERING_BY_DIRECTION[cursor_direction]
        return self._ORDERING_BY_DIRECTION["desc"]

    def decode_cursor(self, request) -> Cursor | None:
        raw_cursor = (request.query_params.get(self.cursor_query_param) or "").strip()
        if not raw_cursor:
            return None
        _, encoded = self._parse_cursor_token(raw_cursor)
        try:
            querystring = b64decode(encoded.encode("ascii"), validate=True).decode(
                "ascii"
            )
            tokens = parse_qs(querystring, keep_blank_values=True)
            if not tokens:
                raise ValueError("Empty cursor payload")
            offset = _positive_int(tokens.get("o", ["0"])[0], cutoff=self.offset_cutoff)
            reverse = bool(int(tokens.get("r", ["0"])[0]))
            position = tokens.get("p", [None])[0]
        except (TypeError, ValueError) as exc:
            raise ValidationError({"cursor": "Invalid cursor."}) from exc
        return Cursor(offset=offset, reverse=reverse, position=cast(Any, position))

    def encode_cursor(self, cursor: Cursor) -> str:
        url = super().encode_cursor(cursor)
        raw_token = self._extract_cursor(url)
        if not raw_token:
            return url
        direction = "asc" if self.ordering == ("created_at", "id") else "desc"
        tagged = f"{direction}.{raw_token}"
        return replace_query_param(url, self.cursor_query_param, tagged)

    @staticmethod
    def _extract_cursor(link: str | None) -> str | None:
        if not link:
            return None
        values = parse_qs(urlparse(link).query).get("cursor")
        return values[0] if values else None

    def get_paginated_response(self, data) -> Response:
        response = super().get_paginated_response(data)
        response.data["next_cursor"] = self._extract_cursor(response.data.get("next"))
        response.data["previous_cursor"] = self._extract_cursor(
            response.data.get("previous")
        )
        return response
