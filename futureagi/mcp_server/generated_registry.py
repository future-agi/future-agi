"""Runtime registry for OpenAPI-generated MCP tools."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from functools import cached_property, lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft7Validator
from mcp.types import Tool, ToolAnnotations

from mcp_server.input_schemas import for_the_default_list
from mcp_server.request_headers import validate_header_mapping

TIERS = ("core", "search", "hidden")
DEFAULT_MANIFEST_PATH = Path(__file__).with_name("catalog") / "tools.generated.json"


class GeneratedToolRegistryError(ValueError):
    """Raised when the generated tool manifest is invalid."""


def _route_shapes(resolver: Any, prefix: str = "") -> Iterator[str]:
    from django.urls import URLResolver
    from django.utils.regex_helper import normalize

    for entry in resolver.url_patterns:
        pattern = entry.pattern.regex.pattern
        for template, _ in normalize(pattern):
            route = prefix + re.sub(r"%\(\w+\)s", "{}", template)
            if isinstance(entry, URLResolver):
                yield from _route_shapes(entry, route)
            else:
                yield route
                if pattern.endswith("/?$") and not route.endswith("/"):
                    yield route + "/"


@lru_cache(maxsize=8)
def _mounted_routes(resolver: Any) -> frozenset[str]:
    return frozenset(_route_shapes(resolver))


@dataclass(frozen=True)
class GeneratedTool:
    name: str
    description: str
    group: str
    input_schema: dict[str, Any]
    annotations: dict[str, Any]
    request: dict[str, Any]
    response: dict[str, Any]
    source: dict[str, Any]
    entitlement: str | None = None
    requires_api_key: bool = False
    # Server settings without which the tool's REST view answers 404.
    requires_settings: tuple[str, ...] = ()
    title: str | None = None
    # "core" is listed by default, "search" is found through search_tools,
    # "hidden" is offered nowhere but still answers a client that calls it.
    tier: str = "search"
    # Place in the default list; tools outside it follow in catalog order.
    rank: int = 1000
    keywords: tuple[str, ...] = ()
    # Inputs of a core tool that the default list leaves to search_tools.
    short: tuple[str, ...] = ()

    @cached_property
    def validator(self) -> Draft7Validator:
        return Draft7Validator(self.input_schema)

    def is_switched_on(self) -> bool:
        """Whether every server setting the tool's view needs is on, read on each call."""
        from django.conf import settings

        return all(getattr(settings, name, False) for name in self.requires_settings)

    def is_available(self) -> bool:
        """Only expose operations mounted in this deployment's URL configuration."""
        from django.urls import get_resolver, get_urlconf

        route = re.sub(r"{[^}]+}", "{}", self.request["path"]).removeprefix("/")
        return route in _mounted_routes(get_resolver(get_urlconf()))

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> GeneratedTool:
        required = {
            "name",
            "description",
            "group",
            "inputSchema",
            "annotations",
            "request",
            "response",
            "source",
        }
        missing = sorted(required - value.keys())
        if missing:
            raise GeneratedToolRegistryError(
                f"Generated tool is missing fields: {', '.join(missing)}"
            )
        try:
            headers = validate_header_mapping(
                value["request"]["parameters"].get("header", [])
            )
            if any(
                name not in value["inputSchema"].get("properties", {})
                for name in headers
            ):
                raise ValueError("Every mapped header must be an explicit input.")
        except (ValueError, KeyError, TypeError) as exc:
            raise GeneratedToolRegistryError("Invalid request header mapping.") from exc
        requires_api_key = value.get("requires_api_key", False)
        if not isinstance(requires_api_key, bool):
            raise GeneratedToolRegistryError("Invalid requires_api_key flag.")
        entitlement = value.get("entitlement")
        if entitlement is not None:
            from tfc.ee_gating import EE_FEATURES_OSS

            # check_ee_feature lets any name outside the gated features through,
            # so an unknown name would leave the tool ungated.
            if not isinstance(entitlement, str) or entitlement not in EE_FEATURES_OSS:
                raise GeneratedToolRegistryError("Unknown tool entitlement.")
        requires_settings = value.get("requires_settings", [])
        if requires_settings:
            from django.conf import settings

            # A misspelled name would read as off and hide the tool for good.
            if not isinstance(requires_settings, list) or not all(
                isinstance(name, str) and hasattr(settings, name)
                for name in requires_settings
            ):
                raise GeneratedToolRegistryError("Unknown required setting.")
        tier = value.get("tier", "search")
        if tier not in TIERS:
            raise GeneratedToolRegistryError("Unknown tool tier.")
        return cls(
            name=value["name"],
            description=value["description"],
            group=value["group"],
            input_schema=value["inputSchema"],
            annotations=value["annotations"],
            request=value["request"],
            response=value["response"],
            source=value["source"],
            entitlement=entitlement,
            requires_api_key=requires_api_key,
            requires_settings=tuple(requires_settings),
            title=value.get("title"),
            tier=tier,
            rank=value.get("rank", 1000),
            keywords=tuple(value.get("keywords", ())),
            short=tuple(value.get("short", ())),
        )

    def to_mcp_tool(self, *, short: bool = False) -> Tool:
        """``short`` only names the inputs that few calls need."""
        description, input_schema = self.description, self.input_schema
        if short:
            input_schema = for_the_default_list(input_schema, self.short)
            if self.short:
                names = ", ".join(self.short)
                description += f" More inputs (see search_tools): {names}."
        return Tool(
            name=self.name,
            title=self.title,
            description=description,
            inputSchema=input_schema,
            annotations=ToolAnnotations.model_validate(self.annotations),
        )

    def to_search_entry(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "group": self.group,
            "description": self.description,
            "keywords": self.keywords,
            "inputSchema": self.input_schema,
            "annotations": self.annotations,
        }

    def to_discovery_dict(self) -> dict[str, Any]:
        required = set(self.input_schema.get("required") or [])
        return {
            "name": self.name,
            "description": self.description,
            "category": self.group,
            "input_schema": self.input_schema,
            "parameters": [
                {
                    "name": name,
                    "type": schema.get("type", "object"),
                    "description": schema.get("description", ""),
                    "required": name in required,
                }
                for name, schema in self.input_schema.get("properties", {}).items()
            ],
        }


class GeneratedToolRegistry:
    def __init__(self, tools: Iterable[GeneratedTool]):
        self._tools: dict[str, GeneratedTool] = {}
        for tool in tools:
            if tool.name in self._tools:
                raise GeneratedToolRegistryError(
                    f"Duplicate generated MCP tool: {tool.name}"
                )
            self._tools[tool.name] = tool

    @classmethod
    def from_manifest(cls, path: Path = DEFAULT_MANIFEST_PATH) -> GeneratedToolRegistry:
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise GeneratedToolRegistryError(
                f"Unable to load generated MCP manifest: {path}"
            ) from exc
        raw_tools = manifest.get("tools")
        if not isinstance(raw_tools, list):
            raise GeneratedToolRegistryError("Generated manifest must contain tools")
        declared_count = manifest.get("tool_count")
        if declared_count != len(raw_tools):
            raise GeneratedToolRegistryError(
                f"Manifest declares {declared_count} tools but contains {len(raw_tools)}"
            )
        return cls(GeneratedTool.from_dict(value) for value in raw_tools)

    def get(self, name: str) -> GeneratedTool | None:
        return self._tools.get(name)

    def list_all(self) -> list[GeneratedTool]:
        return list(self._tools.values())

    def list_by_groups(self, groups: Iterable[str]) -> list[GeneratedTool]:
        enabled = set(groups)
        return [tool for tool in self._tools.values() if tool.group in enabled]

    def count(self) -> int:
        return len(self._tools)


registry = GeneratedToolRegistry.from_manifest()
