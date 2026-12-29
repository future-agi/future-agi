"""Dynamic BM25-IDF Tool Router and O(1) Enterprise Connector Catalog Index.

Indexes catalog-listed connectors and tool schemas in memory with an inverted
BM25-IDF index for fast routing, estimated context-token savings, and strict
tenant allow/deny enforcement. Verification tiers and inline tool counts are
computed dynamically from ``connector_catalog/catalog.json`` rather than
hardcoded claims, and audited unreachable or placeholder/demo hosts are
excluded from default routing.
"""

from __future__ import annotations

import gzip
import heapq
import importlib.util
import json
import math
import re
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

INDEX_PATH = Path(__file__).resolve().parent / "connector_parity_index.json.gz"
CATALOG_BUNDLE_PATH = (
    Path(__file__).resolve().parents[1] / "connector_catalog" / "catalog.json.gz"
)
CATALOG_BUNDLE_FALLBACK_PATH = (
    Path(__file__).resolve().parents[1] / "connector_catalog" / "catalog.json"
)


def _load_unreachable_hosts_module():
    try:
        from agentcc.services import unreachable_hosts as mod

        return mod
    except Exception:
        mod_path = Path(__file__).resolve().parent / "unreachable_hosts.py"
        spec = importlib.util.spec_from_file_location(
            "_agentcc_unreachable_hosts", mod_path
        )
        if spec is None or spec.loader is None:
            raise
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


_UNREACHABLE = _load_unreachable_hosts_module()
_VERIFIED_TIERS = frozenset({"verified", "optimized"})


def _load_catalog_honesty_stats(
    bundle_path: Path = CATALOG_BUNDLE_PATH,
) -> dict[str, Any]:
    """Compute honest connector tier, inline tool, and reachability counts from catalog.json."""
    target = bundle_path
    if not target.exists():
        if target == CATALOG_BUNDLE_PATH and CATALOG_BUNDLE_FALLBACK_PATH.exists():
            target = CATALOG_BUNDLE_FALLBACK_PATH
        else:
            return {
                "bundle_loaded": False,
                "app_count": 0,
                "provider_count": 0,
                "verified_connector_count": 0,
                "inline_tool_count": 0,
                "app_tiers": {},
                "app_has_host_selector": set(),
                "rest_served_apps": set(),
            }
    try:
        if target.suffix == ".gz":
            with gzip.open(target, "rt", encoding="utf-8") as fh:
                raw = json.load(fh)
        else:
            raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {
            "bundle_loaded": False,
            "app_count": 0,
            "provider_count": 0,
            "verified_connector_count": 0,
            "inline_tool_count": 0,
            "app_tiers": {},
            "app_has_host_selector": set(),
            "rest_served_apps": set(),
        }
    apps = raw.get("apps") or []
    providers = raw.get("providers") or []
    tier_rank = {"listed": 0, "official": 1, "verified": 2, "optimized": 3}
    app_tiers: dict[str, str] = {}
    app_has_host_selector: set[str] = set()
    rest_served_apps: set[str] = set()
    served_rest_auth_kinds = {"api_key", "oauth2", "managed_vendor", "none"}
    inline_tool_count = 0
    for provider in providers:
        app_id = provider.get("app")
        if not isinstance(app_id, str):
            continue
        lifecycle_status = str(
            ((provider.get("lifecycle") or {}).get("status")) or "active"
        )
        auth_kind = str(((provider.get("auth") or {}).get("kind")) or "")
        if (
            provider.get("kind") == "rest"
            and lifecycle_status != "sunset"
            and auth_kind in served_rest_auth_kinds
            and _UNREACHABLE.rest_provider_demo_or_placeholder_host(provider) is None
            and _UNREACHABLE.rest_provider_unreachable_origin_host(provider) is None
        ):
            rest_served_apps.add(app_id)
        tier = str(((provider.get("quality") or {}).get("tier")) or "listed")
        prev = app_tiers.get(app_id)
        if prev is None or tier_rank.get(tier, -1) > tier_rank.get(prev, -1):
            app_tiers[app_id] = tier
        if _UNREACHABLE.provider_has_host_selector(provider):
            app_has_host_selector.add(app_id)
        items = (provider.get("tools") or {}).get("items") or []
        if isinstance(items, list):
            inline_tool_count += len(items)
    verified_connector_count = sum(
        1 for tier in app_tiers.values() if tier in _VERIFIED_TIERS
    )
    return {
        "bundle_loaded": True,
        "app_count": len(apps),
        "provider_count": len(providers),
        "verified_connector_count": verified_connector_count,
        "inline_tool_count": inline_tool_count,
        "app_tiers": app_tiers,
        "app_has_host_selector": app_has_host_selector,
        "rest_served_apps": rest_served_apps,
    }


def _connector_endpoint_status(
    conn: dict[str, Any], *, has_host_selector: bool = False
) -> str:
    """Classify a parity-index connector endpoint as reachable, unreachable, or placeholder_or_demo."""
    if has_host_selector:
        return "reachable"
    url = conn.get("mcpEndpoint") or conn.get("baseUrl") or ""
    host = _UNREACHABLE.extract_static_host(url)
    if not host:
        return "reachable"
    if _UNREACHABLE.is_unreachable_host(host):
        return "unreachable"
    if _UNREACHABLE.is_demo_or_placeholder_host(host):
        return "placeholder_or_demo"
    return "reachable"


_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "in",
        "into",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "this",
        "to",
        "via",
        "with",
        "my",
        "our",
        "your",
        "please",
        "can",
        "you",
    }
)
_FIELD_WEIGHTS = {
    "connector": 2.8,
    "tool_name": 3.2,
    "title": 2.2,
    "category": 1.6,
    "description": 1.2,
    "params": 0.9,
}
_BM25_K1 = 1.5
_BM25_B = 0.75


def _tokenize(text: str) -> list[str]:
    if not text:
        return []
    raw = _TOKEN_RE.findall(text.lower())
    out: list[str] = []
    for tok in raw:
        if len(tok) >= 2 and tok not in _STOPWORDS:
            out.append(tok)
            if len(tok) > 4 and tok.endswith("s") and not tok.endswith("ss"):
                out.append(tok[:-1])
    return out


def _estimate_tokens(obj: Any) -> int:
    return max(1, len(json.dumps(obj, separators=(",", ":"))) // 4)


@dataclass(frozen=True)
class IndexedTool:
    idx: int
    full_name: str
    connector_slug: str
    connector_name: str
    vertical: str
    vertical_label: str
    categories: tuple[str, ...]
    auth_scheme: str
    security_tier: str
    quality_tier: str
    verified: bool
    endpoint_status: str
    tool_name: str
    title: str
    description: str
    method: str
    path: str
    read_only: bool
    destructive: bool
    idempotent: bool
    posture: str
    input_schema: dict[str, Any]
    approx_tokens: int


class ConnectorToolRouter:
    """In-memory inverted-index BM25-IDF router over the catalog-listed connectors."""

    def __init__(
        self,
        payload: dict[str, Any],
        *,
        catalog_stats: dict[str, Any] | None = None,
    ) -> None:
        self.schema: str = payload["schema"]
        self.version: str = payload["version"]
        honesty = (
            catalog_stats
            if catalog_stats is not None
            else _load_catalog_honesty_stats()
        )
        app_tiers: dict[str, str] = honesty.get("app_tiers") or {}
        app_has_host_selector: set[str] = set(
            honesty.get("app_has_host_selector") or ()
        )
        rest_served_apps: set[str] = set(honesty.get("rest_served_apps") or ())

        self.catalog_listed_connector_count: int = int(
            honesty.get("app_count") or len(payload.get("connectors") or ())
        )
        self.catalog_provider_count: int = int(honesty.get("provider_count") or 0)
        self.verified_connector_count: int = int(
            honesty.get("verified_connector_count") or 0
        )
        self.catalog_inline_tool_count: int = int(honesty.get("inline_tool_count") or 0)

        self.connectors_by_slug: dict[str, dict[str, Any]] = {}
        self.endpoint_status_by_slug: dict[str, str] = {}
        self.tools: list[IndexedTool] = []
        self.tools_by_full_name: dict[str, IndexedTool] = {}
        self.vertical_counts: dict[str, int] = dict(payload.get("verticalCounts") or {})
        self.auth_scheme_counts: dict[str, int] = dict(
            payload.get("authSchemeCounts") or {}
        )

        # Inverted index: term -> list[(doc_idx, weighted_tf)]
        postings: dict[str, list[tuple[int, float]]] = defaultdict(list)
        doc_lengths: list[float] = []
        total_tokens = 0
        reachable_connectors = 0
        excluded_connectors = 0
        unserved_rest_connectors = 0
        reachable_tools = 0

        for conn in payload["connectors"]:
            slug = conn["slug"]
            quality_tier = app_tiers.get(slug, "listed")
            verified = quality_tier in _VERIFIED_TIERS
            endpoint_status = _connector_endpoint_status(
                conn, has_host_selector=(slug in app_has_host_selector)
            )
            self.endpoint_status_by_slug[slug] = endpoint_status
            if endpoint_status == "reachable":
                reachable_connectors += 1
            else:
                excluded_connectors += 1

            raw_tools = conn.get("tools") or []
            adapter_kind = conn["adapterKind"]
            bundle_loaded = honesty.get("bundle_loaded", True)
            if raw_tools and (
                not bundle_loaded
                or (rest_served_apps and slug not in rest_served_apps)
                or (bundle_loaded and not rest_served_apps)
            ):
                # Fail closed if the catalog bundle could not be parsed, and never
                # offer fabricated REST tools for vendor_mcp-only or unserved REST apps.
                indexed_tools: list[dict[str, Any]] = []
                adapter_kind = "mcp-remote"
                rest_runtime_served = False
                unserved_rest_connectors += 1
            else:
                indexed_tools = raw_tools
                rest_runtime_served = bool(raw_tools)

            # Never emit fabricated "tier1_verified" when catalog.json tier is unverified.
            honest_security_tier = (
                quality_tier if not verified else conn["securityTier"]
            )
            self.connectors_by_slug[slug] = {
                **conn,
                "adapterKind": adapter_kind,
                "tools": indexed_tools,
                "restRuntimeServed": rest_runtime_served,
                "securityTier": honest_security_tier,
                "qualityTier": quality_tier,
                "verified": verified,
                "endpointStatus": endpoint_status,
            }
            conn_tokens = _tokenize(f"{slug.replace('-', ' ')} {conn['name']}")
            cat_tokens = _tokenize(
                f"{conn['vertical']} {conn['verticalLabel']} {' '.join(conn.get('categories') or [])}"
            )
            for t in indexed_tools:
                idx = len(self.tools)
                full_name = f"{slug}__{t['name']}"
                approx = _estimate_tokens(
                    {
                        "name": full_name,
                        "description": t["description"],
                        "inputSchema": t["inputSchema"],
                    }
                )
                if endpoint_status == "reachable":
                    total_tokens += approx
                    reachable_tools += 1
                entry = IndexedTool(
                    idx=idx,
                    full_name=full_name,
                    connector_slug=slug,
                    connector_name=conn["name"],
                    vertical=conn["vertical"],
                    vertical_label=conn["verticalLabel"],
                    categories=tuple(conn.get("categories") or ()),
                    auth_scheme=conn["authScheme"],
                    security_tier=honest_security_tier,
                    quality_tier=quality_tier,
                    verified=verified,
                    endpoint_status=endpoint_status,
                    tool_name=t["name"],
                    title=t["title"],
                    description=t["description"],
                    method=t["method"],
                    path=t["path"],
                    read_only=bool(t["readOnly"]),
                    destructive=bool(t["destructive"]),
                    idempotent=bool(t["idempotent"]),
                    posture=t["posture"],
                    input_schema=t["inputSchema"],
                    approx_tokens=approx,
                )
                self.tools.append(entry)
                self.tools_by_full_name[full_name] = entry

                tf_map: dict[str, float] = defaultdict(float)
                for tok in conn_tokens:
                    tf_map[tok] += _FIELD_WEIGHTS["connector"]
                for tok in _tokenize(t["name"].replace("_", " ")):
                    tf_map[tok] += _FIELD_WEIGHTS["tool_name"]
                for tok in _tokenize(t["title"]):
                    tf_map[tok] += _FIELD_WEIGHTS["title"]
                for tok in cat_tokens:
                    tf_map[tok] += _FIELD_WEIGHTS["category"]
                for tok in _tokenize(t["description"]):
                    tf_map[tok] += _FIELD_WEIGHTS["description"]
                props = (t["inputSchema"] or {}).get("properties") or {}
                for pname, pspec in props.items():
                    pdesc = (
                        pspec.get("description", "") if isinstance(pspec, dict) else ""
                    )
                    for tok in _tokenize(f"{pname.replace('_', ' ')} {pdesc}"):
                        tf_map[tok] += _FIELD_WEIGHTS["params"]

                dl = sum(tf_map.values()) or 1.0
                doc_lengths.append(dl)
                for tok, tf in tf_map.items():
                    postings[tok].append((idx, tf))

        self.reachable_connector_count: int = reachable_connectors
        self.excluded_connector_count: int = excluded_connectors
        self.unserved_rest_connector_count: int = unserved_rest_connectors
        self.reachable_tool_count: int = reachable_tools
        self.total_catalog_tokens: int = total_tokens
        self._doc_lengths: list[float] = doc_lengths
        self._avg_dl: float = (
            (sum(doc_lengths) / len(doc_lengths)) if doc_lengths else 1.0
        )
        self._doc_norm: list[float] = [
            _BM25_K1 * (1.0 - _BM25_B + _BM25_B * (dl / self._avg_dl))
            for dl in doc_lengths
        ]
        self._slug_lower: list[str] = [t.connector_slug.lower() for t in self.tools]
        self._slug_spaced: list[str] = [s.replace("-", " ") for s in self._slug_lower]
        self._name_lower: list[str] = [t.connector_name.lower() for t in self.tools]
        self._tool_spaced: list[str] = [
            t.tool_name.replace("_", " ").lower() for t in self.tools
        ]
        n_docs = len(self.tools)
        self._idf: dict[str, float] = {}
        self._postings: dict[str, list[tuple[int, float]]] = {}
        for tok, plist in postings.items():
            df = len(plist)
            self._idf[tok] = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
            self._postings[tok] = plist

    def get_connector(self, slug: str) -> dict[str, Any] | None:
        return self.connectors_by_slug.get(slug)

    def get_tool(self, full_name: str) -> IndexedTool | None:
        return self.tools_by_full_name.get(full_name)

    def route(
        self,
        query: str,
        *,
        top_k: int = 8,
        vertical: str | None = None,
        allowed_connectors: set[str] | None = None,
        denied_tools: set[str] | None = None,
        read_only_only: bool = False,
        include_unreachable: bool = False,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        k = max(1, min(int(top_k), 50))
        q_tokens = _tokenize(query)
        scores: dict[int, float] = {}
        doc_norm = self._doc_norm
        k1_plus_1 = _BM25_K1 + 1.0

        if q_tokens:
            unique_q = list(dict.fromkeys(q_tokens))
            q_token_set = set(unique_q)
            for qtok in unique_q:
                plist = self._postings.get(qtok)
                if plist:
                    idf_k = self._idf[qtok] * k1_plus_1
                    for doc_idx, tf in plist:
                        scores[doc_idx] = scores.get(doc_idx, 0.0) + idf_k * (
                            tf / (tf + doc_norm[doc_idx])
                        )
                elif len(qtok) >= 4:
                    for term, term_plist in self._postings.items():
                        if term.startswith(qtok):
                            idf_k = self._idf[term] * 0.75 * k1_plus_1
                            for doc_idx, tf in term_plist:
                                scores[doc_idx] = scores.get(doc_idx, 0.0) + idf_k * (
                                    tf / (tf + doc_norm[doc_idx])
                                )
        else:
            q_token_set = set()

        lower_query = query.lower()
        slug_lower = self._slug_lower
        slug_spaced = self._slug_spaced
        name_lower = self._name_lower
        tool_spaced = self._tool_spaced
        tools = self.tools

        ranked: list[tuple[float, str, IndexedTool]] = []
        for doc_idx, score in scores.items():
            tool = tools[doc_idx]
            if not include_unreachable and tool.endpoint_status != "reachable":
                continue
            if vertical and tool.vertical != vertical:
                continue
            if (
                allowed_connectors is not None
                and tool.connector_slug not in allowed_connectors
            ):
                continue
            if denied_tools and (
                tool.full_name in denied_tools or tool.tool_name in denied_tools
            ):
                continue
            if read_only_only and not tool.read_only:
                continue
            sl = slug_lower[doc_idx]
            ss = slug_spaced[doc_idx]
            nl = name_lower[doc_idx]
            if sl in q_token_set or (ss != sl and ss in lower_query):
                score += 18.0
            elif len(nl) >= 3 and nl in lower_query:
                score += 16.0
            if tool_spaced[doc_idx] in lower_query:
                score += 6.0
            ranked.append((score, tool.full_name, tool))

        selected = heapq.nsmallest(k, ranked, key=lambda item: (-item[0], item[1]))
        selected_tokens = sum(t.approx_tokens for _, _, t in selected)
        reduction_pct = (
            round((1.0 - (selected_tokens / self.total_catalog_tokens)) * 100.0, 2)
            if self.total_catalog_tokens > 0
            else 0.0
        )
        latency_ms = round((time.perf_counter() - started) * 1000.0, 3)

        return {
            "query": query,
            "top_k": k,
            "latency_ms": latency_ms,
            "catalog_connectors": self.reachable_connector_count,
            "catalog_listed_connectors": self.catalog_listed_connector_count,
            "verified_connectors": self.verified_connector_count,
            "catalog_tools": self.reachable_tool_count,
            "catalog_inline_tools": self.catalog_inline_tool_count,
            "excluded_unreachable_connectors": self.excluded_connector_count,
            "unserved_rest_connector_count": self.unserved_rest_connector_count,
            "total_catalog_tokens": self.total_catalog_tokens,
            "routed_tokens": selected_tokens,
            "token_reduction_pct": reduction_pct,
            "matches": [
                {
                    "name": t.full_name,
                    "connector": t.connector_slug,
                    "connector_name": t.connector_name,
                    "vertical": t.vertical,
                    "vertical_label": t.vertical_label,
                    "tool": t.tool_name,
                    "title": t.title,
                    "description": t.description,
                    "method": t.method,
                    "path": t.path,
                    "read_only": t.read_only,
                    "destructive": t.destructive,
                    "idempotent": t.idempotent,
                    "posture": t.posture,
                    "auth_scheme": t.auth_scheme,
                    "security_tier": t.security_tier,
                    "quality_tier": t.quality_tier,
                    "verified": t.verified,
                    "endpoint_status": t.endpoint_status,
                    "score": round(score, 4),
                    "input_schema": t.input_schema,
                }
                for score, _, t in selected
            ],
        }

    def parity_summary(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "version": self.version,
            "connector_count": self.reachable_connector_count,
            "catalog_listed_connector_count": self.catalog_listed_connector_count,
            "catalog_provider_count": self.catalog_provider_count,
            "verified_connector_count": self.verified_connector_count,
            "unverified_connector_count": max(
                0, self.catalog_listed_connector_count - self.verified_connector_count
            ),
            "unreachable_or_placeholder_connector_count": self.excluded_connector_count,
            "unserved_rest_connector_count": self.unserved_rest_connector_count,
            "catalog_inline_tool_count": self.catalog_inline_tool_count,
            "tool_count": self.reachable_tool_count,
            "total_catalog_tokens": self.total_catalog_tokens,
            "verticals": self.vertical_counts,
            "auth_schemes": self.auth_scheme_counts,
        }


_ROUTER_LOCK = threading.Lock()
_ROUTER_HOLDER: list[ConnectorToolRouter | None] = [None]


def get_connector_tool_router() -> ConnectorToolRouter:
    router = _ROUTER_HOLDER[0]
    if router is not None:
        return router
    with _ROUTER_LOCK:
        router = _ROUTER_HOLDER[0]
        if router is None:
            with gzip.open(INDEX_PATH, "rb") as gz:
                payload = json.loads(gz.read().decode("utf-8"))
            router = ConnectorToolRouter(payload)
            _ROUTER_HOLDER[0] = router
        return router
