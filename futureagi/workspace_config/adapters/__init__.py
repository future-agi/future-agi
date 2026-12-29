"""Registry of supported workspace setting adapters."""

from __future__ import annotations

from workspace_config.adapters.base import SettingAdapter
from workspace_config.adapters.prompts import PromptsAdapter
from workspace_config.types import SettingKind

ADAPTERS: dict[str, SettingAdapter] = {
    SettingKind.PROMPTS: PromptsAdapter(),
}


def get_adapter(kind: str) -> SettingAdapter:
    return ADAPTERS[kind]
