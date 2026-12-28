"""Django management command for upstream RL environment discovery, pinning, materialization, and warm-cache reconciliation."""

from __future__ import annotations

import importlib
import json
import uuid
from collections.abc import Callable, Mapping
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from simulate.models.env_hub_upstream import (
    EnvHubUpstreamPin,
    UpstreamEcosystem,
    UpstreamPinState,
    UpstreamSourceKind,
    UpstreamStorageTier,
)
from simulate.services.env_hub.importers import get_materializer
from simulate.services.env_hub.importers.contracts import (
    Ecosystem,
    SourceKind,
    UpstreamErrorCode,
    UpstreamIndexError,
    UpstreamRef,
)
from simulate.services.env_hub.importers.materialize import (
    canonical_cli_ref,
    deterministic_workflow_id,
    materialization_available,
)
from simulate.services.env_hub.importers.warm import reconcile_tier1_warm_cache
from simulate.services.env_hub.licenses import LicenseHosting, evaluate_licenses

DiscoverCallable = Callable[..., Mapping[str, Any]]

_DEFAULT_ECOSYSTEM_BY_SOURCE: dict[SourceKind, Ecosystem] = {
    SourceKind.HF_DATASET: Ecosystem.HARBOR,
    SourceKind.HF_SPACE: Ecosystem.HARBOR,
    SourceKind.GITHUB: Ecosystem.VERIFIERS,
}


def parse_upstream_ref(
    raw_ref: str,
    *,
    ecosystem: str | None = None,
) -> UpstreamRef:
    """Parse a pinned upstream reference string into a validated ``UpstreamRef``.

    Supported formats:
    - ``hf://datasets/<owner>/<repo>@<sha40>[#<subpath>]``
    - ``hf://spaces/<owner>/<repo>@<sha40>[#<subpath>]``
    - ``gh://<owner>/<repo>@<sha40>[#<subpath>]``
    - ``github://<owner>/<repo>@<sha40>[#<subpath>]``
    """
    cleaned = (raw_ref or "").strip()
    if not cleaned:
        raise UpstreamIndexError(
            UpstreamErrorCode.PATH_UNSAFE,
            "Upstream reference must not be empty.",
            status_code=400,
        )

    subpath = ""
    if "#" in cleaned:
        cleaned, subpath = cleaned.split("#", 1)

    source_kind: SourceKind
    remainder: str
    if cleaned.startswith("hf://datasets/"):
        source_kind = SourceKind.HF_DATASET
        remainder = cleaned.removeprefix("hf://datasets/")
    elif cleaned.startswith("hf://spaces/"):
        source_kind = SourceKind.HF_SPACE
        remainder = cleaned.removeprefix("hf://spaces/")
    elif cleaned.startswith("gh://"):
        source_kind = SourceKind.GITHUB
        remainder = cleaned.removeprefix("gh://")
    elif cleaned.startswith("github://"):
        source_kind = SourceKind.GITHUB
        remainder = cleaned.removeprefix("github://")
    else:
        raise UpstreamIndexError(
            UpstreamErrorCode.PATH_UNSAFE,
            f"Unsupported upstream reference scheme in {raw_ref!r}. "
            "Use hf://datasets/<org>/<repo>@<sha40>, hf://spaces/<org>/<repo>@<sha40>, "
            "or gh://<org>/<repo>@<sha40>.",
            status_code=400,
        )

    if "@" not in remainder:
        raise UpstreamIndexError(
            UpstreamErrorCode.FLOATING_REF,
            f"Upstream reference {raw_ref!r} is missing an immutable '@<40-hex-sha>' revision.",
            status_code=400,
        )
    repo, revision = remainder.rsplit("@", 1)

    try:
        resolved_ecosystem = (
            Ecosystem(ecosystem)
            if ecosystem
            else _DEFAULT_ECOSYSTEM_BY_SOURCE[source_kind]
        )
    except ValueError as exc:
        allowed = ", ".join(item.value for item in Ecosystem)
        raise UpstreamIndexError(
            UpstreamErrorCode.FORMAT_UNRECOGNIZED,
            f"Invalid ecosystem {ecosystem!r}; expected one of: {allowed}.",
            status_code=400,
        ) from exc

    return UpstreamRef(
        ecosystem=resolved_ecosystem,
        source_kind=source_kind,
        repo=repo,
        revision=revision,
        subpath=subpath,
    )


def _tier_for_pin(
    *,
    featured: bool,
    license_spdx: str,
) -> UpstreamStorageTier:
    if license_spdx:
        decision = evaluate_licenses(license_spdx)
        if decision.hosting is LicenseHosting.BYO_ONLY:
            return UpstreamStorageTier.BYO
        if decision.hosting is LicenseHosting.REFUSED:
            raise UpstreamIndexError(
                UpstreamErrorCode.LICENSE_REFUSED,
                f"License {license_spdx!r} is refused by Env Hub policy.",
                status_code=409,
            )
    return UpstreamStorageTier.FEATURED if featured else UpstreamStorageTier.LONG_TAIL


def _resolve_pin_for_materialize(
    raw_ref: str,
    *,
    ecosystem: str | None = None,
) -> EnvHubUpstreamPin:
    cleaned = (raw_ref or "").strip()
    try:
        pin_uuid = uuid.UUID(cleaned)
    except ValueError:
        pin_uuid = None

    if pin_uuid is not None:
        pin = EnvHubUpstreamPin.objects.filter(id=pin_uuid, deleted=False).first()
        if pin is None:
            raise CommandError(f"Upstream pin with id {pin_uuid} not found.")
        return pin

    parsed = parse_upstream_ref(cleaned, ecosystem=ecosystem)
    qs = EnvHubUpstreamPin.objects.filter(
        repo=parsed.repo,
        revision=parsed.revision,
        subpath=parsed.subpath,
        deleted=False,
    )
    if ecosystem:
        qs = qs.filter(ecosystem=parsed.ecosystem.value)
    pin = qs.first()
    if pin is None:
        raise CommandError(
            f"No EnvHubUpstreamPin found for {canonical_cli_ref(parsed)}; run with --pin first."
        )
    return pin


def _load_default_discover_fn() -> DiscoverCallable | None:
    """Lazily locate the W6 discovery/indexer entry point if installed."""
    for module_name, attr_name in (
        ("simulate.services.env_hub.importers.indexer", "discover_and_index"),
        ("simulate.services.env_hub.importers.indexer", "discover_upstream_pins"),
    ):
        try:
            mod = importlib.import_module(module_name)
        except ModuleNotFoundError as exc:
            if exc.name == module_name:
                continue
            raise
        candidate = getattr(mod, attr_name, None)
        if callable(candidate):
            return candidate
    try:
        tasks_mod = importlib.import_module("simulate.tasks.env_hub_upstream")
    except ModuleNotFoundError as exc:
        if exc.name == "simulate.tasks.env_hub_upstream":
            return None
        raise
    task_fn = getattr(tasks_mod, "discover_upstream_pins", None)
    if callable(task_fn):
        def _run_task_discover(
            *,
            ecosystem: str | None = None,
            featured: bool = False,
            dry_run: bool = False,
        ) -> Mapping[str, Any]:
            if dry_run:
                return {
                    "status": "planned",
                    "ecosystem": ecosystem,
                    "featured": featured,
                    "discovered": 0,
                    "indexed": 0,
                    "dry_run": True,
                }
            return dict(task_fn())

        return _run_task_discover
    return None


class Command(BaseCommand):
    help = (
        "Discover, pin, materialize, and warm external RL environments "
        "for the Environment Hub upstream importer pipeline."
    )

    # Injectable hook for tests or custom discovery wiring.
    discover_fn: DiscoverCallable | None = None

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--discover",
            action="store_true",
            default=False,
            help="Discover upstream repositories and index metadata-only pointers.",
        )
        parser.add_argument(
            "--pin",
            dest="pin_ref",
            type=str,
            default=None,
            help="Register an immutable upstream pin ref (e.g. hf://datasets/org/repo@<sha40>[#subpath]).",
        )
        parser.add_argument(
            "--ecosystem",
            type=str,
            choices=list(UpstreamEcosystem.values),
            default=None,
            help="Target or filter by upstream ecosystem.",
        )
        parser.add_argument(
            "--featured",
            action="store_true",
            default=False,
            help="Mark pinned environment as Tier 1 featured or filter discovery to featured repos.",
        )
        parser.add_argument(
            "--license",
            dest="license_spdx",
            type=str,
            default="",
            help="Optional SPDX license identifier for --pin.",
        )
        parser.add_argument(
            "--materialize",
            dest="materialize_ref",
            type=str,
            default=None,
            help="Trigger isolated materialization for an upstream pin UUID or canonical ref.",
        )
        parser.add_argument(
            "--warm",
            action="store_true",
            default=False,
            help="Reconcile Tier 1 / top-N E2B warm cache from sealed object storage bytes.",
        )
        parser.add_argument(
            "--top-n",
            dest="top_n",
            type=int,
            default=None,
            help="Override ENV_HUB_UPSTREAM_WARM_TOP_N for --warm reconciliation.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            default=False,
            help="Plan actions and validate inputs without mutating DB or starting workflows.",
        )
        parser.add_argument(
            "--json",
            dest="as_json",
            action="store_true",
            default=False,
            help="Emit deterministic JSON output.",
        )

    def handle(self, *args: object, **options: Any) -> None:
        do_discover = bool(options.get("discover"))
        pin_ref = options.get("pin_ref")
        ecosystem = options.get("ecosystem")
        featured = bool(options.get("featured"))
        license_spdx = str(options.get("license_spdx") or "").strip()
        materialize_ref = options.get("materialize_ref")
        do_warm = bool(options.get("warm"))
        top_n = options.get("top_n")
        dry_run = bool(options.get("dry_run"))
        as_json = bool(options.get("as_json"))

        if not any((do_discover, pin_ref, materialize_ref, do_warm)):
            raise CommandError(
                "Specify at least one action: --discover, --pin <ref>, --materialize <ref>, or --warm."
            )

        report: dict[str, Any] = {"dry_run": dry_run}
        summary_lines: list[str] = []

        try:
            if do_discover:
                discover_result = self._handle_discover(
                    ecosystem=ecosystem,
                    featured=featured,
                    dry_run=dry_run,
                )
                report["discover"] = discover_result
                summary_lines.append(
                    f"discover: {discover_result.get('discovered', 0)} discovered, "
                    f"{discover_result.get('indexed', 0)} indexed"
                )

            if pin_ref:
                pin_result = self._handle_pin(
                    raw_ref=str(pin_ref),
                    ecosystem=ecosystem,
                    featured=featured,
                    license_spdx=license_spdx,
                    dry_run=dry_run,
                )
                report["pin"] = pin_result
                action_label = (
                    "planned"
                    if dry_run
                    else ("created" if pin_result.get("created") else "updated")
                )
                summary_lines.append(
                    f"pin ({action_label}): {pin_result['canonical_ref']} "
                    f"[ecosystem={pin_result['ecosystem']} tier={pin_result['tier']}]"
                )

            if materialize_ref:
                mat_result = self._handle_materialize(
                    raw_ref=str(materialize_ref),
                    ecosystem=ecosystem,
                    dry_run=dry_run,
                )
                report["materialize"] = mat_result
                summary_lines.append(
                    f"materialize: pin={mat_result['pin_id']} "
                    f"workflow_id={mat_result['workflow_id']} state={mat_result['state']}"
                )

            if do_warm:
                warm_summary = reconcile_tier1_warm_cache(
                    top_n=top_n,
                    dry_run=dry_run,
                )
                report["warm"] = warm_summary.to_dict()
                summary_lines.append(
                    f"warm (top_n={warm_summary.top_n}): "
                    f"{len(warm_summary.warmed)} warmed, "
                    f"{len(warm_summary.skipped)} skipped, "
                    f"{len(warm_summary.evicted)} evicted, "
                    f"{len(warm_summary.failed)} failed"
                )
        except UpstreamIndexError as exc:
            raise CommandError(f"{exc.code.value}: {exc.message}") from exc

        if as_json:
            self.stdout.write(json.dumps(report, indent=2, sort_keys=True))
        else:
            for line in summary_lines:
                self.stdout.write(line)

    def _handle_discover(
        self,
        *,
        ecosystem: str | None,
        featured: bool,
        dry_run: bool,
    ) -> dict[str, Any]:
        fn = self.discover_fn or _load_default_discover_fn()
        if fn is None:
            raise CommandError(
                "Upstream discovery indexer is not available yet "
                "(simulate.services.env_hub.importers.indexer)."
            )
        result = fn(
            ecosystem=ecosystem,
            featured=featured,
            dry_run=dry_run,
        )
        return dict(result) if isinstance(result, Mapping) else {"result": result}

    def _handle_pin(
        self,
        *,
        raw_ref: str,
        ecosystem: str | None,
        featured: bool,
        license_spdx: str,
        dry_run: bool,
    ) -> dict[str, Any]:
        ref = parse_upstream_ref(raw_ref, ecosystem=ecosystem)
        tier = _tier_for_pin(featured=featured, license_spdx=license_spdx)
        cli_ref = canonical_cli_ref(ref)

        if dry_run:
            return {
                "pin_id": None,
                "created": False,
                "ecosystem": ref.ecosystem.value,
                "source_kind": ref.source_kind.value,
                "repo": ref.repo,
                "subpath": ref.subpath,
                "revision": ref.revision,
                "tier": int(tier),
                "featured": featured and tier is UpstreamStorageTier.FEATURED,
                "upstream_license_spdx": license_spdx,
                "canonical_ref": cli_ref,
                "dry_run": True,
            }

        defaults: dict[str, Any] = {
            "source_kind": UpstreamSourceKind(ref.source_kind.value),
            "tier": tier,
            "featured": featured and tier is UpstreamStorageTier.FEATURED,
            "upstream_license_spdx": license_spdx,
            "state": UpstreamPinState.POINTER,
            "last_checked_at": timezone.now(),
        }
        pin, created = EnvHubUpstreamPin.objects.get_or_create(
            ecosystem=UpstreamEcosystem(ref.ecosystem.value),
            repo=ref.repo,
            subpath=ref.subpath,
            revision=ref.revision,
            defaults=defaults,
        )
        if not created:
            updated_fields: list[str] = []
            if featured and int(pin.tier) != int(UpstreamStorageTier.BYO) and not pin.featured:
                pin.featured = True
                pin.tier = UpstreamStorageTier.FEATURED
                updated_fields.extend(["featured", "tier"])
            if license_spdx and pin.upstream_license_spdx != license_spdx:
                pin.upstream_license_spdx = license_spdx
                updated_fields.append("upstream_license_spdx")
            if updated_fields:
                updated_fields.append("updated_at")
                pin.save(update_fields=updated_fields)

        return {
            "pin_id": str(pin.id),
            "created": created,
            "ecosystem": str(pin.ecosystem),
            "source_kind": str(pin.source_kind),
            "repo": pin.repo,
            "subpath": pin.subpath,
            "revision": pin.revision,
            "tier": int(pin.tier),
            "featured": bool(pin.featured),
            "upstream_license_spdx": pin.upstream_license_spdx,
            "state": str(pin.state),
            "canonical_ref": cli_ref,
            "dry_run": False,
        }

    def _handle_materialize(
        self,
        *,
        raw_ref: str,
        ecosystem: str | None,
        dry_run: bool,
    ) -> dict[str, Any]:
        pin = _resolve_pin_for_materialize(raw_ref, ecosystem=ecosystem)
        workflow_id = deterministic_workflow_id(pin)
        if dry_run:
            if int(pin.tier) == int(UpstreamStorageTier.BYO):
                raise UpstreamIndexError(
                    UpstreamErrorCode.LICENSE_REFUSED,
                    "Tier 3 (BYO) pins cannot be materialized on Future AGI servers.",
                    status_code=409,
                )
            if not materialization_available():
                raise UpstreamIndexError(
                    UpstreamErrorCode.MATERIALIZATION_UNAVAILABLE,
                    "Server-side materialization is unavailable on this deployment.",
                    status_code=501,
                )
            return {
                "pin_id": str(pin.id),
                "workflow_id": workflow_id,
                "state": str(pin.state),
                "would_materialize": pin.state
                not in (
                    UpstreamPinState.SEALED,
                    UpstreamPinState.MATERIALIZING,
                    UpstreamPinState.CERTIFYING,
                ),
                "dry_run": True,
            }

        started_id = get_materializer().request(pin)
        return {
            "pin_id": str(pin.id),
            "workflow_id": started_id,
            "state": str(pin.state),
            "dry_run": False,
        }


__all__ = [
    "Command",
    "parse_upstream_ref",
]
