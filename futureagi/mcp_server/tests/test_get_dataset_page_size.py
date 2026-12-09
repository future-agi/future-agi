"""Verify MCP get_dataset accepts page_size up to the server's 500 ceiling."""

from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from jsonschema import Draft7Validator, ValidationError

from mcp_server.generated_registry import GeneratedToolRegistry
from mcp_server.tool_generation import generate_tool_manifest

REPO_ROOT = Path(__file__).resolve().parents[3]
CONTRACT_PATH = REPO_ROOT / "api_contracts/openapi/swagger.json"
CATALOG_PATH = Path(__file__).resolve().parents[1] / "catalog/tools.yaml"


def test_tools_yaml_declares_get_dataset_page_size_maximum_500():
    catalog = yaml.safe_load(CATALOG_PATH.read_text(encoding="utf-8"))
    by_name = {entry["name"]: entry for entry in catalog["tools"]}

    assert by_name["get_dataset"]["pagination"]["page_size"]["maximum"] == 500
    assert by_name["list_datasets"]["pagination"]["page_size"]["maximum"] == 100


def test_generated_manifest_declares_get_dataset_page_size_maximum_500():
    manifest = generate_tool_manifest(CONTRACT_PATH, CATALOG_PATH)
    generated_by_name = {tool["name"]: tool for tool in manifest["tools"]}
    registry = GeneratedToolRegistry.from_manifest()
    tool = registry.get("get_dataset")

    assert tool is not None
    assert tool.input_schema["properties"]["page_size"]["maximum"] == 500
    assert (
        generated_by_name["get_dataset"]["inputSchema"]["properties"]["page_size"][
            "maximum"
        ]
        == 500
    )
    assert tool.input_schema == generated_by_name["get_dataset"]["inputSchema"]
    assert tool.to_mcp_tool().inputSchema["properties"]["page_size"]["maximum"] == 500


def test_get_dataset_validator_accepts_page_size_500_and_rejects_oversized():
    registry = GeneratedToolRegistry.from_manifest()
    tool = registry.get("get_dataset")
    dataset_id = str(uuid4())

    tool.validator.validate({"dataset_id": dataset_id, "page_size": 500})
    assert Draft7Validator(tool.input_schema).is_valid(
        {"dataset_id": dataset_id, "page_size": 500}
    )

    for invalid in (501, 0, -1, None, True, "500"):
        with pytest.raises(ValidationError):
            tool.validator.validate({"dataset_id": dataset_id, "page_size": invalid})
