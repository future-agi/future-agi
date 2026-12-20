#!/usr/bin/env python3
"""Fail-closed release promotion gate for the signed self-host update manifest.

Verifies that a published GitHub Release carries both the update manifest and
its Sigstore bundle, verifies the cryptographic signature with the exact host
trust anchor that ``bin/update`` enforces (``deploy.update.trust.Verifier``),
validates the manifest schema and release metadata against the exact bytes
verified by cosign, and—for certified releases carrying a compatibility
validation pointer—also verifies the attached compatibility proof document.

Exits 0 with a JSON summary on stdout only when every check passes. Exits 2
with a structured JSON refusal on stderr on any missing asset, metadata
mismatch, signature failure, or proof error.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

# ``python3 -I`` omits the working directory and PYTHONPATH; insert the repo root
# from this checked-in script location so ``deploy.update`` resolves cleanly.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy.update.compatibility import (
    MAX_PROOF_BYTES,
    PROOF_ASSET,
    CompatibilityError,
    validate_release_proof,
)
from deploy.update.manifest import (
    BUNDLE_ASSET,
    MANIFEST_ASSET,
    ManifestError,
    is_prerelease,
    is_version,
    validate_manifest,
)
from deploy.update.settings import load_settings
from deploy.update.trust import (
    MAX_DOWNLOAD_BYTES,
    PROXY_VARIABLES,
    FetchedManifest,
    Verifier,
)

CANONICAL_REPOSITORY = "future-agi/future-agi"
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_SAFE_ENV_KEYS = (
    "PATH",
    "HOME",
    "TMPDIR",
    "USER",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    *PROXY_VARIABLES,
)


class PromotionGateError(RuntimeError):
    """Fail-closed refusal reason for release promotion."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


def _require(condition: bool, code: str, detail: str) -> None:
    if not condition:
        raise PromotionGateError(code, detail)


def _read_regular_bounded(path: Path, limit: int, label: str) -> bytes:
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise PromotionGateError(
            "asset_unreadable", f"cannot stat {label}: {exc.strerror or exc}"
        ) from None
    _require(
        not stat.S_ISLNK(info.st_mode),
        "asset_symlink_refused",
        f"{label} must not be a symlink",
    )
    _require(
        stat.S_ISREG(info.st_mode),
        "asset_not_regular",
        f"{label} must be a regular file",
    )
    _require(
        0 < info.st_size <= limit,
        "asset_size_invalid",
        f"{label} size {info.st_size} outside 1..{limit} bytes",
    )
    with open(path, "rb") as handle:
        raw = handle.read(limit + 1)
    _require(
        0 < len(raw) <= limit,
        "asset_size_invalid",
        f"{label} read size outside 1..{limit} bytes",
    )
    return raw


def _write_private_copy(destination: Path, raw: bytes) -> Path:
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    return destination


def _fetch_release_metadata(
    version: str, repository: str, *, gh_bin: str = "gh"
) -> dict[str, Any]:
    try:
        completed = subprocess.run(
            [
                gh_bin,
                "release",
                "view",
                version,
                "--repo",
                repository,
                "--json",
                "tagName,isDraft,isPrerelease,assets",
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PromotionGateError(
            "release_query_failed", f"failed to query release {version}: {exc}"
        ) from None
    if completed.returncode != 0:
        detail = (
            completed.stderr or completed.stdout or ""
        ).strip() or f"gh exited {completed.returncode}"
        raise PromotionGateError(
            "release_not_found",
            f"release {version} in {repository} unavailable: {detail}",
        )
    try:
        metadata = json.loads(completed.stdout)
    except ValueError as exc:
        raise PromotionGateError(
            "release_metadata_invalid", f"invalid release JSON for {version}: {exc}"
        ) from None
    _require(
        isinstance(metadata, dict),
        "release_metadata_invalid",
        "release metadata must be a JSON object",
    )
    return metadata


def _download_release_asset(
    version: str,
    repository: str,
    asset_name: str,
    destination_dir: Path,
    *,
    gh_bin: str = "gh",
) -> Path:
    try:
        completed = subprocess.run(
            [
                gh_bin,
                "release",
                "download",
                version,
                "--repo",
                repository,
                "--dir",
                str(destination_dir),
                "--pattern",
                asset_name,
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PromotionGateError(
            "asset_download_failed",
            f"failed to download {asset_name} from {repository}@{version}: {exc}",
        ) from None
    if completed.returncode != 0:
        detail = (
            completed.stderr or completed.stdout or ""
        ).strip() or f"gh exited {completed.returncode}"
        raise PromotionGateError(
            "asset_download_failed",
            f"failed to download {asset_name} from {repository}@{version}: {detail}",
        )
    path = destination_dir / asset_name
    _require(
        path.exists(),
        "asset_missing_after_download",
        f"{asset_name} was not written by gh release download",
    )
    return path


def _verifier_for_gate(
    scratch_root: Path,
    *,
    public_key: Path | None = None,
    offline: bool = False,
) -> Verifier:
    env: dict[str, str] = {
        key: os.environ[key] for key in _SAFE_ENV_KEYS if key in os.environ
    }
    if public_key is not None:
        env["FUTURE_AGI_UPDATE_COSIGN_PUBLIC_KEY"] = str(public_key.resolve())
    if offline:
        env["FUTURE_AGI_UPDATE_COSIGN_OFFLINE"] = "true"
    # Load settings against an empty private directory so no local .env file
    # can ever alter the pinned trust identity or OIDC issuer.
    settings = load_settings(scratch_root, environ=env)
    return Verifier(settings, host_only=True)


def verify_release_manifest(
    version: str,
    *,
    repository: str = CANONICAL_REPOSITORY,
    expected_sha: str | None = None,
    release_metadata: Mapping[str, Any] | None = None,
    assets_dir: Path | None = None,
    public_key: Path | None = None,
    offline: bool = False,
    verifier: Verifier | None = None,
    asset_fetcher: Callable[[str, Path], Path] | None = None,
    gh_bin: str = "gh",
) -> dict[str, Any]:
    """Verify a release carries a valid, signed manifest (and proof when certified)."""
    _require(
        is_version(version),
        "invalid_version",
        f"{version!r} is not a valid platform release tag",
    )
    _require(
        repository == CANONICAL_REPOSITORY,
        "noncanonical_repository",
        f"release promotion gate accepts only {CANONICAL_REPOSITORY!r}, got {repository!r}",
    )
    if expected_sha is not None:
        _require(
            bool(_HEX40_RE.fullmatch(expected_sha)),
            "invalid_expected_sha",
            f"expected_sha must be a 40-char lowercase hex commit SHA, got {expected_sha!r}",
        )

    metadata = (
        dict(release_metadata)
        if release_metadata is not None
        else _fetch_release_metadata(version, repository, gh_bin=gh_bin)
    )
    expected_prerelease = is_prerelease(version)
    _require(
        metadata.get("tagName") == version,
        "release_tag_mismatch",
        f"release tagName {metadata.get('tagName')!r} does not match {version!r}",
    )
    _require(
        metadata.get("isDraft") is False,
        "release_is_draft",
        f"release {version} is still a draft",
    )
    _require(
        metadata.get("isPrerelease") is expected_prerelease,
        "release_prerelease_mismatch",
        f"release {version} isPrerelease={metadata.get('isPrerelease')!r}, expected {expected_prerelease!r}",
    )

    raw_assets = metadata.get("assets")
    if not isinstance(raw_assets, list):
        raise PromotionGateError(
            "release_assets_invalid", "release assets must be a list"
        )
    asset_names = {
        item["name"]
        for item in raw_assets
        if isinstance(item, Mapping) and isinstance(item.get("name"), str)
    }
    missing = [
        name for name in (MANIFEST_ASSET, BUNDLE_ASSET) if name not in asset_names
    ]
    _require(
        not missing,
        "missing_signed_manifest_assets",
        f"release {version} is missing required update assets: {', '.join(missing)}",
    )

    with tempfile.TemporaryDirectory(prefix="fagi-release-gate-") as tmp:
        root = Path(tmp)
        os.chmod(root, 0o700)
        settings_dir = root / "settings"
        settings_dir.mkdir(mode=0o700)
        download_dir = root / "downloads"
        download_dir.mkdir(mode=0o700)
        verify_dir = root / "verify"
        verify_dir.mkdir(mode=0o700)

        def obtain(asset_name: str) -> Path:
            if asset_fetcher is not None:
                return asset_fetcher(asset_name, download_dir)
            if assets_dir is not None:
                candidate = assets_dir / asset_name
                _require(
                    candidate.exists(),
                    "asset_missing",
                    f"{asset_name} not found in {assets_dir}",
                )
                return candidate
            return _download_release_asset(
                version, repository, asset_name, download_dir, gh_bin=gh_bin
            )

        manifest_raw = _read_regular_bounded(
            obtain(MANIFEST_ASSET), MAX_DOWNLOAD_BYTES, MANIFEST_ASSET
        )
        bundle_raw = _read_regular_bounded(
            obtain(BUNDLE_ASSET), MAX_DOWNLOAD_BYTES, BUNDLE_ASSET
        )

        manifest_copy = _write_private_copy(verify_dir / MANIFEST_ASSET, manifest_raw)
        bundle_copy = _write_private_copy(verify_dir / BUNDLE_ASSET, bundle_raw)

        try:
            parsed = json.loads(manifest_raw)
        except ValueError as exc:
            raise PromotionGateError(
                "manifest_invalid_json", f"{MANIFEST_ASSET} is not valid JSON: {exc}"
            ) from None
        try:
            manifest = validate_manifest(parsed)
        except ManifestError as exc:
            raise PromotionGateError("manifest_invalid", str(exc)) from None

        _require(
            manifest["version"] == version,
            "manifest_version_mismatch",
            f"manifest version {manifest['version']!r} does not match release {version!r}",
        )
        expected_channel = "beta" if expected_prerelease else "stable"
        _require(
            manifest["channel"] == expected_channel,
            "manifest_channel_mismatch",
            f"manifest channel {manifest['channel']!r} does not match {expected_channel!r}",
        )
        if expected_sha is not None:
            _require(
                manifest["source_sha"] == expected_sha,
                "manifest_sha_mismatch",
                f"manifest source_sha {manifest['source_sha']!r} does not match expected {expected_sha!r}",
            )

        active_verifier = verifier or _verifier_for_gate(
            settings_dir, public_key=public_key, offline=offline
        )
        fetched = FetchedManifest(
            source=f"github:{repository}@{version}/{MANIFEST_ASSET}",
            directory=verify_dir,
            manifest_path=manifest_copy,
            raw=manifest_raw,
            data=manifest,
            bundle_path=bundle_copy,
            bundle_source=f"github:{repository}@{version}/{BUNDLE_ASSET}",
        )
        verification = active_verifier.verify(fetched)
        _require(
            verification.verified is True,
            "signature_verification_failed",
            verification.error or "cosign signature verification failed",
        )

        validation = (manifest.get("compatibility") or {}).get("validation")
        proof_verified = False
        proof_sha256: str | None = None
        if validation is not None:
            _require(
                validation.get("asset") == PROOF_ASSET,
                "proof_asset_name_invalid",
                f"manifest compatibility.validation.asset must be {PROOF_ASSET!r}",
            )
            _require(
                PROOF_ASSET in asset_names,
                "missing_compatibility_proof_asset",
                f"certified release {version} is missing required proof asset {PROOF_ASSET}",
            )
            proof_raw = _read_regular_bounded(
                obtain(PROOF_ASSET), MAX_PROOF_BYTES, PROOF_ASSET
            )
            try:
                validate_release_proof(proof_raw, manifest, repository=repository)
            except CompatibilityError as exc:
                raise PromotionGateError(
                    "compatibility_proof_invalid", str(exc)
                ) from None
            proof_verified = True
            proof_sha256 = hashlib.sha256(proof_raw).hexdigest()

        return {
            "verified": True,
            "repository": repository,
            "version": version,
            "channel": manifest["channel"],
            "source_sha": manifest["source_sha"],
            "manifest_sha256": hashlib.sha256(manifest_raw).hexdigest(),
            "bundle_sha256": hashlib.sha256(bundle_raw).hexdigest(),
            "signature_method": verification.method,
            "signer": verification.signer,
            "automatic_apply": bool(
                (manifest.get("compatibility") or {}).get("automatic_apply", False)
            ),
            "proof_verified": proof_verified,
            "proof_sha256": proof_sha256,
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--version",
        required=True,
        help="Release tag (vX.Y.Z, vX.Y.Z-beta.N, or vX.Y.Z-rc.N)",
    )
    parser.add_argument(
        "--repository",
        default=CANONICAL_REPOSITORY,
        help="GitHub repository (owner/name)",
    )
    parser.add_argument(
        "--expected-sha",
        default=None,
        help="Optional 40-char commit SHA expected in manifest.source_sha",
    )
    parser.add_argument(
        "--release-json",
        type=Path,
        default=None,
        help="Offline release metadata JSON file (tests)",
    )
    parser.add_argument(
        "--assets-dir",
        type=Path,
        default=None,
        help="Offline directory containing release assets (tests)",
    )
    parser.add_argument(
        "--public-key",
        type=Path,
        default=None,
        help="Optional cosign public key (tests)",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Ignore transparency log with --public-key (tests)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        release_metadata = None
        if args.release_json is not None:
            raw_meta = _read_regular_bounded(
                args.release_json, MAX_DOWNLOAD_BYTES, str(args.release_json)
            )
            try:
                decoded = json.loads(raw_meta)
            except ValueError as exc:
                raise PromotionGateError(
                    "release_metadata_invalid", f"invalid release metadata JSON: {exc}"
                ) from None
            _require(
                isinstance(decoded, dict),
                "release_metadata_invalid",
                "release metadata must be a JSON object",
            )
            release_metadata = decoded
        receipt = verify_release_manifest(
            args.version,
            repository=args.repository,
            expected_sha=args.expected_sha,
            release_metadata=release_metadata,
            assets_dir=args.assets_dir,
            public_key=args.public_key,
            offline=args.offline,
        )
    except PromotionGateError as exc:
        payload = {
            "verified": False,
            "code": exc.code,
            "detail": exc.detail,
            "version": args.version,
        }
        print(json.dumps(payload, sort_keys=True), file=sys.stderr)
        return 2
    print(json.dumps(receipt, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
