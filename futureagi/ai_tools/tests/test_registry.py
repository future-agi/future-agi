import ast
import re
from pathlib import Path

import pytest

from ai_tools.base import BaseTool, EmptyInput, ToolResult
from ai_tools.registry import registry


class DummyTool(BaseTool):
    name = "dummy_tool"
    description = "A dummy tool for testing"
    category = "test"
    input_model = EmptyInput

    def execute(self, params, context):
        return ToolResult(content="dummy result")


class AnotherDummyTool(BaseTool):
    name = "another_dummy"
    description = "Another dummy tool"
    category = "test"
    input_model = EmptyInput

    def execute(self, params, context):
        return ToolResult(content="another result")


class DifferentCategoryTool(BaseTool):
    name = "different_cat"
    description = "Tool in different category"
    category = "other"
    input_model = EmptyInput

    def execute(self, params, context):
        return ToolResult(content="different category")


class ConflictingDummyTool(BaseTool):
    name = "dummy_tool"
    description = "Different implementation with colliding name"
    category = "test"
    input_model = EmptyInput

    def execute(self, params, context):
        return ToolResult(content="conflict")


class TestToolRegistry:
    def test_register_and_get(self, fresh_registry):
        tool = DummyTool()
        fresh_registry.register(tool)
        assert fresh_registry.get("dummy_tool") is tool

    def test_get_nonexistent(self, fresh_registry):
        assert fresh_registry.get("nonexistent") is None

    def test_register_duplicate_same_class_is_idempotent(self, fresh_registry):
        fresh_registry.register(DummyTool())
        fresh_registry.register(DummyTool())
        assert fresh_registry.count() == 1

    def test_register_name_collision_raises(self, fresh_registry):
        fresh_registry.register(DummyTool())
        with pytest.raises(ValueError, match="already registered"):
            fresh_registry.register(ConflictingDummyTool())

    def test_list_all(self, fresh_registry):
        fresh_registry.register(DummyTool())
        fresh_registry.register(AnotherDummyTool())
        tools = fresh_registry.list_all()
        assert len(tools) == 2
        names = {t.name for t in tools}
        assert names == {"dummy_tool", "another_dummy"}

    def test_list_by_category(self, fresh_registry):
        fresh_registry.register(DummyTool())
        fresh_registry.register(AnotherDummyTool())
        fresh_registry.register(DifferentCategoryTool())

        test_tools = fresh_registry.list_by_category("test")
        assert len(test_tools) == 2

        other_tools = fresh_registry.list_by_category("other")
        assert len(other_tools) == 1
        assert other_tools[0].name == "different_cat"

    def test_list_by_category_empty(self, fresh_registry):
        assert fresh_registry.list_by_category("nonexistent") == []

    def test_categories(self, fresh_registry):
        fresh_registry.register(DummyTool())
        fresh_registry.register(DifferentCategoryTool())
        cats = fresh_registry.categories()
        assert set(cats) == {"test", "other"}

    def test_count(self, fresh_registry):
        assert fresh_registry.count() == 0
        fresh_registry.register(DummyTool())
        assert fresh_registry.count() == 1

    def test_clear(self, fresh_registry):
        fresh_registry.register(DummyTool())
        assert fresh_registry.count() == 1
        fresh_registry.clear()
        assert fresh_registry.count() == 0
        assert fresh_registry.categories() == []

    def test_global_registry_has_tools(self):
        """Native tools register via @register_tool; the API catalog via ai_tools.generated."""
        from ai_tools.generated import GeneratedAPITool

        assert registry.count() >= 10
        # Native tools with no API equivalent
        assert registry.get("search") is not None
        assert registry.get("read_schema") is not None
        assert registry.get("list_users") is not None
        # Catalog tools shared with the MCP server
        for name in ("whoami", "list_workspaces", "list_datasets", "search_traces"):
            assert isinstance(registry.get(name), GeneratedAPITool), name

    def test_global_registry_categories(self):
        cats = registry.categories()
        assert "context" in cats
        assert "evaluations" in cats
        assert "datasets" in cats
        assert "tracing" in cats
        assert "dashboards" in cats
        assert "users" in cats
        # Catalog groups are mapped onto Falcon's category vocabulary
        assert "observability" not in cats


class TestBaseTool:
    def test_tool_to_dict(self):
        tool = DummyTool()
        d = tool.to_dict()
        assert d["name"] == "dummy_tool"
        assert d["description"] == "A dummy tool for testing"
        assert d["category"] == "test"
        assert (
            "properties" in d["input_schema"]
            or d["input_schema"].get("type") == "object"
        )

    def test_input_schema(self):
        tool = DummyTool()
        schema = tool.input_schema
        assert isinstance(schema, dict)

    def test_run_catches_exceptions(self, tool_context):
        class FailingTool(BaseTool):
            name = "failing"
            description = "Fails"
            category = "test"
            input_model = EmptyInput

            def execute(self, params, context):
                raise RuntimeError("intentional error")

        tool = FailingTool()
        result = tool.run({}, tool_context)
        assert result.is_error
        assert result.error_code == "INTERNAL_ERROR"
        assert "INTERNAL_ERROR" in result.content
        assert "intentional error" not in result.content

    def test_run_validates_input(self, tool_context):
        from pydantic import BaseModel, Field

        class StrictInput(BaseModel):
            required_field: str = Field(description="Required")

        class StrictTool(BaseTool):
            name = "strict"
            description = "Strict"
            category = "test"
            input_model = StrictInput

            def execute(self, params, context):
                return ToolResult(content="ok")

        tool = StrictTool()
        # Missing required field
        result = tool.run({}, tool_context)
        assert result.is_error
        assert "Invalid parameters" in result.content


class TestToolResult:
    def test_error_factory(self):
        result = ToolResult.error("something went wrong")
        assert result.is_error
        assert "something went wrong" in result.content

    def test_not_found_factory(self):
        result = ToolResult.not_found("Dataset", "abc-123")
        assert result.is_error
        assert "Dataset" in result.content
        assert "abc-123" in result.content


class TestNoToolIssuesApiKeys:
    """No assistant or MCP tool can mint, rotate or reveal an API key.

    Org API keys are created only on the Keys page and its authenticated API,
    where the user sees the new key once. A tool call would let the model, or a
    prompt injected into it, create a credential for the organization.
    """

    ISSUING_VERBS = {
        "add",
        "create",
        "generate",
        "issue",
        "mint",
        "regenerate",
        "reset",
        "reveal",
        "rotate",
    }
    KEY_WORDS = re.compile(r"api_?key|secret|credential")
    KEY_ROUTES = re.compile(r"^/(accounts/keys?/|agentcc/api-keys/)")

    def test_no_registered_tool_issues_a_key(self):
        assert registry.get("create_api_key") is None
        issuing = [
            tool.name
            for tool in registry.list_all()
            if tool.name.split("_", 1)[0] in self.ISSUING_VERBS
            and self.KEY_WORDS.search(tool.name)
        ]
        assert issuing == []

    def test_no_catalog_tool_calls_a_key_endpoint(self):
        from ai_tools.generated import GeneratedAPITool

        catalog = [t for t in registry.list_all() if isinstance(t, GeneratedAPITool)]
        assert catalog, "the generated catalog did not load"
        on_key_routes = [
            (tool.name, tool.generated.request["path"])
            for tool in catalog
            if self.KEY_ROUTES.match(tool.generated.request["path"])
        ]
        assert on_key_routes == []

    def test_no_native_tool_creates_a_key_or_reads_its_secret(self):
        """Only revoke_api_key may read a secret, to publish the revocation."""
        import ai_tools.tools

        tools_dir = Path(ai_tools.tools.__file__).parent
        backend = tools_dir.parents[1]
        roots = [tools_dir, backend / "ee" / "falcon_ai" / "tools"]
        sources = [p for root in roots if root.is_dir() for p in root.rglob("*.py")]
        found = []
        for path in sorted(sources):
            relative = path.relative_to(backend).as_posix()
            for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
                if isinstance(node, ast.Call):
                    func = node.func
                    if isinstance(func, ast.Name) and func.id == "OrgApiKey":
                        found.append((relative, "OrgApiKey()"))
                    elif (
                        isinstance(func, ast.Attribute)
                        and func.attr
                        in {
                            "create",
                            "bulk_create",
                            "get_or_create",
                            "update_or_create",
                        }
                        and "OrgApiKey" in ast.unparse(func.value)
                    ):
                        found.append((relative, f"OrgApiKey.{func.attr}()"))
                elif isinstance(node, ast.Attribute) and node.attr in {
                    "generate_api_key",
                    "generate_secret_key",
                }:
                    found.append((relative, node.attr))
                elif (
                    isinstance(node, ast.Attribute)
                    and node.attr == "secret_key"
                    and relative != "ai_tools/tools/users/revoke_api_key.py"
                ):
                    found.append((relative, "secret_key"))
        assert found == []
