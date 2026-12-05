"""Cutover evidence: resolved deployment endpoints, not the operator's ambient env."""

import json
import re
from pathlib import Path

# Several workloads can have the same role. HTTP and native routes may be
# configured independently and must be attested separately.
ROLES = {
    "v2-http": "http",
    "v2-native": "native",
    "legacy": "native",
    "collector": "http",
    "cdc-http": "http",
    "cdc-native": "native",
    "catalog-reader": "native",
    "collector-catalog": "http",
    "catalog-consumer": "http",
}
CATALOG_ROLES = {"catalog-reader", "collector-catalog", "catalog-consumer"}
_FIELDS = {"workload", "transport", "host", "port", "database"}


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key in client inventory")
        result[key] = value
    return result


def load_inventory(path):
    if not path:
        raise ValueError("client routing unknown: --client-inventory FILE is required")
    try:
        return json.loads(Path(path).read_text(), object_pairs_hook=_unique)
    except (OSError, ValueError):
        # Even an invalid inventory might contain credentials. Never echo it.
        raise ValueError(
            "client routing unknown: unreadable, invalid or duplicate-key client inventory"
        ) from None


def endpoint_problems(inventory, target, catalog_database):
    """Compare each attestation with the independently selected target."""
    if not isinstance(inventory, dict):
        return ["client role inventory unknown: expected an object"]
    if inventory.keys() != ROLES.keys():
        missing = ", ".join(sorted(ROLES.keys() - inventory.keys()))
        return [
            f"client role inventory incomplete or unknown: {missing or 'unexpected role'}"
        ]
    problems = []
    for role, transport in ROLES.items():
        entries = inventory[role]
        if entries == "disabled" and role != "v2-http":
            continue
        if not isinstance(entries, list) or not entries:
            problems.append(
                f"{role}: no deployed workload endpoints or valid disabled status"
            )
            continue
        database = catalog_database if role in CATALOG_ROLES else target["database"]
        if role in CATALOG_ROLES and (not database or database == target["database"]):
            problems.append(f"{role}: select the independent --target-catalog-database")
            continue
        port = target["http_port" if transport == "http" else "tcp_port"]
        workloads = set()
        for entry in entries:
            if not isinstance(entry, dict) or entry.keys() != _FIELDS:
                problems.append(f"{role}: malformed deployment endpoint")
                continue
            workload = entry["workload"]
            if (
                not isinstance(workload, str)
                or not re.fullmatch(r"[A-Za-z0-9_.:/-]+", workload)
                or workload in workloads
            ):
                problems.append(f"{role}: missing or ambiguous workload identity")
                continue
            workloads.add(workload)
            if (
                entry["transport"] != transport
                or entry["host"] != target["host"]
                or type(entry["port"]) is not int
                or entry["port"] != port
                or entry["database"] != database
            ):
                problems.append(
                    f"{role} ({workload}): does not match target host, transport, port and database"
                )
    return problems
