"""A paginated MCP list answers with page arguments, never with internal URLs.

The executor builds each internal request itself. DRF pagination turns that
request into absolute ``next`` and ``previous`` URLs: on the factory's default
host (``testserver``) they cannot be followed, and where ``ALLOWED_HOSTS`` is
restricted building them raised ``DisallowedHost`` (a 500 for any list with more
than one page).
"""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import override_settings
from rest_framework.views import APIView

from mcp_server.api_executor import (
    MCPRequestContext,
    _internal_host,
    _mcp_pagination,
    executor,
)
from mcp_server.generated_registry import registry
from tfc.utils.pagination import ExtendedPageNumberPagination

TOOL = "list_harness_environments"


class ThreeRowsView(APIView):
    """A paginated list view with three rows, as the real list views build one."""

    authentication_classes: list = []
    permission_classes: list = []

    def get(self, request):
        paginator = ExtendedPageNumberPagination()
        page = paginator.paginate_queryset(
            [{"id": index} for index in range(3)], request, view=self
        )
        return paginator.get_paginated_response(page)


def _list(user, workspace, **arguments):
    match = SimpleNamespace(func=ThreeRowsView.as_view(), args=(), kwargs={})
    context = MCPRequestContext(user, user.organization, workspace)
    with patch("mcp_server.api_executor.resolve", return_value=match):
        return executor.execute_sync(registry.get(TOOL), arguments, context)


def test_the_tool_takes_the_page_arguments():
    tool = registry.get(TOOL)

    assert {"page", "limit"} <= set(tool.request["parameters"]["query"])
    assert {"page", "limit"} <= set(tool.input_schema["properties"])


@pytest.mark.django_db
class TestRestrictedAllowedHosts:
    @pytest.fixture(autouse=True)
    def restricted_hosts(self, settings):
        settings.ALLOWED_HOSTS = ["api.example"]
        settings.BASE_URL = ""

    def test_first_page_reports_more_and_the_next_page_arguments(
        self, user, workspace
    ):
        result = _list(user, workspace, limit=1)

        assert [row["id"] for row in result["results"]] == [0]
        assert result["has_more"] is True
        assert result["next_arguments"] == {"page": 2, "limit": 1}
        assert "next" not in result and "previous" not in result
        assert "previous_arguments" not in result
        assert "testserver" not in json.dumps(result)

    def test_the_next_page_arguments_fetch_the_next_page(self, user, workspace):
        first = _list(user, workspace, limit=1)

        second = _list(user, workspace, **first["next_arguments"])

        assert [row["id"] for row in second["results"]] == [1]
        assert second["has_more"] is True
        assert second["next_arguments"] == {"page": 3, "limit": 1}
        assert second["previous_arguments"] == {"page": 1, "limit": 1}
        assert "testserver" not in json.dumps(second)

    def test_the_last_page_has_nothing_more(self, user, workspace):
        last = _list(user, workspace, page=3, limit=1)

        assert [row["id"] for row in last["results"]] == [2]
        assert last["has_more"] is False
        assert "next_arguments" not in last
        assert last["previous_arguments"] == {"page": 2, "limit": 1}

    def test_a_single_page_has_nothing_more(self, user, workspace):
        result = _list(user, workspace, limit=10)

        assert len(result["results"]) == 3
        assert result["has_more"] is False
        assert "next_arguments" not in result and "previous_arguments" not in result
        assert "next" not in result and "previous" not in result


class TestInternalHost:
    @pytest.mark.parametrize(
        "allowed,expected",
        [
            (["api.example"], "api.example"),
            (["api.example", "localhost"], "api.example"),
            ([".example.com", "localhost"], "example.com"),
            (["*"], "localhost"),
        ],
    )
    def test_it_is_a_host_the_deployment_accepts(self, allowed, expected):
        with override_settings(ALLOWED_HOSTS=allowed, BASE_URL=""):
            assert _internal_host() == expected

    @pytest.mark.parametrize(
        "base_url,allowed,expected",
        [
            # The public URL's host wins when ALLOWED_HOSTS accepts it.
            (
                "https://public.example",
                ["api.example", "public.example"],
                "public.example",
            ),
            (
                "https://public.example:8443/x",
                ["api.example", ".example"],
                "public.example",
            ),
            ("https://public.example", ["*"], "public.example"),
            # A public host ALLOWED_HOSTS refuses is not used.
            ("https://other.example", ["api.example"], "api.example"),
            ("not a url", ["api.example"], "api.example"),
            ("", ["*"], "localhost"),
        ],
    )
    def test_the_public_url_host_is_preferred(self, base_url, allowed, expected):
        with override_settings(ALLOWED_HOSTS=allowed, BASE_URL=base_url):
            assert _internal_host() == expected


class TestPaginationShape:
    tool = SimpleNamespace(
        input_schema={
            "properties": {
                "page": {"type": "integer"},
                "page_size": {"type": "integer"},
                "search": {"type": "string"},
            }
        }
    )

    def test_the_page_size_name_and_the_call_filters_carry_into_the_arguments(self):
        data = {
            "count": 5,
            "next": "http://host/x/?page=3&page_size=2&search=a+b&unknown=1",
            "previous": "http://host/x/?page_size=2&search=a+b",
            "results": [1, 2],
        }

        result = _mcp_pagination(
            self.tool, data, {"page": 2, "page_size": 2, "search": "a b"}
        )

        assert result["has_more"] is True
        assert result["next_arguments"] == {"page": 3, "page_size": 2, "search": "a b"}
        assert result["previous_arguments"] == {
            "page": 1,
            "page_size": 2,
            "search": "a b",
        }
        assert result["count"] == 5

    def test_a_page_nested_under_result_is_rewritten(self):
        data = {
            "status": True,
            "result": {
                "next": "http://host/x/?page=2",
                "previous": None,
                "results": [1],
            },
        }

        result = _mcp_pagination(self.tool, data)

        assert result["result"]["has_more"] is True
        assert result["result"]["next_arguments"] == {"page": 2}
        assert "next" not in result["result"]

    typed_tool = SimpleNamespace(
        input_schema={
            "properties": {
                "project_id": {"type": "string"},
                "page": {"type": "integer"},
                "limit": {"anyOf": [{"type": "null"}, {"type": "integer"}]},
                "archived": {"type": "boolean"},
                "ratio": {"type": "number"},
                "tags": {"type": "array", "items": {"type": "string"}},
            }
        }
    )

    def test_the_call_arguments_keep_their_types_and_only_the_page_moves(self):
        # The link renders every value as text ("True"); the call's own
        # arguments are what the schema validates, so they are kept as sent.
        arguments = {
            "project_id": "p1",
            "limit": 5,
            "archived": True,
            "ratio": 0.5,
            "tags": ["a", "b"],
        }
        link = (
            "http://host/x/?limit=5&archived=True&ratio=0.5&tags=a&tags=b"
            "&project_id=p1&page=2"
        )
        data = {"next": link, "previous": None, "results": []}

        result = _mcp_pagination(self.typed_tool, data, arguments)

        assert result["next_arguments"] == {**arguments, "page": 2}
        assert result["next_arguments"]["archived"] is True
        assert arguments == {
            "project_id": "p1",
            "limit": 5,
            "archived": True,
            "ratio": 0.5,
            "tags": ["a", "b"],
        }

    def test_the_page_position_is_typed_by_the_schema_even_through_anyof(self):
        data = {
            "next": "http://host/x/?page=4&limit=7",
            "previous": None,
            "results": [],
        }

        result = _mcp_pagination(self.typed_tool, data)

        assert result["next_arguments"] == {"page": 4, "limit": 7}

    @pytest.mark.parametrize("query", ["page=two", "page=2.5", "page="])
    def test_a_page_that_does_not_fit_its_type_is_unreachable(self, query):
        data = {"next": f"http://host/x/?{query}", "previous": None, "results": []}

        result = _mcp_pagination(self.typed_tool, data, {"project_id": "p1"})

        assert result["has_more"] is True
        assert result["more_results_unreachable"] is True
        assert "next_arguments" not in result

    def test_a_path_param_and_filters_survive_into_both_directions(self):
        arguments = {"project_id": "p1", "page": 2, "archived": False}
        data = {
            "next": "http://host/x/?page=3&archived=False",
            "previous": "http://host/x/?archived=False",
            "results": [],
        }

        result = _mcp_pagination(self.typed_tool, data, arguments)

        assert result["next_arguments"] == {
            "project_id": "p1",
            "page": 3,
            "archived": False,
        }
        # The link to the first page leaves ``page`` out; it is still page 1.
        assert result["previous_arguments"] == {
            "project_id": "p1",
            "page": 1,
            "archived": False,
        }
        assert "more_results_unreachable" not in result

    def test_a_tool_without_a_page_argument_reports_more_unreachable(self):
        runs_tool = SimpleNamespace(
            input_schema={"properties": {"run_test_id": {"type": "string"}}}
        )
        data = {
            "next": "http://host/x/?page=2",
            "previous": "http://host/x/?page=1",
            "results": [1],
        }

        result = _mcp_pagination(runs_tool, data, {"run_test_id": "r1"})

        assert result["has_more"] is True
        assert result["more_results_unreachable"] is True
        # Arguments that would only return the same page again are not offered.
        assert "next_arguments" not in result
        assert "previous_arguments" not in result

    def test_a_last_page_is_not_marked_unreachable(self):
        runs_tool = SimpleNamespace(input_schema={"properties": {}})
        data = {"next": None, "previous": None, "results": [1]}

        result = _mcp_pagination(runs_tool, data, {})

        assert result["has_more"] is False
        assert "more_results_unreachable" not in result

    @pytest.mark.parametrize(
        "data",
        [
            {"items": [1], "next": "5"},
            {"results": [1], "next": "5", "previous": None},
            {"results": [1]},
            {"next": "http://host/x/?page=2", "previous": None},
            [1, 2],
            "text",
            None,
        ],
    )
    def test_other_payloads_are_left_alone(self, data):
        before = json.dumps(data)

        assert json.dumps(_mcp_pagination(self.tool, data)) == before
