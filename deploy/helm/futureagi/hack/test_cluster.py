#!/usr/bin/env python3
"""Helm/manifest contracts for opt-in storage; does not claim a Kubernetes run."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

import yaml

CHART = Path(__file__).resolve().parents[1]
REPOSITORY = CHART.parents[2]
# Single-node renderings must equal the merge-base with dev (pinned dev
# 44285494beb2797506c7394f52e7383300019ace) except for these env additions.
SINGLE_NODE_BASELINE = CHART / "hack/single-node-baseline.json"
SINGLE_NODE_VALUES = ("examples/bundled.yaml", "examples/external.yaml")
INTENDED_ENV_ADDITIONS = frozenset(
    {
        # Backend/worker/bootstrap pods: the opt-in switch and its (unused
        # while disabled) topology description.
        "CH_CLUSTER_ENABLED",
        "CH_CLUSTER_NAME",
        "CH_CLUSTER_KEEPER_PREFIX",
        "CH_CLUSTER_SHARDS",
        "CH_CLUSTER_REPLICAS",
        "CH_CLUSTER_INSERT_QUORUM",
        # Collector: Distributed acknowledgement mode, false/0 on a single node.
        "FI_CH_DISTRIBUTED",
        "FI_CH_INSERT_QUORUM",
    }
)


def render_chart(chart, values, *extra):
    args = [os.environ.get("HELM", "helm"), "template", "fixture", str(chart)]
    for value in values:
        args += ["-f", str(CHART / value)]
    result = subprocess.run(args + list(extra), check=True, capture_output=True, text=True)
    return [obj for obj in yaml.safe_load_all(result.stdout) if obj]


def _strip(obj):
    """Remove the intended env additions and per-render random Secret values."""
    if obj.get("kind") == "Secret":
        for key in ("data", "stringData"):
            if key in obj:
                obj[key] = sorted(obj[key])  # random per render; keep key names
    stack = [obj]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            env = node.get("env")
            if isinstance(env, list):
                node["env"] = [
                    item
                    for item in env
                    if not (isinstance(item, dict) and item.get("name") in INTENDED_ENV_ADDITIONS)
                ]
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return obj


def single_node_digests(chart):
    digests = {}
    for values in SINGLE_NODE_VALUES:
        for obj in render_chart(chart, (values,)):
            key = f"{values}:{obj['kind']}/{obj['metadata']['name']}"
            text = json.dumps(_strip(obj), sort_keys=True, separators=(",", ":"))
            digests[key] = hashlib.sha256(text.encode()).hexdigest()
    return digests


def base_chart_digests(revision):
    """Render the chart exactly as committed at ``revision`` (needs git history)."""
    with tempfile.TemporaryDirectory() as directory:
        archive = Path(directory) / "chart.tar"
        subprocess.run(
            ["git", "-C", str(REPOSITORY), "archive", "-o", str(archive), revision, "deploy/helm/futureagi"],
            check=True,
            capture_output=True,
        )
        with tarfile.open(archive) as tar:
            tar.extractall(directory, filter="data")
        return single_node_digests(Path(directory) / "deploy/helm/futureagi")


def has_revision(revision):
    return (
        subprocess.run(
            ["git", "-C", str(REPOSITORY), "cat-file", "-e", f"{revision}^{{commit}}"],
            capture_output=True,
        ).returncode
        == 0
    )


def render(*overrides, cluster=True, external=False, success=True):
    args = [
        os.environ.get("HELM", "helm"),
        "template",
        "fixture",
        str(CHART),
        "-f",
        str(CHART / "examples/bundled.yaml"),
    ]
    if cluster:
        args += ["-f", str(CHART / "examples/clickhouse-cluster.yaml")]
    if external:
        args += ["-f", str(CHART / "examples/clickhouse-external-cluster.yaml")]
    for value in overrides:
        args += ["--set", value]
    result = subprocess.run(args, check=False, capture_output=True, text=True)
    if success:
        if result.returncode:
            raise AssertionError(result.stderr)
        return [obj for obj in yaml.safe_load_all(result.stdout) if obj]
    if result.returncode == 0:
        raise AssertionError("unsafe cluster configuration rendered")
    return result.stderr


class ClusterChartTests(unittest.TestCase):
    def test_single_node_is_unchanged(self):
        objects = render(cluster=False)
        data = [
            o
            for o in objects
            if o["kind"] == "StatefulSet" and "clickhouse" in o["metadata"]["name"]
        ]
        self.assertEqual(
            [(o["metadata"]["name"], o["spec"]["replicas"]) for o in data],
            [("fixture-futureagi-clickhouse", 1)],
        )
        self.assertFalse(any("keeper" in o["metadata"]["name"] for o in objects))

    def test_three_by_two_and_keeper_quorum(self):
        objects = render()
        data = [
            o
            for o in objects
            if o["kind"] == "StatefulSet" and "clickhouse" in o["metadata"]["name"]
        ]
        self.assertEqual(sorted(o["spec"]["replicas"] for o in data), [2, 2, 2, 3])
        for obj in data:
            self.assertEqual(obj["spec"]["updateStrategy"]["type"], "OnDelete")
            self.assertIn("volumeClaimTemplates", obj["spec"])
            pod = obj["spec"]["template"]["spec"]
            self.assertFalse(pod["automountServiceAccountToken"])
            self.assertIn(
                "requiredDuringSchedulingIgnoredDuringExecution",
                pod["affinity"]["podAntiAffinity"],
            )
        config = next(
            o["data"]
            for o in objects
            if o["kind"] == "ConfigMap" and "cluster.xml" in o.get("data", {})
        )
        xml = ET.fromstring(config["cluster.xml"])
        shards = xml.findall("remote_servers/futureagi_cluster/shard")
        self.assertEqual(len(shards), 3)
        hosts = []
        for shard in shards:
            self.assertEqual(shard.findtext("internal_replication"), "true")
            replicas = shard.findall("replica")
            self.assertEqual(len(replicas), 2)
            hosts.extend(r.findtext("host") for r in replicas)
            self.assertTrue(all(r.find("password").get("from_env") for r in replicas))
        self.assertEqual(len(set(hosts)), 6)
        users = ET.fromstring(config["users.xml"])
        self.assertEqual(users.findtext("profiles/default/insert_quorum"), "2")
        self.assertEqual(
            users.findtext("profiles/default/distributed_foreground_insert"), "1"
        )
        self.assertEqual(
            users.findtext("profiles/default/skip_unavailable_shards"), "0"
        )
        self.assertEqual(
            users.findtext("profiles/default/distributed_product_mode"), "global"
        )
        keeper = next(
            o
            for o in objects
            if o["kind"] == "NetworkPolicy"
            and o["metadata"]["name"].endswith("clickhouse-keeper")
        )
        self.assertEqual(keeper["spec"]["policyTypes"], ["Ingress"])

    def test_external_cluster_does_not_create_data_or_keeper_pods(self):
        objects = render(external=True)
        self.assertFalse(
            any(
                o["kind"] == "StatefulSet" and "clickhouse" in o["metadata"]["name"]
                for o in objects
            )
        )
        backend = next(
            o
            for o in objects
            if o["kind"] == "Deployment" and o["metadata"]["name"].endswith("backend")
        )
        env = {
            e["name"]: e.get("value")
            for e in backend["spec"]["template"]["spec"]["containers"][0]["env"]
        }
        self.assertEqual(env["CH_CLUSTER_ENABLED"], "true")
        self.assertEqual(env["CH_HOST"], "clickhouse.internal.example")

    def test_invalid_profiles_fail_before_deployment(self):
        for override in (
            "clickhouse.cluster.insertQuorum=3",
            "clickhouse.database=default",
            "clickhouse.cluster.privateNetwork=false",
            "networkPolicy.enabled=false",
            "clickhouse.cluster.keeper.replicas=2",
            "clickhouse.cluster.name=bad-name",
            "clickhouse.cluster.replicas=1",
        ):
            with self.subTest(override=override):
                render(override, success=False)


class ClusterReadAndCredentialContractTests(unittest.TestCase):
    def _cluster_config(self, *overrides):
        objects = render(*overrides)
        return objects, next(
            o["data"]
            for o in objects
            if o["kind"] == "ConfigMap" and "cluster.xml" in o.get("data", {})
        )

    def test_keeper_probes_need_no_binary_inside_the_image(self):
        objects = render()
        keeper = next(
            o
            for o in objects
            if o["kind"] == "StatefulSet" and o["metadata"]["name"].endswith("clickhouse-keeper")
        )
        container = keeper["spec"]["template"]["spec"]["containers"][0]
        for probe in ("readinessProbe", "startupProbe"):
            self.assertEqual(container[probe].get("tcpSocket"), {"port": "client"}, probe)
            self.assertNotIn("exec", container[probe])
        for obj in objects:
            text = json.dumps(obj)
            self.assertNotIn("| nc ", text, obj["metadata"]["name"])

    def test_profile_bounds_stale_distributed_reads(self):
        objects, config = self._cluster_config()
        users = ET.fromstring(config["users.xml"])
        profile = users.find("profiles/default")
        self.assertEqual(profile.findtext("max_replica_delay_for_distributed_queries"), "30")
        self.assertEqual(profile.findtext("fallback_to_stale_replicas_for_distributed_queries"), "0")
        self.assertEqual(profile.findtext("select_sequential_consistency"), "0")
        backend = next(
            o for o in objects if o["kind"] == "Deployment" and o["metadata"]["name"].endswith("backend")
        )
        env = {
            e["name"]: e.get("value")
            for e in backend["spec"]["template"]["spec"]["containers"][0]["env"]
        }
        self.assertEqual(env["CH_CLUSTER_MAX_REPLICA_DELAY_S"], "30")
        _, tighter = self._cluster_config("clickhouse.cluster.maxReplicaDelaySeconds=5")
        self.assertEqual(
            ET.fromstring(tighter["users.xml"]).findtext(
                "profiles/default/max_replica_delay_for_distributed_queries"
            ),
            "5",
        )

    def test_dictionary_credentials_are_node_local_config_not_ddl(self):
        _, config = self._cluster_config()
        cluster = ET.fromstring(config["cluster.xml"])
        source = cluster.find("named_collections/futureagi_dictionary_source")
        self.assertEqual(source.findtext("user"), "default")
        password = source.find("password")
        self.assertEqual(password.get("from_env"), "CLICKHOUSE_DEFAULT_PASSWORD")
        self.assertFalse((password.text or "").strip(), "no literal password in config")
        users = ET.fromstring(config["users.xml"])
        self.assertEqual(users.findtext("users/default/named_collection_control"), "1")

    def test_invalid_read_delay_fails_before_deployment(self):
        for override in (
            "clickhouse.cluster.maxReplicaDelaySeconds=0",
            "clickhouse.cluster.maxReplicaDelaySeconds=3601",
        ):
            with self.subTest(override=override):
                render(override, success=False)

    def test_single_node_output_matches_merge_base_except_listed_env(self):
        baseline = json.loads(SINGLE_NODE_BASELINE.read_text())
        self.assertEqual(sorted(baseline["intended_env_additions"]), sorted(INTENDED_ENV_ADDITIONS))
        self.assertEqual(list(baseline["values"]), list(SINGLE_NODE_VALUES))
        current = single_node_digests(CHART)
        self.assertEqual(sorted(current), sorted(baseline["objects"]), "object set changed")
        changed = sorted(k for k, v in current.items() if baseline["objects"][k] != v)
        self.assertEqual(changed, [], "single-node objects differ beyond the listed env additions")
        # The additions are really present (the comparison is not vacuous).
        rendered = json.dumps(render_chart(CHART, SINGLE_NODE_VALUES[:1]))
        for name in INTENDED_ENV_ADDITIONS:
            self.assertIn(f'"name": "{name}"', rendered)
        self.assertNotIn("CH_CLUSTER_MAX_REPLICA_DELAY_S", rendered)

    def test_committed_baseline_is_the_merge_base_rendering(self):
        baseline = json.loads(SINGLE_NODE_BASELINE.read_text())
        if not has_revision(baseline["base"]):
            self.skipTest(
                "merge-base commit absent (shallow clone): only the committed digests are compared"
            )
        self.assertEqual(base_chart_digests(baseline["base"]), baseline["objects"])


def write_single_node_baseline(revision):
    data = {
        "base": revision,
        "values": list(SINGLE_NODE_VALUES),
        "intended_env_additions": sorted(INTENDED_ENV_ADDITIONS),
        "objects": base_chart_digests(revision),
    }
    SINGLE_NODE_BASELINE.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--write-single-node-baseline", metavar="REVISION")
    known, rest = parser.parse_known_args()
    if known.write_single_node_baseline:
        write_single_node_baseline(known.write_single_node_baseline)
        sys.exit(0)
    unittest.main(argv=[sys.argv[0], *rest])
