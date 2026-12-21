"""The engine's runner and sink registries keep their real entries.

Both registries are module globals filled when the engine package is imported.
A test fixture that empties one for its own mocks has to put it back, or every
test that runs later in the session loses the real runners and sinks. These
tests fail when some earlier test left a registry empty.
"""

import pytest

from agent_playground.services.engine.node_runner import has_runner
from agent_playground.services.engine.output_sink import list_sinks


@pytest.mark.unit
class TestRealEntriesAreRegistered:
    @pytest.mark.parametrize("template_name", ["llm_prompt", "http_request"])
    def test_runner(self, template_name):
        assert has_runner(template_name)

    def test_cell_sink(self):
        assert "cell" in list_sinks()
