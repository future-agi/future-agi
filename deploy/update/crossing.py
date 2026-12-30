"""trajectdb_crossing: ClickHouse -> TrajectDB is manual by design, never an updater's step.

This release reads TrajectDB only. An install that still has its traces, scores and metrics in
ClickHouse keeps them there until futureagi-migrate-to-trajectdb has moved them. An updater that went
ahead would start a healthy, empty store beside the old data and report success, so every path that
could do that (plan, apply, automatic setup) refuses here first and names the guide.

The switch is what the host has: the project's containers, or its volumes when there are none. It is
never a receipt of the migration tool, which records that a phase ran and not that data arrived.
"""
from __future__ import annotations

from typing import Any, Collection, Iterable, Mapping, Optional

from .install import InstallError

CROSSING = "trajectdb_crossing"
LEGACY_SERVICE, LEGACY_VOLUME = "clickhouse", "clickhouse-data"
SERVICE, VOLUME = "trajectdb", "trajectdb-data"
GUIDE = "docs/MIGRATION_TRAJECTDB.md"
TOOL = "futureagi-migrate-to-trajectdb"
# Fixed text: setup prints it on the terminal, so no path, project name or env value goes in.
REFUSAL = (
    "this install still keeps its traces, scores and metrics in ClickHouse, and this release reads TrajectDB only. "
    f"Moving them is manual by design ({CROSSING}): neither bin/update nor automatic updates do it. Follow {GUIDE}, "
    f"starting with `{TOOL} preflight`. Do not start this release's stack before the guide's cutover: it would come "
    "up with an empty TrajectDB. After the cutover remove the old clickhouse container, keep its clickhouse-data "
    "volume for a rollback, and check again. This run changed nothing"
)


def crosses(source_services: Collection[str], target_services: Collection[str]) -> bool:
    """Whether going from one set of Compose services to the other changes the store.

    A source with both stores is part-way through the guide, so it still crosses.
    """
    return LEGACY_SERVICE in source_services and SERVICE in target_services


def _has_volume(installation: Any, volume: str) -> bool:
    """Compose labels every volume it creates, whatever its name."""
    result = installation.docker_run(
        "volume", "ls", "-q", "--filter", f"label=com.docker.compose.project={installation.project}",
        "--filter", f"label=com.docker.compose.volume={volume}", check=False)
    if result.returncode != 0:
        # Never "no": that would let a ClickHouse install through without looking.
        raise InstallError(installation.describe_failure(result))
    return bool(result.stdout.strip())


def crossing_refusal(installation: Any, containers: Iterable[Mapping[str, Any]]) -> Optional[str]:
    """REFUSAL while the project's data is in ClickHouse, else None. Reads only."""
    services = {c.get("service") for c in containers if not c.get("oneoff")}
    if crosses(services, {SERVICE}):
        return REFUSAL
    if SERVICE in services:
        return None
    # No store container either way, after `docker compose down` say.
    if _has_volume(installation, LEGACY_VOLUME) and not _has_volume(installation, VOLUME):
        return REFUSAL
    return None
