"""Platform Wave 0 shared contracts for external RL environment importers."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from enum import Enum, IntEnum
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Protocol

if TYPE_CHECKING:
    from simulate.models.env_hub_upstream import EnvHubUpstreamPin

__all__ = [
    "OCI_DIGEST_RE",
    "PIN_SCHEMA_ID",
    "PIN_SCHEMA_PATH",
    "REPO_RE",
    "SHA40_RE",
    "UPSTREAM_LOCK_FILENAME",
    "Ecosystem",
    "HeadResult",
    "HeadStatus",
    "MaterializerPort",
    "SourceKind",
    "StorageTier",
    "UpstreamErrorCode",
    "UpstreamIndexError",
    "UpstreamProbe",
    "UpstreamRef",
    "UpstreamSource",
]

UPSTREAM_LOCK_FILENAME: Final[str] = "upstream.lock.json"
PIN_SCHEMA_ID: Final[str] = "futureagi.env-upstream-pin.v1"
PIN_SCHEMA_PATH: Final[Path] = Path(__file__).with_name(
    "env-upstream-pin.v1.schema.json"
)

SHA40_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{40}\Z", re.ASCII)
OCI_DIGEST_RE: Final[re.Pattern[str]] = re.compile(
    r"^sha256:[0-9a-f]{64}\Z", re.ASCII
)
REPO_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*\Z", re.ASCII
)
_CONTROL_CHAR_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")


class Ecosystem(str, Enum):
    HARBOR = "harbor"
    MIMO = "mimo"
    NEMO_GYM = "nemo_gym"
    VERIFIERS = "verifiers"
    SKYRL_VERL = "skyrl_verl"


class StorageTier(IntEnum):
    FEATURED = 1
    LONG_TAIL = 2
    BYO = 3


class SourceKind(str, Enum):
    HF_DATASET = "hf_dataset"
    HF_SPACE = "hf_space"
    GITHUB = "github"


class HeadStatus(str, Enum):
    HEALTHY = "healthy"
    MOVED = "moved"
    GONE = "gone"
    RELICENSED = "relicensed"
    TRANSIENT_ERROR = "transient_error"


class UpstreamErrorCode(str, Enum):
    FLOATING_REF = "FLOATING_REF"
    DIGEST_REQUIRED = "DIGEST_REQUIRED"
    LICENSE_UNKNOWN = "LICENSE_UNKNOWN"
    LICENSE_REFUSED = "LICENSE_REFUSED"
    LICENSE_ACK_REQUIRED = "LICENSE_ACK_REQUIRED"
    TOKEN_REQUIRED = "TOKEN_REQUIRED"
    UPSTREAM_GONE = "UPSTREAM_GONE"
    UPSTREAM_MOVED = "UPSTREAM_MOVED"
    FETCH_DENIED = "FETCH_DENIED"
    PATH_UNSAFE = "PATH_UNSAFE"
    SIZE_LIMIT = "SIZE_LIMIT"
    FORMAT_UNRECOGNIZED = "FORMAT_UNRECOGNIZED"
    NOT_CERTIFIABLE = "NOT_CERTIFIABLE"
    MATERIALIZATION_UNAVAILABLE = "MATERIALIZATION_UNAVAILABLE"
    PIN_CONFLICT = "PIN_CONFLICT"
    GUARD_TRIPPED = "GUARD_TRIPPED"


class UpstreamIndexError(Exception):
    """Fail-loud service error mirroring EnvHubPublishError."""

    def __init__(
        self,
        code: UpstreamErrorCode,
        message: str,
        *,
        status_code: int = 400,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _validate_subpath(subpath: str) -> str:
    if not subpath:
        return ""
    if (
        len(subpath) > 256
        or _CONTROL_CHAR_RE.search(subpath)
        or "\\" in subpath
        or subpath.startswith("/")
    ):
        raise UpstreamIndexError(
            UpstreamErrorCode.PATH_UNSAFE,
            f"Unsafe upstream subpath: {subpath!r}.",
            status_code=400,
        )
    parts = PurePosixPath(subpath).parts
    if any(part in ("", ".", "..") for part in parts):
        raise UpstreamIndexError(
            UpstreamErrorCode.PATH_UNSAFE,
            f"Unsafe upstream subpath traversal segment in {subpath!r}.",
            status_code=400,
        )
    return "/".join(parts)


@dataclass(frozen=True)
class UpstreamRef:
    ecosystem: Ecosystem
    source_kind: SourceKind
    repo: str
    revision: str
    subpath: str = ""
    oci_digests: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if not isinstance(self.ecosystem, Ecosystem):
            object.__setattr__(self, "ecosystem", Ecosystem(self.ecosystem))
        if not isinstance(self.source_kind, SourceKind):
            object.__setattr__(self, "source_kind", SourceKind(self.source_kind))
        if not REPO_RE.fullmatch(self.repo) or ".." in self.repo:
            raise UpstreamIndexError(
                UpstreamErrorCode.PATH_UNSAFE,
                f"Invalid upstream repository identifier: {self.repo!r}.",
                status_code=400,
            )
        if not SHA40_RE.fullmatch(self.revision):
            raise UpstreamIndexError(
                UpstreamErrorCode.FLOATING_REF,
                f"Upstream revision {self.revision!r} must be a 40-char lowercase hex SHA.",
                status_code=400,
            )
        object.__setattr__(self, "subpath", _validate_subpath(self.subpath))

        frozen: dict[str, str] = {}
        for image, digest in sorted(self.oci_digests.items()):
            if not image or _CONTROL_CHAR_RE.search(image) or not OCI_DIGEST_RE.fullmatch(digest):
                raise UpstreamIndexError(
                    UpstreamErrorCode.DIGEST_REQUIRED,
                    f"OCI image {image!r} has invalid or unpinned digest {digest!r}.",
                    status_code=400,
                )
            frozen[image] = digest
        object.__setattr__(self, "oci_digests", MappingProxyType(frozen))

    @property
    def upstream_url(self) -> str:
        if self.source_kind is SourceKind.HF_DATASET:
            base = f"https://huggingface.co/datasets/{self.repo}/tree/{self.revision}"
        elif self.source_kind is SourceKind.HF_SPACE:
            base = f"https://huggingface.co/spaces/{self.repo}/tree/{self.revision}"
        else:
            base = f"https://github.com/{self.repo}/tree/{self.revision}"
        return f"{base}/{self.subpath}" if self.subpath else base


@dataclass(frozen=True)
class UpstreamProbe:
    ref: UpstreamRef
    card_license: str | None = None
    tags: tuple[str, ...] = ()
    columns: tuple[str, ...] = ()
    split_counts: Mapping[str, int] = field(
        default_factory=lambda: MappingProxyType({})
    )
    gated: bool = False
    private: bool = False
    featured: bool = False
    title: str = ""
    summary: str = ""
    domain: str = "general"
    modalities: tuple[str, ...] = ("text",)

    def __post_init__(self) -> None:
        object.__setattr__(self, "tags", tuple(self.tags))
        object.__setattr__(self, "columns", tuple(self.columns))
        object.__setattr__(self, "modalities", tuple(self.modalities))
        object.__setattr__(
            self, "split_counts", MappingProxyType(dict(self.split_counts))
        )


@dataclass(frozen=True)
class HeadResult:
    status: HeadStatus
    current_revision: str | None = None
    current_license_spdx: str | None = None
    detail: str = ""


class MaterializerPort(Protocol):
    """Decouples W6 state/indexer from W7 E2B materializer implementation."""

    def request(self, pin: EnvHubUpstreamPin) -> str:
        """Schedule materialization for a pin and return a workflow/job handle."""
        ...


class UpstreamSource(Protocol):
    """Metadata-only discovery and health probe surface."""

    def discover(self) -> Iterator[UpstreamProbe]: ...

    def head(self, ref: UpstreamRef) -> HeadResult: ...
