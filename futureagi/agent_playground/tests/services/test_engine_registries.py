"""The engine's runner and sink registries keep their real entries.

Both registries are module globals filled when the engine package is imported.
A test fixture that empties one for its own mocks has to put it back, or every
test that runs later in the session loses the real runners and sinks. These
tests fail when some earlier test left a registry empty.
"""

import pytest

from agent_playground.services.engine.node_runner import get_runner
from agent_playground.services.engine.output_sink import get_sink
from agent_playground.services.engine.output_sinks.cell_sink import CellOutputSink
from agent_playground.services.engine.runners.http_request import HttpRequestRunner
from agent_playground.services.engine.runners.llm_prompt import LLMPromptRunner


@pytest.mark.unit
class TestRealEntriesAreRegistered:
    @pytest.mark.parametrize(
        ("template_name", "runner_class"),
        [("llm_prompt", LLMPromptRunner), ("http_request", HttpRequestRunner)],
    )
    def test_runner(self, template_name, runner_class):
        assert type(get_runner(template_name)) is runner_class

    def test_cell_sink(self):
        assert type(get_sink("cell")) is CellOutputSink
