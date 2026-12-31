import pytest
from rest_framework import status

from simulate.models import Scenarios

SCENARIOS_URL = "/simulate/prompt-simulations/scenarios/"


@pytest.fixture
def scenarios(db, organization, workspace):
    """Twenty-one scenarios, one more than the default page holds, oldest first."""
    return [
        Scenarios.objects.create(
            name=f"Paging Scenario {number}",
            source="Paging source",
            organization=organization,
            workspace=workspace,
        )
        for number in range(21)
    ]


def _ids(result):
    return [row["id"] for row in result["results"]]


@pytest.mark.integration
@pytest.mark.api
class TestPromptSimulationScenariosPaging:
    @pytest.mark.parametrize("name", ["limit", "page"])
    @pytest.mark.parametrize("value", ["abc", "", "1.5", "0", "-1"])
    def test_invalid_value_returns_400_with_reason(self, auth_client, name, value):
        response = auth_client.get(SCENARIOS_URL, {name: value})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["status"] is False
        reason = f"{name} must be an integer greater than or equal to 1."
        assert body["message"] == reason

    def test_defaults_return_first_twenty(self, auth_client, scenarios):
        response = auth_client.get(SCENARIOS_URL)

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert (result["count"], result["page"], result["limit"]) == (21, 1, 20)
        assert _ids(result) == [str(s.id) for s in reversed(scenarios[1:])]

    @pytest.mark.parametrize(("page", "position"), [(1, -1), (2, -2)])
    def test_valid_page_and_limit_are_applied(
        self, auth_client, scenarios, page, position
    ):
        response = auth_client.get(SCENARIOS_URL, {"page": page, "limit": 1})

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert (result["count"], result["page"], result["limit"]) == (21, page, 1)
        assert _ids(result) == [str(scenarios[position].id)]

    def test_large_limit_is_not_capped(self, auth_client, scenarios):
        response = auth_client.get(SCENARIOS_URL, {"limit": 1000})

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["limit"] == 1000
        assert len(result["results"]) == 21
