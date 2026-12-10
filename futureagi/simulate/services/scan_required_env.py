"""Static detection of required environment variable names during an agent scan.

An agent scan (``POST /agents/scan/``) finds candidate agents and lists the env
names their code or templates mention, before the agent is connected or read by
an LLM. This module enriches each scanned agent with ``required_env_names``
using the source archive the backend already acquired for the scan:

1. Strict code reads that fail at runtime if unset: unguarded Python
   ``os.environ["NAME"]`` (AST), Docker Compose ``${NAME:?...}`` / ``${NAME?...}``,
   and unguarded JS/TS ``process.env.NAME`` / ``process.env["NAME"]``.
2. Voice connector credential families detected in the agent's scope (matching
   preflight's ``detect_source_credentials``).
3. All LLM / model provider credentials referenced by the agent — both via
   implicit SDK client constructors (without a literal ``api_key=``) and via
   known provider API key names in ``env_names`` — so primary and fallback
   providers are both covered.
"""

from __future__ import annotations

import ast
import re
import tarfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Any

from simulate.credential_validation import RUNNER_RESERVED_ENVIRONMENT
from simulate.serializers.harness_job import CONNECTOR_ALIASES
from simulate.services.harness_credential_probes import PROVIDER_PROBES
from simulate.services.hosted_harness_gateway import (
    code_only,
    source_credentials_from_texts,
    source_texts,
)

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MAX_ENV_NAME_LENGTH = 128
_MAX_ENV_NAMES = 200

_CREDENTIAL_FILE_ENV_NAMES = frozenset(
    {
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_APPLICATION_CREDENTIALS_JSON",
    }
)

_NON_USER_ENV_NAMES = frozenset(
    {
        "CI",
        "ENVIRONMENT",
        "HOST",
        "LANG",
        "LC_ALL",
        "LOG_LEVEL",
        "NODE_ENV",
        "PORT",
        "PWD",
        "SHELL",
        "TERM",
        "TMPDIR",
        "TZ",
        "USER",
        "VIRTUAL_ENV",
    }
)

_CREDENTIAL_ALIAS_GROUPS: tuple[tuple[str, ...], ...] = (
    ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"),
    ("ELEVENLABS_API_KEY", "ELEVEN_API_KEY"),
    ("COHERE_API_KEY", "CO_API_KEY"),
    ("HF_TOKEN", "HUGGINGFACEHUB_API_TOKEN", "HUGGING_FACE_HUB_TOKEN"),
)

_BASE_LLM_PROVIDER_CREDENTIAL_NAMES = frozenset(
    {
        # LLM providers
        "OPENAI_API_KEY",
        "AZURE_OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "MISTRAL_API_KEY",
        "CO_API_KEY",
        "COHERE_API_KEY",
        "GROQ_API_KEY",
        "XAI_API_KEY",
        "TOGETHER_API_KEY",
        "FIREWORKS_API_KEY",
        "DEEPSEEK_API_KEY",
        "OPENROUTER_API_KEY",
        "PERPLEXITY_API_KEY",
        "CEREBRAS_API_KEY",
        "SAMBANOVA_API_KEY",
        "BEDROCK_API_KEY",
        "HUGGINGFACEHUB_API_TOKEN",
        "HF_TOKEN",
        "HUGGING_FACE_HUB_TOKEN",
        "AGENTCC_API_KEY",
        # Voice / speech / realtime model providers
        "DEEPGRAM_API_KEY",
        "CARTESIA_API_KEY",
        "ELEVENLABS_API_KEY",
        "ELEVEN_API_KEY",
        "ASSEMBLYAI_API_KEY",
        "GLADIA_API_KEY",
        "SONIOX_API_KEY",
        "RIME_API_KEY",
        "PLAYHT_API_KEY",
        # Voice agent platforms
        "LIVEKIT_URL",
        "LIVEKIT_API_KEY",
        "LIVEKIT_API_SECRET",
        "VAPI_API_KEY",
        "RETELL_API_KEY",
        # Search / agent tool keys
        "TAVILY_API_KEY",
    }
)

LLM_PROVIDER_CREDENTIAL_NAMES: frozenset[str] = (
    _BASE_LLM_PROVIDER_CREDENTIAL_NAMES
    | frozenset(alias for probe in PROVIDER_PROBES.values() for alias in probe.aliases)
    | frozenset(alias for aliases in CONNECTOR_ALIASES.values() for alias in aliases)
)

_SCRIPT_SUFFIXES = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx")
_COMPOSE_FILENAMES = frozenset(
    {
        "docker-compose.yml",
        "docker-compose.yaml",
        "compose.yml",
        "compose.yaml",
    }
)

_PYTHON_STRICT_ENV_FALLBACK_RE = re.compile(
    r"""\bos\.environ\s*\[\s*["']([A-Za-z_][A-Za-z0-9_]*)["']\s*\]"""
)
_COMPOSE_REQUIRED_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*):?\?[^}]*\}")
_JS_PROCESS_ENV_RE = re.compile(
    r"""(?<![\w$.])process\.env(?:\.([A-Za-z_][A-Za-z0-9_]*)|\[\s*(?:"([A-Za-z_][A-Za-z0-9_]*)"|'([A-Za-z_][A-Za-z0-9_]*)'|`([A-Za-z_][A-Za-z0-9_]*)`)\s*\])"""
)
_JS_FALLBACK_AFTER_RE = re.compile(r"^\s*(?:\|\||\?\?|\?|=(?!=))")
_JS_GUARD_BEFORE_RE = re.compile(r"(?:typeof\s+|!\s*|\bBoolean\s*\(\s*)$")
_JS_CONDITION_OPEN_RE = re.compile(r"\b(?:if|while)\s*\(")
_JS_GUARD_THROW_RE = re.compile(
    r"""\bif\s*\(\s*!\s*process\.env(?:\.([A-Za-z_][A-Za-z0-9_]*)|\[\s*["']([A-Za-z_][A-Za-z0-9_]*)["']\s*\])\s*\)\s*\{?\s*throw\b"""
)

# Python SDK constructors -> (default env names, alternative env names already acceptable).
_PYTHON_SDK_CONSTRUCTORS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "openai.OpenAI": (("OPENAI_API_KEY",), ()),
    "openai.AsyncOpenAI": (("OPENAI_API_KEY",), ()),
    "openai.AzureOpenAI": (("AZURE_OPENAI_API_KEY", "AZURE_OPENAI_ENDPOINT"), ()),
    "openai.AsyncAzureOpenAI": (
        ("AZURE_OPENAI_API_KEY", "AZURE_OPENAI_ENDPOINT"),
        (),
    ),
    "langchain_openai.ChatOpenAI": (("OPENAI_API_KEY",), ()),
    "langchain_openai.OpenAI": (("OPENAI_API_KEY",), ()),
    "langchain_openai.AzureChatOpenAI": (
        ("AZURE_OPENAI_API_KEY", "AZURE_OPENAI_ENDPOINT"),
        (),
    ),
    "anthropic.Anthropic": (("ANTHROPIC_API_KEY",), ("ANTHROPIC_AUTH_TOKEN",)),
    "anthropic.AsyncAnthropic": (("ANTHROPIC_API_KEY",), ("ANTHROPIC_AUTH_TOKEN",)),
    "langchain_anthropic.ChatAnthropic": (
        ("ANTHROPIC_API_KEY",),
        ("ANTHROPIC_AUTH_TOKEN",),
    ),
    "google.genai.Client": (("GEMINI_API_KEY",), ("GOOGLE_API_KEY",)),
    "langchain_google_genai.ChatGoogleGenerativeAI": (
        ("GOOGLE_API_KEY",),
        ("GEMINI_API_KEY",),
    ),
    "mistralai.Mistral": (("MISTRAL_API_KEY",), ()),
    "langchain_mistralai.ChatMistralAI": (("MISTRAL_API_KEY",), ()),
    "groq.Groq": (("GROQ_API_KEY",), ()),
    "groq.AsyncGroq": (("GROQ_API_KEY",), ()),
    "langchain_groq.ChatGroq": (("GROQ_API_KEY",), ()),
    "cohere.Client": (("CO_API_KEY",), ("COHERE_API_KEY",)),
    "cohere.ClientV2": (("CO_API_KEY",), ("COHERE_API_KEY",)),
    "langchain_cohere.ChatCohere": (("COHERE_API_KEY",), ("CO_API_KEY",)),
}

_LIVEKIT_PLUGIN_ENV: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "deepgram": (("DEEPGRAM_API_KEY",), ()),
    "cartesia": (("CARTESIA_API_KEY",), ()),
    "elevenlabs": (("ELEVEN_API_KEY",), ("ELEVENLABS_API_KEY",)),
    "openai": (("OPENAI_API_KEY",), ()),
    "anthropic": (("ANTHROPIC_API_KEY",), ("ANTHROPIC_AUTH_TOKEN",)),
    "google": (("GEMINI_API_KEY",), ("GOOGLE_API_KEY",)),
    "groq": (("GROQ_API_KEY",), ()),
    "assemblyai": (("ASSEMBLYAI_API_KEY",), ()),
    "gladia": (("GLADIA_API_KEY",), ()),
    "rime": (("RIME_API_KEY",), ()),
}
_LIVEKIT_PLUGIN_CONSTRUCTORS = frozenset({"LLM", "STT", "TTS", "RealtimeModel"})

_PIPECAT_SERVICE_ENV: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "openai": (("OPENAI_API_KEY",), ()),
    "anthropic": (("ANTHROPIC_API_KEY",), ("ANTHROPIC_AUTH_TOKEN",)),
    "google": (("GOOGLE_API_KEY",), ("GEMINI_API_KEY",)),
    "gemini": (("GEMINI_API_KEY",), ("GOOGLE_API_KEY",)),
    "deepgram": (("DEEPGRAM_API_KEY",), ()),
    "cartesia": (("CARTESIA_API_KEY",), ()),
    "elevenlabs": (("ELEVENLABS_API_KEY",), ("ELEVEN_API_KEY",)),
    "groq": (("GROQ_API_KEY",), ()),
    "mistral": (("MISTRAL_API_KEY",), ()),
    "cohere": (("COHERE_API_KEY",), ("CO_API_KEY",)),
    "together": (("TOGETHER_API_KEY",), ()),
    "fireworks": (("FIREWORKS_API_KEY",), ()),
    "deepseek": (("DEEPSEEK_API_KEY",), ()),
    "openrouter": (("OPENROUTER_API_KEY",), ()),
    "perplexity": (("PERPLEXITY_API_KEY",), ()),
    "xai": (("XAI_API_KEY",), ()),
    "cerebras": (("CEREBRAS_API_KEY",), ()),
    "assemblyai": (("ASSEMBLYAI_API_KEY",), ()),
    "gladia": (("GLADIA_API_KEY",), ()),
    "rime": (("RIME_API_KEY",), ()),
    "playht": (("PLAYHT_API_KEY",), ()),
}

# Model-router SDK calls whose provider key comes from a "provider/model" or "provider:model" string.
_MODEL_ROUTER_CALLS = frozenset(
    {
        "litellm.completion",
        "litellm.acompletion",
        "litellm.embedding",
        "litellm.aembedding",
        "langchain.chat_models.init_chat_model",
        "init_chat_model",
        "pydantic_ai.Agent",
        "crewai.LLM",
    }
)
_ROUTER_PROVIDER_ENV: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "openai": (("OPENAI_API_KEY",), ()),
    "azure": (("AZURE_OPENAI_API_KEY", "AZURE_OPENAI_ENDPOINT"), ()),
    "anthropic": (("ANTHROPIC_API_KEY",), ("ANTHROPIC_AUTH_TOKEN",)),
    "gemini": (("GEMINI_API_KEY",), ("GOOGLE_API_KEY",)),
    "google-gla": (("GEMINI_API_KEY",), ("GOOGLE_API_KEY",)),
    "google_genai": (("GOOGLE_API_KEY",), ("GEMINI_API_KEY",)),
    "mistral": (("MISTRAL_API_KEY",), ()),
    "groq": (("GROQ_API_KEY",), ()),
    "cohere": (("CO_API_KEY",), ("COHERE_API_KEY",)),
    "together_ai": (("TOGETHER_API_KEY",), ()),
    "together": (("TOGETHER_API_KEY",), ()),
    "fireworks_ai": (("FIREWORKS_API_KEY",), ()),
    "fireworks": (("FIREWORKS_API_KEY",), ()),
    "deepseek": (("DEEPSEEK_API_KEY",), ()),
    "openrouter": (("OPENROUTER_API_KEY",), ()),
    "perplexity": (("PERPLEXITY_API_KEY",), ()),
    "xai": (("XAI_API_KEY",), ()),
    "cerebras": (("CEREBRAS_API_KEY",), ()),
}

_TEST_PATH_SKIP_DIRS = (
    "/tests/",
    "/test/",
    "/__tests__/",
    "/__pycache__/",
)
_TEST_FILE_SUFFIXES = (
    "_test.py",
    ".test.js",
    ".test.jsx",
    ".test.ts",
    ".test.tsx",
    ".spec.js",
    ".spec.jsx",
    ".spec.ts",
    ".spec.tsx",
)

# JS/TS SDK imports + instantiation signals -> (default env names, alternative names).
_JS_SDK_SIGNALS: tuple[
    tuple[re.Pattern[str], re.Pattern[str], tuple[str, ...], tuple[str, ...]], ...
] = (
    (
        re.compile(
            r"""['"](?:openai|@openai/agents|@langchain/openai|@ai-sdk/openai)['"]"""
        ),
        re.compile(r"\b(?:new\s+(?:Azure)?OpenAI|new\s+ChatOpenAI|openai)\s*\("),
        ("OPENAI_API_KEY",),
        ("AZURE_OPENAI_API_KEY",),
    ),
    (
        re.compile(
            r"""['"](?:@anthropic-ai/sdk|@langchain/anthropic|@ai-sdk/anthropic)['"]"""
        ),
        re.compile(r"\b(?:new\s+Anthropic|new\s+ChatAnthropic|anthropic)\s*\("),
        ("ANTHROPIC_API_KEY",),
        ("ANTHROPIC_AUTH_TOKEN",),
    ),
    (
        re.compile(
            r"""['"](?:@google/genai|@google/generative-ai|@langchain/google-genai|@ai-sdk/google)['"]"""
        ),
        re.compile(
            r"\b(?:new\s+GoogleGenAI|new\s+GoogleGenerativeAI|new\s+ChatGoogleGenerativeAI|google)\s*\("
        ),
        ("GEMINI_API_KEY",),
        ("GOOGLE_API_KEY",),
    ),
    (
        re.compile(
            r"""['"](?:@mistralai/mistralai|@langchain/mistralai|@ai-sdk/mistral)['"]"""
        ),
        re.compile(r"\b(?:new\s+Mistral|new\s+ChatMistralAI|mistral)\s*\("),
        ("MISTRAL_API_KEY",),
        (),
    ),
    (
        re.compile(r"""['"](?:groq-sdk|@langchain/groq|@ai-sdk/groq)['"]"""),
        re.compile(r"\b(?:new\s+Groq|new\s+ChatGroq|groq)\s*\("),
        ("GROQ_API_KEY",),
        (),
    ),
    (
        re.compile(r"""['"](?:cohere-ai|@langchain/cohere|@ai-sdk/cohere)['"]"""),
        re.compile(r"\b(?:new\s+CohereClient(?:V2)?|new\s+ChatCohere|cohere)\s*\("),
        ("CO_API_KEY",),
        ("COHERE_API_KEY",),
    ),
)


@dataclass(frozen=True)
class _FolderSignals:
    direct_names: frozenset[str]
    sdk_specs: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...]
    # Every env name the code reads in any way; None when the archive was unreadable.
    read_names: frozenset[str] | None = None


_EXAMPLE_DIRS = frozenset({"examples", "example", "samples", "sample", "demo", "demos"})
_PYTHON_ANY_ENV_READ_RE = re.compile(
    r"""\b(?:environ\s*\[|environ\.get\s*\(|getenv\s*\()\s*["']([A-Za-z_][A-Za-z0-9_]*)["']"""
)


def is_user_env_name(name: str) -> bool:
    """Whether ``name`` is a value the user supplies: not the runner's own, not a
    credential file alias."""
    return _is_user_env_name(name)


def _is_user_env_name(name: str, *, allow_file_name: bool = False) -> bool:
    if (
        not isinstance(name, str)
        or not name
        or len(name) > _MAX_ENV_NAME_LENGTH
        or _ENV_NAME_RE.fullmatch(name) is None
    ):
        return False
    if name in RUNNER_RESERVED_ENVIRONMENT or name in _NON_USER_ENV_NAMES:
        return False
    if name.startswith(("SIMULATOR_", "ALK_")):
        return False
    if not allow_file_name and name in _CREDENTIAL_FILE_ENV_NAMES:
        return False
    return True


def _dotted_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return ""


def _catches_key_error(handler: ast.ExceptHandler, *, small_try: bool) -> bool:
    if handler.type is None:
        return small_try
    names: list[str] = []
    if isinstance(handler.type, ast.Tuple):
        names.extend(_dotted_name(item) for item in handler.type.elts)
    else:
        names.append(_dotted_name(handler.type))
    return any(name in {"KeyError", "LookupError"} for name in names)


def _key_error_guarded_nodes(tree: ast.AST) -> set[ast.AST]:
    guarded: set[ast.AST] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Try):
            small_try = len(node.body) <= 2
            if any(
                _catches_key_error(handler, small_try=small_try)
                for handler in node.handlers
            ):
                for stmt in node.body:
                    guarded.update(ast.walk(stmt))
    return guarded


def _is_empty_default(expr: ast.AST | None) -> bool:
    if expr is None:
        return True
    if isinstance(expr, ast.Constant):
        return expr.value is None or expr.value == ""
    return False


def _nullable_env_call_name(
    expr: ast.AST, getenv_names: AbstractSet[str]
) -> str | None:
    """Return NAME for ``os.getenv("NAME")`` / ``os.environ.get("NAME")`` with no non-empty default."""
    if not (
        isinstance(expr, ast.Call)
        and _dotted_name(expr.func) in getenv_names
        and expr.args
        and isinstance(expr.args[0], ast.Constant)
        and isinstance(expr.args[0].value, str)
    ):
        return None
    if len(expr.args) >= 2 and not _is_empty_default(expr.args[1]):
        return None
    for kw in expr.keywords:
        if kw.arg == "default" and not _is_empty_default(kw.value):
            return None
    return expr.args[0].value


def _negated_env_var(
    test: ast.AST, var_to_env: Mapping[str, str], getenv_names: AbstractSet[str]
) -> str | None:
    """Return the env name checked for absence in ``if not x:`` or ``if x is None:``."""
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        operand = test.operand
        if isinstance(operand, ast.Name) and operand.id in var_to_env:
            return var_to_env[operand.id]
        return _nullable_env_call_name(operand, getenv_names)
    if (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and len(test.comparators) == 1
        and isinstance(test.ops[0], (ast.Is, ast.Eq))
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value in (None, "")
    ):
        left = test.left
        if isinstance(left, ast.Name) and left.id in var_to_env:
            return var_to_env[left.id]
        return _nullable_env_call_name(left, getenv_names)
    return None


def _block_always_raises(stmts: Sequence[ast.stmt]) -> bool:
    return any(isinstance(stmt, ast.Raise) for stmt in stmts)


def _walk_guarded_getenv_raises(
    stmts: Sequence[ast.stmt],
    getenv_names: AbstractSet[str],
    inherited: Mapping[str, str],
    found: set[str],
) -> None:
    env_vars = dict(inherited)
    for stmt in stmts:
        if isinstance(stmt, ast.Assign):
            assigned = _nullable_env_call_name(stmt.value, getenv_names)
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    if assigned:
                        env_vars[target.id] = assigned
                    else:
                        env_vars.pop(target.id, None)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            assigned = (
                _nullable_env_call_name(stmt.value, getenv_names)
                if stmt.value is not None
                else None
            )
            if assigned:
                env_vars[stmt.target.id] = assigned
            else:
                env_vars.pop(stmt.target.id, None)
        elif isinstance(stmt, ast.Assert):
            if isinstance(stmt.test, ast.Name) and stmt.test.id in env_vars:
                found.add(env_vars[stmt.test.id])
            else:
                direct = _nullable_env_call_name(stmt.test, getenv_names)
                if direct:
                    found.add(direct)
        elif isinstance(stmt, ast.If):
            checked = _negated_env_var(stmt.test, env_vars, getenv_names)
            if checked and _block_always_raises(stmt.body):
                found.add(checked)
            _walk_guarded_getenv_raises(stmt.body, getenv_names, env_vars, found)
            _walk_guarded_getenv_raises(stmt.orelse, getenv_names, env_vars, found)
            for name in _assigned_names((*stmt.body, *stmt.orelse)):
                env_vars.pop(name, None)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            params = _parameter_names(stmt.args)
            scoped = {k: v for k, v in env_vars.items() if k not in params}
            _walk_guarded_getenv_raises(stmt.body, getenv_names, scoped, found)
        elif isinstance(stmt, ast.ClassDef):
            _walk_guarded_getenv_raises(stmt.body, getenv_names, {}, found)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            _walk_guarded_getenv_raises(stmt.body, getenv_names, env_vars, found)
        elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            _walk_guarded_getenv_raises(stmt.body, getenv_names, env_vars, found)
            _walk_guarded_getenv_raises(stmt.orelse, getenv_names, env_vars, found)
        elif isinstance(stmt, ast.Try):
            _walk_guarded_getenv_raises(stmt.body, getenv_names, env_vars, found)
            for handler in stmt.handlers:
                _walk_guarded_getenv_raises(handler.body, getenv_names, env_vars, found)
            _walk_guarded_getenv_raises(stmt.orelse, getenv_names, env_vars, found)
            _walk_guarded_getenv_raises(stmt.finalbody, getenv_names, env_vars, found)
        elif hasattr(ast, "Match") and isinstance(stmt, ast.Match):
            for case in stmt.cases:
                _walk_guarded_getenv_raises(case.body, getenv_names, env_vars, found)


def _parameter_names(args: ast.arguments) -> set[str]:
    names = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    if args.vararg is not None:
        names.add(args.vararg.arg)
    if args.kwarg is not None:
        names.add(args.kwarg.arg)
    return names


def _assigned_names(stmts: Sequence[ast.stmt]) -> set[str]:
    """Names bound by assignments in ``stmts``, nested blocks included but not nested
    function or class bodies."""
    names: set[str] = set()
    pending = list(stmts)
    while pending:
        stmt = pending.pop()
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(stmt, ast.Assign):
            names.update(t.id for t in stmt.targets if isinstance(t, ast.Name))
        elif isinstance(stmt, (ast.AnnAssign, ast.AugAssign)) and isinstance(
            stmt.target, ast.Name
        ):
            names.add(stmt.target.id)
        for field in ("body", "orelse", "finalbody"):
            pending.extend(getattr(stmt, field, None) or [])
        for handler in getattr(stmt, "handlers", None) or []:
            pending.extend(handler.body)
        for case in getattr(stmt, "cases", None) or []:
            pending.extend(case.body)
    return names


def _is_optional_annotation(annotation: ast.AST) -> bool:
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        return _is_none_expr(annotation.left) or _is_none_expr(annotation.right)
    if isinstance(annotation, ast.Subscript):
        base = _dotted_name(annotation.value).rsplit(".", 1)[-1]
        if base == "Optional":
            return True
        if base == "Union" and isinstance(annotation.slice, ast.Tuple):
            return any(_is_none_expr(elt) for elt in annotation.slice.elts)
        if base == "ClassVar":
            return True
    if isinstance(annotation, ast.Name) and annotation.id == "ClassVar":
        return True
    return False


def _is_none_expr(expr: ast.AST) -> bool:
    return isinstance(expr, ast.Constant) and expr.value is None


def _assigns_model_config(stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.Assign):
        return any(
            isinstance(target, ast.Name) and target.id == "model_config"
            for target in stmt.targets
        )
    return (
        isinstance(stmt, ast.AnnAssign)
        and isinstance(stmt.target, ast.Name)
        and stmt.target.id == "model_config"
        and stmt.value is not None
    )


def _extract_settings_env_prefix(cls: ast.ClassDef) -> str:
    for stmt in cls.body:
        if _assigns_model_config(stmt):
            if isinstance(stmt.value, ast.Call):
                for kw in stmt.value.keywords:
                    if (
                        kw.arg == "env_prefix"
                        and isinstance(kw.value, ast.Constant)
                        and isinstance(kw.value.value, str)
                    ):
                        return kw.value.value
            elif isinstance(stmt.value, ast.Dict):
                for key, val in zip(stmt.value.keys, stmt.value.values, strict=True):
                    if (
                        isinstance(key, ast.Constant)
                        and key.value == "env_prefix"
                        and isinstance(val, ast.Constant)
                        and isinstance(val.value, str)
                    ):
                        return val.value
        elif isinstance(stmt, ast.ClassDef) and stmt.name == "Config":
            for inner in stmt.body:
                if (
                    isinstance(inner, ast.Assign)
                    and any(
                        isinstance(target, ast.Name) and target.id == "env_prefix"
                        for target in inner.targets
                    )
                    and isinstance(inner.value, ast.Constant)
                    and isinstance(inner.value.value, str)
                ):
                    return inner.value.value
    return ""


def _pydantic_field_required_and_alias(
    value: ast.AST | None,
) -> tuple[bool, str | None]:
    if value is None:
        return True, None
    if not isinstance(value, ast.Call):
        return False, None
    func_tail = _dotted_name(value.func).rsplit(".", 1)[-1]
    if func_tail != "Field":
        return False, None
    alias: str | None = None
    has_default = False
    if value.args:
        first = value.args[0]
        if not (isinstance(first, ast.Constant) and first.value is Ellipsis):
            has_default = True
    for kw in value.keywords:
        if kw.arg in {"default", "default_factory"}:
            if not (
                kw.arg == "default"
                and isinstance(kw.value, ast.Constant)
                and kw.value.value is Ellipsis
            ):
                has_default = True
        elif (
            kw.arg in {"alias", "validation_alias"}
            and isinstance(kw.value, ast.Constant)
            and isinstance(kw.value.value, str)
        ):
            alias = kw.value.value
    return (not has_default), alias


def _python_base_settings_required(tree: ast.AST) -> set[str]:
    """Extract required (no-default, non-Optional) fields from Pydantic BaseSettings subclasses."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        base_tails = {_dotted_name(base).rsplit(".", 1)[-1] for base in node.bases}
        if "BaseSettings" not in base_tails:
            continue
        prefix = _extract_settings_env_prefix(node)
        for stmt in node.body:
            if not isinstance(stmt, ast.AnnAssign) or not isinstance(
                stmt.target, ast.Name
            ):
                continue
            field_name = stmt.target.id
            if field_name.startswith("_") or field_name == "model_config":
                continue
            if _is_optional_annotation(stmt.annotation):
                continue
            is_required, alias = _pydantic_field_required_and_alias(stmt.value)
            if not is_required:
                continue
            env_name = (alias if alias else f"{prefix}{field_name}").upper()
            if _is_user_env_name(env_name):
                found.add(env_name)
    return found


def _guarded_env_names_in_test(
    test: ast.AST,
    environ_names: AbstractSet[str],
    getenv_names: AbstractSet[str],
) -> set[str]:
    """Env names whose presence is checked by an ``if`` / ternary condition."""
    checked: set[str] = set()
    for node in ast.walk(test):
        if (
            isinstance(node, ast.Call)
            and _dotted_name(node.func) in getenv_names
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            checked.add(node.args[0].value)
        elif (
            isinstance(node, ast.Compare)
            and len(node.ops) == 1
            and isinstance(node.ops[0], (ast.In, ast.NotIn))
            and isinstance(node.left, ast.Constant)
            and isinstance(node.left.value, str)
            and len(node.comparators) == 1
            and _dotted_name(node.comparators[0]) in environ_names
        ):
            checked.add(node.left.value)
    return checked


def _test_is_negated(test: ast.AST) -> bool:
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return True
    return (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.NotIn)
    )


def _env_conditional_calls(tree: ast.AST) -> set[int]:
    """Ids of calls made only when an ``if`` on an env value picks their branch: the
    provider a fallback or a switch reaches is not a credential every run needs."""
    environ_names = {"os.environ"}
    getenv_names = {"os.getenv", "os.environ.get"}
    conditional: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.If, ast.IfExp)):
            continue
        if not _guarded_env_names_in_test(node.test, environ_names, getenv_names):
            continue
        branches = (
            (node.body, node.orelse)
            if isinstance(node, ast.IfExp)
            else (*node.body, *node.orelse)
        )
        for branch in branches:
            for sub in ast.walk(branch):
                if isinstance(sub, ast.Call):
                    conditional.add(id(sub))
    return conditional


def _condition_guarded_subscripts(
    tree: ast.AST,
    environ_names: AbstractSet[str],
    getenv_names: AbstractSet[str],
) -> set[ast.AST]:
    """Subscript nodes ``os.environ["NAME"]`` guarded by a surrounding ``If`` or ``IfExp``
    whose condition checks ``os.getenv("NAME")``, ``os.environ.get("NAME")``, or
    ``"NAME" in os.environ`` (even across multiple lines)."""
    guarded: set[ast.AST] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.IfExp):
            names = _guarded_env_names_in_test(node.test, environ_names, getenv_names)
            if not names:
                continue
            branch = node.orelse if _test_is_negated(node.test) else node.body
            for sub in ast.walk(branch):
                if (
                    isinstance(sub, ast.Subscript)
                    and _dotted_name(sub.value) in environ_names
                    and isinstance(sub.slice, ast.Constant)
                    and sub.slice.value in names
                ):
                    guarded.add(sub)
        elif isinstance(node, ast.If):
            names = _guarded_env_names_in_test(node.test, environ_names, getenv_names)
            if not names:
                continue
            branch = node.orelse if _test_is_negated(node.test) else node.body
            for stmt in branch:
                for sub in ast.walk(stmt):
                    if (
                        isinstance(sub, ast.Subscript)
                        and _dotted_name(sub.value) in environ_names
                        and isinstance(sub.slice, ast.Constant)
                        and sub.slice.value in names
                    ):
                        guarded.add(sub)
    return guarded


def _python_strict_fallback(text: str) -> set[str]:
    code = code_only("source.py", text)
    return {
        match.group(1)
        for match in _PYTHON_STRICT_ENV_FALLBACK_RE.finditer(code)
        if _is_user_env_name(match.group(1))
    }


def _python_strict_env_reads(tree: ast.AST) -> set[str]:
    nodes = list(ast.walk(tree))
    environ_names = {"os.environ"}
    getenv_names = {"os.getenv", "os.environ.get"}
    for node in nodes:
        if isinstance(node, ast.ImportFrom) and node.module == "os":
            for alias in node.names:
                local = alias.asname or alias.name
                if alias.name == "environ":
                    environ_names.add(local)
                    getenv_names.add(f"{local}.get")
                elif alias.name == "getenv":
                    getenv_names.add(local)

    augmented_targets = {
        node.target for node in nodes if isinstance(node, ast.AugAssign)
    }
    key_error_guarded = _key_error_guarded_nodes(tree) | _condition_guarded_subscripts(
        tree, environ_names, getenv_names
    )

    nullable_reads: set[tuple[int, str]] = set()
    for node in nodes:
        if (
            isinstance(node, ast.Call)
            and _dotted_name(node.func) in getenv_names
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            nullable_reads.add((node.lineno, node.args[0].value))
        elif (
            isinstance(node, ast.Compare)
            and len(node.ops) == 1
            and isinstance(node.ops[0], (ast.In, ast.NotIn))
            and isinstance(node.left, ast.Constant)
            and isinstance(node.left.value, str)
            and len(node.comparators) == 1
            and _dotted_name(node.comparators[0]) in environ_names
        ):
            nullable_reads.add((node.lineno, node.left.value))

    found: set[str] = set()
    for node in nodes:
        if (
            isinstance(node, ast.Subscript)
            and (isinstance(node.ctx, ast.Load) or node in augmented_targets)
            and node not in key_error_guarded
            and _dotted_name(node.value) in environ_names
            and isinstance(node.slice, ast.Constant)
            and isinstance(node.slice.value, str)
        ):
            name = node.slice.value
            if (node.lineno, name) not in nullable_reads and _is_user_env_name(name):
                found.add(name)

    guarded_raises: set[str] = set()
    if isinstance(tree, ast.Module):
        _walk_guarded_getenv_raises(tree.body, getenv_names, {}, guarded_raises)
    found.update(name for name in guarded_raises if _is_user_env_name(name))
    found.update(_python_base_settings_required(tree))
    return found


def _env_name_from_expr(expr: ast.AST) -> str | None:
    if (
        isinstance(expr, ast.Subscript)
        and _dotted_name(expr.value) == "os.environ"
        and isinstance(expr.slice, ast.Constant)
        and isinstance(expr.slice.value, str)
    ):
        return expr.slice.value
    return _nullable_env_call_name(expr, {"os.getenv", "os.environ.get"})


def _api_key_override(call: ast.Call) -> tuple[bool, str | None]:
    """Inspect ``api_key=...`` on a constructor call.

    Returns ``(handled, explicit_env_name)``:
    - ``(False, None)`` when no ``api_key=`` is given, or it is ``None`` or ``""``.
    - ``(True, NAME)`` when ``api_key=os.getenv("NAME")`` / ``os.environ["NAME"]``
      with no non-empty default.
    - ``(True, None)`` for any other value: a literal, a defaulted env read, or a
      key the agent loads some other way (settings, a vault, a function call).
    """
    for keyword in call.keywords:
        if keyword.arg != "api_key":
            continue
        value = keyword.value
        if isinstance(value, ast.Constant) and (
            value.value is None
            or (isinstance(value.value, str) and not value.value.strip())
        ):
            return False, None
        env_name = _env_name_from_expr(value)
        if env_name and _is_user_env_name(env_name):
            return True, env_name
        return True, None
    return False, None


def _has_vertex_enabled(call: ast.Call) -> bool:
    for keyword in call.keywords:
        if (
            keyword.arg == "vertexai"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value is True
        ):
            return True
    return False


def _choose_provider_names(
    primary: tuple[str, ...],
    alternatives: tuple[str, ...],
    existing: AbstractSet[str],
) -> set[str]:
    matched_alt = [name for name in alternatives if name in existing]
    if matched_alt:
        return set(matched_alt)
    return set(primary)


def _router_call_spec(
    call: ast.Call,
) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    provider: str | None = None
    for kw in call.keywords:
        if (
            kw.arg == "model_provider"
            and isinstance(kw.value, ast.Constant)
            and isinstance(kw.value.value, str)
        ):
            provider = kw.value.value.strip().lower()
            break
    if provider is None:
        model_expr: ast.AST | None = None
        for kw in call.keywords:
            if kw.arg == "model":
                model_expr = kw.value
                break
        if model_expr is None and call.args:
            model_expr = call.args[0]
        if isinstance(model_expr, ast.Constant) and isinstance(model_expr.value, str):
            raw = model_expr.value.strip().lower()
            for sep in (":", "/"):
                if sep in raw:
                    provider = raw.split(sep, 1)[0].strip()
                    break
    return _ROUTER_PROVIDER_ENV.get(provider or "")


def _python_sdk_signals(
    tree: ast.AST,
) -> tuple[set[str], list[tuple[tuple[str, ...], tuple[str, ...]]]]:
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".", 1)[0]
                aliases[local] = alias.name if alias.asname else local
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            for alias in node.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                aliases[local] = f"{module}.{alias.name}" if module else alias.name

    direct: set[str] = set()
    specs: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
    conditional = _env_conditional_calls(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or id(node) in conditional:
            continue
        dotted = _dotted_name(node.func)
        if not dotted:
            continue
        head, _, tail = dotted.partition(".")
        resolved = (
            f"{aliases[head]}.{tail}"
            if head in aliases and tail
            else aliases.get(head, dotted)
        )

        spec: tuple[tuple[str, ...], tuple[str, ...]] | None = None
        if resolved in _PYTHON_SDK_CONSTRUCTORS:
            if resolved in {
                "google.genai.Client",
                "langchain_google_genai.ChatGoogleGenerativeAI",
            } and _has_vertex_enabled(node):
                continue
            spec = _PYTHON_SDK_CONSTRUCTORS[resolved]
        elif resolved.startswith("livekit.plugins."):
            parts = resolved.split(".")
            if (
                len(parts) >= 4
                and parts[2] in _LIVEKIT_PLUGIN_ENV
                and parts[-1] in _LIVEKIT_PLUGIN_CONSTRUCTORS
            ):
                if parts[2] == "google" and _has_vertex_enabled(node):
                    continue
                spec = _LIVEKIT_PLUGIN_ENV[parts[2]]
        elif resolved.startswith("pipecat.services."):
            parts = resolved.split(".")
            if (
                len(parts) >= 4
                and parts[2] in _PIPECAT_SERVICE_ENV
                and parts[-1].endswith("Service")
            ):
                spec = _PIPECAT_SERVICE_ENV[parts[2]]
        elif resolved in _MODEL_ROUTER_CALLS:
            spec = _router_call_spec(node)

        if spec is None:
            continue

        handled, explicit_env = _api_key_override(node)
        if handled:
            if explicit_env:
                direct.add(explicit_env)
            continue
        specs.append(spec)

    return direct, specs


def _inside_js_condition(before: str) -> bool:
    opened = None
    for found in _JS_CONDITION_OPEN_RE.finditer(before):
        opened = found.end()
    if opened is None:
        return False
    tail = before[opened:]
    return tail.count("(") >= tail.count(")")


def _script_strict_env_reads(code: str) -> set[str]:
    found: set[str] = set()
    for match in _JS_PROCESS_ENV_RE.finditer(code):
        name = next((group for group in match.groups() if group), None)
        if not name or not _is_user_env_name(name):
            continue
        before = code[max(0, match.start() - 120) : match.start()]
        after = code[match.end() : match.end() + 16]
        if (
            _JS_GUARD_BEFORE_RE.search(before)
            or _inside_js_condition(before)
            or _JS_FALLBACK_AFTER_RE.match(after)
        ):
            continue
        found.add(name)
    for match in _JS_GUARD_THROW_RE.finditer(code):
        name = match.group(1) or match.group(2)
        if name and _is_user_env_name(name):
            found.add(name)
    return found


def _script_sdk_signals(
    code: str,
) -> list[tuple[tuple[str, ...], tuple[str, ...]]]:
    specs: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
    for import_re, call_re, primary, alternatives in _JS_SDK_SIGNALS:
        if import_re.search(code) and call_re.search(code):
            specs.append((primary, alternatives))
    return specs


def _compose_strict_env_reads(name: str, text: str) -> set[str]:
    if name.lower() not in _COMPOSE_FILENAMES:
        return set()
    code = code_only(name, text)
    return {
        match.group(1)
        for match in _COMPOSE_REQUIRED_RE.finditer(code)
        if _is_user_env_name(match.group(1))
    }


def _is_test_member_path(member_name: str) -> bool:
    path = "/" + member_name.lstrip("./").lower()
    if any(skip in path for skip in _TEST_PATH_SKIP_DIRS):
        return True
    filename = path.rsplit("/", 1)[-1]
    return (
        filename.startswith("test_")
        and filename.endswith(".py")
        or filename.endswith(_TEST_FILE_SUFFIXES)
    )


def _python_env_read_names(text: str) -> set[str]:
    return set(_PYTHON_ANY_ENV_READ_RE.findall(code_only("source.py", text)))


def _script_env_read_names(code: str) -> set[str]:
    return {
        next((group for group in match.groups() if group), "")
        for match in _JS_PROCESS_ENV_RE.finditer(code)
    } - {""}


def _python_signals(
    text: str,
) -> tuple[set[str], list[tuple[tuple[str, ...], tuple[str, ...]]]]:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return _python_strict_fallback(text), []
    try:
        strict = _python_strict_env_reads(tree)
    except RecursionError:
        strict = _python_strict_fallback(text)
    try:
        sdk_direct, specs = _python_sdk_signals(tree)
    except RecursionError:
        sdk_direct, specs = set(), []
    return strict | sdk_direct, specs


def _signals_from_texts(
    texts: Iterable[tuple[str, str]],
) -> tuple[set[str], list[tuple[tuple[str, ...], tuple[str, ...]]], set[str]]:
    direct: set[str] = set()
    specs: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
    read: set[str] = set()
    for name, text in texts:
        lower = name.lower()
        if lower.endswith(".py"):
            py_direct, py_specs = _python_signals(text)
            direct.update(py_direct)
            specs.extend(py_specs)
            read.update(_python_env_read_names(text))
        elif lower.endswith(_SCRIPT_SUFFIXES):
            code = code_only(name, text)
            direct.update(_script_strict_env_reads(code))
            specs.extend(_script_sdk_signals(code))
            read.update(_script_env_read_names(code))
        elif lower in _COMPOSE_FILENAMES:
            direct.update(_compose_strict_env_reads(name, text))
    return (
        {name for name in direct if _is_user_env_name(name)},
        list(dict.fromkeys(specs)),
        read,
    )


def _read_source_texts(
    archive: bytes,
    subfolder: str | None,
    skip: Callable[[str], bool] | None = None,
) -> list[tuple[str, str]] | None:
    """The agent's runtime files, read once; None when the archive is unreadable."""

    def skipped(member: str) -> bool:
        return _is_test_member_path(member) or (skip is not None and skip(member))

    try:
        return list(source_texts(archive, subfolder, skip=skipped))
    except (tarfile.TarError, OSError, EOFError):
        return None


def _add_sdk_names(
    required: set[str],
    specs: Iterable[tuple[tuple[str, ...], tuple[str, ...]]],
    existing_names: AbstractSet[str],
) -> None:
    for primary, alternatives in specs:
        if any(name in required for name in (*primary, *alternatives)):
            continue
        for name in _choose_provider_names(primary, alternatives, existing_names):
            if _is_user_env_name(name):
                required.add(name)


def _scan_folder_signals(
    archive: bytes,
    subfolder: str | None,
    skip: Callable[[str], bool] | None = None,
) -> _FolderSignals:
    if not archive:
        return _FolderSignals(direct_names=frozenset(), sdk_specs=())
    texts = _read_source_texts(archive, subfolder, skip)
    if texts is None:
        return _FolderSignals(direct_names=frozenset(), sdk_specs=())

    detected_connectors, _required_files, _scanned = source_credentials_from_texts(
        texts
    )
    direct = {
        alias
        for connector in detected_connectors
        for alias in CONNECTOR_ALIASES.get(connector, ())
        if _is_user_env_name(alias)
    }
    source_direct, specs, read = _signals_from_texts(texts)
    return _FolderSignals(
        direct_names=frozenset(direct | source_direct),
        sdk_specs=tuple(specs),
        read_names=frozenset(read),
    )


def _agent_scope_skip(
    subfolder: str, entry: str, others: Sequence[tuple[str, str]]
) -> Callable[[str], bool]:
    """Skip files that belong to another scanned agent: its folder (unless that folder
    holds this agent too), its entry file, and example or demo trees this agent is not
    in."""

    def norm(path: str) -> str:
        return path.removeprefix("./").removeprefix("source/").strip("/")

    own = norm(subfolder)
    own_entry = norm(entry)
    own_in_examples = any(part in _EXAMPLE_DIRS for part in own.split("/"))
    foreign_folders: set[str] = set()
    foreign_entries: set[str] = set()
    for other_folder, other_entry in others:
        folder = norm(other_folder)
        if folder and folder != own and not own.startswith(f"{folder}/"):
            foreign_folders.add(folder)
        candidate = norm(other_entry)
        if candidate and candidate != own_entry:
            foreign_entries.add(candidate)
            if folder and not candidate.startswith(f"{folder}/"):
                foreign_entries.add(f"{folder}/{candidate}")

    def skip(member: str) -> bool:
        path = norm(member)
        if path in foreign_entries:
            return True
        if any(path.startswith(f"{folder}/") for folder in foreign_folders):
            return True
        if own_in_examples:
            return False
        return any(part in _EXAMPLE_DIRS for part in path.split("/")[:-1])

    return skip


def detect_preflight_required_env_names(
    archive: bytes,
    *,
    subfolder: str | None = None,
    existing_names: Iterable[str] = (),
) -> list[str]:
    """Infer required environment variable names from non-test runtime files for
    hosted preflight (strict AST reads, guarded-getenv raises, Pydantic
    ``BaseSettings``, SDK constructors, and model routers)."""
    if not archive:
        return []
    texts = _read_source_texts(archive, subfolder)
    if texts is None:
        return []
    required, specs, _read = _signals_from_texts(texts)
    _add_sdk_names(required, specs, {str(name) for name in existing_names if name})
    return sorted(required)[:_MAX_ENV_NAMES]


def _resolve_required_names(
    signals: _FolderSignals, existing_names: AbstractSet[str]
) -> list[str]:
    required: set[str] = set(signals.direct_names)
    # A provider key listed only in .env.example is not required; the code has to read
    # it (nullably counts: a fallback chain) or use its SDK. An unreadable archive keeps
    # the listed provider keys, there being nothing better to go on.
    known_in_existing = {
        name
        for name in existing_names
        if name in LLM_PROVIDER_CREDENTIAL_NAMES
        and _is_user_env_name(name)
        and (signals.read_names is None or name in signals.read_names)
    }
    for group in _CREDENTIAL_ALIAS_GROUPS:
        present = [name for name in group if name in known_in_existing]
        if len(present) > 1:
            # Prefer a member already required directly; otherwise keep the canonical first alias.
            kept = [name for name in present if name in required] or [present[0]]
            for drop in present:
                if drop not in kept:
                    known_in_existing.discard(drop)
    required.update(known_in_existing)
    _add_sdk_names(required, signals.sdk_specs, existing_names)
    return sorted(required)[:_MAX_ENV_NAMES]


def detect_scan_required_env_names(
    archive: bytes,
    *,
    subfolder: str | None = None,
    env_names: Iterable[str] = (),
) -> list[str]:
    """Infer required environment variable names for one scanned agent."""
    existing = {str(name) for name in env_names if name}
    signals = _scan_folder_signals(archive, subfolder)
    return _resolve_required_names(signals, existing)


def enrich_scan_agents_required_env(
    archive: bytes, agents: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Attach ``required_env_names`` to each scanned agent and ensure every
    required name also appears in ``env_names`` (within the serializer cap)."""
    by_scope: dict[tuple[str, str], _FolderSignals] = {}
    enriched: list[dict[str, Any]] = []
    scopes = [
        (str(agent.get("subfolder") or ""), str(agent.get("entry") or ""))
        for agent in agents
    ]

    for index, agent in enumerate(agents):
        subfolder, entry = scopes[index]
        existing_list = [str(n) for n in (agent.get("env_names") or []) if n]
        existing_set = set(existing_list)
        preset_required = {
            str(n)
            for n in (agent.get("required_env_names") or [])
            if _is_user_env_name(str(n))
        }

        signals = by_scope.get((subfolder, entry))
        if signals is None:
            others = [scope for i, scope in enumerate(scopes) if i != index]
            signals = _scan_folder_signals(
                archive, subfolder or None, _agent_scope_skip(subfolder, entry, others)
            )
            by_scope[(subfolder, entry)] = signals

        required_set = preset_required | set(
            _resolve_required_names(signals, existing_set)
        )

        merged_env = list(existing_list)
        for name in sorted(required_set):
            if name not in existing_set and len(merged_env) < _MAX_ENV_NAMES:
                merged_env.append(name)
                existing_set.add(name)

        required_names = sorted(name for name in required_set if name in existing_set)
        enriched.append(
            {
                **agent,
                "env_names": merged_env,
                "required_env_names": required_names,
            }
        )

    return enriched
