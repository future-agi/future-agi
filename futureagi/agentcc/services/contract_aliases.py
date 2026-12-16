"""Call a generated gateway contract model's input-alias normalizer directly."""

from typing import Any, cast

from pydantic import BaseModel


def normalize_input_aliases(model: type[BaseModel], data: Any) -> Any:
    """``data`` with ``model``'s ``_normalize_input_aliases`` applied, without
    validating it. The generated contracts declare that normalizer as a
    pydantic ``model_validator`` classmethod, which pydantic wraps in a
    descriptor mypy does not see as callable."""
    return cast(Any, model)._normalize_input_aliases(data)
