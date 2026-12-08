import pytest

from simulate.tests.test_agent_overview_api import _agent, _environment
from simulate.tests.test_harness_environment_list_filters import _get, _ids


@pytest.mark.django_db
def test_environment_id_search_returns_only_the_exact_destination(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "Synthetic agent")
    older = _environment(agent, 1)
    _environment(agent, 2)

    assert _ids(_get(auth_client, workspace, search=str(older.id))) == {str(older.id)}
