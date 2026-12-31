"""Read-only report of org MCP servers carrying a ``catalog_ref`` and the
config version that introduced each.

Run before or after connector catalog migrations for operational visibility.
Opens a PostgreSQL read-only transaction and exits 0.
"""

from __future__ import annotations

from collections.abc import Mapping

from django.core.management.base import BaseCommand
from django.db import connection, transaction

from agentcc.models.org_config import AgentccOrgConfig

CATALOG_DESCRIPTION_PREFIXES = (
    "Add connector ",
    "Add OAuth connector ",
    "Configure MCP OAuth app ",
)


def _catalog_ref_keys(entry: object) -> frozenset[str]:
    if not isinstance(entry, Mapping):
        return frozenset()
    return frozenset(k for k in ("catalog_ref", "catalogRef") if k in entry)


def _connector_catalog_ref(entry: object) -> str | None:
    if not isinstance(entry, Mapping):
        return None
    for key in ("catalog_ref", "catalogRef"):
        raw = entry.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _servers(config: AgentccOrgConfig) -> dict[str, object]:
    mcp = config.mcp if isinstance(config.mcp, dict) else {}
    servers = mcp.get("servers")
    return servers if isinstance(servers, dict) else {}


def _introducing_version(
    versions: list[AgentccOrgConfig], server_id: str, keys: frozenset[str]
) -> AgentccOrgConfig:
    introduced = versions[-1]
    for config in reversed(versions):
        if _catalog_ref_keys(_servers(config).get(server_id)) != keys:
            break
        introduced = config
    return introduced


def _census(
    config_rows: list[AgentccOrgConfig],
) -> list[tuple[str, int, bool, bool, bool]]:
    rows: list[tuple[str, int, bool, bool, bool]] = []
    active = config_rows[-1]
    for server_id, entry in sorted(_servers(active).items()):
        keys = _catalog_ref_keys(entry)
        if not keys:
            continue
        introduced = _introducing_version(config_rows, server_id, keys)
        from_catalog = (introduced.change_description or "").startswith(
            CATALOG_DESCRIPTION_PREFIXES
        )
        has_ref = _connector_catalog_ref(entry) is not None
        odd = not has_ref or "catalog_ref" not in keys
        rows.append((server_id, introduced.version, has_ref, from_catalog, odd))
    return rows


class Command(BaseCommand):
    help = (
        "Read-only report of org servers with a catalog_ref and the write that "
        "introduced each. --counts-only prints only integer counts."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--counts-only",
            action="store_true",
            help="Print only integer counts: no org, server, URL or ref.",
        )

    def handle(self, *args: object, **options: object) -> None:
        del args
        orgs = servers_with_ref = non_catalog = odd_refs = 0
        lines: list[str] = []
        with transaction.atomic():
            if connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION READ ONLY")
            org_ids = (
                AgentccOrgConfig._base_manager.filter(is_active=True, deleted=False)
                .values_list("organization_id", flat=True)
                .distinct()
            )
            for org_id in org_ids:
                # Only these columns: the check also runs from the new image
                # before its migrations add columns to this table.
                configs = list(
                    AgentccOrgConfig._base_manager.filter(
                        organization_id=org_id, deleted=False
                    )
                    .only("version", "is_active", "mcp", "change_description")
                    .order_by("version")
                )
                active = [c for c in configs if c.is_active]
                if not active:
                    continue
                orgs += 1
                chain = [c for c in configs if c.version <= active[-1].version]
                for server_id, version, has_ref, from_catalog, odd in _census(chain):
                    servers_with_ref += int(has_ref)
                    non_catalog += int(has_ref and not from_catalog)
                    odd_refs += int(odd)
                    flag = "" if from_catalog else " NON-CATALOG"
                    lines.append(
                        f"org={org_id} server={server_id} version={version} "
                        f"ref={'set' if has_ref else 'null-or-blank'}"
                        f"{' odd-spelling' if odd and has_ref else ''}{flag}"
                    )
        if not options.get("counts_only"):
            for line in lines:
                self.stdout.write(line)
        self.stdout.write(f"orgs_scanned={orgs}")
        self.stdout.write(f"servers_with_catalog_ref={servers_with_ref}")
        self.stdout.write(f"servers_ref_introduced_by_non_catalog_write={non_catalog}")
        self.stdout.write(f"servers_with_null_blank_or_camelcase_ref={odd_refs}")
