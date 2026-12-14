from __future__ import annotations

import io
import json
import sys
import tarfile
from unittest.mock import patch

from simulate.services import prebuild_gate
from simulate.services.hosted_harness_gateway import detect_source_prebuild_gate
from simulate.services.prebuild_gate import (
    _detect_js_ts_agent_fallback,
    evaluate_prebuild_gate,
)


def _tarball(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, content in files.items():
            raw = content.encode("utf-8")
            info = tarfile.TarInfo(f"source/{name}")
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


def test_detect_source_prebuild_gate_bridges_to_alk_runner_python_on_import_error(
    monkeypatch, tmp_path
):
    stub_root = tmp_path / "stub_pkg"
    stub_mod = stub_root / "fi" / "alk" / "harness"
    stub_mod.mkdir(parents=True)
    for pkg_dir in (stub_root / "fi", stub_root / "fi" / "alk", stub_mod):
        (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (stub_mod / "static_analyzer.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "def analyze_target(target_dir, *, repo_root=None, subfolder='', use_llm_fallback=False, llm_model=None):\n"
        "    assert Path.cwd().resolve() != Path(target_dir).resolve()\n"
        "    assert 'FAKE_SECRET_DO_NOT_LEAK' not in os.environ\n"
        "    return {\n"
        "        'agent_found': True,\n"
        "        'entrypoints': ['agent.py'],\n"
        "        'framework': 'langgraph',\n"
        "        'env_vars': {'required': ['OPENAI_API_KEY'], 'optional': [], 'either_or_groups': [], 'all_names': ['OPENAI_API_KEY']},\n"
        "        'run_mode': {'mode': 'cli', 'install_command': 'pip install -r requirements.txt', 'install_family': 'pip', 'start_command': 'python agent.py', 'language': 'python', 'runtime_supported': True},\n"
        "        'confidence': {'overall': 'high'},\n"
        "    }\n",
        encoding="utf-8",
    )

    monkeypatch.setitem(sys.modules, "fi.alk.harness.static_analyzer", None)
    monkeypatch.setenv("ALK_RUNNER_PYTHON", sys.executable)
    monkeypatch.setenv("PYTHONPATH", str(stub_root))
    monkeypatch.setenv("FAKE_SECRET_DO_NOT_LEAK", "top-secret")

    archive = _tarball(
        {
            "requirements.txt": "langgraph\n",
            "agent.py": "import os\nKEY = os.environ['OPENAI_API_KEY']\n",
        }
    )
    gate = detect_source_prebuild_gate(archive)

    assert gate["agent_found"] is True
    assert gate["framework"] == "langgraph"
    assert gate["entrypoints"] == ["agent.py"]
    assert gate["env_vars"]["required"] == ["OPENAI_API_KEY"]
    assert gate["verdict"] == "pass"
    assert gate["should_start_sandbox"] is True


def test_detect_source_prebuild_gate_catches_non_import_error_analyzer_faults(
    monkeypatch,
):
    archive = _tarball({"agent.py": "print('hi')\n"})

    with patch(
        "simulate.services.hosted_harness_gateway.evaluate_prebuild_gate",
        side_effect=RuntimeError("boom"),
    ):
        gate = detect_source_prebuild_gate(archive)

    assert gate["verdict"] == "warn"
    assert gate["should_start_sandbox"] is True
    assert gate["archive_inspected"] is False
    assert gate["warnings"][0]["code"] == "static_analyzer_fault"


def test_evaluate_prebuild_gate_catches_in_process_analyzer_runtime_fault(
    monkeypatch, tmp_path
):
    (tmp_path / "agent.py").write_text("print('hi')\n", encoding="utf-8")

    class _FaultMod:
        @staticmethod
        def analyze_target(*_args, **_kwargs):
            raise ValueError("corrupt ast")

    monkeypatch.setitem(sys.modules, "fi.alk.harness.static_analyzer", _FaultMod())

    gate = evaluate_prebuild_gate(tmp_path)

    assert gate["verdict"] == "warn"
    assert gate["should_start_sandbox"] is True
    assert any(w["code"] == "static_analyzer_fault" for w in gate["warnings"])


def test_picked_entry_prevents_no_agent_block_when_file_exists(monkeypatch, tmp_path):
    (tmp_path / "custom_start.py").write_text(
        "print('custom agent')\n", encoding="utf-8"
    )

    class _NoAgentMod:
        @staticmethod
        def analyze_target(*_args, **_kwargs):
            return {
                "agent_found": False,
                "entrypoints": [],
                "framework": "none",
                "env_vars": {
                    "required": [],
                    "optional": [],
                    "either_or_groups": [],
                    "all_names": [],
                },
                "run_mode": {
                    "mode": "none",
                    "language": "python",
                    "runtime_supported": True,
                },
                "confidence": {"overall": "high"},
            }

    monkeypatch.setitem(sys.modules, "fi.alk.harness.static_analyzer", _NoAgentMod())

    blocked = evaluate_prebuild_gate(tmp_path)
    assert blocked["verdict"] == "block"
    assert blocked["blocks"][0]["code"] == "no_agent"
    assert blocked["picked_entry_exists"] is False

    allowed = evaluate_prebuild_gate(tmp_path, entry="custom_start.py")
    assert allowed["picked_entry_exists"] is True
    assert allowed["agent_found"] is True
    assert allowed["entrypoints"] == ["custom_start.py"]
    assert allowed["verdict"] != "block"
    assert not any(b["code"] == "no_agent" for b in allowed["blocks"])

    missing_entry = evaluate_prebuild_gate(tmp_path, entry="missing.py")
    assert missing_entry["picked_entry_exists"] is False
    assert missing_entry["verdict"] == "block"

    traversal_entry = evaluate_prebuild_gate(tmp_path, entry="../escape.py")
    assert traversal_entry["picked_entry_exists"] is False


def test_picked_entry_supports_repo_relative_path_with_subfolder(monkeypatch):
    archive = _tarball(
        {
            "agents/support/main.py": "print('support')\n",
            "agents/support/requirements.txt": "openai\n",
        }
    )

    class _NoAgentMod:
        @staticmethod
        def analyze_target(*_args, **_kwargs):
            return {
                "agent_found": False,
                "entrypoints": [],
                "framework": "none",
                "env_vars": {
                    "required": [],
                    "optional": [],
                    "either_or_groups": [],
                    "all_names": [],
                },
                "run_mode": {
                    "mode": "none",
                    "language": "python",
                    "runtime_supported": True,
                },
                "confidence": {"overall": "high"},
            }

    monkeypatch.setitem(sys.modules, "fi.alk.harness.static_analyzer", _NoAgentMod())

    gate = detect_source_prebuild_gate(
        archive,
        subfolder="agents/support",
        entry="agents/support/main.py",
    )
    assert gate["picked_entry_exists"] is True
    assert gate["agent_found"] is True
    assert gate["entrypoints"] == ["main.py"]
    assert gate["verdict"] != "block"


def test_js_ts_fallback_detects_nextjs_vercel_ai_and_required_envs_without_tree_sitter(
    monkeypatch, tmp_path
):
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "name": "deep-research-ai-agent",
                "private": True,
                "scripts": {"dev": "next dev", "start": "next start"},
                "dependencies": {
                    "ai": "^6.0.0",
                    "@openrouter/ai-sdk-provider": "^2.8.1",
                    "exa-js": "^2.0.0",
                    "next": "^16.0.0",
                },
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "bun.lock").write_text("", encoding="utf-8")
    (tmp_path / ".env.example").write_text(
        "OPENROUTER_API_KEY='add your openrouter api key here'\n"
        "EXA_SEARCH_API_KEY='add your exa search api key here'\n"
        "LOG_LEVEL=info\n",
        encoding="utf-8",
    )
    api_dir = tmp_path / "src" / "app" / "api" / "deep-research"
    api_dir.mkdir(parents=True)
    (api_dir / "route.ts").write_text(
        'import { createUIMessageStream, createUIMessageStreamResponse } from "ai";\n'
        "export async function POST(req: Request) {\n"
        "  const stream = createUIMessageStream({ execute: async () => {} });\n"
        "  return createUIMessageStreamResponse({ stream });\n"
        "}\n",
        encoding="utf-8",
    )
    (api_dir / "services.ts").write_text(
        "import { createOpenRouter } from '@openrouter/ai-sdk-provider';\n"
        "export const getExa = () => {\n"
        "  const apiKey = process.env.EXA_SEARCH_API_KEY;\n"
        "  if (!apiKey) { throw new Error('missing'); }\n"
        "  return apiKey;\n"
        "};\n"
        "export const openrouter = createOpenRouter({\n"
        '  apiKey: process.env.OPENROUTER_API_KEY || "",\n'
        "});\n"
        'export const optUrl = process.env.OPTIONAL_BASE_URL || "https://example.com";\n'
        "if (process.env.ENABLE_TRACING) { console.log('on'); }\n",
        encoding="utf-8",
    )

    monkeypatch.setitem(sys.modules, "fi.alk.harness.static_analyzer", None)
    monkeypatch.delenv("ALK_RUNNER_PYTHON", raising=False)
    monkeypatch.setattr(prebuild_gate, "_has_tree_sitter", lambda: False)

    gate = evaluate_prebuild_gate(tmp_path)

    assert gate["agent_found"] is True
    assert gate["framework"] == "vercel_ai"
    assert gate["entrypoints"][0] == "src/app/api/deep-research/route.ts"
    assert gate["env_vars"]["required"] == [
        "EXA_SEARCH_API_KEY",
        "OPENROUTER_API_KEY",
    ]
    assert "OPTIONAL_BASE_URL" in gate["env_vars"]["optional"]
    assert "ENABLE_TRACING" in gate["env_vars"]["optional"]
    assert gate["run_mode"] == "http"
    assert gate["install_command"] == "bun install"
    assert gate["start_command"] == "bun run start"
    assert gate["verdict"] == "pass"


def test_js_ts_fallback_covers_langgraph_mastra_openai_and_anthropic_and_skips_sdks(
    tmp_path,
):
    cases = [
        (
            "lg",
            "langgraph",
            'import { StateGraph } from "@langchain/langgraph";\n'
            "const g = new StateGraph({}).compile();\n"
            "const key = process.env.OPENAI_API_KEY!;\n",
            ["OPENAI_API_KEY"],
        ),
        (
            "mastra",
            "mastra",
            'import { Agent } from "@mastra/core/agent";\n'
            "export const a = new Agent({ name: 'a' });\n"
            'const k = process.env["ANTHROPIC_API_KEY"];\n',
            ["ANTHROPIC_API_KEY"],
        ),
        (
            "oai",
            "openai_agents",
            'import { Agent, run } from "@openai/agents";\n'
            "const agent = new Agent({ name: 'helper' });\n"
            "run(agent, 'hi');\n",
            [],
        ),
        (
            "anth",
            "anthropic_sdk",
            'import Anthropic from "@anthropic-ai/sdk";\n'
            "const c = new Anthropic({ apiKey: process.env.ANTHROPIC_API_KEY });\n"
            "c.messages.create({ model: 'claude', max_tokens: 10, messages: [] });\n",
            ["ANTHROPIC_API_KEY"],
        ),
    ]
    for name, expected_fw, code, expected_req in cases:
        sub = tmp_path / name
        sub.mkdir()
        (sub / "package.json").write_text(
            json.dumps(
                {"name": name, "private": True, "scripts": {"start": "node index.ts"}}
            ),
            encoding="utf-8",
        )
        (sub / "index.ts").write_text(code, encoding="utf-8")
        res = _detect_js_ts_agent_fallback(sub)
        assert res is not None, name
        assert res["agent_found"] is True
        assert res["framework"] == expected_fw
        assert res["env_vars"]["required"] == expected_req

    sdk_dir = tmp_path / "published_sdk"
    sdk_dir.mkdir()
    (sdk_dir / "package.json").write_text(
        json.dumps(
            {
                "name": "my-sdk",
                "exports": {".": "./dist/index.js"},
                "types": "./dist/index.d.ts",
            }
        ),
        encoding="utf-8",
    )
    (sdk_dir / "index.ts").write_text(
        'import { generateText } from "ai";\nexport const wrap = () => generateText({});\n',
        encoding="utf-8",
    )
    assert _detect_js_ts_agent_fallback(sdk_dir) is None
