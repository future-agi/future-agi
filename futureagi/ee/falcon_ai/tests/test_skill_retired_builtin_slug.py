import pytest

from ee.falcon_ai.models import Skill
from tfc.middleware.workspace_context import restored_workspace_context

URL = "/falcon-ai/skills/"


def _global_builtin(slug, name, *, is_active):
    # The fixtures leave an organization and workspace bound, and the
    # tfc.utils.signals save receivers would stamp them on a new row, turning
    # the global built-in into an organization skill. Build it with no context.
    with restored_workspace_context(workspace=None, organization=None, user=None):
        skill, _ = Skill.no_workspace_objects.update_or_create(
            organization=None,
            slug=slug,
            defaults={
                "name": name,
                "instructions": "Built-in instructions.",
                "is_builtin": True,
                "is_active": is_active,
                "workspace": None,
            },
        )
    skill.refresh_from_db()
    assert skill.organization_id is None
    assert skill.workspace_id is None
    return skill


def _payload(name):
    return {
        "name": name,
        "instructions": "Custom instructions.",
        "trigger_phrases": ["custom"],
    }


@pytest.mark.django_db
class TestRetiredBuiltinSlug:
    def test_retired_builtin_does_not_reserve_slug(self, auth_client):
        retired = _global_builtin("localize-errors", "Localize Errors", is_active=False)

        created = auth_client.post(URL, _payload("Localize Errors"), format="json")

        assert created.status_code == 201
        assert created.data["result"]["slug"] == "localize-errors"
        listed = auth_client.get(URL)
        assert listed.status_code == 200
        rows = [r for r in listed.data["results"] if r["slug"] == "localize-errors"]
        assert len(rows) == 1
        assert rows[0]["id"] == created.data["result"]["id"]
        assert rows[0]["id"] != str(retired.id)
        retired.refresh_from_db()
        assert retired.is_active is False

    def test_active_builtin_still_reserves_slug(self, auth_client):
        _global_builtin("debug-traces", "Debug Traces", is_active=True)

        resp = auth_client.post(URL, _payload("Debug Traces"), format="json")

        assert resp.status_code == 409

    def test_inactive_custom_skill_still_reserves_slug(self, auth_client):
        created = auth_client.post(URL, _payload("Retired Custom"), format="json")
        assert created.status_code == 201
        Skill.no_workspace_objects.filter(id=created.data["result"]["id"]).update(
            is_active=False
        )

        resp = auth_client.post(URL, _payload("Retired Custom"), format="json")

        assert resp.status_code == 409
