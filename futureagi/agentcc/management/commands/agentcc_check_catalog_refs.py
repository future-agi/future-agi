"""Report, read-only, the org servers that carry a catalog_ref and which write
introduced each.

Only the connector catalog's own add may give a server a catalog_ref. A ref
stored before that rule may have been written some other way. For each org's
active config this lists every server with a catalog_ref key (under any
spelling, a null or blank one included) and the config version that first
introduced it: the oldest version from which the server carries the same ref
keys through to the active version. The heuristic: a version is a catalog
write when its change description is one the catalog writers set ("Add
connector ... from the catalog", "Add OAuth connector ...", "Configure MCP
OAuth app ..."); any other introducing version is flagged NON-CATALOG. A
description is only a hint (an older version may carry a description from a
legacy writer), so a flagged ref is a lead to look at, not proof.

``--counts-only`` prints only integer counts, no org, server, URL or ref, and is
the form to use outside local diagnosis. The command opens a read-only
transaction and exits 0.
"""

from django.core.management.base import BaseCommand
from django.db import connection, transaction

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.serializers.org_config import _catalog_ref_keys, connector_catalog_ref

CATALOG_DESCRIPTION_PREFIXES = (
    "Add connector ",
    "Add OAuth connector ",
    "Configure MCP OAuth app ",
)


def _servers(config):
    mcp = config.mcp if isinstance(config.mcp, dict) else {}
    servers = mcp.get("servers")
    return servers if isinstance(servers, dict) else {}


def _introducing_version(versions, server_id, keys):
    """The oldest version from which ``server_id`` carries ``keys`` through
    the last (active) version of ``versions`` (oldest first)."""
    introduced = versions[-1]
    for config in reversed(versions):
        if _catalog_ref_keys(_servers(config).get(server_id)) != keys:
            break
        introduced = config
    return introduced


def _census(config_rows):
    """Findings of one org: (server_id, version, description, kinds)."""
    rows = []
    active = config_rows[-1]
    for server_id, entry in sorted(_servers(active).items()):
        keys = _catalog_ref_keys(entry)
        if not keys:
            continue
        introduced = _introducing_version(config_rows, server_id, keys)
        catalog = (introduced.change_description or "").startswith(
            CATALOG_DESCRIPTION_PREFIXES
        )
        has_ref = connector_catalog_ref(entry) is not None
        odd = not has_ref or "catalog_ref" not in keys
        rows.append((server_id, introduced.version, has_ref, catalog, odd))
    return rows


class Command(BaseCommand):
    help = (
        "Read-only report of org servers with a catalog_ref and the write that "
        "introduced each. --counts-only prints only integer counts."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--counts-only",
            action="store_true",
            help="Print only integer counts: no org, server, URL or ref.",
        )

    def handle(self, *args, **options):
        orgs = servers_with_ref = non_catalog = odd_refs = 0
        lines = []
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
            org_ids = (
                AgentccOrgConfig._base_manager.filter(is_active=True, deleted=False)
                .values_list("organization_id", flat=True)
                .distinct()
            )
            for org_id in org_ids:
                configs = list(
                    AgentccOrgConfig._base_manager.filter(
                        organization_id=org_id, deleted=False
                    ).order_by("version")
                )
                active = [c for c in configs if c.is_active]
                if not active:
                    continue
                orgs += 1
                chain = [c for c in configs if c.version <= active[-1].version]
                for server_id, version, has_ref, catalog, odd in _census(chain):
                    servers_with_ref += has_ref
                    non_catalog += has_ref and not catalog
                    odd_refs += odd
                    flag = "" if catalog else " NON-CATALOG"
                    lines.append(
                        f"org={org_id} server={server_id} version={version} "
                        f"ref={'set' if has_ref else 'null-or-blank'}"
                        f"{' odd-spelling' if odd and has_ref else ''}{flag}"
                    )
        if not options["counts_only"]:
            for line in lines:
                self.stdout.write(line)
        self.stdout.write(f"orgs_scanned={orgs}")
        self.stdout.write(f"servers_with_catalog_ref={servers_with_ref}")
        self.stdout.write(f"servers_ref_introduced_by_non_catalog_write={non_catalog}")
        self.stdout.write(f"servers_with_null_blank_or_camelcase_ref={odd_refs}")
