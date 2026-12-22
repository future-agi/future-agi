"""A dataset row's prompt runs for the organization's id, not the object."""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from accounts.models.organization import Organization
from model_hub.views import run_prompt


@pytest.mark.parametrize("on_request", [True, False])
def test_a_row_runs_for_the_organizations_id(on_request):
    organization: Organization = Organization(name="Synthetic row org")
    request: SimpleNamespace = (
        SimpleNamespace(
            organization=organization,
            user=SimpleNamespace(organization=SimpleNamespace(id=uuid.uuid4())),
        )
        if on_request
        else SimpleNamespace(user=SimpleNamespace(organization=organization))
    )
    prompt: MagicMock = MagicMock()
    prompt.return_value.litellm_response.return_value = (
        "synthetic reply",
        {"data": {"response": "synthetic reply"}},
    )

    with (
        patch.object(run_prompt, "RunPrompt", prompt),
        patch.object(run_prompt, "populate_placeholders", return_value=[]),
        patch.object(run_prompt, "remove_empty_text_from_messages", return_value=[]),
        patch.object(run_prompt, "Cell") as cell,
    ):
        run_prompt.LitellmAPIView().process_row(
            SimpleNamespace(id=uuid.uuid4()),
            {"model": "synthetic-model", "messages": []},
            SimpleNamespace(id=uuid.uuid4(), workspace=None),
            SimpleNamespace(id=uuid.uuid4()),
            request,
        )

    defaults: dict = cell.objects.update_or_create.call_args.kwargs["defaults"]
    if on_request:
        assert prompt.call_args.kwargs["organization_id"] == organization.id
        assert defaults["value"] == "synthetic reply"
    else:
        prompt.assert_not_called()
        assert defaults["status"] == run_prompt.CellStatus.ERROR.value
