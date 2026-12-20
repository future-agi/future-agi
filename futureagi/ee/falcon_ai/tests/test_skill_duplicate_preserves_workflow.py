import pytest

from ee.falcon_ai.builtin_skills_loader import sync_builtin_skills
from ee.falcon_ai.models import Skill
from ee.falcon_ai.prompt_builder import PromptBuilder
from tfc.middleware.workspace_context import restored_workspace_context

SKILLS_URL = "/falcon-ai/skills/"


@pytest.mark.django_db
class TestDuplicateBuiltinSkillPreservesWorkflow:
    def test_duplicate_builtin_skill_retains_tools_and_example_workflow(
        self, auth_client, user
    ):
        with restored_workspace_context(workspace=None, organization=None, user=None):
            sync_builtin_skills()
        builtin = Skill.no_workspace_objects.get(
            organization__isnull=True, is_builtin=True, slug="build-dataset"
        )

        orig_resp = auth_client.get(f"{SKILLS_URL}{builtin.id}/")
        assert orig_resp.status_code == 200
        orig = orig_resp.data["result"]
        assert len(orig["tool_names"]) == 7
        assert len(orig["example_trajectories"]) >= 1

        payload = {
            "name": f"{orig['name']} (copy)",
            "description": orig["description"],
            "icon": orig["icon"],
            "instructions": orig["instructions"],
            "trigger_phrases": orig["trigger_phrases"],
            "tool_names": orig["tool_names"],
            "example_trajectories": orig["example_trajectories"],
        }
        create_resp = auth_client.post(SKILLS_URL, payload, format="json")
        assert create_resp.status_code == 201
        created = create_resp.data["result"]

        copy_resp = auth_client.get(f"{SKILLS_URL}{created['id']}/")
        assert copy_resp.status_code == 200
        copy = copy_resp.data["result"]

        assert copy["id"] != orig["id"]
        assert copy["is_builtin"] is False
        assert copy["tool_names"] == orig["tool_names"]
        assert copy["example_trajectories"] == orig["example_trajectories"]

        builder = PromptBuilder()
        orig_prompt = builder._skill(builtin)
        copy_skill = Skill.objects.get(id=copy["id"])
        copy_prompt = builder._skill(copy_skill, user_id=user.id)
        assert "Example workflow:" in orig_prompt
        assert "Example workflow:" in copy_prompt
        assert (
            copy_prompt.split("Example workflow:", 1)[1]
            == orig_prompt.split("Example workflow:", 1)[1]
        )
