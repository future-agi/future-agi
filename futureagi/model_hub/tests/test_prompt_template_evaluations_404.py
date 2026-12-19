from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from django.http import Http404

from model_hub.views.prompt_template import PromptTemplateViewSet


def test_retrieve_evaluations_propagates_http404_instead_of_500():
    view = PromptTemplateViewSet()
    view.get_object = MagicMock(side_effect=Http404("Not found"))
    request = SimpleNamespace(query_params={})

    with pytest.raises(Http404):
        view.retrieve_evaluations(request, pk="00000000-0000-0000-0000-000000000001")
