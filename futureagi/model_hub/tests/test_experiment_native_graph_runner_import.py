"""experiment_native_graph validates with the deterministic_text runner module.

The service imports validate_config from the runner module and keeps a copy of
the same schema for when that import fails. A missing module therefore does not
stop the import of the service; it only makes the service use the copy. This test
pins that the module is found.
"""

import pytest

from model_hub.services import experiment_native_graph

RUNNER_MODULE = "agent_playground.services.engine.runners.deterministic_text"


def test_service_uses_the_runner_modules_validate_config():
    assert experiment_native_graph.validate_config.__module__ == RUNNER_MODULE


def test_validate_config_accepts_a_valid_config():
    experiment_native_graph.validate_config(
        {"input_key": "text", "transform": "upper", "prefix": "a", "suffix": "b"}
    )


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"input_key": ""},
        {"input_key": "text", "transform": "title"},
        {"input_key": "text", "unknown": 1},
    ],
)
def test_validate_config_refuses_an_invalid_config(config):
    with pytest.raises(ValueError, match="Invalid deterministic_text config"):
        experiment_native_graph.validate_config(config)
