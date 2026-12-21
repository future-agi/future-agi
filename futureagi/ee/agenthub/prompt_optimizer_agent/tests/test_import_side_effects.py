"""Importing the prompt optimizer builds no LLM client.

A client built at import time ran while Django loaded the URL conf. With a
licence key configured, every process start, `manage.py migrate` included,
then asked the licence server for a service token and wrote the deployment
telemetry row, so a migrate on a restored database wrote a row that a
migrate from zero never writes.
"""

import importlib
from unittest.mock import patch

from ee.agenthub.prompt_optimizer_agent import agent_task_v2


def test_import_builds_no_llm_client():
    try:
        with patch("agentic_eval.core.llm.llm.LLM") as llm:
            importlib.reload(agent_task_v2)
        llm.assert_not_called()
    finally:
        # The reload above bound the module's LLM name to the mock.
        importlib.reload(agent_task_v2)
    assert agent_task_v2.LLM is not llm
