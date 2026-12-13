"""The code sandbox's network in the Helm chart: codeExecutor.allowNetwork, the
`code-executor` NetworkPolicy (templates/networkpolicy.yaml) and the
executor's environment. The render tests need the helm binary and skip
without it; the template checks run everywhere."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy" / "helm" / "futureagi"
NETWORK_VALUES = CHART / "ci" / "code-executor-network.yaml"
# The example CIDRs of ci/code-executor-network.yaml: service, pods, IPv6.
CLUSTER_CIDRS = ("10.96.0.0/12", "10.244.0.0/16", "fd00:10:96::/112")
BLOCKED_IPV4 = {
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.0.0.0/24",
    "192.0.2.0/24",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "198.51.100.0/24",
    "203.0.113.0/24",
    "224.0.0.0/4",
    "240.0.0.0/4",
    "255.255.255.255/32",
    "168.63.129.16/32",
}
NO_CIDRS = "codeExecutor.allowNetwork=true needs networkPolicy.clusterCIDRs"


def _helm(*extra_args: str) -> subprocess.CompletedProcess:
    if shutil.which("helm") is None:
        pytest.skip("helm binary not installed")
    cmd = [
        "helm",
        "template",
        "futureagi",
        str(CHART),
        "-f",
        str(CHART / "examples" / "bundled.yaml"),
        "--set",
        "codeExecutor.enabled=true",
        *extra_args,
    ]
    return subprocess.run(cmd, check=False, capture_output=True, text=True)


def _helm_render(*extra_args: str) -> list[dict]:
    res = _helm(*extra_args)
    assert res.returncode == 0, res.stderr
    return [doc for doc in yaml.safe_load_all(res.stdout) if doc]


def _component(doc: dict) -> str:
    return (doc.get("metadata", {}).get("labels") or {}).get(
        "app.kubernetes.io/component", ""
    )


def _sandbox_policy(docs: list[dict]) -> dict:
    return next(
        d
        for d in docs
        if d["kind"] == "NetworkPolicy"
        and d["spec"]["podSelector"].get("matchLabels", {}).get(
            "app.kubernetes.io/component"
        )
        == "code-executor"
    )


def _sandbox_env(docs: list[dict]) -> dict[str, str]:
    deployment = next(
        d
        for d in docs
        if d["kind"] == "Deployment" and _component(d) == "code-executor"
    )
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    return {item["name"]: item.get("value") for item in container.get("env", [])}


def _internet_rules(policy: dict) -> list[dict]:
    return [
        rule
        for rule in policy["spec"]["egress"]
        if any("ipBlock" in peer for peer in rule.get("to", []))
    ]


def _dns_rule(policy: dict) -> dict:
    return next(
        rule
        for rule in policy["spec"]["egress"]
        if {p["port"] for p in rule.get("ports", [])} == {53}
    )


def _assert_dns_to_cluster_dns(policy: dict, namespace: str = "kube-system") -> None:
    rule = _dns_rule(policy)
    # One peer with both selectors: the DNS pods in that namespace only.
    assert rule.get("to") == [
        {
            "namespaceSelector": {
                "matchLabels": {"kubernetes.io/metadata.name": namespace}
            },
            "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}},
        }
    ], rule
    assert {(p["port"], p["protocol"]) for p in rule["ports"]} == {
        (53, "UDP"),
        (53, "TCP"),
    }


def test_templates_wire_the_sandbox_network_values():
    templates = CHART / "templates"
    policy = (templates / "networkpolicy.yaml").read_text(encoding="utf-8")
    deployment = (templates / "code-executor" / "deployment.yaml").read_text(
        encoding="utf-8"
    )
    validate = (templates / "validate.yaml").read_text(encoding="utf-8")
    values = (CHART / "values.yaml").read_text(encoding="utf-8")

    assert "kubernetes.io/metadata.name: {{ $ce.dnsSelector.namespace" in policy
    assert "toYaml $ce.dnsSelector.podLabels" in policy
    assert "{{- if $ce.allowNetwork }}" in policy
    assert "allowInternetEgress" not in policy
    for cidr in BLOCKED_IPV4:
        assert f'"{cidr}"' in policy, cidr
    assert "::/0" not in policy
    assert '"CODE_EXECUTOR_ALLOW_NETWORK" "true"' in deployment
    assert '"CODE_EXECUTOR_BLOCKED_CIDRS"' in deployment
    assert NO_CIDRS in validate
    assert "codeExecutor.allowInternetEgress=true needs codeExecutor.allowNetwork=true" in validate
    assert "\n  allowNetwork: false\n" in values
    assert "\n  allowInternetEgress: null\n" in values
    assert "\n  clusterCIDRs: []\n" in values
    assert "\n      k8s-app: kube-dns\n" in values


def test_default_render_sends_dns_to_the_cluster_dns_pods_only():
    docs = _helm_render()
    policy = _sandbox_policy(docs)

    _assert_dns_to_cluster_dns(policy)
    assert len(policy["spec"]["egress"]) == 1, policy["spec"]["egress"]
    assert not _internet_rules(policy)
    env = _sandbox_env(docs)
    assert "CODE_EXECUTOR_ALLOW_NETWORK" not in env
    assert "CODE_EXECUTOR_BLOCKED_CIDRS" not in env


def test_dns_namespace_follows_dns_selector():
    docs = _helm_render("--set", "codeExecutor.dnsSelector.namespace=cluster-dns")
    _assert_dns_to_cluster_dns(_sandbox_policy(docs), namespace="cluster-dns")


def test_allow_network_opens_public_ipv4_on_http_and_https_only():
    docs = _helm_render("-f", str(NETWORK_VALUES))
    policy = _sandbox_policy(docs)

    _assert_dns_to_cluster_dns(policy)
    internet = _internet_rules(policy)
    assert len(internet) == 1, internet
    rule = internet[0]
    assert len(rule["to"]) == 1, rule
    block = rule["to"][0]["ipBlock"]
    assert block["cidr"] == "0.0.0.0/0"
    excepted = set(block["except"])
    missing = BLOCKED_IPV4 | {"10.96.0.0/12", "10.244.0.0/16"}
    assert not missing - excepted, sorted(missing - excepted)
    # An ipBlock holds one address family: the IPv6 CIDR stays out of it, and
    # no rule admits IPv6.
    assert not [c for c in excepted if ":" in c], excepted
    every_block = [
        peer["ipBlock"]
        for egress in policy["spec"]["egress"]
        for peer in egress.get("to", [])
        if "ipBlock" in peer
    ]
    assert all(":" not in b["cidr"] for b in every_block), every_block
    assert "::/0" not in yaml.safe_dump(policy)
    assert sorted((p["port"], p["protocol"]) for p in rule["ports"]) == [
        (80, "TCP"),
        (443, "TCP"),
    ]

    env = _sandbox_env(docs)
    assert env["CODE_EXECUTOR_ALLOW_NETWORK"] == "true"
    assert env["CODE_EXECUTOR_BLOCKED_CIDRS"] == ",".join(CLUSTER_CIDRS)


@pytest.mark.parametrize(
    "extra_args",
    [
        ("--set", "codeExecutor.allowNetwork=true"),
        (
            "--set",
            "codeExecutor.allowNetwork=true",
            "--set",
            "networkPolicy.enabled=false",
        ),
    ],
    ids=["with-network-policies", "without-network-policies"],
)
def test_allow_network_without_cluster_cidrs_fails_the_render(extra_args):
    res = _helm(*extra_args)
    assert res.returncode != 0, res.stdout
    assert NO_CIDRS in res.stderr


def test_allow_internet_egress_true_alone_fails_the_render():
    res = _helm("--set", "codeExecutor.allowInternetEgress=true")
    assert res.returncode != 0, res.stdout
    assert (
        "codeExecutor.allowInternetEgress=true needs codeExecutor.allowNetwork=true"
        in res.stderr
    )


def test_allow_internet_egress_false_adds_no_internet_rule():
    docs = _helm_render("--set", "codeExecutor.allowInternetEgress=false")
    assert not _internet_rules(_sandbox_policy(docs))


def test_allow_internet_egress_true_with_allow_network_renders():
    docs = _helm_render(
        "-f", str(NETWORK_VALUES), "--set", "codeExecutor.allowInternetEgress=true"
    )
    assert len(_internet_rules(_sandbox_policy(docs))) == 1


def test_network_flag_in_extra_env_fails_the_render():
    res = _helm(
        "--set-string", "codeExecutor.extraEnv.CODE_EXECUTOR_ALLOW_NETWORK=true"
    )
    assert res.returncode != 0, res.stdout
    assert "codeExecutor.extraEnv.CODE_EXECUTOR_ALLOW_NETWORK" in res.stderr


def test_a_resolver_in_extra_env_fails_the_render():
    """The executor allows port 53 to its resolver ahead of every blocked
    range, so on Kubernetes it stays the cluster DNS the policy allows."""
    res = _helm(
        "-f",
        str(NETWORK_VALUES),
        "--set-string",
        "codeExecutor.extraEnv.CODE_EXECUTOR_DNS_IP=10.0.0.53",
    )
    assert res.returncode != 0, res.stdout
    assert "codeExecutor.extraEnv.CODE_EXECUTOR_DNS_IP" in res.stderr
