"""The Console's model list: every model an organization can run, and who pays.

One row per model the Console's run path can serve for the org, in the
gateway's own payer words, in the run path's order (agentcc-gateway
internal/server/handlers.go orgRouteFor):

- ``byok``: one of the org's own usable providers serves it.
- ``byos``: no own key serves it, and an account the person can use on the
  Connected Accounts page does.
- ``managed``: neither serves it, the org's Future AGI credits are on, and the
  managed catalog prices it.
"""

import re
from decimal import Decimal

import structlog
from django.core.cache import cache

from agentcc.services.gateway_client import GatewayClientError, get_gateway_client
from tfc.constants.levels import Level

logger = structlog.get_logger(__name__)

MAX_ROWS = 200
MAX_TOP = 12
CATALOG_CACHE_KEY = "agentcc:managed-models:catalog"
CATALOG_CACHE_SECONDS = 300

KNOWN_PROVIDER_NAMES = frozenset(
    {
        "openai",
        "anthropic",
        "google",
        "gemini",
        "vertex",
        "bedrock",
        "azure",
        "cohere",
        "groq",
        "mistral",
        "together",
        "fireworks",
        "deepinfra",
        "perplexity",
        "cerebras",
        "xai",
        "huggingface",
        "anyscale",
        "replicate",
        "openrouter",
        "deepseek",
        "vercel",
        "vercel-ai-gateway",
    }
)

# A key of these saved without a model list serves the gateway's Vercel catalog.
VERCEL_PROVIDERS = frozenset({"vercel", "vercel-ai-gateway"})

# The modes of the gateway's model listing that a chat can run.
_CHAT_MODES = frozenset({"chat", "completion", "language", "responses"})

# Providers of connected accounts: the sign-ins the gateway offers, and the
# clients they belong to. An organization's own OIDC app stays "custom".
CONNECTED_ACCOUNT_PROVIDER_NAMES = frozenset(
    {
        "claude-code",
        "github-copilot",
        "github-models",
        "kimi",
        "openai-codex",
        "qwen",
    }
)

# The vendor words the gateway reads as one provider when it looks for an
# account that serves "<vendor>/<model>" (agentcc-gateway
# internal/accountpool/router.go canonicalCatalogProvider).
_ACCOUNT_VENDORS = {
    alias: vendor
    for vendor, aliases in {
        "anthropic": ("anthropic-oauth", "claude", "claude-oauth"),
        "azure": ("azure-entra", "azure_ai", "azure_text"),
        "github-models": ("github", "github_copilot"),
        "google": ("google-oauth", "gemini", "vertex", "vertex_ai", "palm"),
        "kimi": ("kimi-oauth", "moonshot"),
        "openai": ("openai-codex", "openai-oidc", "codex", "chatgpt"),
        "openrouter": ("openrouter-oauth",),
        "qwen": ("qwen-oauth", "dashscope", "alibaba"),
        "xai": ("x-ai", "xai-oauth", "grok"),
    }.items()
    for alias in aliases
}

_NON_CHAT_SUFFIX = (
    r"(?:image|audio|realtime|transcribe|tts|embed|embedding|guard|video|search)"
)
# Names of models a chat cannot run, for a listing that does not say the mode.
# Search, audio and Gemini image models answer a chat, so they are not here.
_NON_CHAT_NAME_RE = re.compile(
    r"(?:^|[/-])(?:realtime|transcribe|tts|embed|embedding|guard|video|decider"
    r"|decisions?|happywan|live|rerank|seedance|seedream|stt|veo|voice|wan"
    r"|whisper)(?=[-.]|$)"
    r"|^(?!google/gemini-)(?:.*[/-])?image(?=[-.]|$)"
    r"|^(?:assemblyai|bfl|deepgram|elevenlabs|fish-audio|heygen|klingai|recraft"
    r"|topaz|voyage)/"
    # Video only.
    r"|^minimax/minimax-(?:h\d+(?:\.\d+)?(?:-max)?|max)$"
    # These score, classify or extract. They do not converse.
    r"|^(?:baseten|nace-ai)/"
    r"|^(?:convaiinnovations/laya|langchain/raven|liquid/d\d|modaic/mo"
    r"|scaledown/(?:extract|scaledown-classify)|subquadratic/subq-snap"
    r"|typesafe-ai/jev)(?=[-.]|$)",
    re.IGNORECASE,
)
_FLAGSHIP_VAR = rf"(?:-(?!mini\b|nano\b|{_NON_CHAT_SUFFIX}\b)[a-z]+(?:-(?!{_NON_CHAT_SUFFIX}\b)[a-z]+)*)?"
_ANY_VAR = rf"(?:-(?!{_NON_CHAT_SUFFIX}\b)[a-z]+(?:-(?!{_NON_CHAT_SUFFIX}\b)[a-z]+)*)?"
_DATE_TAIL = r"(?:-(?:\d{4}-\d{2}-\d{2}|\d{8}|\d{4}))?"
_VER_SEG = r"\d+(?:[.-]\d+)*"

# The curated "top" families, ordered so flagship frontier lines (including
# GPT-6, Gemini 4, Claude Fable, Claude Mythos, Grok, DeepSeek, Kimi, Llama,
# and Mistral Large) always occupy the attested 12 top slots before secondary
# mini/haiku/flash tiers fill remaining capacity.
TOP_FAMILIES = (
    re.compile(rf"^gpt-({_VER_SEG}{_FLAGSHIP_VAR}{_DATE_TAIL})$"),
    re.compile(rf"^claude-mythos-({_VER_SEG}{_ANY_VAR}{_DATE_TAIL})$"),
    re.compile(rf"^claude-fable-({_VER_SEG}{_ANY_VAR}{_DATE_TAIL})$"),
    re.compile(rf"^claude-sonnet-({_VER_SEG}{_ANY_VAR}{_DATE_TAIL})$"),
    re.compile(rf"^claude-opus-({_VER_SEG}{_ANY_VAR}{_DATE_TAIL})$"),
    re.compile(
        rf"^gemini-(?!.*-{_NON_CHAT_SUFFIX}\b)({_VER_SEG}-[a-z]+(?:-[a-z]+)*{_DATE_TAIL})$"
    ),
    re.compile(rf"^grok-({_VER_SEG}{_ANY_VAR}{_DATE_TAIL})$"),
    re.compile(rf"^deepseek-v({_VER_SEG}{_ANY_VAR}{_DATE_TAIL})$"),
    re.compile(rf"^kimi-k({_VER_SEG}{_ANY_VAR}{_DATE_TAIL})$"),
    re.compile(
        rf"^llama-(?!guard\b)({_VER_SEG}-(?:maverick|scout)(?:-[a-z]+)*{_DATE_TAIL})$"
    ),
    re.compile(rf"^mistral-large-({_VER_SEG}{_ANY_VAR}{_DATE_TAIL})$"),
    re.compile(rf"^gpt-({_VER_SEG}-mini{_DATE_TAIL})$"),
    re.compile(rf"^claude-haiku-({_VER_SEG}{_ANY_VAR}{_DATE_TAIL})$"),
    re.compile(
        rf"^gemini-(?!.*-{_NON_CHAT_SUFFIX}\b)({_VER_SEG}-flash(?:-[a-z]+)*{_DATE_TAIL})$"
    ),
)

_HYPHEN_ISO_DATE_RE = re.compile(
    r"^(.*?)-(20\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$"
)
_YYYYMMDD_RE = re.compile(r"^(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])$")
_YYMM_RE = re.compile(r"^(2[0-9])(0[1-9]|1[0-2])$")
_MMDD_RE = re.compile(r"^(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])$")
_NUM_SEG_RE = re.compile(r"^\d+(?:\.\d+)*$")


class ConsoleModelsUnavailable(Exception):
    """Raised when org providers or config cannot be read."""

    def __init__(self, status=503):
        super().__init__("console_models_unavailable")
        self.status = 502 if status == 502 else 503


def _has_credentials(cfg):
    return bool(
        cfg.get("api_key")
        or cfg.get("service_account_json")
        or (cfg.get("aws_access_key_id") and cfg.get("aws_secret_access_key"))
    )


_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}")


def _unassembled_providers(org_id, assembled_ids):
    from agentcc.models.provider_credential import AgentccProviderCredential

    unsure = {}  # type: ignore[var-annotated]
    rows = AgentccProviderCredential.no_workspace_objects.filter(
        organization_id=org_id, is_active=True, deleted=False
    ).values_list("provider_name", "models_list")
    for provider_name, models in rows:
        if not isinstance(provider_name, str) or provider_name in assembled_ids:
            continue
        ids = []
        for entry in models if isinstance(models, list) else []:
            value = entry.get("id") if isinstance(entry, dict) else entry
            if isinstance(value, str) and value:
                ids.append(value)
        unsure.setdefault(provider_name, []).extend(ids)
    return unsure


def _usable_org_providers(org_id):
    from agentcc.services.config_push import _assemble_providers

    assembled = _assemble_providers(org_id) or {}
    usable = {}
    for provider_id, cfg in assembled.items():
        if not isinstance(cfg, dict):
            continue
        if cfg.get("enabled") is not True or not _has_credentials(cfg):
            continue
        models = cfg.get("models") or []
        usable[str(provider_id)] = [m for m in models if isinstance(m, str) and m]
    unsure = _unassembled_providers(org_id, set(assembled))
    return usable, unsure


def _known_provider_names():
    try:
        from agentcc.services.provider_validation import KNOWN_PROVIDER_NAMES as names

        return names | KNOWN_PROVIDER_NAMES
    except ImportError:
        return KNOWN_PROVIDER_NAMES


def _provider_label(provider_id):
    return provider_id if provider_id in _known_provider_names() else "custom"


def _account_provider_label(provider):
    name = provider.strip().lower()
    return name if name in CONNECTED_ACCOUNT_PROVIDER_NAMES else _provider_label(name)


def _account_vendor(name):
    name = name.strip().lower()
    return _ACCOUNT_VENDORS.get(name, name)


def _runs_a_chat(model, mode):
    if mode:
        return mode in _CHAT_MODES
    return _NON_CHAT_NAME_RE.search(model) is None


def _vercel_catalog_models(client, org_id, providers, model_map):
    """What the org's Vercel keys without a model list serve, and why not.

    The gateway lists such a key with its Vercel catalog and routes a call there
    after every provider that names the model itself, so a model one of those
    lists is left out here. Returns ``({provider: {model: details}}, error)``,
    the details in the managed catalog's words.
    """
    unlisted = {
        provider_id
        for provider_id, models in providers.items()
        if not models and provider_id.lower() in VERCEL_PROVIDERS
    }
    if not unlisted:
        return {}, None
    try:
        listing = client.get_org_models(org_id)
        entries = listing["data"]
    except GatewayClientError as error:
        logger.warning("console_models_vercel_unavailable", org_id=org_id)
        return {}, _source_error(error)
    except (KeyError, TypeError, ValueError):
        logger.warning("console_models_vercel_unreadable", org_id=org_id)
        return {}, _source_error(GatewayClientError("Invalid gateway response.", 502))
    found = {}  # type: ignore[var-annotated]
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict) or entry.get("owned_by") not in unlisted:
            continue
        model = entry.get("id")
        if (
            not isinstance(model, str)
            or not _runs_a_chat(model, entry.get("mode"))
            or model.endswith("-batch")
            or _byok_provider(model, providers, model_map) is not None
        ):
            continue
        prices = entry.get("pricing")
        prices = prices if isinstance(prices, dict) else {}
        vendor, sep, _ = model.partition("/")
        found.setdefault(entry["owned_by"], {})[model] = {
            "vendor": vendor if sep else None,
            "created": entry.get("created") or None,
            "input_per_mtok": prices.get("input_per_m_tokens"),
            "output_per_mtok": prices.get("output_per_m_tokens"),
            "context_length": entry.get("max_input_tokens"),
        }
    return found, None


def _add_account_model(rows, item, model_id, provider):
    """Put one model of the person's connected accounts into ``rows``.

    The gateway asks the org's own keys first, then connected accounts, then
    Future AGI credits. So an account takes over the row that credits would pay
    for and is only another payer of an own key's. An account of ``anthropic``
    that serves ``claude-x`` also answers for ``anthropic/claude-x``: the two are
    one row, except next to an own key's, where the bare ID is the only one that
    reaches the account.
    """
    same = [model_id] if model_id in rows else []
    if "/" not in model_id:
        vendor = _account_vendor(provider)
        for other, row in rows.items():
            prefix, sep, bare = other.partition("/")
            if (
                sep
                and row["billing_mode"] != "byok"
                and _account_vendor(prefix) == vendor
                and _equal_fold(bare, model_id)
            ):
                same.append(other)
    label = _account_provider_label(provider)
    for other in same:
        row = rows[other]
        row["payers"] = sorted({*row["payers"], "byos"})
        if row["billing_mode"] == "managed":
            row.update(
                billing_mode="byos",
                provider=label,
                priced=False,
                input_per_mtok_usd=None,
                output_per_mtok_usd=None,
            )
    if not same:
        rows[model_id] = _row(
            model_id,
            item.get("name"),
            label,
            item.get("vendor"),
            "byos",
            ["byos"],
            (0.0, 0.0),
            item.get("context_length"),
        )


def _org_settings(organization):
    from agentcc.models.org_config import AgentccOrgConfig

    active = AgentccOrgConfig.no_workspace_objects.filter(
        organization=organization, is_active=True, deleted=False
    ).first()
    if active is None:
        return False, {}
    credits_on = bool((getattr(active, "managed_models", None) or {}).get("enabled"))
    model_map = active.model_map if isinstance(active.model_map, dict) else {}
    return credits_on, model_map


_ASCII_FOLD_PARTNERS = {"k": "\u212a", "s": "\u017f"}


def _fold_set(char):
    seen, todo = {char}, [char]
    while todo:
        current = todo.pop()
        for other in (current.lower(), current.upper(), current.casefold()):
            if len(other) == 1 and other not in seen:
                seen.add(other)
                todo.append(other)
    return seen


def _chars_fold(a, b):
    if a == b:
        return True
    if a.isascii() and b.isascii():
        return a.lower() == b.lower()
    if a.isascii() or b.isascii():
        ascii_char, other = (a, b) if a.isascii() else (b, a)
        return _ASCII_FOLD_PARTNERS.get(ascii_char.lower()) == other
    return bool(_fold_set(a) & _fold_set(b))


def _equal_fold(left, right):
    return len(left) == len(right) and all(
        _chars_fold(a, b) for a, b in zip(left, right, strict=True)
    )


def _redirected(model, providers, model_map):
    mapped = model_map.get(model)
    if not isinstance(mapped, str) or mapped not in providers:
        return False
    listed = providers[mapped]
    return len(listed) == 1 and not _model_matches(listed[0], model, mapped)


def _model_matches(listed, requested, provider_id):
    if listed == requested:
        return True
    prefix, sep, bare = requested.partition("/")
    return bool(sep and prefix) and _equal_fold(prefix, provider_id) and listed == bare


def _byok_provider(model, providers, model_map):
    mapped = model_map.get(model)
    if isinstance(mapped, str) and mapped in providers:
        return mapped
    prefix, sep, _ = model.partition("/")
    if sep and prefix:
        for provider_id in sorted(providers):
            if _equal_fold(prefix, provider_id) and any(
                _model_matches(m, model, provider_id) for m in providers[provider_id]
            ):
                return provider_id
    for provider_id in sorted(providers):
        if any(_model_matches(m, model, provider_id) for m in providers[provider_id]):
            return provider_id
    return None


def _error_code(error):
    return getattr(error, "code", None) or getattr(error, "error_code", "gateway_error")


def _source_error(error):
    return {
        "code": _error_code(error),
        "message": getattr(
            error, "public_message", "The gateway service is temporarily unavailable."
        ),
    }


def _catalog(client):
    try:
        data = cache.get(CATALOG_CACHE_KEY)
    except Exception:  # noqa: BLE001 - boundary exception handling
        data = None
    if data is None:
        data = client.get_catalog()
        try:
            cache.set(CATALOG_CACHE_KEY, data, CATALOG_CACHE_SECONDS)
        except Exception:  # noqa: BLE001 - boundary exception handling
            logger.info("console_models_catalog_cache_unavailable")
    return data


def _number(value):
    return (
        value
        if isinstance(value, (int, float)) and not isinstance(value, bool)
        else None
    )


def _row(model, name, provider, vendor, billing_mode, payers, prices, context_length):
    input_price, output_price = prices
    priced = bool(input_price and output_price and input_price > 0 and output_price > 0)
    return {
        "model": model,
        "name": name or model,
        "provider": provider,
        "vendor": vendor or None,
        "billing_mode": billing_mode,
        "payers": payers,
        "priced": priced,
        "input_per_mtok_usd": input_price if priced else None,
        "output_per_mtok_usd": output_price if priced else None,
        "cached_input_per_mtok_usd": None,
        "context_length": context_length if isinstance(context_length, int) else None,
        "top": False,
        "top_rank": None,
    }


def _parse_version_key(tail):
    """Compare undated BYOK tails semantically, keeping YYMM/MMDD/YYYYMMDD as dates."""
    date_tuple = (0, 0)
    iso_match = _HYPHEN_ISO_DATE_RE.match(tail)
    if iso_match:
        tail = iso_match.group(1)
        date_tuple = (
            1,
            int(f"{iso_match.group(2)}{iso_match.group(3)}{iso_match.group(4)}"),
        )

    ver_tokens = []
    for part in tail.split("-"):
        if not part:
            continue
        if _YYYYMMDD_RE.fullmatch(part):
            date_tuple = max(date_tuple, (1, int(part)))
        elif _YYMM_RE.fullmatch(part):
            date_tuple = max(date_tuple, (1, 20000000 + int(part) * 100))
        elif _MMDD_RE.fullmatch(part):
            date_tuple = max(date_tuple, (0, int(part)))
        elif _NUM_SEG_RE.fullmatch(part):
            ver_tokens.extend(part.split("."))

    if not ver_tokens:
        return (0, (0, Decimal(0), ()), date_tuple)
    major = int(ver_tokens[0])
    minor = Decimal(f"0.{ver_tokens[1]}") if len(ver_tokens) >= 2 else Decimal(0)
    rest = tuple(int(s) for s in ver_tokens[2:])
    return (1, (major, minor, rest), date_tuple)


def _is_chat_candidate(info):
    if not isinstance(info, dict) or not info:
        return True
    output_modalities = info.get("output_modalities")
    if isinstance(output_modalities, list) and output_modalities:
        return "text" in output_modalities
    modality = info.get("modality")
    if isinstance(modality, str) and "->" in modality:
        _, _, outputs = modality.partition("->")
        return "text" in outputs.lower()
    return True


def _mark_top(rows, created_by_model=None, info_by_model=None):
    created_map = created_by_model or {}
    info_map = info_by_model or {}
    picked = []
    picked_ids = set()

    for family in TOP_FAMILIES:
        candidates = []
        for row in rows:
            model_id = row["model"]
            if model_id in picked_ids or not _is_chat_candidate(info_map.get(model_id)):
                continue
            match = family.match(model_id.rsplit("/", 1)[-1])
            if match:
                candidates.append((match.group(1), row))
        if not candidates:
            continue

        all_dated = all(
            isinstance(created_map.get(row["model"]), (int, float))
            and not isinstance(created_map.get(row["model"]), bool)
            and created_map[row["model"]] > 0
            for _, row in candidates
        )
        if all_dated:
            _, chosen = max(
                candidates,
                key=lambda item: (
                    created_map[item[1]["model"]],
                    _parse_version_key(item[0]),
                    1 if item[1]["billing_mode"] == "byok" else 0,
                    item[1]["model"],
                ),
            )
        else:
            _, chosen = max(
                candidates,
                key=lambda item: (
                    _parse_version_key(item[0]),
                    created_map.get(item[1]["model"]) or 0,
                    1 if item[1]["billing_mode"] == "byok" else 0,
                    item[1]["model"],
                ),
            )
        picked.append(chosen)
        picked_ids.add(chosen["model"])
        if len(picked) == MAX_TOP:
            break

    for rank, row in enumerate(picked, start=1):
        row["top"] = True
        row["top_rank"] = rank


def list_console_models(organization, workspace=None, *, user=None):
    """Return the organization Console model list including BYOS models."""
    del workspace
    org_id = str(organization.id)
    client = get_gateway_client()

    try:
        credits_on, model_map = _org_settings(organization)
        providers, unsure = _usable_org_providers(org_id)
    except Exception:  # noqa: BLE001 - boundary exception handling
        logger.warning("console_models_org_unavailable", org_id=org_id)
        raise ConsoleModelsUnavailable(503) from None

    managed = {
        "available": False,
        "enabled": credits_on,
        "balance_usd": None,
        "markup_percent": None,
        "error": None,
    }
    catalog_models = []
    try:
        from agentcc.services.managed_models_default import (
            hosted_managed_models_deployment,
        )

        credits = client.get_org_credits(org_id)
        effective_enabled = hosted_managed_models_deployment() or credits_on
        managed.update(
            available=True,
            enabled=effective_enabled,
            balance_usd=_number(credits.get("balance_usd")),
            markup_percent=_number(credits.get("markup_percent")),
        )
        credits_on = effective_enabled
        catalog = _catalog(client)
        if catalog.get("available") is False:
            managed["available"] = False
            managed["enabled"] = False
            credits_on = False
        else:
            catalog_models = [
                m for m in catalog.get("models") or [] if isinstance(m, dict)
            ]
    except GatewayClientError as error:
        if not (
            error.status_code == 404 and _error_code(error) == "managed_models_disabled"
        ):
            managed["available"] = False
            managed["error"] = _source_error(error)
        else:
            managed["available"] = False
            managed["enabled"] = False
            credits_on = False

    catalog_by_id = {
        m.get("id"): m for m in catalog_models if isinstance(m.get("id"), str)
    }
    catalog_by_model = {}  # type: ignore[var-annotated]
    for key in sorted(catalog_by_id):  # type: ignore[type-var]
        prefix, sep, bare = key.partition("/")  # type: ignore[union-attr]
        if sep and prefix and bare:
            catalog_by_model.setdefault(bare, []).append((prefix, catalog_by_id[key]))

    def prefixed_details(model, provider_id):
        for prefix, details in catalog_by_model.get(model, ()):
            if _equal_fold(prefix, provider_id):
                return details
        return None

    rows = {}
    created_by_model = {}
    info_by_model = {}

    from_vercel, byok_error = _vercel_catalog_models(
        client, org_id, providers, model_map
    )
    vercel_details = {}
    for provider_id, details in from_vercel.items():
        vercel_details.update(details)
        providers = {**providers, provider_id: list(details)}

    listed = {}  # type: ignore[var-annotated]
    for provider_id in sorted(providers):
        for model in providers[provider_id]:
            listed.setdefault(model, provider_id)
    for model in listed:
        if ":batch" in model or not _showable(model):
            continue
        if _redirected(model, providers, model_map):
            continue
        provider_id = _byok_provider(model, providers, model_map)
        if provider_id is None:
            continue
        info = (
            catalog_by_id.get(model)
            or prefixed_details(model, provider_id)
            or vercel_details.get(model)
            or {}
        )
        if _number(info.get("created")) is not None:
            created_by_model[model] = info["created"]
        if info:
            info_by_model[model] = info
        payers = (
            ["byok", "managed"]
            if (
                credits_on
                and model in catalog_by_id
                and _billed(catalog_by_id[model]) is not None
            )
            else ["byok"]
        )
        rows[model] = _row(
            model,
            info.get("name"),
            _provider_label(provider_id),
            info.get("vendor"),
            "byok",
            payers,
            (_number(info.get("input_per_mtok")), _number(info.get("output_per_mtok"))),
            info.get("context_length"),
        )

    if credits_on and managed["available"]:
        for model_id, info in catalog_by_id.items():
            if ":batch" in model_id or model_id in rows or not _showable(model_id):  # type: ignore[operator]
                continue
            if _redirected(model_id, providers, model_map):
                continue
            billed = _billed(info)
            if billed is None:
                continue
            if model_map.get(model_id) in unsure or (
                _byok_provider(model_id, unsure, {}) is not None
            ):
                continue
            if _number(info.get("created")) is not None:
                created_by_model[model_id] = info["created"]
            info_by_model[model_id] = info
            provider_id = _byok_provider(model_id, providers, model_map)
            if provider_id is not None:
                rows[model_id] = _row(
                    model_id,
                    info.get("name"),
                    _provider_label(provider_id),
                    info.get("vendor"),
                    "byok",
                    ["byok", "managed"],
                    (
                        _number(info.get("input_per_mtok")),
                        _number(info.get("output_per_mtok")),
                    ),
                    info.get("context_length"),
                )
                continue
            raw_managed_provider = str(info.get("provider") or "")
            is_managed_vercel = "vercel" in raw_managed_provider.lower()
            if is_managed_vercel and (
                str(model_id or "").lower().startswith("vercel/")
                or str(info.get("vendor") or "").strip().lower() == "vercel"
            ):
                continue
            rows[model_id] = _row(
                model_id,
                info.get("name"),
                "future_agi" if is_managed_vercel else raw_managed_provider,
                info.get("vendor"),
                "managed",
                ["managed"],
                billed,
                info.get("context_length"),
            )

    byos = {"available": False, "providers": [], "error": None}
    try:
        level = (
            user.get_membership_level(organization) or 0
            if user and hasattr(user, "get_membership_level")
            else 0
        )
        headers = {
            "X-Org-Id": org_id,
            "X-Account-Pool-User-Id": str(user.pk)
            if user and getattr(user, "pk", None) is not None
            else "workspace",
            "X-Account-Pool-Role": (
                (
                    "owner"
                    if level >= Level.OWNER
                    else "admin"
                    if level >= Level.ADMIN
                    else "member"
                )
                if user and hasattr(user, "get_membership_level")
                else "workspace"
            ),
        }
        response = client.account_pools_request(
            "GET", "/-/account-pools/models", headers=headers
        )
        status_code = response[0] if isinstance(response, tuple) else 200
        pool = response[1] if isinstance(response, tuple) else response
        if isinstance(status_code, int) and status_code >= 400:
            error_obj = pool.get("error") if isinstance(pool, dict) else None
            byos["error"] = (
                error_obj.get("code")
                if isinstance(error_obj, dict) and error_obj.get("code")
                else f"gateway_http_{status_code}"
            )
        pool_models = pool.get("models", []) if isinstance(pool, dict) else []
        pool_providers = set()
        for item in pool_models if isinstance(pool_models, list) else []:
            if not isinstance(item, dict):
                continue
            model_id = item.get("model") or item.get("id")
            if not isinstance(model_id, str) or not _showable(model_id):
                continue
            provider = str(item.get("provider") or model_id.split("/", 1)[0])
            pool_providers.add(provider)
            _add_account_model(rows, item, model_id, provider)
        byos = {
            "available": bool(pool_models),
            "providers": sorted({_account_provider_label(p) for p in pool_providers}),
            "error": byos.get("error"),
        }
    except Exception as exc:  # noqa: BLE001 - optional BYOS mirror
        byos["error"] = type(exc).__name__
    ordered = list(rows.values())
    _mark_top(ordered, created_by_model=created_by_model, info_by_model=info_by_model)
    # A whole catalog follows what the org named and what the person connected, so
    # that the row limit cuts the catalog first.
    ordered.sort(
        key=lambda r: (
            0 if r["top"] else 1,
            r["top_rank"] or 0,
            0
            if r["billing_mode"] == "byok" and r["model"] not in vercel_details
            else {"byos": 1, "byok": 2}.get(r["billing_mode"], 3),
            (r["vendor"] or "").lower(),
            r["name"].lower(),
            r["model"],
        )
    )
    return {
        "sources": {
            "byok": {
                "available": bool(providers),
                "providers": sorted({_provider_label(p) for p in providers}),
                "error": byok_error,
            },
            "managed": managed,
            "byos": byos,
        },
        "models": ordered[:MAX_ROWS],
        "total": len(ordered),
        "truncated": len(ordered) > MAX_ROWS,
    }


def _billed(info):
    billed_in = _number(info.get("billed_input_per_mtok"))
    billed_out = _number(info.get("billed_output_per_mtok"))
    if billed_in is None or billed_out is None or billed_in <= 0 or billed_out <= 0:
        return None
    return billed_in, billed_out


_ROUTER_NAMES = frozenset({"auto", "agentcc/auto", "omega-default", "omega/auto"})


def _showable(model):
    if not _MODEL_ID.fullmatch(model) or "://" in model:
        return False
    if model.rsplit("/", 1)[-1].casefold() == "auto":
        return False
    return model.casefold() not in _ROUTER_NAMES
