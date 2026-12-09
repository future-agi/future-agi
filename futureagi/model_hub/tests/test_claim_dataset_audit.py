"""Launch audit proof gaps: workspace lookup and cross-tenant cursor binding."""

# Imported pytest fixtures are injected by name.
# ruff: noqa: F811

import pytest

from accounts.models.workspace import Workspace
from model_hub.tests.test_dataset_audit import (
    query,
    read,
    tenants,  # noqa: F401
    version,
)


@pytest.mark.parametrize("key", ["a", "b"])
def test_audit_workspace_lookup_never_lists_another_organization(tenants, key):
    a, b, clients = tenants
    own, other = (a, b) if key == "a" else (b, a)
    # useWorkspaceFromList uses this paginated endpoint, not /accounts/workspaces/.
    response = clients[key].get("/accounts/workspace/list/", {"page": 1, "limit": 100})
    assert response.status_code == 200, response.content
    body = response.json()
    expected = {
        str(pk)
        for pk in Workspace.no_workspace_objects.filter(
            organization=own["org"], is_active=True
        ).values_list("pk", flat=True)
    }
    assert str(own["workspace"].pk) in expected
    assert {row["id"] for row in body["results"]} == expected
    assert body["count"] == len(expected)
    assert body["next"] is None
    assert str(other["workspace"].pk) not in expected
    assert all(row["user_ws_level"] == 8 for row in body["results"])

    foreign_search = clients[key].get(
        "/accounts/workspace/list/",
        {"search": other["workspace"].name, "page": 1, "limit": 100},
    )
    assert foreign_search.status_code == 200, foreign_search.content
    assert foreign_search.json()["results"] == []
    assert foreign_search.json()["count"] == 0


def test_audit_cursor_from_another_tenant_is_rejected_on_own_valid_scope(tenants):
    a, b, clients = tenants
    version(a, "First tenant A snapshot")
    version(a, "Second tenant A snapshot")
    version(b, "Tenant B snapshot")
    first = read(clients["a"], query(a, page_size=1))
    assert first["total"] == 2
    assert first["next_cursor"]
    before_b = read(clients["b"], query(b))
    assert before_b["total"] == 1

    response = clients["b"].get(
        "/model-hub/audit/", query(b, cursor=first["next_cursor"], page_size=1)
    )
    assert response.status_code == 400, response.content
    assert response.json()["details"]["cursor"] == [
        "This audit cursor is invalid or expired."
    ]
    assert "First tenant A snapshot" not in str(response.json())
    assert "Second tenant A snapshot" not in str(response.json())
    assert read(clients["b"], query(b)) == before_b
    assert read(clients["a"], query(a))["total"] == 2
