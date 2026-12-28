"""Metadata-only Hugging Face / GitHub upstream discovery & health source."""

from __future__ import annotations

import ipaddress
import json
import os
import socket
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any, Final

import structlog

from simulate.services.env_hub.importers.contracts import (
    SHA40_RE,
    Ecosystem,
    HeadResult,
    HeadStatus,
    SourceKind,
    UpstreamErrorCode,
    UpstreamIndexError,
    UpstreamProbe,
    UpstreamRef,
)
from simulate.services.env_hub.importers.tiers import normalize_spdx

logger = structlog.get_logger(__name__)

__all__ = [
    "ALLOWED_METADATA_HOSTS",
    "FEATURED_UPSTREAM_REPOS",
    "FeaturedSeed",
    "HfUpstreamSource",
    "get_default_sources",
]

ALLOWED_METADATA_HOSTS: Final[frozenset[str]] = frozenset(
    {
        "huggingface.co",
        "api.github.com",
    }
)
_MAX_METADATA_BYTES: Final[int] = 2 * 1024 * 1024
_DEFAULT_TIMEOUT_S: Final[float] = 15.0
_MAX_REDIRECT_HOPS: Final[int] = 5
_REDIRECT_STATUS_CODES: Final[frozenset[int]] = frozenset({301, 302, 303, 307, 308})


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
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.HF_DATASET,
        repo="PrimeIntellect/R2E-Gym-Subset-Verified",
        domain="software_engineering",
        featured=True,
        title="R2E-Gym Subset Verified",
        summary="Prime Intellect verified software engineering tasks.",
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


def _fetch_json_metadata(
    url: str, *, timeout: float = _DEFAULT_TIMEOUT_S
) -> tuple[int, Any]:
    current_url = _validate_metadata_url(url)
    initial_host = (urllib.parse.urlsplit(current_url).hostname or "").lower()
    headers = {
        "Accept": "application/json",
        "User-Agent": "futureagi-env-hub-indexer/1.0",
    }
    token = os.environ.get("HF_TOKEN") or os.environ.get("ALK_UPSTREAM_TOKEN")
    if token and initial_host == "huggingface.co":
        headers["Authorization"] = f"Bearer {token}"

    opener = urllib.request.build_opener(_NoRedirectHandler())
    for _hop in range(_MAX_REDIRECT_HOPS + 1):
        req = urllib.request.Request(current_url, headers=dict(headers), method="GET")
        try:
            with opener.open(req, timeout=timeout) as resp:  # noqa: S310
                raw = resp.read(_MAX_METADATA_BYTES + 1)
                if len(raw) > _MAX_METADATA_BYTES:
                    raise UpstreamIndexError(
                        UpstreamErrorCode.SIZE_LIMIT,
                        "Upstream metadata payload exceeded size cap.",
                        status_code=502,
                    )
                return int(resp.status), json.loads(raw.decode("utf-8"))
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
            return status_code, None
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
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


def _extract_card_license(payload: dict[str, Any]) -> str | None:
    card = payload.get("cardData") or {}
    raw = card.get("license")
    if isinstance(raw, list) and raw:
        raw = raw[0]
    if isinstance(raw, str) and raw.strip():
        return normalize_spdx(raw)
    for tag in payload.get("tags") or ():
        if isinstance(tag, str) and tag.startswith("license:"):
            return normalize_spdx(tag.split(":", 1)[1])
    return None


class HfUpstreamSource:
    """Metadata-only UpstreamSource querying HF Hub metadata endpoints (never task bytes)."""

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
            if seed.source_kind is not SourceKind.HF_DATASET:
                continue
            url = f"https://huggingface.co/api/datasets/{seed.repo}"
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
            ref = UpstreamRef(
                ecosystem=seed.ecosystem,
                source_kind=seed.source_kind,
                repo=seed.repo,
                revision=sha,
            )
            tags = tuple(str(t) for t in (data.get("tags") or ()) if isinstance(t, str))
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

    def head(self, ref: UpstreamRef) -> HeadResult:
        if ref.source_kind is not SourceKind.HF_DATASET:
            return HeadResult(
                status=HeadStatus.TRANSIENT_ERROR, detail="unsupported_source_kind"
            )
        rev_url = f"https://huggingface.co/api/datasets/{ref.repo}/revision/{ref.revision}"
        try:
            rev_status, rev_data = _fetch_json_metadata(rev_url, timeout=self._timeout)
        except UpstreamIndexError as exc:
            return HeadResult(status=HeadStatus.TRANSIENT_ERROR, detail=exc.message)

        if rev_status == 200 and isinstance(rev_data, dict):
            pinned_license = _extract_card_license(rev_data)
            repo_url = f"https://huggingface.co/api/datasets/{ref.repo}"
            try:
                repo_status, repo_data = _fetch_json_metadata(
                    repo_url, timeout=self._timeout
                )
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
            repo_url = f"https://huggingface.co/api/datasets/{ref.repo}"
            try:
                repo_status, repo_data = _fetch_json_metadata(
                    repo_url, timeout=self._timeout
                )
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


def get_default_sources() -> list[HfUpstreamSource]:
    return [HfUpstreamSource()]
