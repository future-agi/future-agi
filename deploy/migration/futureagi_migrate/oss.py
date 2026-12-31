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
    sizing = {
        "memory": "2–4 GiB for small single-user/dev stores; 16–32 GiB for multi-reader 500k–2M+ span stores",
        "query_memory": "512 MiB per query on v1.14.2; v1.14.16 adds --max-total-query-memory-mb",
    }
    if topology == "standalone-compose": return TopologyPlan(topology,"ghcr.io/future-agi/trajectdb:v1.14.2",("trajectdb","trajectdb-pg-mirror"),("postgres","legacy-clickhouse-volume"),("clickhouse","oss_outbox_cdc"),sizing)
    if topology == "distributed-compose": return TopologyPlan(topology,"ghcr.io/future-agi/trajectdb:v1.14.2",("trajectdb","trajectdb-pg-mirror","trajectdb-bootstrap"),("error-feed-kafka","postgres","legacy-clickhouse-volume"),("clickhouse","peerdb","property-catalog-clickhouse"),sizing)
    return TopologyPlan(topology,"ghcr.io/future-agi/trajectdb:v1.14.2",("trajectdb","trajectdb-pg-mirror","migration-job"),("postgres","legacy-clickhouse-pvc-keep"),("clickhouse-statefulset","outbox-cdc"),sizing)
def cutover_steps(topology: Topology) -> tuple[str,...]:
    """The runbook's three steps. One store takes writes at any moment, so the
    new release starts last."""
    return (
        "1 transfer: start trajectdb","1 transfer: schema","1 transfer: start trajectdb-pg-mirror","1 transfer: preflight","1 transfer: backfill","1 transfer: catchup",
        "2 verify: stop writers","2 verify: freeze","2 verify: catchup","2 verify: populate","2 verify: verify V1-V7","2 verify: cutover",
        "3 switch: stop clickhouse","3 switch: start the new release","3 switch: smoke",
        "soak","decommission",
    )
