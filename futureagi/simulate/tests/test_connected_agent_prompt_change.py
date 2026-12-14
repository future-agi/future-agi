import pytest

from simulate.serializers.requests.agent_version import (
    AgentVersionChangeRequestSerializer,
)


@pytest.mark.parametrize("prompt", ["", "   "])
def test_empty_manual_prompt_is_rejected_before_it_can_be_inherited(prompt):
    request = AgentVersionChangeRequestSerializer(
        data={"kind": "manual", "prompt": prompt}
    )
    assert not request.is_valid()
    assert request.errors["prompt"][0].code == "blank"
