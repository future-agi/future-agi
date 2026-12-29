from __future__ import annotations

import io
import json
import sys
import tarfile
import zipfile
from unittest.mock import patch

import pytest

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
            'const k = process.env["ANTHROPIC_API_KEY"];\n'
            "if (!k) { throw new Error('missing key'); }\n",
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


def test_js_ts_fallback_defaults_boolean_and_bare_env_reads_to_optional(tmp_path):
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "name": "js-env-test",
                "private": True,
                "scripts": {"start": "node index.ts"},
                "dependencies": {"ai": "^6.0.0"},
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "index.ts").write_text(
        'import { generateText } from "ai";\n'
        'const t = process.env.ENABLE_TRACING === "true";\n'
        "const bare = process.env.SOME_FEATURE_FLAG;\n"
        'const { UNGUARDED_OPT, DEFAULTED_OPT = "x", GUARDED_REQ } = process.env;\n'
        "if (!GUARDED_REQ) { throw new Error('missing'); }\n"
        "const exaKey = process.env.EXA_API_KEY;\n"
        "if (!exaKey) { throw new Error('missing exa'); }\n"
        "const openAiKey = process.env.OPENAI_API_KEY!;\n"
        "export const run = () => generateText({ apiKey: process.env.OPENROUTER_API_KEY || '' });\n",
        encoding="utf-8",
    )

    res = _detect_js_ts_agent_fallback(tmp_path)
    assert res is not None
    assert res["env_vars"]["required"] == [
        "EXA_API_KEY",
        "GUARDED_REQ",
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
    ]
    for opt_name in (
        "ENABLE_TRACING",
        "SOME_FEATURE_FLAG",
        "UNGUARDED_OPT",
        "DEFAULTED_OPT",
    ):
        assert opt_name in res["env_vars"]["optional"]
        assert opt_name not in res["env_vars"]["required"]


def test_alk_runner_subprocess_uses_safepath_private_cwd_and_caps_stdout(
    monkeypatch, tmp_path
):
    stub_root = tmp_path / "stub_safe"
    stub_mod = stub_root / "fi" / "alk" / "harness"
    stub_mod.mkdir(parents=True)
    for pkg_dir in (stub_root / "fi", stub_root / "fi" / "alk", stub_mod):
        (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (stub_mod / "static_analyzer.py").write_text(
        "import os, sys, tempfile\n"
        "from pathlib import Path\n"
        "def analyze_target(target_dir, *, repo_root=None, subfolder='', use_llm_fallback=False, llm_model=None):\n"
        "    cwd = Path.cwd().resolve()\n"
        "    assert cwd != Path(tempfile.gettempdir()).resolve()\n"
        "    assert list(cwd.iterdir()) == []\n"
        "    assert '' not in sys.path\n"
        "    assert Path(sys.path[0]).resolve() != Path(tempfile.gettempdir()).resolve()\n"
        "    assert os.environ.get('PYTHONSAFEPATH') == '1'\n"
        "    if os.environ.get('TRIGGER_OVERFLOW') == '1':\n"
        "        return {'agent_found': True, 'blob': 'x' * 4096}\n"
        "    return {\n"
        "        'agent_found': True,\n"
        "        'entrypoints': ['agent.py'],\n"
        "        'framework': 'langgraph',\n"
        "        'env_vars': {'required': [], 'optional': [], 'either_or_groups': [], 'all_names': []},\n"
        "        'run_mode': {'mode': 'cli', 'language': 'python', 'runtime_supported': True},\n"
        "        'confidence': {'overall': 'high'},\n"
        "    }\n",
        encoding="utf-8",
    )

    monkeypatch.setitem(sys.modules, "fi.alk.harness.static_analyzer", None)
    monkeypatch.setenv("PYTHONPATH", str(stub_root))
    monkeypatch.delenv("ALK_RUNNER_PYTHON", raising=False)
    monkeypatch.setattr(prebuild_gate, "_ALK_RUNNER_CANDIDATE_PATHS", (sys.executable,))

    agent_dir = tmp_path / "repo"
    agent_dir.mkdir()
    (agent_dir / "agent.py").write_text("print('ok')\n", encoding="utf-8")

    result = prebuild_gate._run_alk_static_analysis_subprocess(
        agent_dir,
        repo_root=agent_dir,
        subfolder="",
        use_llm_fallback=False,
    )
    assert result is not None
    assert result["agent_found"] is True

    monkeypatch.setattr(prebuild_gate, "_ALK_SUBPROCESS_MAX_STDOUT_BYTES", 512)
    monkeypatch.setattr(
        prebuild_gate,
        "_ALK_SUBPROCESS_SCRIPT",
        "import sys; sys.stdout.write('x' * 2048)\n",
    )
    overflowed = prebuild_gate._run_alk_static_analysis_subprocess(
        agent_dir,
        repo_root=agent_dir,
        subfolder="",
        use_llm_fallback=False,
    )
    assert overflowed is None


def _zip_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, raw in files.items():
            zf.writestr(name, raw)
    return buf.getvalue()


def test_zip_extraction_whitelists_ancestors_accounts_actual_bytes_and_suggests_subfolders(
    monkeypatch, tmp_path
):
    archive = _zip_bytes(
        {
            "source/README.md": b"not a manifest\n",
            "source/pyproject.toml": b"[project]\nname='root'\n",
            "source/agent_a/pyproject.toml": b"[project]\nname='a'\n",
            "source/agent_a/main.py": b"print('a')\n",
            "source/agent_b/requirements.txt": b"openai\n",
        }
    )
    dest = tmp_path / "out"
    dest.mkdir()
    stats, suggestions, err = prebuild_gate._extract_zip_to_dir(
        archive, dest, "agent_a"
    )
    assert err is None
    assert stats is not None
    assert (dest / "pyproject.toml").is_file()
    assert not (dest / "README.md").exists()
    assert (dest / "agent_a" / "main.py").is_file()
    assert suggestions == ["agent_a", "agent_b"]

    missing_sub = evaluate_prebuild_gate(archive, subfolder="missing_sub")
    assert missing_sub["verdict"] == "block"
    assert missing_sub["blocks"][0]["code"] == "subfolder_not_found"
    assert missing_sub["suggested_subfolders"] == ["agent_a", "agent_b"]

    quota_archive = _zip_bytes(
        {
            "source/pyproject.toml": b"a" * 600,
            "source/agent_a/main.py": b"b" * 600,
        }
    )
    monkeypatch.setattr(prebuild_gate, "PREBUILD_MAX_BYTES", 1024)
    blocked = evaluate_prebuild_gate(quota_archive, subfolder="agent_a")
    assert blocked["verdict"] == "block"
    assert blocked["blocks"][0]["code"] == "source_too_large"

    spoof_zip = _zip_bytes({"agent.py": b"x" * 10})
    with patch.object(
        zipfile.ZipFile,
        "open",
        side_effect=lambda *_args, **_kwargs: io.BytesIO(b"x" * 1500),
    ):
        spoof_blocked = evaluate_prebuild_gate(spoof_zip)
    assert spoof_blocked["verdict"] == "block"
    assert spoof_blocked["blocks"][0]["code"] == "source_too_large"


def test_tar_extraction_streams_without_getmembers_validates_symlinks_and_accounts_ancestors(
    monkeypatch, tmp_path
):
    def _forbid_getmembers(*_args, **_kwargs):
        raise AssertionError("getmembers must not be called")

    monkeypatch.setattr(tarfile.TarFile, "getmembers", _forbid_getmembers)

    archive = _tarball(
        {
            "README.md": "ignore ancestor\n",
            "pyproject.toml": "[project]\nname='root'\n",
            "svc_a/pyproject.toml": "[project]\nname='a'\n",
            "svc_a/agent.py": "print('a')\n",
            "svc_b/requirements.txt": "openai\n",
        }
    )
    dest = tmp_path / "tar_out"
    dest.mkdir()
    stats, suggestions, err = prebuild_gate._extract_tar_to_dir(archive, dest, "svc_a")
    assert err is None
    assert stats is not None
    assert (dest / "pyproject.toml").is_file()
    assert not (dest / "README.md").exists()
    assert suggestions == ["svc_a", "svc_b"]

    missing_sub = evaluate_prebuild_gate(archive, subfolder="does_not_exist")
    assert missing_sub["verdict"] == "block"
    assert missing_sub["blocks"][0]["code"] == "subfolder_not_found"
    assert missing_sub["suggested_subfolders"] == ["svc_a", "svc_b"]

    def _tar_with_symlink(link_path: str, link_target: str) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            raw = b"print('ok')\n"
            reg = tarfile.TarInfo("source/agent.py")
            reg.size = len(raw)
            tar.addfile(reg, io.BytesIO(raw))
            sym = tarfile.TarInfo(link_path)
            sym.type = tarfile.SYMTYPE
            sym.linkname = link_target
            tar.addfile(sym)
        return buf.getvalue()

    ignored_venv_symlink = evaluate_prebuild_gate(
        _tar_with_symlink("source/.venv/bin/python", "/usr/bin/python3")
    )
    assert not any(
        b.get("code") == "security_violation"
        for b in ignored_venv_symlink.get("blocks") or []
    )

    ignored_nm_symlink = evaluate_prebuild_gate(
        _tar_with_symlink("source/node_modules/.bin/tsc", "../../etc/passwd")
    )
    assert not any(
        b.get("code") == "security_violation"
        for b in ignored_nm_symlink.get("blocks") or []
    )

    post_strip_escape = evaluate_prebuild_gate(
        _tar_with_symlink("source/evil", "../outside")
    )
    assert post_strip_escape["verdict"] == "block"
    assert post_strip_escape["blocks"][0]["code"] == "security_violation"

    quota_tar = _tarball(
        {
            "pyproject.toml": "a" * 600,
            "svc_a/agent.py": "b" * 600,
        }
    )
    monkeypatch.setattr(prebuild_gate, "PREBUILD_MAX_BYTES", 1024)
    quota_blocked = evaluate_prebuild_gate(quota_tar, subfolder="svc_a")
    assert quota_blocked["verdict"] == "block"
    assert quota_blocked["blocks"][0]["code"] == "source_too_large"


def test_overrides_entrypoint_traversal_blocked_and_runtime_blocks_enforced(
    monkeypatch, tmp_path
):
    (tmp_path / "README.md").write_text("root file\n", encoding="utf-8")
    sub = tmp_path / "agents" / "support"
    sub.mkdir(parents=True)
    (sub / "app.py").write_text("print('hi')\n", encoding="utf-8")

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

    traversal_ov = evaluate_prebuild_gate(
        sub,
        repo_root=tmp_path,
        subfolder="agents/support",
        overrides={"entrypoint": "../escape.py"},
    )
    assert traversal_ov["picked_entry_exists"] is False
    assert traversal_ov["agent_found"] is False
    assert traversal_ov["entrypoints"] == []
    assert traversal_ov["verdict"] == "block"

    outside_sub = evaluate_prebuild_gate(
        sub,
        repo_root=tmp_path,
        subfolder="agents/support",
        entry="README.md",
    )
    assert outside_sub["picked_entry_exists"] is False
    assert outside_sub["agent_found"] is False

    class _RuntimeBlockedAgentMod:
        @staticmethod
        def analyze_target(*_args, **_kwargs):
            return {
                "agent_found": True,
                "entrypoints": ["app.py"],
                "framework": "langgraph",
                "env_vars": {
                    "required": ["OPENAI_API_KEY", "TAVILY_API_KEY"],
                    "optional": ["LOG_LEVEL"],
                    "either_or_groups": [],
                    "all_names": ["OPENAI_API_KEY", "TAVILY_API_KEY", "LOG_LEVEL"],
                },
                "run_mode": {
                    "mode": "cli",
                    "language": "rust",
                    "runtime_supported": False,
                    "runtime_blocks": [
                        {
                            "code": "unsupported_runtime",
                            "message": "Rust runtime is unsupported.",
                            "fix_suggestion": "Use Python or JS/TS.",
                        }
                    ],
                },
                "confidence": {"overall": "high"},
            }

    monkeypatch.setitem(
        sys.modules, "fi.alk.harness.static_analyzer", _RuntimeBlockedAgentMod()
    )
    blocked = evaluate_prebuild_gate(
        sub,
        repo_root=tmp_path,
        subfolder="agents/support",
        provided_env_names=["OPENAI_API_KEY"],
    )
    assert blocked["agent_found"] is True
    assert blocked["verdict"] == "block"
    assert blocked["blocks"][0]["code"] == "unsupported_runtime"
    assert blocked["missing_env_prompt"]["required"] == ["TAVILY_API_KEY"]
    assert blocked["missing_env_prompt"]["all_required"] == [
        "OPENAI_API_KEY",
        "TAVILY_API_KEY",
    ]
    assert blocked["missing_env_prompt"]["all_optional"] == ["LOG_LEVEL"]


def test_js_blank_env_example_entry_stays_optional_and_does_not_422_creation(
    monkeypatch, settings, tmp_path
):
    from simulate.services.harness_agent_versions import (
        CredentialSet,
        SubmittedCredentials,
        check_creation_credentials,
    )
    from simulate.services.harness_provider import _SourceAnalysis

    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}

    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "name": "js-blank-template-agent",
                "private": True,
                "scripts": {"start": "next start"},
                "dependencies": {"ai": "^4.0.0", "next": "^15.0.0"},
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / ".env.example").write_text(
        "ENABLE_TRACING=\n"
        "OPTIONAL_MODE=\n"
        "NONBLANK_PLACEHOLDER=your_placeholder_here\n"
        "REQUIRED_ASSERTED=\n",
        encoding="utf-8",
    )
    route_dir = tmp_path / "src" / "app" / "api" / "chat"
    route_dir.mkdir(parents=True)
    (route_dir / "route.ts").write_text(
        'import { streamText } from "ai";\n'
        'const tracing = process.env.ENABLE_TRACING === "true";\n'
        "const mode = process.env.OPTIONAL_MODE;\n"
        "const nb = process.env.NONBLANK_PLACEHOLDER;\n"
        "const key = process.env.REQUIRED_ASSERTED!;\n"
        "export async function POST(req: Request) {\n"
        "  return streamText({ model: key, prompt: `${tracing}:${mode}:${nb}` });\n"
        "}\n",
        encoding="utf-8",
    )

    monkeypatch.setitem(sys.modules, "fi.alk.harness.static_analyzer", None)
    monkeypatch.delenv("ALK_RUNNER_PYTHON", raising=False)
    monkeypatch.setattr(prebuild_gate, "_has_tree_sitter", lambda: False)

    gate = evaluate_prebuild_gate(tmp_path)

    assert gate["agent_found"] is True
    assert gate["env_vars"]["required"] == ["REQUIRED_ASSERTED"]
    assert "ENABLE_TRACING" in gate["env_vars"]["optional"]
    assert "OPTIONAL_MODE" in gate["env_vars"]["optional"]
    assert "NONBLANK_PLACEHOLDER" in gate["env_vars"]["optional"]
    assert "ENABLE_TRACING" not in gate["env_vars"]["required"]
    assert "OPTIONAL_MODE" not in gate["env_vars"]["required"]
    assert "NONBLANK_PLACEHOLDER" not in gate["env_vars"]["required"]

    analysis = _SourceAnalysis(
        ([], [], 3, [], [], []),
        prebuild_gate=gate,
        gate_required_envs=list(gate["env_vars"]["required"]),
        gate_optional_envs=list(gate["env_vars"]["optional"]),
        gate_either_or_groups=[],
    )
    payload = {
        "schema_version": 1,
        "agent": {
            "connector": "auto",
            "config": {},
            "secret_refs": {},
        },
        "source": {"kind": "upload", "upload_id": "upload-blank-template"},
        "runtime": {"engine": "hosted", "parallelism": 1},
    }
    with patch(
        "simulate.services.harness_provider._preflight_credential_probe",
        return_value=[],
    ):
        result = check_creation_credentials(
            None,
            payload,
            SubmittedCredentials(
                secret_set=CredentialSet(env={}),
                provider_secrets={},
            ),
            analysis,
        )
    assert result.required_variable_names == []


def test_web_fallback_detects_python_agents_ignores_writes_and_warns_not_blocks_without_alk(
    monkeypatch, tmp_path
):
    monkeypatch.setitem(sys.modules, "fi.alk.harness.static_analyzer", None)
    monkeypatch.setitem(sys.modules, "fi.alk.harness.scan_walk", None)
    monkeypatch.delenv("ALK_RUNNER_PYTHON", raising=False)

    py_agent = tmp_path / "py_agent"
    py_agent.mkdir()
    (py_agent / "requirements.txt").write_text("langgraph>=0.2\n", encoding="utf-8")
    (py_agent / "app.py").write_text(
        "import os\n"
        "from langgraph.graph import StateGraph\n"
        "os.environ['LANGSMITH_TRACING'] = 'true'\n"
        "os.environ.setdefault('DEFAULT_REGION', 'us-east-1')\n"
        "if 'GUARDED_KEY' in os.environ:\n"
        "    g = os.environ['GUARDED_KEY']\n"
        "t = os.environ['TERNARY_KEY'] if 'TERNARY_KEY' in os.environ else 'x'\n"
        "b = 'BOOL_KEY' in os.environ and os.environ['BOOL_KEY']\n"
        "def cleanup(req):\n"
        "    del os.environ['DELETED_FLAG']\n"
        "    return req.environ['REQUEST_ONLY']\n"
        "KEY = os.environ['OPENAI_API_KEY']\n"
        "OPT = os.getenv('SENTRY_DSN')\n"
        "graph = StateGraph(dict).compile()\n"
        "if __name__ == '__main__':\n"
        "    print(graph)\n",
        encoding="utf-8",
    )

    gate_agent = evaluate_prebuild_gate(py_agent)
    assert gate_agent["agent_found"] is True
    assert gate_agent["framework"] == "langgraph"
    assert gate_agent["entrypoints"] == ["app.py"]
    assert gate_agent["env_vars"]["required"] == ["OPENAI_API_KEY"]
    for opt_name in (
        "SENTRY_DSN",
        "DEFAULT_REGION",
        "GUARDED_KEY",
        "TERNARY_KEY",
        "BOOL_KEY",
    ):
        assert opt_name in gate_agent["env_vars"]["optional"]
        assert opt_name not in gate_agent["env_vars"]["required"]
    for excluded in ("LANGSMITH_TRACING", "DELETED_FLAG", "REQUEST_ONLY"):
        assert excluded not in gate_agent["env_vars"]["required"]
        assert excluded not in gate_agent["env_vars"]["optional"]
    assert gate_agent["verdict"] == "pass"

    for name, req_txt, code, expected_fw in (
        (
            "bedrock",
            "boto3>=1.35\n",
            "import boto3\n"
            "client = boto3.client('bedrock-runtime')\n"
            "resp = client.converse(modelId='anthropic.claude-3-5-sonnet', messages=[])\n",
            "custom_loop",
        ),
        (
            "vertex",
            "google-cloud-aiplatform>=1.60\n",
            "from vertexai.generative_models import GenerativeModel\n"
            "model = GenerativeModel('gemini-2.0-flash')\n"
            "resp = model.generate_content('hello')\n",
            "custom_loop",
        ),
        (
            "hf_hub",
            "huggingface-hub>=0.25\n",
            "from huggingface_hub import InferenceClient\n"
            "client = InferenceClient()\n"
            "out = client.chat_completion(messages=[])\n",
            "custom_loop",
        ),
        (
            "smol",
            "smolagents>=1.0\n",
            "from smolagents import CodeAgent\n"
            "agent = CodeAgent(tools=[], model=None)\n",
            "smolagents",
        ),
    ):
        sub = tmp_path / name
        sub.mkdir()
        (sub / "requirements.txt").write_text(req_txt, encoding="utf-8")
        (sub / "main.py").write_text(code, encoding="utf-8")
        res = evaluate_prebuild_gate(sub)
        assert res["agent_found"] is True, name
        assert res["framework"] == expected_fw, name
        assert res["verdict"] != "block", name

    plain_lib = tmp_path / "plain_lib"
    plain_lib.mkdir()
    (plain_lib / "pyproject.toml").write_text(
        '[project]\nname = "math-utils"\nversion = "1.0.0"\n', encoding="utf-8"
    )
    (plain_lib / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8"
    )

    gate_non_agent = evaluate_prebuild_gate(plain_lib)
    assert gate_non_agent["agent_found"] is False
    assert gate_non_agent["verdict"] == "warn"
    assert gate_non_agent["blocks"] == []
    assert gate_non_agent["should_start_sandbox"] is True

    plain_s3 = tmp_path / "plain_s3"
    plain_s3.mkdir()
    (plain_s3 / "requirements.txt").write_text("boto3>=1.35\n", encoding="utf-8")
    (plain_s3 / "sync.py").write_text(
        "import boto3\ns3 = boto3.client('s3')\ns3.list_buckets()\n",
        encoding="utf-8",
    )
    gate_s3 = evaluate_prebuild_gate(plain_s3)
    assert gate_s3["agent_found"] is False
    assert gate_s3["verdict"] == "warn"
    assert gate_s3["blocks"] == []

    ambiguous = tmp_path / "ambiguous"
    ambiguous.mkdir()
    (ambiguous / "requirements.txt").write_text("openai>=1.50\n", encoding="utf-8")
    (ambiguous / "helper.py").write_text(
        "import openai\ndef name():\n    return openai.__name__\n", encoding="utf-8"
    )

    gate_ambiguous = evaluate_prebuild_gate(ambiguous)
    assert gate_ambiguous["agent_found"] is False
    assert gate_ambiguous["verdict"] == "warn"
    assert gate_ambiguous["blocks"] == []


def test_zip_skips_committed_venv_symlink_without_blocking(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("source/calc.py", "def add(a, b): return a + b\n")
        sym_info = zipfile.ZipInfo("source/.venv/bin/python")
        sym_info.external_attr = 0o120777 << 16
        zf.writestr(sym_info, "/usr/bin/python3")

    dest = tmp_path / "zip_venv_out"
    dest.mkdir()
    stats, _suggestions, err = prebuild_gate._extract_zip_to_dir(
        buf.getvalue(), dest, ""
    )
    assert err is None
    assert stats is not None
    assert stats["total_files"] == 1


_AGENT_FILES = {
    "main.py": "from openai import OpenAI\n\nif __name__ == '__main__':\n    OpenAI()\n",
    "requirements.txt": "openai\n",
}


def _archive(kind: str, files: dict[str, str]) -> bytes:
    if kind == "zip":
        return _zip_bytes({name: text.encode() for name, text in files.items()})
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, text in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(text.encode())
            tar.addfile(info, io.BytesIO(text.encode()))
    return buf.getvalue()


def _codes(gate) -> list[str]:
    return [block["code"] for block in gate["blocks"]]


@pytest.mark.parametrize("kind", ["tar", "zip"])
@pytest.mark.parametrize("root", ["source/", ""])
@pytest.mark.parametrize(
    ("chosen", "plain"),
    [
        ("target", "agent"),
        ("dist", "agent"),
        ("build/agent", "pkg/agent"),
        ("lib/site-packages", "lib/agent"),
    ],
)
def test_a_chosen_subfolder_is_read_whatever_it_is_called(kind, root, chosen, plain):
    def gate_for(folder):
        files = {f"{root}{folder}/{name}": text for name, text in _AGENT_FILES.items()}
        files[f"{root}{folder}/node_modules/pkg/index.js"] = "module.exports = 1\n"
        files[f"{root}node_modules/pkg/index.js"] = "module.exports = 1\n"
        return evaluate_prebuild_gate(_archive(kind, files), subfolder=folder)

    gate = gate_for(chosen)
    expected = gate_for(plain)

    assert gate["archive_inspected"] is True
    assert gate["source_stats"]["total_files"] == len(_AGENT_FILES)
    assert gate["source_stats"]["code_or_config_files"] == len(_AGENT_FILES)
    assert (gate["verdict"], _codes(gate)) == (expected["verdict"], _codes(expected))


@pytest.mark.parametrize("kind", ["tar", "zip"])
@pytest.mark.parametrize("root", ["source/", ""])
@pytest.mark.parametrize(
    ("folder", "subfolder"),
    [("target", ""), ("lib/site-packages", ""), ("agent/target", "agent")],
)
def test_source_only_in_a_set_aside_folder_is_left_to_the_sandbox(
    kind, root, folder, subfolder
):
    files = {f"{root}{folder}/{name}": text for name, text in _AGENT_FILES.items()}

    gate = evaluate_prebuild_gate(_archive(kind, files), subfolder=subfolder)

    assert gate["blocks"] == []
    assert gate["archive_inspected"] is False
    assert gate["should_start_sandbox"] is True


@pytest.mark.parametrize("kind", ["tar", "zip"])
@pytest.mark.parametrize(
    "path",
    [
        "source/node_modules/pkg/index.js",
        "source/venv/lib/site-packages/pkg/tool.py",
        "source/target/logo.png",
    ],
)
def test_a_source_without_own_code_stays_empty(kind, path):
    gate = evaluate_prebuild_gate(_archive(kind, {path: "x\n"}))

    assert _codes(gate) == ["empty_source"]


@pytest.mark.parametrize("kind", ["tar", "zip"])
def test_installed_packages_beside_the_agent_are_not_counted(kind):
    files = {f"source/{name}": text for name, text in _AGENT_FILES.items()}
    files["source/env/lib/python3.11/site-packages/pkg/tool.py"] = "x = 1\n"

    gate = evaluate_prebuild_gate(_archive(kind, files))

    assert gate["archive_inspected"] is True
    assert gate["source_stats"]["total_files"] == len(_AGENT_FILES)
