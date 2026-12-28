"""Metadata-only Hugging Face / GitHub / Harbor upstream discovery & health sources."""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import posixpath
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any, Final

import structlog

from simulate.services.env_hub.importers.contracts import (
    REPO_RE,
    SHA40_RE,
    Ecosystem,
    HeadResult,
    HeadStatus,
    SourceKind,
    UpstreamErrorCode,
    UpstreamIndexError,
    UpstreamProbe,
    UpstreamRef,
    UpstreamSource,
)
from simulate.services.env_hub.importers.tiers import normalize_spdx
from simulate.services.env_hub.licenses import LicenseHosting, evaluate_licenses

logger = structlog.get_logger(__name__)

__all__ = [
    "ALLOWED_METADATA_HOSTS",
    "CURATED_GITHUB_DIRECTORIES",
    "CURATED_HF_QUERIES",
    "FEATURED_UPSTREAM_REPOS",
    "HARBOR_REGISTRY_URL",
    "FeaturedSeed",
    "GitHubDirectorySource",
    "GitHubDirectorySpec",
    "HarborRegistrySource",
    "HfOrgDiscoverySource",
    "HfOrgQuery",
    "HfUpstreamSource",
    "get_bulk_discovery_sources",
    "get_default_sources",
]

ALLOWED_METADATA_HOSTS: Final[frozenset[str]] = frozenset(
    {
        "huggingface.co",
        "api.github.com",
        "raw.githubusercontent.com",
    }
)
HARBOR_REGISTRY_URL: Final[str] = (
    "https://raw.githubusercontent.com/laude-institute/harbor/main/registry.json"
)
_HARBOR_REGISTRY_REPO: Final[str] = "laude-institute/harbor"
_MAX_METADATA_BYTES: Final[int] = 2 * 1024 * 1024
_MAX_REGISTRY_BYTES: Final[int] = 25 * 1024 * 1024
_DEFAULT_TIMEOUT_S: Final[float] = 15.0
_MAX_REDIRECT_HOPS: Final[int] = 5
_REDIRECT_STATUS_CODES: Final[frozenset[int]] = frozenset({301, 302, 303, 307, 308})
_DEFAULT_HF_PAGE_SIZE: Final[int] = 100
_DEFAULT_MAX_PAGES: Final[int] = 50
_HF_DATASET_EXPAND_QUERY: Final[str] = (
    "expand[]=sha&expand[]=cardData&expand[]=tags"
    "&expand[]=gated&expand[]=private&expand[]=downloads&expand[]=likes"
)
_LINK_NEXT_RE: Final[re.Pattern[str]] = re.compile(
    r'<([^>]+)>\s*;\s*[^,]*\brel="?next"?', re.IGNORECASE
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Disable automatic urllib redirect following so every hop is manually validated."""

    def redirect_request(  # type: ignore[override]
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        return None


@dataclass(frozen=True)
class FeaturedSeed:
    ecosystem: Ecosystem
    source_kind: SourceKind
    repo: str
    domain: str
    featured: bool = True
    title: str = ""
    summary: str = ""
    subpath: str = ""


@dataclass(frozen=True)
class HfOrgQuery:
    ecosystem: Ecosystem
    source_kind: SourceKind = SourceKind.HF_DATASET
    author: str | None = None
    search: str | None = None
    domain: str = "general"
    official: bool = True
    featured_min_downloads: int = 100
    featured_min_likes: int = 5
    max_items: int | None = None


@dataclass(frozen=True)
class GitHubDirectorySpec:
    ecosystem: Ecosystem
    repo: str
    root_dir: str
    domain: str = "general"
    branch: str = ""
    featured: bool = True
    featured_subpaths: tuple[str, ...] = ()
    exclude_names: frozenset[str] = frozenset(
        {
            "__pycache__",
            "common",
            "docs",
            "scripts",
            "shared",
            "templates",
            "tests",
            "utils",
        }
    )


FEATURED_UPSTREAM_REPOS: Final[tuple[FeaturedSeed, ...]] = (
    FeaturedSeed(
        ecosystem=Ecosystem.HARBOR,
        source_kind=SourceKind.HF_DATASET,
        repo="FineEnvs/MiMo-V2.6-RL-harbor-code",
        domain="software_engineering",
        featured=True,
        title="MiMo V2.6 RL Harbor Code",
        summary="Harbor-packaged coding tasks from MiMo V2.6 RL.",
    ),
    FeaturedSeed(
        ecosystem=Ecosystem.HARBOR,
        source_kind=SourceKind.HF_DATASET,
        repo="harborframework/terminal-bench-2.0",
        domain="software_engineering",
        featured=True,
        title="Terminal-Bench 2.0 (Harbor)",
        summary="Official Harbor terminal software engineering benchmark tasks.",
    ),
    FeaturedSeed(
        ecosystem=Ecosystem.MIMO,
        source_kind=SourceKind.HF_DATASET,
        repo="XiaomiMiMo/MiMo-V2.6-RL-oss",
        domain="coding",
        featured=True,
        title="MiMo V2.6 RL OSS",
        summary="Multi-domain verifiable RL tasks from XiaomiMiMo.",
    ),
    FeaturedSeed(
        ecosystem=Ecosystem.NEMO_GYM,
        source_kind=SourceKind.HF_DATASET,
        repo="nvidia/Nemotron-RL-math-OpenMathReasoning",
        domain="math",
        featured=True,
        title="Nemotron RL Math",
        summary="NeMo Gym verifiable math reasoning dataset.",
    ),
    FeaturedSeed(
        ecosystem=Ecosystem.NEMO_GYM,
        source_kind=SourceKind.GITHUB,
        repo="NVIDIA-NeMo/Gym",
        subpath="resources_servers/code_gen",
        domain="coding",
        featured=True,
        title="NeMo Gym Code Gen",
        summary="Official NVIDIA NeMo Gym verifiable code generation environment.",
    ),
    FeaturedSeed(
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.HF_DATASET,
        repo="PrimeIntellect/R2E-Gym-Subset-Verified",
        domain="software_engineering",
        featured=True,
        title="R2E-Gym Subset Verified",
        summary="Prime Intellect verified software engineering tasks.",
    ),
    FeaturedSeed(
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.GITHUB,
        repo="PrimeIntellect-ai/verifiers",
        subpath="environments/wordle",
        domain="reasoning",
        featured=True,
        title="Prime Verifiers Wordle",
        summary="Official Prime Intellect Verifiers interactive reasoning environment.",
    ),
    FeaturedSeed(
        ecosystem=Ecosystem.SKYRL_VERL,
        source_kind=SourceKind.HF_DATASET,
        repo="NovaSky-AI/SkyRL-SQL-653-data",
        domain="coding",
        featured=True,
        title="SkyRL SQL",
        summary="SkyRL / verl SQL verifiable training tasks.",
    ),
)

_FEATURED_REPO_KEYS: Final[frozenset[tuple[Ecosystem, str, str]]] = frozenset(
    (seed.ecosystem, seed.repo, seed.subpath)
    for seed in FEATURED_UPSTREAM_REPOS
    if seed.featured
)

CURATED_HF_QUERIES: Final[tuple[HfOrgQuery, ...]] = (
    HfOrgQuery(
        ecosystem=Ecosystem.HARBOR,
        source_kind=SourceKind.HF_DATASET,
        author="harborframework",
        domain="software_engineering",
        official=True,
    ),
    HfOrgQuery(
        ecosystem=Ecosystem.HARBOR,
        source_kind=SourceKind.HF_DATASET,
        author="FineEnvs",
        domain="coding",
        official=True,
    ),
    HfOrgQuery(
        ecosystem=Ecosystem.MIMO,
        source_kind=SourceKind.HF_DATASET,
        author="XiaomiMiMo",
        search="RL",
        domain="coding",
        official=True,
    ),
    HfOrgQuery(
        ecosystem=Ecosystem.NEMO_GYM,
        source_kind=SourceKind.HF_DATASET,
        author="nvidia",
        search="Nemotron-RL",
        domain="reasoning",
        official=True,
    ),
    HfOrgQuery(
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.HF_DATASET,
        author="PrimeIntellect",
        domain="coding",
        official=True,
    ),
    HfOrgQuery(
        ecosystem=Ecosystem.SKYRL_VERL,
        source_kind=SourceKind.HF_DATASET,
        author="NovaSky-AI",
        domain="coding",
        official=True,
    ),
)

CURATED_GITHUB_DIRECTORIES: Final[tuple[GitHubDirectorySpec, ...]] = (
    GitHubDirectorySpec(
        ecosystem=Ecosystem.NEMO_GYM,
        repo="NVIDIA-NeMo/Gym",
        root_dir="resources_servers",
        domain="reasoning",
        featured=True,
    ),
    GitHubDirectorySpec(
        ecosystem=Ecosystem.VERIFIERS,
        repo="PrimeIntellect-ai/prime-environments",
        root_dir="environments",
        domain="coding",
        featured=True,
    ),
    GitHubDirectorySpec(
        ecosystem=Ecosystem.VERIFIERS,
        repo="PrimeIntellect-ai/verifiers",
        root_dir="environments",
        domain="coding",
        featured=True,
    ),
)


def _validate_metadata_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https":
        raise UpstreamIndexError(
            UpstreamErrorCode.FETCH_DENIED,
            f"Metadata fetch requires https://, got {parsed.scheme!r}.",
            status_code=400,
        )
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_METADATA_HOSTS:
        raise UpstreamIndexError(
            UpstreamErrorCode.FETCH_DENIED,
            f"Metadata host {host!r} is not on the allowlist.",
            status_code=400,
        )
    try:
        infos = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise UpstreamIndexError(
            UpstreamErrorCode.FETCH_DENIED,
            f"DNS lookup failed for {host!r}: {exc}",
            status_code=502,
        ) from exc
    for _, _, _, _, sockaddr in infos:
        addr = ipaddress.ip_address(sockaddr[0])
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        if not addr.is_global:
            raise UpstreamIndexError(
                UpstreamErrorCode.FETCH_DENIED,
                f"Blocked non-global IP resolution for {host!r}.",
                status_code=400,
            )
    return url


def _parse_link_next(link_header: str | None) -> str | None:
    if not link_header or not isinstance(link_header, str):
        return None
    match = _LINK_NEXT_RE.search(link_header)
    if not match:
        return None
    return match.group(1).strip()


def _fetch_json_page(
    url: str,
    *,
    timeout: float = _DEFAULT_TIMEOUT_S,
    max_bytes: int = _MAX_METADATA_BYTES,
) -> tuple[int, Any, str | None]:
    current_url = _validate_metadata_url(url)
    initial_host = (urllib.parse.urlsplit(current_url).hostname or "").lower()
    headers = {
        "Accept": "application/json",
        "User-Agent": "futureagi-env-hub-indexer/1.0",
    }
    if initial_host == "huggingface.co":
        token = os.environ.get("HF_TOKEN") or os.environ.get("ALK_UPSTREAM_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
    elif initial_host == "api.github.com":
        gh_token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        if gh_token:
            headers["Authorization"] = f"Bearer {gh_token}"
        headers["X-GitHub-Api-Version"] = "2022-11-28"

    opener = urllib.request.build_opener(_NoRedirectHandler())
    for _hop in range(_MAX_REDIRECT_HOPS + 1):
        req = urllib.request.Request(current_url, headers=dict(headers), method="GET")
        try:
            with opener.open(req, timeout=timeout) as resp:  # noqa: S310
                raw = resp.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    raise UpstreamIndexError(
                        UpstreamErrorCode.SIZE_LIMIT,
                        "Upstream metadata payload exceeded size cap.",
                        status_code=502,
                    )
                resp_headers = getattr(resp, "headers", None)
                link_header = (
                    resp_headers.get("Link")
                    if resp_headers is not None and hasattr(resp_headers, "get")
                    else None
                )
                next_url = _parse_link_next(link_header)
                if next_url:
                    next_url = urllib.parse.urljoin(current_url, next_url)
                return int(resp.status), json.loads(raw.decode("utf-8")), next_url
        except urllib.error.HTTPError as exc:
            status_code = int(exc.code)
            if status_code in _REDIRECT_STATUS_CODES:
                location = exc.headers.get("Location") if exc.headers else None
                if not location:
                    raise UpstreamIndexError(
                        UpstreamErrorCode.FETCH_DENIED,
                        f"Metadata redirect ({status_code}) missing Location header.",
                        status_code=502,
                    ) from exc
                next_url = urllib.parse.urljoin(current_url, location)
                _validate_metadata_url(next_url)
                next_host = (urllib.parse.urlsplit(next_url).hostname or "").lower()
                if next_host != initial_host:
                    headers.pop("Authorization", None)
                current_url = next_url
                continue
            return status_code, None, None
        except UpstreamIndexError:
            raise
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            http.client.IncompleteRead,
            ConnectionResetError,
            TimeoutError,
            OSError,
            UnicodeDecodeError,
            json.JSONDecodeError,
        ) as exc:
            raise UpstreamIndexError(
                UpstreamErrorCode.FETCH_DENIED,
                f"Metadata request failed: {exc}",
                status_code=502,
            ) from exc

    raise UpstreamIndexError(
        UpstreamErrorCode.FETCH_DENIED,
        f"Metadata fetch exceeded maximum redirect hops ({_MAX_REDIRECT_HOPS}).",
        status_code=502,
    )


def _fetch_json_metadata(
    url: str,
    *,
    timeout: float = _DEFAULT_TIMEOUT_S,
    max_bytes: int = _MAX_METADATA_BYTES,
) -> tuple[int, Any]:
    status, data, _ = _fetch_json_page(url, timeout=timeout, max_bytes=max_bytes)
    return status, data


def _extract_card_license(payload: dict[str, Any]) -> str | None:
    card = payload.get("cardData") or {}
    if isinstance(card, dict):
        raw = card.get("license")
        if isinstance(raw, list) and raw:
            raw = raw[0]
        if isinstance(raw, str) and raw.strip():
            return normalize_spdx(raw)
    raw_top = payload.get("license")
    if isinstance(raw_top, dict):
        spdx_id = raw_top.get("spdx_id")
        if isinstance(spdx_id, str) and spdx_id.strip():
            return normalize_spdx(spdx_id)
    elif isinstance(raw_top, str) and raw_top.strip():
        return normalize_spdx(raw_top)
    for tag in payload.get("tags") or ():
        if isinstance(tag, str) and tag.startswith("license:"):
            return normalize_spdx(tag.split(":", 1)[1])
    return None


def _is_commercial_safe_license(raw_spdx: str | None) -> bool:
    normalized = normalize_spdx(raw_spdx)
    if not normalized:
        return False
    decision = evaluate_licenses(normalized)
    return decision.hosting is LicenseHosting.HOSTED


def _infer_domain(name: str, tags: Sequence[str] = (), default: str = "general") -> str:
    if default and default != "general":
        return default
    haystack = f"{name} {' '.join(tags)}".lower()
    if any(tok in haystack for tok in ("swe", "terminal", "shell", "repo", "bugfix")):
        return "software_engineering"
    if any(tok in haystack for tok in ("math", "aime", "olympiad", "gsm8k", "calc")):
        return "math"
    if any(tok in haystack for tok in ("sql", "code", "coding", "python", "humaneval")):
        return "coding"
    if any(tok in haystack for tok in ("web", "browser", "dom", "html")):
        return "web"
    if any(tok in haystack for tok in ("reason", "logic", "puzzle", "wordle", "game")):
        return "reasoning"
    return default or "general"


def _parse_github_repo(url_or_repo: str) -> str | None:
    cleaned = (url_or_repo or "").strip()
    if not cleaned:
        return None
    if "://" in cleaned:
        parsed = urllib.parse.urlsplit(cleaned)
        host = (parsed.hostname or "").lower()
        if host not in ("github.com", "www.github.com"):
            return None
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) < 2:
            return None
        owner, repo = parts[0], parts[1]
    elif cleaned.startswith("git@github.com:"):
        remainder = cleaned.removeprefix("git@github.com:")
        parts = [p for p in remainder.split("/") if p]
        if len(parts) < 2:
            return None
        owner, repo = parts[0], parts[1]
    else:
        parts = [p for p in cleaned.split("/") if p]
        if len(parts) != 2:
            return None
        owner, repo = parts[0], parts[1]

    if repo.endswith(".git"):
        repo = repo[:-4]
    candidate = f"{owner}/{repo}"
    if not REPO_RE.fullmatch(candidate) or ".." in candidate:
        return None
    return candidate


def _parse_hf_dataset_repo(url_or_repo: str) -> str | None:
    cleaned = (url_or_repo or "").strip()
    if not cleaned:
        return None
    if "://" in cleaned:
        parsed = urllib.parse.urlsplit(cleaned)
        host = (parsed.hostname or "").lower()
        if host != "huggingface.co":
            return None
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 3 and parts[0] == "datasets":
            candidate = f"{parts[1]}/{parts[2]}"
        else:
            return None
    else:
        candidate = cleaned.removeprefix("datasets/").strip("/")
    if not REPO_RE.fullmatch(candidate) or ".." in candidate:
        return None
    return candidate


def _hf_api_prefix(source_kind: SourceKind) -> str:
    if source_kind is SourceKind.HF_SPACE:
        return "https://huggingface.co/api/spaces"
    return "https://huggingface.co/api/datasets"


def _hf_single_repo_url(
    source_kind: SourceKind,
    repo: str,
    *,
    revision: str | None = None,
) -> str:
    base = f"{_hf_api_prefix(source_kind)}/{repo}"
    if revision:
        base = f"{base}/revision/{revision}"
    if source_kind is SourceKind.HF_DATASET:
        return f"{base}?{_HF_DATASET_EXPAND_QUERY}"
    return base


def _head_for_ref(
    ref: UpstreamRef, *, timeout: float = _DEFAULT_TIMEOUT_S
) -> HeadResult:
    if ref.source_kind in (SourceKind.HF_DATASET, SourceKind.HF_SPACE):
        rev_url = _hf_single_repo_url(ref.source_kind, ref.repo, revision=ref.revision)
        try:
            rev_status, rev_data = _fetch_json_metadata(rev_url, timeout=timeout)
        except UpstreamIndexError as exc:
            return HeadResult(status=HeadStatus.TRANSIENT_ERROR, detail=exc.message)

        if rev_status == 200 and isinstance(rev_data, dict):
            pinned_license = _extract_card_license(rev_data)
            repo_url = _hf_single_repo_url(ref.source_kind, ref.repo)
            try:
                repo_status, repo_data = _fetch_json_metadata(repo_url, timeout=timeout)
            except UpstreamIndexError as exc:
                return HeadResult(status=HeadStatus.TRANSIENT_ERROR, detail=exc.message)
            if repo_status == 404:
                return HeadResult(status=HeadStatus.GONE, detail="repo_404")
            if repo_status != 200 or not isinstance(repo_data, dict):
                return HeadResult(
                    status=HeadStatus.TRANSIENT_ERROR,
                    detail=f"head_http_{repo_status}",
                )
            head_license = _extract_card_license(repo_data)
            if head_license != pinned_license:
                return HeadResult(
                    status=HeadStatus.RELICENSED,
                    current_revision=str(
                        repo_data.get("sha") or rev_data.get("sha") or ref.revision
                    ).lower(),
                    current_license_spdx=head_license,
                    detail=f"license_changed:{pinned_license or 'unknown'}->{head_license or 'unknown'}",
                )
            return HeadResult(
                status=HeadStatus.HEALTHY,
                current_revision=str(rev_data.get("sha") or ref.revision).lower(),
                current_license_spdx=head_license,
            )
        if rev_status == 404:
            repo_url = _hf_single_repo_url(ref.source_kind, ref.repo)
            try:
                repo_status, repo_data = _fetch_json_metadata(repo_url, timeout=timeout)
            except UpstreamIndexError as exc:
                return HeadResult(status=HeadStatus.TRANSIENT_ERROR, detail=exc.message)
            if repo_status == 404:
                return HeadResult(status=HeadStatus.GONE, detail="repo_404")
            if repo_status == 200 and isinstance(repo_data, dict):
                new_sha = str(repo_data.get("sha") or "").strip().lower()
                return HeadResult(
                    status=HeadStatus.MOVED,
                    current_revision=new_sha if SHA40_RE.fullmatch(new_sha) else None,
                    current_license_spdx=_extract_card_license(repo_data),
                    detail="revision_404_repo_alive",
                )
        return HeadResult(
            status=HeadStatus.TRANSIENT_ERROR,
            detail=f"http_{rev_status}",
        )

    if ref.source_kind is SourceKind.GITHUB:
        repo_url = f"https://api.github.com/repos/{ref.repo}"
        try:
            repo_status, repo_data = _fetch_json_metadata(repo_url, timeout=timeout)
        except UpstreamIndexError as exc:
            return HeadResult(status=HeadStatus.TRANSIENT_ERROR, detail=exc.message)
        if repo_status == 404:
            return HeadResult(status=HeadStatus.GONE, detail="repo_404")
        if repo_status != 200 or not isinstance(repo_data, dict):
            return HeadResult(
                status=HeadStatus.TRANSIENT_ERROR, detail=f"repo_http_{repo_status}"
            )
        head_license = _extract_card_license(repo_data)
        commit_url = f"https://api.github.com/repos/{ref.repo}/commits/{ref.revision}"
        try:
            commit_status, commit_data = _fetch_json_metadata(
                commit_url, timeout=timeout
            )
        except UpstreamIndexError as exc:
            return HeadResult(status=HeadStatus.TRANSIENT_ERROR, detail=exc.message)
        if commit_status == 200 and isinstance(commit_data, dict):
            return HeadResult(
                status=HeadStatus.HEALTHY,
                current_revision=str(commit_data.get("sha") or ref.revision).lower(),
                current_license_spdx=head_license,
            )
        if commit_status in (404, 422):
            branch = str(repo_data.get("default_branch") or "main").strip()
            branch_url = (
                f"https://api.github.com/repos/{ref.repo}/branches/"
                f"{urllib.parse.quote(branch, safe='')}"
            )
            try:
                b_status, b_data = _fetch_json_metadata(branch_url, timeout=timeout)
            except UpstreamIndexError as exc:
                return HeadResult(status=HeadStatus.TRANSIENT_ERROR, detail=exc.message)
            new_sha = (
                str(((b_data or {}).get("commit") or {}).get("sha") or "")
                .strip()
                .lower()
                if b_status == 200 and isinstance(b_data, dict)
                else ""
            )
            return HeadResult(
                status=HeadStatus.MOVED,
                current_revision=new_sha if SHA40_RE.fullmatch(new_sha) else None,
                current_license_spdx=head_license,
                detail="commit_not_found_repo_alive",
            )
        return HeadResult(
            status=HeadStatus.TRANSIENT_ERROR, detail=f"commit_http_{commit_status}"
        )

    return HeadResult(
        status=HeadStatus.TRANSIENT_ERROR, detail="unsupported_source_kind"
    )


def _resolve_github_repo_head(
    repo: str,
    *,
    branch: str = "",
    timeout: float = _DEFAULT_TIMEOUT_S,
) -> tuple[str | None, str | None, bool] | None:
    """Return ``(commit_sha, license_spdx, private)`` for a GitHub repo via metadata APIs."""
    repo_url = f"https://api.github.com/repos/{repo}"
    status, repo_data = _fetch_json_metadata(repo_url, timeout=timeout)
    if status != 200 or not isinstance(repo_data, dict):
        return None
    private = bool(repo_data.get("private"))
    license_spdx = _extract_card_license(repo_data)
    target_branch = (
        branch.strip() or str(repo_data.get("default_branch") or "main").strip()
    )
    branch_url = (
        f"https://api.github.com/repos/{repo}/branches/"
        f"{urllib.parse.quote(target_branch, safe='')}"
    )
    b_status, b_data = _fetch_json_metadata(branch_url, timeout=timeout)
    if b_status != 200 or not isinstance(b_data, dict):
        return None
    sha = str(((b_data.get("commit") or {}).get("sha")) or "").strip().lower()
    if not SHA40_RE.fullmatch(sha):
        return None
    return sha, license_spdx, private


class HfUpstreamSource:
    """Metadata-only UpstreamSource for curated featured seeds (HF Hub + GitHub)."""

    def __init__(
        self,
        seeds: Sequence[FeaturedSeed] = FEATURED_UPSTREAM_REPOS,
        *,
        timeout: float = _DEFAULT_TIMEOUT_S,
    ) -> None:
        self._seeds = tuple(seeds)
        self._timeout = timeout

    def discover(self) -> Iterator[UpstreamProbe]:
        for seed in self._seeds:
            if seed.source_kind in (SourceKind.HF_DATASET, SourceKind.HF_SPACE):
                url = _hf_single_repo_url(seed.source_kind, seed.repo)
                try:
                    status, data = _fetch_json_metadata(url, timeout=self._timeout)
                except UpstreamIndexError as exc:
                    logger.warning(
                        "env_hub_upstream_discover_fetch_failed",
                        repo=seed.repo,
                        ecosystem=seed.ecosystem.value,
                        error=exc.message,
                    )
                    continue
                if status != 200 or not isinstance(data, dict):
                    logger.warning(
                        "env_hub_upstream_discover_unexpected_status",
                        repo=seed.repo,
                        ecosystem=seed.ecosystem.value,
                        status=status,
                    )
                    continue
                sha = str(data.get("sha") or "").strip().lower()
                if not SHA40_RE.fullmatch(sha):
                    logger.warning(
                        "env_hub_upstream_discover_invalid_sha",
                        repo=seed.repo,
                        ecosystem=seed.ecosystem.value,
                        sha=sha,
                    )
                    continue
                try:
                    ref = UpstreamRef(
                        ecosystem=seed.ecosystem,
                        source_kind=seed.source_kind,
                        repo=seed.repo,
                        revision=sha,
                        subpath=seed.subpath,
                    )
                except UpstreamIndexError:
                    continue
                tags = tuple(
                    str(t) for t in (data.get("tags") or ()) if isinstance(t, str)
                )
                yield UpstreamProbe(
                    ref=ref,
                    card_license=_extract_card_license(data),
                    tags=tags,
                    gated=bool(data.get("gated")),
                    private=bool(data.get("private")),
                    featured=seed.featured,
                    title=seed.title or seed.repo.split("/")[-1],
                    summary=seed.summary
                    or f"External {seed.ecosystem.value} environment from {seed.repo}.",
                    domain=seed.domain,
                )
            elif seed.source_kind is SourceKind.GITHUB:
                try:
                    resolved = _resolve_github_repo_head(
                        seed.repo, timeout=self._timeout
                    )
                except UpstreamIndexError as exc:
                    logger.warning(
                        "env_hub_upstream_discover_github_failed",
                        repo=seed.repo,
                        ecosystem=seed.ecosystem.value,
                        error=exc.message,
                    )
                    continue
                if resolved is None:
                    continue
                sha, license_spdx, private = resolved
                if not sha:
                    continue
                try:
                    ref = UpstreamRef(
                        ecosystem=seed.ecosystem,
                        source_kind=SourceKind.GITHUB,
                        repo=seed.repo,
                        revision=sha,
                        subpath=seed.subpath,
                    )
                except UpstreamIndexError:
                    continue
                yield UpstreamProbe(
                    ref=ref,
                    card_license=license_spdx,
                    tags=(seed.ecosystem.value, "github"),
                    gated=False,
                    private=private,
                    featured=seed.featured and not private and _is_commercial_safe_license(license_spdx),
                    title=seed.title or (seed.subpath.split("/")[-1] if seed.subpath else seed.repo.split("/")[-1]),
                    summary=seed.summary
                    or f"External {seed.ecosystem.value} environment from {seed.repo}.",
                    domain=seed.domain,
                )

    def head(self, ref: UpstreamRef) -> HeadResult:
        return _head_for_ref(ref, timeout=self._timeout)


class HarborRegistrySource:
    """Metadata-only discovery of Harbor's curated ``registry.json`` datasets.

    Optionally pins ``laude-institute/harbor`` via GitHub API commit SHA and/or
    includes Harbor HF orgs (``harborframework``, ``FineEnvs``).
    Uses the allowlisted 25 MiB cap specifically for ``registry.json``.
    """

    def __init__(
        self,
        *,
        registry_url: str = HARBOR_REGISTRY_URL,
        pin_via_github_api: bool = True,
        include_hf_orgs: bool = False,
        max_items: int | None = None,
        featured_limit: int = 25,
        timeout: float = _DEFAULT_TIMEOUT_S,
    ) -> None:
        self._registry_url = registry_url
        self._pin_via_github_api = pin_via_github_api
        self._include_hf_orgs = include_hf_orgs
        self._max_items = max_items
        self._featured_limit = featured_limit
        self._timeout = timeout
        self._repo_license_cache: dict[str, tuple[str | None, bool, str | None]] = {}

    def _resolve_registry_url(self) -> str:
        if not self._pin_via_github_api or self._registry_url != HARBOR_REGISTRY_URL:
            return self._registry_url
        try:
            resolved = _resolve_github_repo_head(
                _HARBOR_REGISTRY_REPO, timeout=self._timeout
            )
        except UpstreamIndexError as exc:
            logger.warning(
                "env_hub_harbor_registry_pin_failed",
                repo=_HARBOR_REGISTRY_REPO,
                error=exc.message,
                fallback_url=self._registry_url,
            )
            return self._registry_url
        if resolved is None or not resolved[0]:
            logger.warning(
                "env_hub_harbor_registry_pin_unavailable",
                repo=_HARBOR_REGISTRY_REPO,
                fallback_url=self._registry_url,
            )
            return self._registry_url
        sha = resolved[0]
        return f"https://raw.githubusercontent.com/{_HARBOR_REGISTRY_REPO}/{sha}/registry.json"

    def _lookup_github_repo_meta(
        self, repo: str
    ) -> tuple[str | None, bool, str | None]:
        cached = self._repo_license_cache.get(f"gh:{repo}")
        if cached is not None:
            return cached
        try:
            status, data = _fetch_json_metadata(
                f"https://api.github.com/repos/{repo}", timeout=self._timeout
            )
        except UpstreamIndexError:
            result = (None, False, None)
            self._repo_license_cache[f"gh:{repo}"] = result
            return result
        if status == 200 and isinstance(data, dict):
            result = (_extract_card_license(data), bool(data.get("private")), None)
        else:
            result = (None, False, None)
        self._repo_license_cache[f"gh:{repo}"] = result
        return result

    def _lookup_hf_dataset_meta(
        self, repo: str
    ) -> tuple[str | None, bool, str | None]:
        cached = self._repo_license_cache.get(f"hf:{repo}")
        if cached is not None:
            return cached
        try:
            status, data = _fetch_json_metadata(
                _hf_single_repo_url(SourceKind.HF_DATASET, repo),
                timeout=self._timeout,
            )
        except UpstreamIndexError:
            result = (None, False, None)
            self._repo_license_cache[f"hf:{repo}"] = result
            return result
        if status == 200 and isinstance(data, dict):
            sha = str(data.get("sha") or "").strip().lower()
            result = (
                _extract_card_license(data),
                bool(data.get("private")) or bool(data.get("gated")),
                sha if SHA40_RE.fullmatch(sha) else None,
            )
        else:
            result = (None, False, None)
        self._repo_license_cache[f"hf:{repo}"] = result
        return result

    @staticmethod
    def _common_subpath(paths: Sequence[str]) -> str:
        cleaned = [p.strip("/") for p in paths if isinstance(p, str) and p.strip("/")]
        if not cleaned:
            return ""
        if len(cleaned) == 1:
            return cleaned[0]
        parts_list = [p.split("/") for p in cleaned]
        common: list[str] = []
        for segments in zip(*parts_list, strict=False):
            if len(set(segments)) == 1:
                common.append(segments[0])
            else:
                break
        if not common:
            return ""
        joined = posixpath.normpath("/".join(common)).strip("/")
        return "" if joined in ("", ".") else joined

    def discover(self) -> Iterator[UpstreamProbe]:
        emitted = 0
        featured_emitted = 0
        url = self._resolve_registry_url()
        try:
            status, payload = _fetch_json_metadata(
                url, timeout=self._timeout, max_bytes=_MAX_REGISTRY_BYTES
            )
        except UpstreamIndexError as exc:
            logger.warning(
                "env_hub_harbor_registry_fetch_failed",
                url=url,
                error=exc.message,
            )
            payload = None
            status = 0

        entries: list[Any] = []
        if status == 200:
            if isinstance(payload, list):
                entries = payload
            elif isinstance(payload, dict):
                raw_datasets = payload.get("datasets") or payload.get("items") or []
                if isinstance(raw_datasets, list):
                    entries = raw_datasets

        for item in entries:
            if self._max_items is not None and emitted >= self._max_items:
                return
            if not isinstance(item, dict):
                continue

            name = str(item.get("name") or "").strip()
            version = str(item.get("version") or "").strip()
            description = str(item.get("description") or "").strip()
            raw_license = item.get("license")
            explicit_license = (
                normalize_spdx(raw_license)
                if isinstance(raw_license, str) and raw_license.strip()
                else None
            )

            source_kind: SourceKind | None = None
            repo: str | None = None
            revision = ""
            subpath = ""
            task_count = 0

            tasks = item.get("tasks")
            if isinstance(tasks, list) and tasks:
                task_count = len(tasks)
                task_paths: list[str] = []
                for task in tasks:
                    if not isinstance(task, dict):
                        continue
                    t_git_url = str(
                        task.get("git_url") or task.get("repo_url") or ""
                    ).strip()
                    t_gh_repo = _parse_github_repo(t_git_url)
                    t_revision = str(
                        task.get("git_commit_id")
                        or task.get("revision")
                        or ""
                    ).strip().lower()
                    if repo is None and t_gh_repo:
                        repo = t_gh_repo
                        source_kind = SourceKind.GITHUB
                        revision = t_revision
                    if repo is None or t_gh_repo != repo or t_revision != revision:
                        continue
                    t_path = task.get("path")
                    if isinstance(t_path, str) and t_path.strip():
                        task_paths.append(t_path.strip())
                if task_paths:
                    # Prefer parent directory when each task points to its own folder.
                    parent_dirs = [
                        posixpath.dirname(p.strip("/")) for p in task_paths
                    ]
                    subpath = self._common_subpath(
                        parent_dirs if len(task_paths) > 1 else task_paths
                    )

            if repo is None:
                direct_git = str(
                    item.get("git_url") or item.get("repo_url") or ""
                ).strip()
                gh_repo = _parse_github_repo(direct_git)
                if gh_repo:
                    repo = gh_repo
                    source_kind = SourceKind.GITHUB
                    revision = str(
                        item.get("git_commit_id") or item.get("revision") or ""
                    ).strip().lower()
                    subpath = str(item.get("path") or item.get("subpath") or "").strip("/")

            if repo is None:
                direct_hf = str(
                    item.get("hf_dataset")
                    or item.get("hf_repo")
                    or item.get("huggingface_url")
                    or item.get("dataset_id")
                    or ""
                ).strip()
                hf_repo = _parse_hf_dataset_repo(direct_hf)
                if hf_repo:
                    repo = hf_repo
                    source_kind = SourceKind.HF_DATASET
                    revision = str(item.get("revision") or item.get("sha") or "").strip().lower()
                    subpath = str(item.get("subpath") or "").strip("/")

            if repo is None or source_kind is None:
                continue

            gated = bool(item.get("gated"))
            private = bool(item.get("private"))
            upstream_license: str | None = None

            if source_kind is SourceKind.GITHUB:
                gh_lic, gh_private, _ = self._lookup_github_repo_meta(repo)
                upstream_license = normalize_spdx(gh_lic) or None
                private = private or gh_private
            elif source_kind is SourceKind.HF_DATASET:
                hf_lic, hf_restricted, hf_sha = self._lookup_hf_dataset_meta(repo)
                upstream_license = normalize_spdx(hf_lic) or None
                if hf_restricted:
                    gated = True
                if not SHA40_RE.fullmatch(revision) and hf_sha:
                    revision = hf_sha

            norm_explicit = normalize_spdx(explicit_license) or None
            if (
                norm_explicit is not None
                and upstream_license is not None
                and norm_explicit != upstream_license
            ):
                logger.warning(
                    "env_hub_upstream_harbor_license_mismatch",
                    name=name,
                    repo=repo,
                    source_kind=source_kind.value,
                    registry_license=norm_explicit,
                    upstream_license=upstream_license,
                )
                continue

            # Never trust third-party registry.json license over upstream metadata;
            # keep card_license=None when upstream metadata is missing/unknown so
            # classify_tier fails closed.
            card_license = upstream_license

            if not SHA40_RE.fullmatch(revision):
                continue

            try:
                ref = UpstreamRef(
                    ecosystem=Ecosystem.HARBOR,
                    source_kind=source_kind,
                    repo=repo,
                    revision=revision,
                    subpath=subpath,
                )
            except UpstreamIndexError:
                continue

            commercial_safe = _is_commercial_safe_license(card_license)
            is_featured = (
                commercial_safe
                and not gated
                and not private
                and featured_emitted < self._featured_limit
            )
            if is_featured:
                featured_emitted += 1

            title_label = (
                f"{name} {version}".strip() if name else repo.split("/")[-1]
            )
            summary_text = description or (
                f"Harbor registry dataset {title_label} ({task_count} tasks)."
                if task_count
                else f"Harbor registry dataset {title_label} from {repo}."
            )
            split_counts = {"test": task_count} if task_count > 0 else {}
            emitted += 1
            yield UpstreamProbe(
                ref=ref,
                card_license=card_license,
                tags=("harbor", "harbor-registry"),
                split_counts=split_counts,
                gated=gated,
                private=private,
                featured=is_featured,
                title=title_label,
                summary=summary_text,
                domain=_infer_domain(title_label, ("harbor",), default="software_engineering"),
            )

        if self._include_hf_orgs:
            remaining = (
                max(0, self._max_items - emitted)
                if self._max_items is not None
                else None
            )
            if remaining is None or remaining > 0:
                hf_queries = tuple(
                    q
                    for q in CURATED_HF_QUERIES
                    if q.ecosystem is Ecosystem.HARBOR
                )
                hf_source = HfOrgDiscoverySource(
                    queries=hf_queries,
                    max_per_query=remaining,
                    timeout=self._timeout,
                )
                for probe in hf_source.discover():
                    if self._max_items is not None and emitted >= self._max_items:
                        return
                    emitted += 1
                    yield probe

    def head(self, ref: UpstreamRef) -> HeadResult:
        return _head_for_ref(ref, timeout=self._timeout)


class HfOrgDiscoverySource:
    """Paginated metadata-only crawler across curated Hugging Face orgs & search queries.

    Queries ``/api/datasets`` and ``/api/spaces`` with strict SSRF host allowlist,
    manual redirect validation, and automatic Tier 1 / Tier 2 / Tier 3 BYO
    classification signals (never downloads task bytes).
    """

    def __init__(
        self,
        queries: Sequence[HfOrgQuery] = CURATED_HF_QUERIES,
        *,
        page_size: int = _DEFAULT_HF_PAGE_SIZE,
        max_pages: int = _DEFAULT_MAX_PAGES,
        max_per_query: int | None = None,
        resolve_missing_sha: bool = True,
        timeout: float = _DEFAULT_TIMEOUT_S,
    ) -> None:
        self._queries = tuple(queries)
        self._page_size = max(1, min(int(page_size), 500))
        self._max_pages = max(1, int(max_pages))
        self._max_per_query = max_per_query
        self._resolve_missing_sha = resolve_missing_sha
        self._timeout = timeout

    def _build_initial_url(self, query: HfOrgQuery) -> str:
        params: dict[str, str] = {
            "full": "true",
            "limit": str(self._page_size),
            "sort": "likes" if query.source_kind is SourceKind.HF_SPACE else "downloads",
            "direction": "-1",
        }
        if query.author:
            params["author"] = query.author
        if query.search:
            params["search"] = query.search
        base = _hf_api_prefix(query.source_kind)
        return f"{base}?{urllib.parse.urlencode(params)}"

    def _resolve_item_sha(
        self, source_kind: SourceKind, repo: str
    ) -> tuple[str, dict[str, Any] | None]:
        url = _hf_single_repo_url(source_kind, repo)
        try:
            status, detail = _fetch_json_metadata(url, timeout=self._timeout)
        except UpstreamIndexError:
            return "", None
        if status != 200 or not isinstance(detail, dict):
            return "", None
        return str(detail.get("sha") or "").strip().lower(), detail

    def discover(self) -> Iterator[UpstreamProbe]:
        seen_repos: set[tuple[Ecosystem, SourceKind, str]] = set()

        for query in self._queries:
            if query.source_kind not in (SourceKind.HF_DATASET, SourceKind.HF_SPACE):
                continue

            limit_for_query = (
                query.max_items
                if query.max_items is not None
                else self._max_per_query
            )
            emitted_for_query = 0
            next_url: str | None = self._build_initial_url(query)
            pages_fetched = 0

            while next_url and pages_fetched < self._max_pages:
                pages_fetched += 1
                try:
                    status, payload, link_next = _fetch_json_page(
                        next_url, timeout=self._timeout
                    )
                except UpstreamIndexError as exc:
                    logger.warning(
                        "env_hub_hf_org_discover_page_failed",
                        ecosystem=query.ecosystem.value,
                        author=query.author,
                        search=query.search,
                        error=exc.message,
                    )
                    break

                if status != 200 or not isinstance(payload, list) or not payload:
                    break

                for item in payload:
                    if (
                        limit_for_query is not None
                        and emitted_for_query >= limit_for_query
                    ):
                        next_url = None
                        break
                    if not isinstance(item, dict):
                        continue

                    repo = str(item.get("id") or "").strip()
                    if not REPO_RE.fullmatch(repo) or ".." in repo:
                        continue

                    dedup_key = (query.ecosystem, query.source_kind, repo)
                    if dedup_key in seen_repos:
                        continue

                    sha = str(item.get("sha") or "").strip().lower()
                    detail_payload = item
                    if not SHA40_RE.fullmatch(sha) and self._resolve_missing_sha:
                        resolved_sha, detail = self._resolve_item_sha(
                            query.source_kind, repo
                        )
                        if SHA40_RE.fullmatch(resolved_sha) and detail is not None:
                            sha = resolved_sha
                            detail_payload = detail

                    if not SHA40_RE.fullmatch(sha):
                        continue

                    try:
                        ref = UpstreamRef(
                            ecosystem=query.ecosystem,
                            source_kind=query.source_kind,
                            repo=repo,
                            revision=sha,
                        )
                    except UpstreamIndexError:
                        continue

                    card_license = _extract_card_license(detail_payload)
                    gated = bool(detail_payload.get("gated"))
                    private = bool(detail_payload.get("private"))
                    try:
                        downloads = int(detail_payload.get("downloads") or 0)
                    except (TypeError, ValueError):
                        downloads = 0
                    try:
                        likes = int(detail_payload.get("likes") or 0)
                    except (TypeError, ValueError):
                        likes = 0
                    tags = tuple(
                        str(t)
                        for t in (detail_payload.get("tags") or ())
                        if isinstance(t, str)
                    )

                    commercial_safe = _is_commercial_safe_license(card_license)
                    is_explicit_featured = (
                        query.ecosystem,
                        repo,
                        "",
                    ) in _FEATURED_REPO_KEYS
                    is_popular = (
                        downloads >= query.featured_min_downloads
                        or likes >= query.featured_min_likes
                    )
                    featured = (
                        commercial_safe
                        and not gated
                        and not private
                        and (is_explicit_featured or (query.official and is_popular))
                    )

                    seen_repos.add(dedup_key)
                    emitted_for_query += 1
                    short_name = repo.split("/")[-1]
                    yield UpstreamProbe(
                        ref=ref,
                        card_license=card_license,
                        tags=tags,
                        gated=gated,
                        private=private,
                        featured=featured,
                        title=short_name,
                        summary=(
                            f"External {query.ecosystem.value} "
                            f"{'Space' if query.source_kind is SourceKind.HF_SPACE else 'dataset'} "
                            f"from {repo}."
                        ),
                        domain=_infer_domain(short_name, tags, default=query.domain),
                    )

                if link_next and link_next != next_url:
                    next_url = link_next
                else:
                    next_url = None

    def head(self, ref: UpstreamRef) -> HeadResult:
        return _head_for_ref(ref, timeout=self._timeout)


class GitHubDirectorySource:
    """Metadata-only discovery of pinned subdirectories in official upstream GitHub repos."""

    def __init__(
        self,
        specs: Sequence[GitHubDirectorySpec] = CURATED_GITHUB_DIRECTORIES,
        *,
        max_per_repo: int | None = None,
        timeout: float = _DEFAULT_TIMEOUT_S,
    ) -> None:
        self._specs = tuple(specs)
        self._max_per_repo = max_per_repo
        self._timeout = timeout

    def discover(self) -> Iterator[UpstreamProbe]:
        for spec in self._specs:
            try:
                resolved = _resolve_github_repo_head(
                    spec.repo, branch=spec.branch, timeout=self._timeout
                )
            except UpstreamIndexError as exc:
                logger.warning(
                    "env_hub_github_dir_repo_failed",
                    repo=spec.repo,
                    ecosystem=spec.ecosystem.value,
                    error=exc.message,
                )
                continue
            if resolved is None:
                continue
            sha, card_license, private = resolved
            if not sha:
                continue

            root_clean = spec.root_dir.strip("/")
            contents_url = (
                f"https://api.github.com/repos/{spec.repo}/contents/"
                f"{urllib.parse.quote(root_clean, safe='/')}?ref={sha}"
            )
            try:
                c_status, entries = _fetch_json_metadata(
                    contents_url, timeout=self._timeout
                )
            except UpstreamIndexError as exc:
                logger.warning(
                    "env_hub_github_dir_contents_failed",
                    repo=spec.repo,
                    root_dir=root_clean,
                    error=exc.message,
                )
                continue
            if c_status != 200 or not isinstance(entries, list):
                continue

            commercial_safe = _is_commercial_safe_license(card_license)
            emitted = 0
            repo_short = spec.repo.split("/")[-1]

            for entry in entries:
                if self._max_per_repo is not None and emitted >= self._max_per_repo:
                    break
                if not isinstance(entry, dict) or entry.get("type") != "dir":
                    continue
                name = str(entry.get("name") or "").strip()
                if (
                    not name
                    or name.startswith(".")
                    or name.startswith("_")
                    or name in spec.exclude_names
                ):
                    continue
                subpath = str(entry.get("path") or f"{root_clean}/{name}").strip("/")
                try:
                    ref = UpstreamRef(
                        ecosystem=spec.ecosystem,
                        source_kind=SourceKind.GITHUB,
                        repo=spec.repo,
                        revision=sha,
                        subpath=subpath,
                    )
                except UpstreamIndexError:
                    continue

                if spec.featured_subpaths:
                    subdir_featured = (
                        subpath in spec.featured_subpaths
                        or name in spec.featured_subpaths
                    )
                else:
                    subdir_featured = spec.featured

                is_featured = commercial_safe and not private and subdir_featured
                emitted += 1
                yield UpstreamProbe(
                    ref=ref,
                    card_license=card_license,
                    tags=(spec.ecosystem.value, "github"),
                    gated=False,
                    private=private,
                    featured=is_featured,
                    title=f"{repo_short}: {name}",
                    summary=f"External {spec.ecosystem.value} environment '{subpath}' from {spec.repo}.",
                    domain=_infer_domain(name, (spec.ecosystem.value,), default=spec.domain),
                )

    def head(self, ref: UpstreamRef) -> HeadResult:
        return _head_for_ref(ref, timeout=self._timeout)


def _normalize_ecosystems(
    ecosystems: Sequence[Ecosystem | str] | None,
) -> frozenset[Ecosystem]:
    if ecosystems is None:
        return frozenset(Ecosystem)
    resolved: set[Ecosystem] = set()
    for raw in ecosystems:
        if isinstance(raw, Ecosystem):
            resolved.add(raw)
        else:
            cleaned = str(raw).strip().lower()
            if not cleaned:
                continue
            try:
                resolved.add(Ecosystem(cleaned))
            except ValueError as exc:
                allowed = ", ".join(item.value for item in Ecosystem)
                raise UpstreamIndexError(
                    UpstreamErrorCode.FORMAT_UNRECOGNIZED,
                    f"Unknown ecosystem {raw!r}; expected one of: {allowed}.",
                    status_code=400,
                ) from exc
    if not resolved:
        return frozenset(Ecosystem)
    return frozenset(resolved)


def get_bulk_discovery_sources(
    ecosystems: Sequence[Ecosystem | str] | None = None,
    *,
    include_github: bool = True,
    include_harbor_registry: bool = True,
    include_spaces: bool = True,
    pin_via_github_api: bool = True,
    max_per_source: int | None = None,
    timeout: float = _DEFAULT_TIMEOUT_S,
) -> list[UpstreamSource]:
    """Build multi-source 5-ecosystem metadata discovery sources for bulk catalog seeding."""
    selected = _normalize_ecosystems(ecosystems)
    sources: list[UpstreamSource] = []

    matching_seeds = tuple(
        seed
        for seed in FEATURED_UPSTREAM_REPOS
        if seed.ecosystem in selected
        and (include_github or seed.source_kind is not SourceKind.GITHUB)
        and (include_spaces or seed.source_kind is not SourceKind.HF_SPACE)
    )
    if matching_seeds:
        sources.append(HfUpstreamSource(seeds=matching_seeds, timeout=timeout))

    if include_harbor_registry and Ecosystem.HARBOR in selected:
        sources.append(
            HarborRegistrySource(
                pin_via_github_api=pin_via_github_api,
                include_hf_orgs=False,
                max_items=max_per_source,
                timeout=timeout,
            )
        )

    matching_hf_queries = tuple(
        query
        for query in CURATED_HF_QUERIES
        if query.ecosystem in selected
        and (include_spaces or query.source_kind is not SourceKind.HF_SPACE)
    )
    if matching_hf_queries:
        sources.append(
            HfOrgDiscoverySource(
                queries=matching_hf_queries,
                max_per_query=max_per_source,
                timeout=timeout,
            )
        )

    if include_github:
        matching_gh_dirs = tuple(
            spec for spec in CURATED_GITHUB_DIRECTORIES if spec.ecosystem in selected
        )
        if matching_gh_dirs:
            sources.append(
                GitHubDirectorySource(
                    specs=matching_gh_dirs,
                    max_per_repo=max_per_source,
                    timeout=timeout,
                )
            )

    return sources


def get_default_sources() -> list[HfUpstreamSource]:
    return [HfUpstreamSource()]
