"""Tests for static required-env detection during agent scans."""

from __future__ import annotations

import io
import tarfile
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.models import AgentScan
from simulate.serializers.response.agent_connect import AgentScanResponseSerializer
from simulate.services import agent_reading_sandbox
from simulate.services.agent_reading import AgentScan as CollectedScan
from simulate.services.scan_required_env import (
    detect_scan_required_env_names,
    enrich_scan_agents_required_env,
)
from simulate.views.agent_connect import _scan_body


def _archive(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path, content in files.items():
            raw = content.encode("utf-8")
            info = tarfile.TarInfo(name=f"source/{path}")
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


class TestDetectScanRequiredEnvNames:
    def test_strict_python_reads_are_required_while_nullable_and_guarded_are_optional(
        self,
    ):
        archive = _archive(
            {
                "agent.py": "\n".join(
                    [
                        "import os",
                        "from os import environ",
                        'STRICT = os.environ["CUSTOM_SECRET"]',
                        'ALIAS_STRICT = environ["DB_DSN"]',
                        'OPTIONAL_GET = os.getenv("OPTIONAL_FLAG", "off")',
                        'OPTIONAL_ENV_GET = os.environ.get("ANOTHER_OPT")',
                        'INLINE_GUARDED = os.environ["GUARDED_A"] if "GUARDED_A" in os.environ else "x"',
                        'INLINE_GETENV = os.environ["GUARDED_B"] if os.getenv("GUARDED_B") else "y"',
                        "try:",
                        '    TRY_OPT = os.environ["TRY_GUARDED"]',
                        "except KeyError:",
                        '    TRY_OPT = "fallback"',
                        "try:",
                        '    INNER = os.environ["STRICT_IN_BROAD_TRY"]',
                        "except Exception:",
                        "    raise",
                    ]
                )
            }
        )

        required = detect_scan_required_env_names(
            archive,
            env_names=[
                "CUSTOM_SECRET",
                "DB_DSN",
                "OPTIONAL_FLAG",
                "ANOTHER_OPT",
                "GUARDED_A",
                "GUARDED_B",
                "TRY_GUARDED",
                "STRICT_IN_BROAD_TRY",
            ],
        )

        assert required == ["CUSTOM_SECRET", "DB_DSN", "STRICT_IN_BROAD_TRY"]

    def test_llm_fallback_switching_marks_both_primary_and_fallback_providers_required(
        self,
    ):
        archive = _archive(
            {
                "agent.py": "\n".join(
                    [
                        "from anthropic import Anthropic",
                        "from openai import OpenAI",
                        "",
                        "def run():",
                        "    try:",
                        "        return Anthropic()",
                        "    except Exception:",
                        "        return OpenAI()",
                    ]
                )
            }
        )

        required = detect_scan_required_env_names(archive)

        assert required == ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]

    def test_env_names_with_nullable_llm_fallback_marks_both_keys_and_leaves_knobs_optional(
        self,
    ):
        archive = _archive(
            {
                "agent.py": "\n".join(
                    [
                        "import os",
                        'key = os.getenv("ANTHROPIC_API_KEY") or os.getenv("OPENAI_API_KEY")',
                        'base = os.getenv("OPENAI_BASE_URL")',
                        'level = os.getenv("LOG_LEVEL", "info")',
                    ]
                )
            }
        )

        required = detect_scan_required_env_names(
            archive,
            env_names=[
                "ANTHROPIC_API_KEY",
                "OPENAI_API_KEY",
                "OPENAI_BASE_URL",
                "ANTHROPIC_BASE_URL",
                "LOG_LEVEL",
                "OTEL_SERVICE_NAME",
            ],
        )

        assert required == ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]

    def test_sdk_constructor_honors_explicit_api_key_env_and_ignores_literal_or_vertex(
        self,
    ):
        archive = _archive(
            {
                "agent.py": "\n".join(
                    [
                        "import os",
                        "from google import genai",
                        "from openai import OpenAI",
                        "from anthropic import Anthropic",
                        'custom = OpenAI(api_key=os.getenv("MY_CUSTOM_OPENAI_KEY"))',
                        'hardcoded = Anthropic(api_key="sk-ant-inline")',
                        "vertex = genai.Client(vertexai=True)",
                    ]
                )
            }
        )

        required = detect_scan_required_env_names(
            archive, env_names=["MY_CUSTOM_OPENAI_KEY"]
        )

        assert required == ["MY_CUSTOM_OPENAI_KEY"]

    def test_google_genai_prefers_existing_alternative_name_without_duplicating(self):
        archive = _archive(
            {
                "agent.py": "\n".join(
                    [
                        "from google import genai",
                        "client = genai.Client()",
                    ]
                )
            }
        )

        assert detect_scan_required_env_names(archive) == ["GEMINI_API_KEY"]
        assert detect_scan_required_env_names(
            archive, env_names=["GOOGLE_API_KEY"]
        ) == ["GOOGLE_API_KEY"]

    def test_js_ts_strict_reads_and_sdk_fallback_ignore_defaulted_and_guarded_reads(
        self,
    ):
        archive = _archive(
            {
                "agent.ts": "\n".join(
                    [
                        'import OpenAI from "openai";',
                        'import Anthropic from "@anthropic-ai/sdk";',
                        "const primary = new Anthropic();",
                        "const fallback = new OpenAI();",
                        "const webhook = process.env.WEBHOOK_SECRET;",
                        'const token = process.env["INTERNAL_TOKEN"];',
                        'const logLevel = process.env.LOG_LEVEL ?? "info";',
                        'const cache = process.env.CACHE_URL || "memory";',
                        "const enabled = process.env.FEATURE_X ? true : false;",
                        "if (process.env.DEBUG_MODE) { console.log(1); }",
                        'if (typeof process.env.TYPEOF_GUARD === "string") {}',
                    ]
                )
            }
        )

        required = detect_scan_required_env_names(archive)

        assert required == [
            "ANTHROPIC_API_KEY",
            "INTERNAL_TOKEN",
            "OPENAI_API_KEY",
            "WEBHOOK_SECRET",
        ]

    def test_compose_required_substitution_and_livekit_connector_detection(self):
        archive = _archive(
            {
                "docker-compose.yml": "\n".join(
                    [
                        "services:",
                        "  agent:",
                        "    environment:",
                        "      - DATABASE_URL=${DATABASE_URL:?must be set}",
                        "      - SIGNING_SECRET=${SIGNING_SECRET?required}",
                        "      - OPT_WITH_DEFAULT=${OPT_WITH_DEFAULT:-abc}",
                        "      - PLAIN_OPT=${PLAIN_OPT}",
                    ]
                ),
                "agent.py": "\n".join(
                    [
                        "from livekit.agents import AgentSession",
                        "from livekit.plugins import deepgram",
                        "stt = deepgram.STT()",
                    ]
                ),
            }
        )

        required = detect_scan_required_env_names(archive)

        assert required == [
            "DATABASE_URL",
            "DEEPGRAM_API_KEY",
            "LIVEKIT_API_KEY",
            "LIVEKIT_API_SECRET",
            "LIVEKIT_URL",
            "SIGNING_SECRET",
        ]

    def test_filters_reserved_system_and_file_names(self):
        archive = _archive(
            {
                "agent.py": "\n".join(
                    [
                        "import os",
                        'a = os.environ["FI_API_KEY"]',
                        'b = os.environ["SIMULATOR_SECRET"]',
                        'c = os.environ["ALK_HARNESS"]',
                        'd = os.environ["PORT"]',
                        'e = os.environ["PATH"]',
                        'f = os.environ["GOOGLE_APPLICATION_CREDENTIALS_JSON"]',
                        'g = os.environ["REAL_TOKEN"]',
                    ]
                )
            }
        )

        assert detect_scan_required_env_names(archive) == ["REAL_TOKEN"]

    def test_subfolder_scoping_keeps_sibling_agents_isolated(self):
        archive = _archive(
            {
                "agents/a/agent.py": 'import os\nKEY_A = os.environ["A_SECRET"]\n',
                "agents/b/agent.py": 'import os\nKEY_B = os.environ["B_SECRET"]\n',
            }
        )

        enriched = enrich_scan_agents_required_env(
            archive,
            [
                {
                    "name": "agent-a",
                    "subfolder": "agents/a",
                    "entry": "agents/a/agent.py",
                    "env_names": ["A_SECRET", "OPTIONAL_A"],
                },
                {
                    "name": "agent-b",
                    "subfolder": "agents/b",
                    "entry": "agents/b/agent.py",
                    "env_names": [],
                },
            ],
        )

        assert enriched[0]["required_env_names"] == ["A_SECRET"]
        assert enriched[0]["env_names"] == ["A_SECRET", "OPTIONAL_A"]
        assert enriched[1]["required_env_names"] == ["B_SECRET"]
        assert enriched[1]["env_names"] == ["B_SECRET"]

    def test_invalid_archive_bytes_fall_back_gracefully_to_env_names(self):
        enriched = enrich_scan_agents_required_env(
            b"not-a-tarball",
            [
                {
                    "name": "support",
                    "subfolder": "",
                    "entry": "agent.py",
                    "env_names": ["OPENAI_API_KEY", "LOG_LEVEL"],
                }
            ],
        )

        assert enriched[0]["required_env_names"] == ["OPENAI_API_KEY"]
        assert enriched[0]["env_names"] == ["OPENAI_API_KEY", "LOG_LEVEL"]

    def test_detects_pydantic_base_settings_required_fields_with_prefix_and_alias(self):
        archive = _archive(
            {
                "config.py": "\n".join(
                    [
                        "from typing import ClassVar, Optional",
                        "from pydantic import Field",
                        "from pydantic_settings import BaseSettings, SettingsConfigDict",
                        "",
                        "class Settings(BaseSettings):",
                        '    model_config = SettingsConfigDict(env_prefix="APP_")',
                        "    crm_api_key: str",
                        '    webhook_secret: str = Field(..., alias="CUSTOM_WEBHOOK_SECRET")',
                        "    timeout_s: int = 30",
                        "    opt_key: Optional[str] = None",
                        "    maybe_key: str | None",
                        "    retry_limit: int = Field(default=3)",
                        '    label: ClassVar[str] = "agent"',
                    ]
                )
            }
        )

        assert detect_scan_required_env_names(archive) == [
            "APP_CRM_API_KEY",
            "CUSTOM_WEBHOOK_SECRET",
        ]

    def test_detects_guarded_getenv_raise_and_assert_while_ignoring_defaulted(self):
        archive = _archive(
            {
                "agent.py": "\n".join(
                    [
                        "import os",
                        "from os import getenv",
                        "",
                        "def load():",
                        '    stripe_key = os.getenv("STRIPE_SECRET_KEY")',
                        "    if not stripe_key:",
                        '        raise ValueError("STRIPE_SECRET_KEY is required")',
                        '    token = getenv("ERP_TOKEN")',
                        "    assert token",
                        '    if os.environ.get("SIGNING_KEY") is None:',
                        '        raise RuntimeError("missing")',
                        '    opt_with_default = os.getenv("OPTIONAL_MODE", "dev")',
                        "    if not opt_with_default:",
                        '        raise ValueError("never")',
                        '    plain_opt = os.getenv("PLAIN_OPT")',
                        "    return plain_opt",
                    ]
                )
            }
        )

        assert detect_scan_required_env_names(archive) == [
            "ERP_TOKEN",
            "SIGNING_KEY",
            "STRIPE_SECRET_KEY",
        ]

    def test_with_blocks_and_pipecat_services_are_handled_cleanly(self):
        archive = _archive(
            {
                "bot.py": "\n".join(
                    [
                        "import os",
                        "from contextlib import nullcontext",
                        "from pipecat.services.deepgram.stt import DeepgramSTTService",
                        "from pipecat.services.cartesia.tts import CartesiaTTSService",
                        "from pipecat.services.openai.llm import OpenAILLMService",
                        "",
                        "def run():",
                        "    with nullcontext():",
                        '        tok = os.getenv("PIPELINE_TOKEN")',
                        "        if not tok:",
                        '            raise RuntimeError("missing")',
                        '    DeepgramSTTService(api_key=os.getenv("DEEPGRAM_API_KEY"))',
                        '    CartesiaTTSService(api_key=os.getenv("CARTESIA_API_KEY"))',
                        '    OpenAILLMService(api_key=os.getenv("OPENAI_API_KEY"))',
                    ]
                )
            }
        )

        assert detect_scan_required_env_names(archive) == [
            "CARTESIA_API_KEY",
            "DEEPGRAM_API_KEY",
            "OPENAI_API_KEY",
            "PIPELINE_TOKEN",
        ]

    def test_multiline_ternary_guard_and_google_alias_deduplication(self):
        archive = _archive(
            {
                "agent.py": "\n".join(
                    [
                        "import os",
                        "from livekit.plugins import deepgram, google",
                        "",
                        "max_fare = (",
                        '    float(os.environ["MAX_FARE_WITHOUT_OTP"])',
                        '    if os.environ.get("MAX_FARE_WITHOUT_OTP")',
                        "    else None",
                        ")",
                        'if "OPTIONAL_FLAG" in os.environ:',
                        '    flag = os.environ["OPTIONAL_FLAG"]',
                        'deepgram_key = os.environ["DEEPGRAM_API_KEY"]',
                        "llm = google.LLM(",
                        '    api_key=os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")',
                        ")",
                    ]
                )
            }
        )

        required = detect_scan_required_env_names(
            archive,
            env_names=[
                "DEEPGRAM_API_KEY",
                "GEMINI_API_KEY",
                "GOOGLE_API_KEY",
                "MAX_FARE_WITHOUT_OTP",
                "OPTIONAL_FLAG",
            ],
        )

        assert required == [
            "DEEPGRAM_API_KEY",
            "GEMINI_API_KEY",
            "LIVEKIT_API_KEY",
            "LIVEKIT_API_SECRET",
            "LIVEKIT_URL",
        ]

    def test_detects_model_router_sdks_and_ignores_livekit_cloud_inference(self):
        archive = _archive(
            {
                "router.py": "\n".join(
                    [
                        "import litellm",
                        "from langchain.chat_models import init_chat_model",
                        "from pydantic_ai import Agent",
                        "from crewai import LLM",
                        "",
                        'litellm.completion(model="anthropic/claude-3-7-sonnet", messages=[])',
                        'init_chat_model("openai:gpt-4o")',
                        'Agent("google-gla:gemini-2.5-flash")',
                        'LLM(model="groq/llama-3.3-70b-versatile")',
                    ]
                )
            }
        )
        assert detect_scan_required_env_names(archive) == [
            "ANTHROPIC_API_KEY",
            "GEMINI_API_KEY",
            "GROQ_API_KEY",
            "OPENAI_API_KEY",
        ]

        livekit_inference_archive = _archive(
            {
                "main.py": "\n".join(
                    [
                        "from livekit.agents import AgentSession, inference",
                        'session = AgentSession(llm=inference.LLM("openai/gpt-5.4-mini"), stt=inference.STT("deepgram/nova-3"))',
                    ]
                )
            }
        )
        assert detect_scan_required_env_names(livekit_inference_archive) == [
            "LIVEKIT_API_KEY",
            "LIVEKIT_API_SECRET",
            "LIVEKIT_URL",
        ]

    def test_excludes_test_directories_and_test_files(self):
        archive = _archive(
            {
                "agent.py": 'import os\nREAL = os.environ["REAL_API_KEY"]\n',
                "tests/test_live.py": 'import os\nJUDGE = os.environ["LIVE_JUDGE_KEY"]\nfrom openai import OpenAI\nOpenAI()\n',
                "test_unit.py": 'import os\nUNIT = os.environ["UNIT_ONLY_KEY"]\n',
                "helper.test.ts": "const x = process.env.TS_TEST_ONLY_KEY;\n",
            }
        )

        assert detect_scan_required_env_names(archive) == ["REAL_API_KEY"]

    def test_preflight_source_connectors_flags_missing_sdk_credentials(self):
        from simulate.services.harness_provider import (
            _connector_credential_readiness,
            _preflight_source_connectors,
        )

        archive = _archive(
            {
                "agent.py": "\n".join(
                    [
                        "from langchain_anthropic import ChatAnthropic",
                        "from livekit.agents import AgentSession",
                        "from livekit.plugins import deepgram",
                        "llm = ChatAnthropic(model='claude-sonnet-4-5')",
                        "stt = deepgram.STT()",
                    ]
                )
            }
        )
        payload = {
            "source": {"kind": "archive", "archive_artifact_id": "art-1"},
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        }
        with patch(
            "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
            return_value=(archive, None),
        ):
            detected, required_files, scanned, api_keys, optional_api_keys = (
                _preflight_source_connectors(None, payload)
            )

        assert detected == ["livekit"]
        assert "ANTHROPIC_API_KEY" in api_keys
        assert "DEEPGRAM_API_KEY" in api_keys

        readiness = _connector_credential_readiness(
            payload, detected, scanned, required_files, api_keys, optional_api_keys
        )
        missing = set(readiness["missing"])
        assert {
            "ANTHROPIC_API_KEY",
            "DEEPGRAM_API_KEY",
            "LIVEKIT_API_KEY",
            "LIVEKIT_API_SECRET",
            "LIVEKIT_URL",
        }.issubset(missing)

    def test_scan_body_and_serializer_preserve_and_default_required_env_names(self):
        fake_scan = SimpleNamespace(
            id="11111111-1111-1111-1111-111111111111",
            organization_id="org-1",
            workspace_id="ws-1",
            status=AgentScan.Status.FOUND,
            source={"kind": "github", "repository": "acme/agent", "ref": "main"},
            report={
                "commit_sha": "a" * 40,
                "agents": [
                    {
                        "name": "enriched",
                        "subfolder": "",
                        "entry": "agent.py",
                        "framework": {
                            "name": "langgraph",
                            "version": None,
                            "label": None,
                        },
                        "confidence": "high",
                        "evidence": ["agent.py"],
                        "env_names": [
                            "LOG_LEVEL",
                            "ANTHROPIC_API_KEY",
                            "OPENAI_API_KEY",
                        ],
                        "required_env_names": ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
                        "estimates": {"tools": 1, "prompt_files": 0},
                    },
                    {
                        "name": "legacy",
                        "subfolder": "old",
                        "entry": "old/agent.py",
                        "framework": {"name": "none", "version": None, "label": None},
                        "confidence": "medium",
                        "evidence": ["old/agent.py"],
                        "env_names": ["OPENAI_API_KEY"],
                        "estimates": {"tools": 0, "prompt_files": 0},
                    },
                ],
                "truncated": False,
                "error": None,
            },
            failure=None,
        )

        with patch(
            "simulate.services.agent_connect.existing_connected_agents",
            return_value=[None, None],
        ):
            data = AgentScanResponseSerializer(_scan_body(fake_scan)).data

        assert data["agents"][0]["required_env_names"] == [
            "ANTHROPIC_API_KEY",
            "OPENAI_API_KEY",
        ]
        assert data["agents"][1]["required_env_names"] == []


@pytest.mark.django_db
class TestScanSourceAndDetailRequiredEnvNames:
    def test_scan_source_enriches_agents_and_detail_endpoint_returns_required_env_names(
        self, auth_client, organization, workspace
    ):
        scan = AgentScan.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            source={"kind": "github", "repository": "acme/agent", "ref": "main"},
            status=AgentScan.Status.PENDING,
        )
        archive = _archive(
            {
                "agent.py": "\n".join(
                    [
                        "import os",
                        "from anthropic import Anthropic",
                        "from openai import OpenAI",
                        "Anthropic()",
                        "OpenAI()",
                        'LOG = os.getenv("LOG_LEVEL", "info")',
                    ]
                )
            }
        )
        raw_report = {
            "schema_version": "futureagi.agent-scan.v1",
            "status": "found",
            "commit_sha": "a" * 40,
            "agents": [
                {
                    "name": "support",
                    "subfolder": "",
                    "entry": "agent.py",
                    "framework": {
                        "name": "langgraph",
                        "version": None,
                        "label": None,
                    },
                    "confidence": "high",
                    "evidence": ["agent.py"],
                    "env_names": ["LOG_LEVEL"],
                    "estimates": {"tools": 1, "prompt_files": 0},
                }
            ],
            "truncated": False,
            "error": None,
        }

        def fake_run_reading(_archive, _job, *, args, labels, collect, files=None):
            return collect(
                SimpleNamespace(
                    exit_code=0,
                    output="",
                    full_output="",
                    sandbox_id="sb-1",
                    sandbox=SimpleNamespace(),
                    started_at=None,
                    finished_at=None,
                    secret_values=(),
                )
            )

        with (
            patch.object(agent_reading_sandbox, "require_harness_authoring"),
            patch.object(
                agent_reading_sandbox,
                "acquire_source_archive",
                return_value=(archive, "a" * 40),
            ),
            patch(
                "simulate.services.agent_versions.branch_head_of",
                return_value="a" * 40,
            ),
            patch.object(
                agent_reading_sandbox, "run_reading", side_effect=fake_run_reading
            ),
            patch.object(
                agent_reading_sandbox,
                "collect_scan",
                return_value=CollectedScan(failure=None, scan=raw_report),
            ),
            patch.object(agent_reading_sandbox, "_spend", return_value=None),
            patch.object(
                agent_reading_sandbox,
                "_persist_reading_diagnostics",
                return_value=None,
            ),
        ):
            agent_reading_sandbox.scan_source(scan.id)

        response = auth_client.get(f"/simulate/agents/scan/{scan.id}/")
        assert response.status_code == 200
        agent = response.json()["agents"][0]
        assert agent["required_env_names"] == ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]
        assert set(agent["env_names"]) == {
            "LOG_LEVEL",
            "ANTHROPIC_API_KEY",
            "OPENAI_API_KEY",
        }

    def test_detail_endpoint_defaults_required_env_names_for_existing_stored_scans(
        self, auth_client, organization, workspace
    ):
        scan = AgentScan.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            source={"kind": "github", "repository": "acme/agent", "ref": "main"},
            status=AgentScan.Status.FOUND,
            report={
                "schema_version": "futureagi.agent-scan.v1",
                "status": "found",
                "commit_sha": "a" * 40,
                "agents": [
                    {
                        "name": "legacy",
                        "subfolder": "",
                        "entry": "agent.py",
                        "framework": {
                            "name": "none",
                            "version": None,
                            "label": None,
                        },
                        "confidence": "high",
                        "evidence": ["agent.py"],
                        "env_names": ["OPENAI_API_KEY"],
                        "estimates": {"tools": 0, "prompt_files": 0},
                    }
                ],
                "truncated": False,
                "error": None,
            },
        )

        response = auth_client.get(f"/simulate/agents/scan/{scan.id}/")
        assert response.status_code == 200
        assert response.json()["agents"][0]["required_env_names"] == []
