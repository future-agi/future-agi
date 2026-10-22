"""The hosted 3x2 replacement proof covers every packaged identity table.

Offline: compares deploy/clickhouse/cluster-acceptance/acceptance.py's
inventory with the packaged cluster plan. The proof itself runs only in the
hosted cluster job.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

from tracer.services.clickhouse.v2.cluster_schema import ClusterTopology, native_plan


def _acceptance_module():
    path = (
        Path(__file__).resolve().parents[3]
        / "deploy/clickhouse/cluster-acceptance/acceptance.py"
    )
    spec = importlib.util.spec_from_file_location("cluster_acceptance_inventory", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_hosted_replacement_proof_covers_every_native_identity_table():
    """A new ReplacingMergeTree table cannot silently escape the hosted proof."""
    topology = ClusterTopology("test_cluster_v1", "test_cluster", "/tests/cluster")
    planned = {
        step.name.removesuffix("_local")
        for step in native_plan(topology)
        if step.engine == "ReplicatedReplacingMergeTree"
    }
    assert planned == set(_acceptance_module().NATIVE_IDENTITY_TABLES)
