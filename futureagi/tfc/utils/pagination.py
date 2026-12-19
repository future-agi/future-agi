from urllib.parse import parse_qs, urlparse

from rest_framework.exceptions import APIException
from rest_framework.pagination import CursorPagination, PageNumberPagination
from rest_framework.response import Response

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


class StableCursorPagination(CursorPagination):
    """Opt-in cursor pagination with stable ``(created_at, id)`` tie-breaking."""

    page_size = 10
    page_size_query_param = "limit"
    max_page_size = API_MAX_PAGE_SIZE
    cursor_query_param = "cursor"
    ordering: tuple[str, ...] = ("-created_at", "-id")

    def get_ordering(self, request, queryset, view):
        requested = (request.query_params.get("ordering") or "").strip()
        if requested == "created_at":
            return ("created_at", "id")
        return ("-created_at", "-id")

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
