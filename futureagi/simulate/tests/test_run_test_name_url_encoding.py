"""Run test names containing URL-special characters resolve by name."""

import pytest
from django.urls import resolve
from rest_framework import status

from simulate.tests.test_chat_simulation_functional import _seed_chat_stack

URL = "/simulate/run-tests/get-id-by-name/{name}/"


def test_route_name_is_unchanged_and_accepts_slash():
    match = resolve("/simulate/run-tests/get-id-by-name/a/b/")

    assert match.url_name == "run-test-get-id-by-name"
    assert match.kwargs == {"run_test_name": "a/b"}


@pytest.mark.integration
@pytest.mark.api
class TestRunTestNameUrlEncoding:
    def test_name_with_slash_query_and_hash_resolves(
        self, auth_client, organization, workspace
    ):
        run_test = _seed_chat_stack(organization, workspace, run_test_name="a/b?c#d")[
            "run_test"
        ]

        response = auth_client.get(URL.format(name="a%2Fb%3Fc%23d"))

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["run_test_id"] == str(run_test.id)
        assert result["run_test_name"] == "a/b?c#d"

    def test_name_with_percent_sequence_resolves(
        self, auth_client, organization, workspace
    ):
        run_test = _seed_chat_stack(organization, workspace, run_test_name="a/100%41")[
            "run_test"
        ]

        # A literal "%41" is sent as "%2541"; the slash keeps the path
        # converter in play (the default str converter would 404).
        response = auth_client.get(URL.format(name="a%2F100%2541"))

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["run_test_id"] == str(run_test.id)
        assert result["run_test_name"] == "a/100%41"
