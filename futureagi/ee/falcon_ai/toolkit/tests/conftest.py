from types import SimpleNamespace

import pytest

from ai_tools.base import ToolContext


def switch_on_every_tool(settings):
    """A tool whose view needs a server setting is not offered while that is off."""
    from mcp_server.generated_registry import registry

    for tool in registry.list_all():
        for name in tool.requires_settings:
            setattr(settings, name, True)


@pytest.fixture
def context():
    return ToolContext.unauthenticated()


@pytest.fixture(scope="session")
def catalogue():
    """Every tool of a hosted install, with the real schemas."""
    from ai_tools import generated
    from ai_tools.registry import ToolRegistry, registry

    target = ToolRegistry()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(generated, "_route_is_mounted", lambda path: True)
        generated.register_generated_tools(target=target)
    known = {tool.name for tool in target.list_all()}
    return [
        *(tool for tool in registry.list_all() if tool.name not in known),
        *target.list_all(),
    ]


@pytest.fixture
def make_toolkit(catalogue, monkeypatch, settings):
    """``chat_toolkit`` for an organization whose plan has every feature, on a server
    with every setting that a tool needs."""
    from ee.falcon_ai import modes
    from ee.falcon_ai.toolkit import chat_toolkit

    monkeypatch.setattr(modes, "check_ee_feature", lambda *args, **kwargs: None)
    switch_on_every_tool(settings)

    def make(**kwargs):
        arguments = {
            "tool_context": SimpleNamespace(organization=SimpleNamespace(id="org")),
            "catalogue_tools": catalogue,
            "page_tools": [],
            "mcp_tools": [],
            "recent_names": [],
        }
        return chat_toolkit(**{**arguments, **kwargs})

    return make


@pytest.fixture
def connector_tool():
    """A tool of a connected app, as the chat loads it."""
    from ee.falcon_ai.mcp_tools import MCPToolWrapper

    def make(name="create_issue", description="Creates an issue", app="Linear", **more):
        schema = {
            "name": name,
            "description": description,
            "inputSchema": {
                "type": "object",
                "properties": {"title": {"type": "string", "description": description}},
                "required": ["title"],
            },
            **more,
        }
        return MCPToolWrapper(SimpleNamespace(name=app, pk="c1", id="c1"), schema)

    return make
