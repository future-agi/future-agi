"""OSS topology and cutover planning helpers."""
from __future__ import annotations
from dataclasses import dataclass
from typing import Literal
Topology = Literal["standalone-compose", "distributed-compose", "self-hosted-helm"]
@dataclass(frozen=True)
class TopologyPlan:
    topology: Topology
    target_image: str
    services: tuple[str, ...]
    retained_services: tuple[str, ...]
    retired_services: tuple[str, ...]
    sizing: dict[str, str]
def topology_plan(topology: Topology) -> TopologyPlan:
    if topology == "standalone-compose": return TopologyPlan(topology,"ghcr.io/future-agi/trajectdb:v1.14.2",("trajectdb","trajectdb-pg-mirror"),("postgres","legacy-clickhouse-volume"),("clickhouse","oss_outbox_cdc"),{"memory":"2-4 GiB","query_memory":"1024 MiB"})
    if topology == "distributed-compose": return TopologyPlan(topology,"ghcr.io/future-agi/trajectdb:v1.14.2",("trajectdb","trajectdb-pg-mirror","trajectdb-bootstrap"),("error-feed-kafka","postgres","legacy-clickhouse-volume"),("clickhouse","peerdb","property-catalog-clickhouse"),{"memory":"8-32 GiB","query_memory":"2048 MiB"})
    return TopologyPlan(topology,"ghcr.io/future-agi/trajectdb:v1.14.2",("trajectdb","trajectdb-pg-mirror","migration-job"),("postgres","legacy-clickhouse-pvc-keep"),("clickhouse-statefulset","outbox-cdc"),{"memory":"8-32 GiB","query_memory":"2048-4096 MiB"})
def cutover_steps(topology: Topology) -> tuple[str,...]: return ("preflight","plan","schema","backfill","catchup","stop writers","freeze","catchup","populate","verify V1-V7","cutover","smoke","soak","decommission")
