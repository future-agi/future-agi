"""The code executor's network layers with CODE_EXECUTOR_ALLOW_NETWORK.

Kernel, the boundary: each run's own network namespace, whose only way out is
the nftables table inet codeexec the server loads at start (it does not start
without the table and working per-run namespaces). In process, an aid that
gives a clear early error: each run's guard, which resolves before it
connects and raises on any address that is not public. Neither nft, ip nor a
real connection runs here: subprocess.run is replaced (FakeNet), the guard's
helpers are called directly (install=False installs nothing in this
process), and a run that installs the guard is a child process whose connects
stop in an audit hook before any packet is sent.
"""

import contextlib
import fnmatch
import importlib.util
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import types
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "futureagi" / "code-executor" / "server.py"
DNS_IP = "10.96.0.10"
# Pod and service CIDRs outside the default blocked set, and one inside it.
POD_CIDRS = ("11.0.0.0/16", "34.118.224.0/20")
NESTED_CIDR = "10.244.0.0/16"
PUBLIC = "93.184.215.14"
DENIED = "network destination not allowed"
DISABLED = "Outbound network access is disabled in code evaluation"


def _falcon_stub():
    # server.py imports falcon at module level; the backend venv lacks it.
    falcon = types.ModuleType("falcon")

    class App:
        def add_route(self, *args):
            pass

    falcon.App = App
    falcon.HTTP_503 = "503 Service Unavailable"
    return falcon


def load_executor(env=None, run=None, *, nsjail=True, tmp=None):
    """server.py loaded with `env` over a clean network setting, and with
    subprocess.run replaced by `run` while it loads. `nsjail` says whether the
    nsjail binary is found (network on needs it). `tmp` holds the slot locks,
    the runs' resolv.conf and a /proc/sys stand-in with ip_forward at 0."""
    values = {
        "CODE_EXECUTOR_ALLOW_NETWORK": "",
        "CODE_EXECUTOR_EGRESS_PORTS": "",
        "CODE_EXECUTOR_DNS_IP": "",
        "CODE_EXECUTOR_BLOCKED_CIDRS": "",
        "CODE_EXECUTOR_NET_POOL": "",
        "CODE_EXECUTOR_NET_SLOTS": "",
        **(env or {}),
    }
    if tmp is not None:
        forward = Path(tmp) / "sys" / "net" / "ipv4" / "ip_forward"
        forward.parent.mkdir(parents=True, exist_ok=True)
        forward.write_text("0\n")
        # The kernel makes conf/<dev>/ when a veth appears; here every slot's.
        for n in range(16):
            conf = forward.parent / "conf" / f"cxr{n}h"
            conf.mkdir(parents=True, exist_ok=True)
            (conf / "rp_filter").write_text("0\n")
        values["CODE_EXECUTOR_NET_STATE_DIR"] = str(Path(tmp) / "state")
        values["CODE_EXECUTOR_PROC_SYS"] = str(Path(tmp) / "sys")
    real_which = shutil.which

    def which(name, *args, **kwargs):
        if name == "nsjail":
            return "/usr/local/bin/nsjail" if nsjail else None
        return real_which(name, *args, **kwargs)

    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.dict(sys.modules, {"falcon": _falcon_stub()}))
        stack.enter_context(mock.patch.dict(os.environ, values))
        stack.enter_context(mock.patch.object(shutil, "which", which))
        if run is not None:
            stack.enter_context(mock.patch.object(subprocess, "run", run))
        spec = importlib.util.spec_from_file_location("egress_layers_executor", SERVER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


@pytest.fixture()
def executor():
    return load_executor()


# --- Kernel: the nftables table ---------------------------------------------


def _chain(ruleset, name):
    """(rules, policy) of chain `name`; the policy is None for a regular
    chain, which returns to its caller when no rule decides."""
    lines = [line.strip() for line in ruleset.splitlines()]
    start = lines.index(f"chain {name} {{") + 1
    body = lines[start : lines.index("}", start)]
    policy = None
    if body and body[0].startswith("type "):
        policy = re.search(r"policy (\w+);", body[0])[1]
        body = body[1:]
    return body, policy


def chain_rules(ruleset, name="out"):
    """The rules of chain `name`, in order, without its hook line."""
    return _chain(ruleset, name)[0]


def set_elements(ruleset):
    """The networks of set blocked4."""
    [line] = [
        line.strip()
        for line in ruleset.splitlines()
        if line.strip().startswith("elements = {")
    ]
    inner = line[len("elements = {") :].rstrip("}").strip()
    return [ipaddress.ip_network(item.strip()) for item in inner.split(",")]


# One condition each, read left to right; a rule matches when all do.
CONDITIONS = [
    (
        r"meta l4proto (udp|tcp) ct original ip daddr (\S+) ct original "
        r"proto-dst (\d+)",
        lambda p, m: p["proto"] == m[1] and p["original"] == (m[2], int(m[3])),
    ),
    (r"meta skuid (!= )?(\d+)", lambda p, m: (p["uid"] == int(m[2])) != bool(m[1])),
    (
        r"(iif|oif)name (!= )?\"([^\"]+)\"",
        lambda p, m: fnmatch.fnmatchcase(p[m[1]], m[3]) != bool(m[2]),
    ),
    (r"meta nfproto ipv6", lambda p, m: p["daddr"].version == 6),
    (
        r"ip saddr (!= )?(\S+)",
        lambda p, m: (
            p["daddr"].version == 4
            and (p["saddr"] in ipaddress.ip_network(m[2])) != bool(m[1])
        ),
    ),
    (
        r"ip daddr @blocked4",
        lambda p, m: (
            p["daddr"].version == 4 and any(p["daddr"] in n for n in p["blocked"])
        ),
    ),
    (r"ip daddr (\S+)", lambda p, m: p["daddr"] == ipaddress.ip_address(m[1])),
    (
        r"tcp dport \{ ([\d, ]+) \}",
        lambda p, m: p["proto"] == "tcp" and p["dport"] in map(int, m[1].split(",")),
    ),
    (
        r"(udp|tcp) dport (\d+)",
        lambda p, m: (p["proto"], p["dport"]) == (m[1], int(m[2])),
    ),
    (r"ct state ([a-z,]+)", lambda p, m: p["ct"] in m[1].split(",")),
]


def _matches(condition, packet):
    rest = condition
    while rest:
        for pattern, test in CONDITIONS:
            found = re.match(pattern + r"(?: |$)", rest)
            if found:
                if not test(packet, found):
                    return False
                rest = rest[found.end() :]
                break
        else:
            raise AssertionError(f"no reading for the rule condition {rest!r}")
    return True


def evaluate(ruleset, name, packet):
    """What chain `name` does with `packet`: a verdict, or None when a
    regular chain returns to its caller."""
    rules, policy = _chain(ruleset, name)
    for rule in rules:
        if found := re.fullmatch(r"(.*?) ?jump (\w+)", rule):
            if _matches(found[1], packet):
                result = evaluate(ruleset, found[2], packet)
                if result is not None:
                    return result
            continue
        condition, _, action = rule.rpartition(" ")
        if _matches(condition, packet):
            return action
    return policy


def _packet(ruleset, *, daddr, dport, proto="tcp", **fields):
    ip = ipaddress.ip_address(daddr)
    packet = {
        "uid": 0,
        "iif": "eth0",
        "oif": "lo" if ip.is_loopback else "eth0",
        "saddr": ipaddress.ip_address("198.18.0.2"),
        "daddr": ip,
        "proto": proto,
        "dport": dport,
        "original": (str(ip), dport),
        "ct": "new",
        "blocked": set_elements(ruleset),
    }
    for key, value in fields.items():
        if value is not None:
            packet[key] = ipaddress.ip_address(value) if key == "saddr" else value
    return packet


def verdict(ruleset, *, uid, proto, daddr, dport, original=None):
    """What chain out does with one packet a socket of `uid` in the server's
    namespace sends. `original` is the connection's original (address, port)
    when NAT changed it before the hook; by default the packet's own."""
    packet = _packet(
        ruleset, uid=uid, proto=proto, daddr=daddr, dport=dport, original=original
    )
    return evaluate(ruleset, "out", packet)


def forward_verdict(ruleset, *, daddr, dport, proto="tcp", **fields):
    """What chain forward_guard does with one packet: by default one a run (198.18.0.2,
    in through cxr0h) sends out of eth0 to open a connection."""
    iif = fields.pop("iif", "cxr0h")
    packet = _packet(ruleset, daddr=daddr, dport=dport, proto=proto, iif=iif, **fields)
    return evaluate(ruleset, "forward_guard", packet)


JAIL_SUCCESS = '{"status": "success", "data": {"result": 1.0}}'
POD_ADDRESSES = [
    {"ifname": "lo", "addr_info": [{"local": "127.0.0.1", "prefixlen": 8}]},
    {"ifname": "eth0", "addr_info": [{"local": "10.4.0.7", "prefixlen": 32}]},
]


def listed(ruleset):
    """The table as `nft list` shows it: not the text it was given."""
    lines = ruleset.splitlines()[2:]
    return "\n".join(line.replace("    ", "\t") for line in lines) + "\n"


class FakeNet:
    """subprocess.run for network on: answers nft, ip, conntrack and the tool
    probes as a working privileged container would. `fail(argv, input)` may
    return a CompletedProcess to answer instead, or raise."""

    def __init__(self, fail=None, routes=None, links=(), pids="", jail_error=None):
        self.calls = []
        self.fail = fail
        self.ruleset = None
        self.links = list(links)
        self.pids = pids
        # A jail (nsenter ... nsjail) answers JAIL_SUCCESS, or raises this.
        self.jail_error = jail_error
        self.routes = routes or [
            {"dst": "default", "gateway": "169.254.1.1", "dev": "eth0"},
            {"dst": "169.254.1.1", "dev": "eth0", "scope": "link"},
        ]

    def __call__(self, argv, **kwargs):
        argv = list(argv)
        stdin = kwargs.get("input")
        self.calls.append((argv, stdin))
        if self.fail is not None:
            injected = self.fail(argv, stdin)
            if injected is not None:
                return injected

        def answer(stdout="", stderr="", rc=0):
            return subprocess.CompletedProcess(argv, rc, stdout, stderr)

        tail = argv[1:]
        if tail and tail[0].startswith("--net="):
            if self.jail_error is not None:
                raise self.jail_error
            return answer(JAIL_SUCCESS)
        if tail == ["-f", "-"]:
            self.ruleset = stdin
            return answer()
        if tail == ["list", "table", "inet", "codeexec"]:
            if self.ruleset is None:
                return answer(rc=1, stderr="No such file or directory")
            return answer(listed(self.ruleset))
        if tail == ["--version"]:
            return answer("version 1")
        if tail == ["-4", "-j", "route", "show", "default"]:
            return answer(json.dumps(self.routes[:1]))
        if tail[:3] == ["-j", "link", "show"]:
            if len(tail) == 3:
                return answer(json.dumps(self.links))
            return answer(json.dumps([{"ifname": tail[-1], "mtu": 1450}]))
        if tail == ["-4", "-j", "addr", "show"]:
            return answer(json.dumps(POD_ADDRESSES))
        if tail == ["-4", "-j", "route", "show", "table", "all"]:
            return answer(json.dumps(self.routes))
        if tail[:1] == ["-n"] and tail[2:] == ["-4", "-j", "route", "show", "default"]:
            route = {"dst": "default", "gateway": "198.18.0.1", "dev": f"{tail[1]}j"}
            return answer(json.dumps([route]))
        if tail[:1] == ["-force"]:
            return answer(self.pids)
        if tail[:1] == ["-D"]:
            return answer(
                rc=1, stderr="conntrack v1.4.7: 0 flow entries have been deleted."
            )
        return answer()

    def argvs(self):
        return [argv for argv, _ in self.calls]


def network_on(tmp_path, fake=None, env=None):
    fake = fake or FakeNet()
    executor = load_executor({**NETWORK_ON, **(env or {})}, run=fake, tmp=tmp_path)
    return executor, fake


def test_the_ruleset_text_holds_every_rule_in_order(executor):
    ruleset = executor._nftables_ruleset(
        65534, DNS_IP, (*POD_CIDRS, NESTED_CIDR, "fd00:10::/64"), (80, 443)
    )
    # Loading it again replaces the table.
    assert ruleset.startswith(
        "table inet codeexec\ndelete table inet codeexec\ntable inet codeexec {\n"
    )
    # Only the jail uid's packets enter the filter, so the server's own,
    # including packets no socket owns any more, pass.
    assert chain_rules(ruleset) == ["meta skuid 65534 jump jail_out"]
    assert chain_rules(ruleset, "jail_out") == [
        f"meta l4proto udp ct original ip daddr {DNS_IP} ct original proto-dst 53"
        " accept",
        f"meta l4proto tcp ct original ip daddr {DNS_IP} ct original proto-dst 53"
        " accept",
        'oifname "lo" drop',
        "meta nfproto ipv6 drop",
        "ip daddr @blocked4 drop",
        "tcp dport { 80, 443 } accept",
        "drop",
    ]
    assert "type filter hook output priority 0; policy accept;" in ruleset
    assert "#" not in ruleset


def test_the_ruleset_adds_forward_input_and_nat_chains(executor):
    ruleset = executor._nftables_ruleset(65534, DNS_IP, POD_CIDRS, (80, 443))
    assert _chain(ruleset, "forward_guard") == (
        [
            'iifname "cxr*" jump run_out',
            'oifname "cxr*" ct state established,related accept',
        ],
        "drop",
    )
    assert _chain(ruleset, "run_out") == (
        [
            'oifname "cxr*" drop',
            "meta nfproto ipv6 drop",
            "ip saddr != 198.18.0.0/24 drop",
            "ct state invalid drop",
            f"ip daddr {DNS_IP} udp dport 53 accept",
            f"ip daddr {DNS_IP} tcp dport 53 accept",
            "ip daddr @blocked4 drop",
            "tcp dport { 80, 443 } accept",
            "drop",
        ],
        None,
    )
    assert _chain(ruleset, "in") == (['iifname "cxr*" drop'], "accept")
    assert _chain(ruleset, "post") == (
        ['ip saddr 198.18.0.0/24 oifname != "cxr*" masquerade'],
        "accept",
    )
    assert "type filter hook forward priority 0; policy drop;" in ruleset
    assert "type nat hook postrouting priority srcnat; policy accept;" in ruleset
    assert set(executor.NFT_CHAINS) == {
        line.strip().split()[1]
        for line in ruleset.splitlines()
        if line.strip().startswith("chain ")
    }


# nft statement and expression keywords; a chain with one of these names does
# not parse ("chain fwd" kept the whole table from loading). The fake
# evaluator above reads any name, so this list guards the real parser.
NFT_KEYWORDS = set(
    "accept continue counter ct dnat drop dup flow fwd goto icmp ip ip6 jump"
    " limit log map masquerade meta meter notrack queue quota redirect reject"
    " return set snat tcp udp".split()
)


def test_no_chain_is_named_after_an_nft_keyword(executor):
    assert not set(executor.NFT_CHAINS) & NFT_KEYWORDS


def test_real_nft_parses_the_ruleset(executor):
    """`nft -c` parses and checks the ruleset without loading it. It needs the
    nft binary and CAP_NET_ADMIN, so it is skipped where those are missing."""
    nft = shutil.which("nft")
    if nft is None:
        pytest.skip("nft is not installed")
    probe = subprocess.run(
        [nft, "-c", "-f", "-"],
        input="table inet codeexec_probe { }\n",
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        pytest.skip(f"nft cannot check rulesets here: {probe.stderr.strip()}")
    ruleset = executor._nftables_ruleset(65534, DNS_IP, POD_CIDRS, (80, 443))
    result = subprocess.run(
        [nft, "-c", "-f", "-"],
        input=ruleset,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"daddr": PUBLIC, "dport": 443}, "accept"),
        ({"daddr": PUBLIC, "dport": 80}, "accept"),
        ({"daddr": DNS_IP, "dport": 53, "proto": "udp"}, "accept"),
        ({"daddr": DNS_IP, "dport": 53, "proto": "tcp"}, "accept"),
        ({"daddr": PUBLIC, "dport": 22}, "drop"),
        ({"daddr": PUBLIC, "dport": 443, "proto": "udp"}, "drop"),
        ({"daddr": "8.8.8.8", "dport": 53, "proto": "udp"}, "drop"),
        ({"daddr": DNS_IP, "dport": 80}, "drop"),
        ({"daddr": "169.254.169.254", "dport": 80}, "drop"),
        ({"daddr": "10.96.0.1", "dport": 443}, "drop"),
        ({"daddr": "34.118.224.5", "dport": 443}, "drop"),
        ({"daddr": "10.4.0.7", "dport": 8060}, "drop"),
        # Another run, through its own veth.
        ({"daddr": "198.18.0.6", "dport": 443, "oif": "cxr1h"}, "drop"),
        ({"daddr": "2606:4700:4700::1111", "dport": 443}, "drop"),
        ({"daddr": PUBLIC, "dport": 443, "saddr": "10.4.0.9"}, "drop"),
        ({"daddr": PUBLIC, "dport": 443, "ct": "invalid"}, "drop"),
    ],
)
def test_a_run_reaches_public_ipv4_only_through_the_forward_chain(
    executor, fields, expected
):
    ruleset = executor._nftables_ruleset(65534, DNS_IP, POD_CIDRS, (80, 443))
    assert forward_verdict(ruleset, **fields) == expected


def test_replies_reach_a_run_only_for_its_own_connections(executor):
    ruleset = executor._nftables_ruleset(65534, DNS_IP, POD_CIDRS, (80, 443))
    inbound = {"daddr": "198.18.0.2", "dport": 41000, "iif": "eth0", "oif": "cxr0h"}
    assert forward_verdict(ruleset, ct="established", **inbound) == "accept"
    assert forward_verdict(ruleset, ct="new", **inbound) == "drop"
    # Nothing else is forwarded: the chain's policy.
    through = {"daddr": PUBLIC, "dport": 443, "iif": "eth0", "oif": "eth0"}
    assert forward_verdict(ruleset, **through) == "drop"


def test_no_address_of_the_server_namespace_is_reachable_from_a_run(executor):
    ruleset = executor._nftables_ruleset(65534, DNS_IP, POD_CIDRS, (80, 443))
    for daddr, dport in (("10.4.0.7", 8060), ("198.18.0.1", 8060), (DNS_IP, 53)):
        packet = _packet(ruleset, daddr=daddr, dport=dport, iif="cxr7h")
        assert evaluate(ruleset, "in", packet) == "drop", daddr
    packet = _packet(ruleset, daddr="10.4.0.7", dport=8060, iif="eth0")
    assert evaluate(ruleset, "in", packet) == "accept"


def test_the_pool_is_blocked_and_masqueraded_away_from_runs(executor):
    ruleset = executor._nftables_ruleset(
        65534, DNS_IP, (), (80, 443), pool="100.127.0.0/24"
    )
    elements = set_elements(ruleset)
    pool = ipaddress.ip_network("100.127.0.0/24")
    assert any(pool.subnet_of(network) for network in elements)
    assert 'ip saddr 100.127.0.0/24 oifname != "cxr*" masquerade' in ruleset
    assert "ip saddr != 100.127.0.0/24 drop" in ruleset


def test_the_blocked_set_holds_each_range_and_the_cluster_cidrs(executor):
    ruleset = executor._nftables_ruleset(
        65534, DNS_IP, (*POD_CIDRS, NESTED_CIDR, "fd00:10::/64"), (80, 443)
    )
    elements = set_elements(ruleset)
    for cidr in (*executor.BLOCKED_IPV4_NETWORKS, *POD_CIDRS):
        assert ipaddress.ip_network(cidr) in elements, cidr
    # Inside 10.0.0.0/8, so left out: interval set elements must not overlap.
    assert ipaddress.ip_network(NESTED_CIDR) not in elements
    for network in elements:
        assert network.version == 4
        assert not any(
            other != network and network.overlaps(other) for other in elements
        )
    # The design's blocked IPv4 set, address by address.
    for address in (
        "0.0.0.0",
        "127.0.0.1",
        "10.1.2.3",
        "172.16.0.1",
        "192.168.1.1",
        "100.64.0.1",
        "100.100.100.200",
        "169.254.169.254",
        "192.0.0.9",
        "198.18.0.1",
        "224.0.0.1",
        "240.0.0.1",
        "255.255.255.255",
        "168.63.129.16",
        "10.244.3.4",
        "34.118.224.5",
    ):
        ip = ipaddress.ip_address(address)
        assert any(ip in network for network in elements), address
    assert not any(ipaddress.ip_address(PUBLIC) in network for network in elements)


def test_the_ruleset_opens_only_the_configured_ports(executor):
    ruleset = executor._nftables_ruleset(65534, DNS_IP, (), (8443,))
    for chain in ("jail_out", "run_out"):
        port_rules = [
            rule for rule in chain_rules(ruleset, chain) if rule.startswith("tcp dport")
        ]
        assert port_rules == ["tcp dport { 8443 } accept"]
    jail = {"uid": 65534, "proto": "tcp", "daddr": PUBLIC}
    assert verdict(ruleset, dport=8443, **jail) == "accept"
    assert verdict(ruleset, dport=443, **jail) == "drop"
    assert verdict(ruleset, dport=80, **jail) == "drop"
    assert forward_verdict(ruleset, daddr=PUBLIC, dport=8443) == "accept"
    assert forward_verdict(ruleset, daddr=PUBLIC, dport=443) == "drop"


@pytest.mark.parametrize(
    ("proto", "daddr", "dport", "expected"),
    [
        ("tcp", PUBLIC, 443, "accept"),
        ("tcp", PUBLIC, 80, "accept"),
        ("tcp", PUBLIC, 22, "drop"),
        ("udp", PUBLIC, 443, "drop"),
        ("udp", DNS_IP, 53, "accept"),
        ("tcp", DNS_IP, 53, "accept"),
        ("udp", "8.8.8.8", 53, "drop"),
        ("tcp", "127.0.0.1", 8060, "drop"),
        ("tcp", "169.254.169.254", 80, "drop"),
        ("tcp", "100.100.100.200", 80, "drop"),
        ("tcp", "168.63.129.16", 80, "drop"),
        ("tcp", "10.96.0.1", 443, "drop"),
        ("tcp", "34.118.224.5", 443, "drop"),
        ("tcp", "2606:4700:4700::1111", 443, "drop"),
        ("tcp", "fd00:ec2::254", 80, "drop"),
    ],
)
def test_the_jail_uid_reaches_public_ipv4_only(executor, proto, daddr, dport, expected):
    ruleset = executor._nftables_ruleset(65534, DNS_IP, POD_CIDRS, (80, 443))
    found = verdict(ruleset, uid=65534, proto=proto, daddr=daddr, dport=dport)
    assert found == expected
    # The server's own uid is not filtered.
    assert verdict(ruleset, uid=0, proto=proto, daddr=daddr, dport=dport) == "accept"


def test_a_loopback_resolver_is_reached_on_port_53_only(executor):
    """Docker's embedded DNS answers on 127.0.0.11: its port 53 stays open
    and every other loopback destination stays dropped."""
    ruleset = executor._nftables_ruleset(65534, "127.0.0.11", (), (80, 443))
    rules = chain_rules(ruleset, "jail_out")
    loopback_drop = rules.index('oifname "lo" drop')
    for proto in ("udp", "tcp"):
        rule = (
            f"meta l4proto {proto} ct original ip daddr 127.0.0.11 "
            "ct original proto-dst 53 accept"
        )
        assert rules.index(rule) < loopback_drop
    jail = {"uid": 65534}
    for proto in ("udp", "tcp"):
        found = verdict(ruleset, proto=proto, daddr="127.0.0.11", dport=53, **jail)
        assert found == "accept", proto
        # Docker's NAT has already moved port 53 to another port at this hook.
        found = verdict(
            ruleset,
            proto=proto,
            daddr="127.0.0.11",
            dport=41853,
            original=("127.0.0.11", 53),
            **jail,
        )
        assert found == "accept", proto
    for proto, daddr, dport in (
        ("tcp", "127.0.0.1", 8060),
        ("udp", "127.0.0.1", 53),
        ("tcp", "127.0.0.11", 80),
        ("udp", "127.0.0.11", 5353),
    ):
        found = verdict(ruleset, proto=proto, daddr=daddr, dport=dport, **jail)
        assert found == "drop", (proto, daddr, dport)


def test_the_resolver_comes_from_resolv_conf_unless_set(
    executor, tmp_path, monkeypatch
):
    resolv = tmp_path / "resolv.conf"
    resolv.write_text(
        "search svc.cluster.local\nnameserver 10.96.0.10\nnameserver 1.1.1.1\n"
    )
    monkeypatch.setattr(executor, "RESOLV_CONF", str(resolv))
    monkeypatch.delenv("CODE_EXECUTOR_DNS_IP", raising=False)
    assert executor._dns_ipv4() == "10.96.0.10"
    monkeypatch.setenv("CODE_EXECUTOR_DNS_IP", "172.20.0.10")
    assert executor._dns_ipv4() == "172.20.0.10"
    monkeypatch.setenv("CODE_EXECUTOR_DNS_IP", "fd00::a")
    with pytest.raises(ValueError, match="IPv4"):
        executor._dns_ipv4()


def test_the_cluster_cidrs_come_from_the_environment(executor, monkeypatch):
    monkeypatch.setenv("CODE_EXECUTOR_BLOCKED_CIDRS", " 10.244.0.0/16, fd00:10::/64 ,")
    assert executor._blocked_cidrs_setting() == ("10.244.0.0/16", "fd00:10::/64")
    monkeypatch.setenv("CODE_EXECUTOR_BLOCKED_CIDRS", "10.244.0.0/16,pods")
    with pytest.raises(ValueError, match="CODE_EXECUTOR_BLOCKED_CIDRS"):
        executor._blocked_cidrs_setting()


NETWORK_ON = {
    "CODE_EXECUTOR_ALLOW_NETWORK": "1",
    "CODE_EXECUTOR_DNS_IP": DNS_IP,
    "CODE_EXECUTOR_BLOCKED_CIDRS": ",".join(POD_CIDRS),
}


def test_network_on_loads_the_table_then_checks_a_run_namespace(tmp_path):
    forward = tmp_path / "sys" / "net" / "ipv4" / "ip_forward"
    seen = []

    def fail(argv, stdin):
        # ip_forward as each call finds it.
        seen.append((argv[1:], forward.read_text().strip()))

    executor, fake = network_on(tmp_path, FakeNet(fail=fail))
    argvs = [argv[1:] for argv in fake.argvs()]
    (_, ruleset), _ = fake.calls[:2]
    assert argvs[:5] == [
        ["-f", "-"],
        ["list", "table", "inet", "codeexec"],
        ["--version"],
        ["--version"],
        ["--version"],
    ]
    uid = executor.NSJAIL_RUN_UID
    assert f"meta skuid {uid} jump jail_out" in ruleset
    assert f"ct original ip daddr {DNS_IP} ct original proto-dst 53 accept" in ruleset
    assert all(cidr in ruleset for cidr in POD_CIDRS)
    # Forwarding goes on only after the table is loaded and listed and the
    # pool is checked; the stale-slot scan and the self-test come after.
    reap = argvs.index(["-j", "link", "show"])
    assert argvs[reap - 1] == ["-4", "-j", "route", "show", "table", "all"]
    assert {state for _, state in seen[:reap]} == {"0"}
    assert {state for _, state in seen[reap:]} == {"1"}
    adds = [i for i, argv in enumerate(argvs) if argv[:2] == ["netns", "add"]]
    assert len(adds) == 1
    namespace = argvs[adds[0]][2]
    route = ["-n", namespace, "-4", "-j", "route", "show", "default"]
    host = namespace + "h"
    assert argvs[adds[0] + 1 : adds[0] + 6] == [
        ["-batch", "-"],
        ["link", "set", "dev", host, "up"],
        ["-n", namespace, "-batch", "-"],
        route,
        ["-force", "-batch", "-"],
    ]
    assert (
        (tmp_path / "state" / "resolv.conf")
        .read_text()
        .startswith(f"nameserver {DNS_IP}\n")
    )


@pytest.mark.parametrize(
    "run",
    [
        mock.Mock(
            return_value=subprocess.CompletedProcess(
                ["nft"],
                1,
                "",
                "Error: Could not process rule: Operation not permitted",
            )
        ),
        mock.Mock(side_effect=FileNotFoundError("nft")),
        mock.Mock(side_effect=subprocess.TimeoutExpired("nft", 30)),
        # Loaded, but `nft list table` does not find it.
        mock.Mock(
            side_effect=[
                subprocess.CompletedProcess(["nft"], 0, "", ""),
                subprocess.CompletedProcess(["nft"], 1, "", "No such file"),
            ]
        ),
    ],
    ids=["nft-fails", "no-nft", "nft-hangs", "not-listed"],
)
def test_the_server_does_not_start_when_the_table_cannot_be_loaded(run, tmp_path):
    with pytest.raises(RuntimeError, match="table inet codeexec could not be loaded"):
        load_executor(NETWORK_ON, run=run, tmp=tmp_path)


def test_the_server_does_not_start_with_network_on_and_no_nsjail():
    """The subprocess fallback has no uid of its own for the table to match."""
    run = mock.Mock(side_effect=AssertionError("nft must not run"))
    with pytest.raises(RuntimeError, match="needs nsjail"):
        load_executor(NETWORK_ON, run=run, nsjail=False)
    run.assert_not_called()


def test_the_server_does_not_start_without_an_ipv4_resolver():
    run = mock.Mock(side_effect=AssertionError("nft must not run"))
    with pytest.raises(RuntimeError, match="must be an IPv4 address"):
        load_executor({**NETWORK_ON, "CODE_EXECUTOR_DNS_IP": "fd00::a"}, run=run)
    run.assert_not_called()


def test_a_loopback_resolver_is_not_used_with_network_on(tmp_path):
    """A run's namespace has a loopback of its own: Docker's 127.0.0.11 is not
    reachable from it, so network on needs a resolver address that is not."""
    run = mock.Mock(side_effect=AssertionError("nothing may run"))
    with pytest.raises(RuntimeError, match="loopback"):
        load_executor(
            {**NETWORK_ON, "CODE_EXECUTOR_DNS_IP": "127.0.0.11"}, run=run, tmp=tmp_path
        )
    run.assert_not_called()


def test_pool_and_slot_settings(executor, monkeypatch):
    assert executor._slot_addresses(0) == ("198.18.0.1", "198.18.0.2")
    assert executor._slot_addresses(15) == ("198.18.0.61", "198.18.0.62")
    assert all(len(name) <= 15 for name in executor._slot_names(255))
    assert executor._net_slots_setting() == 16
    for pool, slots in (("198.18.0.0/28", "16"), ("fd00::/64", "1"), ("x", "1")):
        monkeypatch.setenv("CODE_EXECUTOR_NET_POOL", pool)
        monkeypatch.setenv("CODE_EXECUTOR_NET_SLOTS", slots)
        with pytest.raises(ValueError, match="CODE_EXECUTOR_NET_POOL"):
            executor._net_slots_setting()
    monkeypatch.setenv("CODE_EXECUTOR_NET_POOL", "198.18.0.0/24")
    for slots in ("0", "257", "many"):
        monkeypatch.setenv("CODE_EXECUTOR_NET_SLOTS", slots)
        with pytest.raises(ValueError, match="CODE_EXECUTOR_NET_SLOTS"):
            executor._net_slots_setting()


def _answer(argv, rc, stderr=""):
    return subprocess.CompletedProcess(argv, rc, "", stderr)


def _no_nsenter(argv, stdin):
    if argv[1:] == ["--version"] and argv[0].endswith("nsenter"):
        raise FileNotFoundError(argv[0])


def _netns_add_fails(argv, stdin):
    if argv[1:3] == ["netns", "add"]:
        return _answer(argv, 1, "File exists")


def _pool_is_routed(argv, stdin):
    if argv[1:] == ["-4", "-j", "route", "show", "table", "all"]:
        routes = [{"dst": "198.18.0.0/24", "dev": "eth0"}]
        return subprocess.CompletedProcess(argv, 0, json.dumps(routes), "")


SETUP_FAILURES = {
    "no-nsenter": _no_nsenter,
    "netns-add-fails": _netns_add_fails,
    "pool-is-routed": _pool_is_routed,
}


@pytest.mark.parametrize("failure", sorted(SETUP_FAILURES))
def test_the_server_does_not_start_when_per_run_namespaces_fail(tmp_path, failure):
    fake = FakeNet(fail=SETUP_FAILURES[failure])
    with pytest.raises(RuntimeError, match="per-run network namespaces could not"):
        network_on(tmp_path, fake)


def test_the_server_does_not_start_when_the_pool_is_a_blocked_cidr(tmp_path):
    """The pool must not overlap CODE_EXECUTOR_BLOCKED_CIDRS."""
    env = {"CODE_EXECUTOR_BLOCKED_CIDRS": "198.18.0.0/16"}
    with pytest.raises(RuntimeError, match="per-run network namespaces could not"):
        network_on(tmp_path, env=env)


def test_the_server_does_not_start_when_forwarding_cannot_be_set(tmp_path):
    def fail(argv, stdin):
        if argv[1:] == ["-4", "-j", "route", "show", "table", "all"]:
            # The /proc/sys stand-in goes away before ip_forward is written.
            shutil.rmtree(tmp_path / "sys")

    with pytest.raises(RuntimeError, match="per-run network namespaces could not"):
        network_on(tmp_path, FakeNet(fail=fail))


def test_the_pool_check_ignores_the_runs_own_veths(tmp_path):
    routes = [
        *FakeNet().routes,
        {"dst": "198.18.0.12/30", "dev": "cxr3h", "prefsrc": "198.18.0.13"},
    ]
    executor, _ = network_on(tmp_path, FakeNet(routes=routes))
    assert executor._NFT_LISTING is not None


def test_a_changed_table_counts_as_not_loaded(tmp_path):
    executor, fake = network_on(tmp_path)
    with mock.patch.object(executor.subprocess, "run", fake):
        assert executor._nftables_table_loaded() is True
        fake.ruleset = fake.ruleset.replace("tcp dport { 80, 443 }", "tcp dport { 22 }")
        assert executor._nftables_table_loaded() is False
        fake.ruleset = None
        assert executor._nftables_table_loaded() is False


def test_dockerfile_preloads_gunicorn_workers():
    dockerfile = (
        Path(__file__).resolve().parents[1] / "code-executor" / "Dockerfile"
    ).read_text(encoding="utf-8")
    assert '"--preload"' in dockerfile


def test_install_network_table_reuses_matching_saved_table_and_reloads_on_change(
    tmp_path, monkeypatch
):
    executor, fake = network_on(tmp_path)
    apply_calls = [
        argv for argv, _ in fake.calls if argv[:3] == [executor.NFT_PATH, "-f", "-"]
    ]
    assert len(apply_calls) == 1
    first_listing = executor._NFT_LISTING
    assert first_listing is not None

    fake.calls.clear()
    monkeypatch.setattr(executor.subprocess, "run", fake)
    monkeypatch.setattr(executor, "CODE_EXECUTOR_ALLOW_NETWORK", True)
    monkeypatch.setattr(executor, "NSJAIL_AVAILABLE", True)
    monkeypatch.setenv("CODE_EXECUTOR_DNS_IP", DNS_IP)
    monkeypatch.setenv("CODE_EXECUTOR_BLOCKED_CIDRS", ",".join(POD_CIDRS))
    monkeypatch.setenv("CODE_EXECUTOR_NET_POOL", "")
    monkeypatch.setenv("CODE_EXECUTOR_NET_SLOTS", "")
    monkeypatch.setattr(executor, "_NFT_LISTING", None)

    # A second worker starting against the same live table and ruleset digest
    # reuses the saved table without flushing/reloading nftables.
    executor._install_network_table()
    second_apply_calls = [
        argv for argv, _ in fake.calls if argv[:3] == [executor.NFT_PATH, "-f", "-"]
    ]
    assert second_apply_calls == []
    assert executor._NFT_LISTING == first_listing

    # If the live table drifts, startup reloads it atomically.
    fake.calls.clear()
    fake.ruleset = fake.ruleset.replace("tcp dport { 80, 443 }", "tcp dport { 22 }")
    executor._install_network_table()
    reload_apply_calls = [
        argv for argv, _ in fake.calls if argv[:3] == [executor.NFT_PATH, "-f", "-"]
    ]
    assert len(reload_apply_calls) == 1


def test_network_off_never_runs_nft():
    run = mock.Mock(side_effect=AssertionError("nft must not run"))
    executor = load_executor(run=run)
    response = types.SimpleNamespace(media=None, status="200 OK")
    with mock.patch.object(executor.subprocess, "run", run):
        executor.HealthResource().on_get(None, response)
        with executor._run_network() as netns_path:
            assert netns_path is None
    run.assert_not_called()
    assert response.media["network_guard"] == "off"
    assert response.media["network_table_loaded"] is False
    assert response.media["network_isolation"] == "off"
    assert response.media["network_forwarding"] is False
    assert response.media["status"] == "ok"


@pytest.mark.parametrize("loaded", [True, False])
@pytest.mark.parametrize("forwarding", [True, False])
def test_health_reports_the_table_with_network_on(
    executor, monkeypatch, loaded, forwarding
):
    monkeypatch.setattr(executor, "CODE_EXECUTOR_ALLOW_NETWORK", True)
    monkeypatch.setattr(executor, "_nftables_table_loaded", lambda: loaded)
    monkeypatch.setattr(executor, "_ip_forward_enabled", lambda: forwarding)
    stopped = []
    monkeypatch.setattr(executor, "_stop_forwarding", lambda: stopped.append(True))
    response = types.SimpleNamespace(media=None, status="200 OK")
    executor.HealthResource().on_get(None, response)
    healthy = loaded and forwarding
    # Without the table, forwarding stops: no run's packets pass unfiltered.
    assert stopped == ([] if loaded else [True])
    assert response.media["network_guard"] == "nftables"
    assert response.media["network_isolation"] == "per-run-netns"
    assert response.media["network_table_loaded"] is loaded
    assert response.media["network_forwarding"] is forwarding
    assert response.media["status"] == ("ok" if healthy else "error")
    assert response.status == ("200 OK" if healthy else executor.falcon.HTTP_503)


@pytest.mark.parametrize("allow", [True, False])
def test_nsjail_joins_the_runs_own_namespace_with_network_on(
    executor, tmp_path, monkeypatch, allow
):
    monkeypatch.setattr(executor, "CODE_EXECUTOR_ALLOW_NETWORK", allow)
    monkeypatch.setattr(executor, "NSJAIL_PATH", "/usr/local/bin/nsjail")
    cmd = executor._nsjail_command(
        str(tmp_path),
        [],
        ["python", "/sandbox/eval.py"],
        netns_path="/run/netns/cxr3" if allow else None,
    )
    if allow:
        assert cmd[:6] == [
            executor.NSENTER_PATH,
            "--net=/run/netns/cxr3",
            executor.SETPRIV_PATH,
            "--pdeathsig",
            "KILL",
            "/usr/local/bin/nsjail",
        ]
        assert cmd.index("--") > 5
        root = cmd.index("/")
        assert cmd[root + 1 : root + 3] == [
            "-R",
            f"{executor._resolv_conf_path()}:/etc/resolv.conf",
        ]
    else:
        assert cmd[0] == "/usr/local/bin/nsjail"
        assert "/etc/resolv.conf" not in " ".join(cmd)
    assert ("-N" in cmd) is allow


def test_nsjail_never_shares_the_server_namespace(executor, tmp_path, monkeypatch):
    monkeypatch.setattr(executor, "CODE_EXECUTOR_ALLOW_NETWORK", True)
    with pytest.raises(executor.NetworkSetupError):
        executor._nsjail_command(str(tmp_path), [], ["python", "/sandbox/eval.py"])


# --- Kernel: one run's namespace ---------------------------------------------

RUNS = {
    "python": ("_execute_python_nsjail", "def evaluate(**kw): return 1"),
    "javascript": ("_execute_javascript", "function evaluate(i) { return 1; }"),
}


@pytest.fixture()
def net(tmp_path, monkeypatch):
    """A network-on executor and its FakeNet, with the load's calls cleared,
    runs staged under tmp_path and slot 2 tried first."""
    executor, fake = network_on(tmp_path)
    fake.calls.clear()
    monkeypatch.setattr(executor.subprocess, "run", fake)
    monkeypatch.setattr(executor, "RUN_BASE_DIR", str(tmp_path / "runs"))
    monkeypatch.setattr(executor, "NODE_PATH", "/usr/bin/node")
    monkeypatch.setattr(executor, "NETNS_RUN_DIR", str(tmp_path / "netns"))
    monkeypatch.setattr(executor, "_slot_order", lambda: [2, 3])
    return executor, fake


def run_code(executor, language):
    launcher, code = RUNS[language]
    return getattr(executor, launcher)(code, {}, 10)


def teardown_input(n):
    return f"link del dev cxr{n}h\nnetns pids cxr{n}\nnetns del cxr{n}\n"


@pytest.mark.parametrize("language", sorted(RUNS))
def test_a_run_sets_up_and_tears_down_its_namespace_in_order(net, language):
    executor, fake = net
    assert run_code(executor, language) == json.loads(JAIL_SUCCESS)
    steps = [(argv[1:], stdin) for argv, stdin in fake.calls]
    flush = (["-D", "--orig-src", "198.18.0.10"], None)
    jail = steps[8]
    assert steps[:8] == [
        (["list", "table", "inet", "codeexec"], None),
        (["-force", "-batch", "-"], teardown_input(2)),
        flush,
        flush,
        (["netns", "add", "cxr2"], None),
        (
            ["-batch", "-"],
            "link add cxr2h mtu 1450 type veth peer name cxr2j mtu 1450 netns cxr2\n"
            "link set dev cxr2h addrgenmode none\n"
            "addr add 198.18.0.9/30 dev cxr2h\n",
        ),
        (["link", "set", "dev", "cxr2h", "up"], None),
        (
            ["-n", "cxr2", "-batch", "-"],
            "link set dev lo up\n"
            "link set dev cxr2j addrgenmode none\n"
            "addr add 198.18.0.10/30 dev cxr2j\n"
            "link set dev cxr2j up\n"
            "route add default via 198.18.0.9 dev cxr2j\n",
        ),
    ]
    # Strict reverse-path check on the server side before the veth is up.
    rp_filter = executor.PROC_SYS + "/net/ipv4/conf/cxr2h/rp_filter"
    assert Path(rp_filter).read_text() == "1"
    netns = os.path.join(executor.NETNS_RUN_DIR, "cxr2")
    assert fake.calls[8][0][:2] == [executor.NSENTER_PATH, f"--net={netns}"]
    assert jail[0][1:4] == [executor.SETPRIV_PATH, "--pdeathsig", "KILL"]
    assert steps[9:] == [(["-force", "-batch", "-"], teardown_input(2)), flush]
    # The slot is free again.
    fd = executor._try_lock_slot(2)
    assert fd is not None
    os.close(fd)


def test_stale_processes_of_a_slot_are_killed_before_it_is_used(net):
    executor, fake = net
    fake.pids = "4242\n"
    with mock.patch.object(executor.os, "kill") as kill:
        run_code(executor, "python")
    first_add = next(
        i for i, (argv, _) in enumerate(fake.calls) if argv[1:3] == ["netns", "add"]
    )
    assert kill.call_args_list[0] == mock.call(4242, signal.SIGKILL)
    teardowns = [i for i, (argv, _) in enumerate(fake.calls) if argv[1:2] == ["-force"]]
    assert teardowns[0] < first_add


def _fail_on(match, stderr="Operation not permitted"):
    def fail(argv, stdin):
        if match(argv[1:]):
            return _answer(argv, 1, stderr)

    return fail


RUN_FAILURES = {
    "netns-add": _fail_on(lambda tail: tail[:2] == ["netns", "add"]),
    "server-side-batch": _fail_on(lambda tail: tail == ["-batch", "-"]),
    "run-side-batch": _fail_on(lambda tail: tail[:1] == ["-n"] and "-batch" in tail),
    "conntrack": _fail_on(lambda tail: tail[:1] == ["-D"]),
}


@pytest.mark.parametrize("language", sorted(RUNS))
@pytest.mark.parametrize("failure", [*sorted(RUN_FAILURES), "table-changed"])
def test_a_failed_setup_never_starts_the_jail(net, language, failure):
    executor, fake = net
    if failure == "table-changed":
        fake.ruleset = fake.ruleset.replace("ct state invalid drop", "")
    else:
        fake.fail = RUN_FAILURES[failure]
    result = run_code(executor, language)
    assert result == {"status": "error", "data": executor.NETWORK_SETUP_FAILED}
    assert not any(argv[1].startswith("--net=") for argv, _ in fake.calls)
    # A changed table also stops forwarding until the server loads it again.
    assert executor._ip_forward_enabled() is (failure != "table-changed")
    assert fake.calls[-2][0][1:] == ["-force", "-batch", "-"]
    for n in (2, 3):
        fd = executor._try_lock_slot(n)
        assert fd is not None
        os.close(fd)


@pytest.mark.parametrize("language", sorted(RUNS))
def test_the_namespace_is_removed_after_a_timeout(net, language):
    executor, fake = net
    fake.jail_error = subprocess.TimeoutExpired("nsjail", 15)
    result = run_code(executor, language)
    assert result["status"] == "error"
    assert "imed out" in result["data"]
    jail = next(
        i for i, (argv, _) in enumerate(fake.calls) if argv[1].startswith("--net=")
    )
    assert fake.calls[jail + 1][0][1:] == ["-force", "-batch", "-"]


def test_slots_are_held_by_one_run_at_a_time(net, tmp_path):
    executor, _ = net
    first, first_fd = executor._acquire_slot()
    second, second_fd = executor._acquire_slot()
    assert (first, second) == (2, 3)
    with pytest.raises(executor.NetworkSetupError, match="no free network slot"):
        executor._acquire_slot()
    os.close(first_fd)
    again, again_fd = executor._acquire_slot()
    assert again == 2
    os.close(again_fd)
    os.close(second_fd)
    slots = tmp_path / "state" / "slots"
    assert oct(slots.stat().st_mode & 0o777) == "0o700"
    assert oct((slots / "2.lock").stat().st_mode & 0o777) == "0o600"


def test_start_cleans_up_only_slots_no_run_holds(net, tmp_path):
    executor, fake = net
    (tmp_path / "netns").mkdir()
    (tmp_path / "netns" / "cxr7").touch()
    (tmp_path / "netns" / "other").touch()
    fake.links = [{"ifname": "cxr5h"}, {"ifname": "cxr6h"}, {"ifname": "eth0"}]
    held = executor._try_lock_slot(6)
    try:
        executor._reap_idle_slots()
    finally:
        os.close(held)
    removed = [stdin for argv, stdin in fake.calls if argv[1:2] == ["-force"]]
    assert removed == [teardown_input(5), teardown_input(7)]


@pytest.mark.parametrize("allow", [True, False])
def test_with_network_on_the_jail_uid_is_the_same_outside_its_namespace(
    executor, tmp_path, monkeypatch, allow
):
    """The table matches the socket owner's uid as the host sees it, so with
    network on the jail maps its uid and gid to the same numbers outside."""
    monkeypatch.setattr(executor, "CODE_EXECUTOR_ALLOW_NETWORK", allow)
    monkeypatch.setattr(executor, "NSJAIL_PATH", "/usr/local/bin/nsjail")
    cmd = executor._nsjail_command(
        str(tmp_path),
        [],
        ["python", "/sandbox/eval.py"],
        netns_path="/run/netns/cxr0" if allow else None,
    )
    uid, gid = executor.NSJAIL_RUN_UID, executor.NSJAIL_RUN_GID
    expected_uid = f"{uid}:{uid}:1" if allow else f"{uid}:{uid}"
    expected_gid = f"{gid}:{gid}:1" if allow else f"{gid}:{gid}"
    assert cmd[cmd.index("-u") + 1] == expected_uid
    assert cmd[cmd.index("-g") + 1] == expected_gid


# --- In process: the Python guard -------------------------------------------


def guard(executor, allow=True, dns_ip=DNS_IP, extra=()):
    """The guard's helpers, as a run would get them, without installing."""
    namespace = {}
    exec(executor._PYTHON_NETWORK_GUARD, namespace)
    return namespace["_network_guard"](
        allow_public_egress=allow,
        dns_ip=dns_ip,
        blocked=[*executor.BLOCKED_IPV4_NETWORKS, *extra],
        install=False,
    )


def answer(*addresses, port=443):
    """A getaddrinfo answer holding `addresses`."""
    infos = []
    for address in addresses:
        if ":" in address:
            infos.append(
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, port, 0, 0))
            )
        else:
            infos.append((socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port)))
    return infos


def sock(family=socket.AF_INET, kind=socket.SOCK_STREAM):
    return types.SimpleNamespace(family=family, type=kind)


def test_a_public_answer_is_connected_to(executor):
    helpers = guard(executor)
    lookup = helpers["wrap_getaddrinfo"](lambda *args, **kwargs: answer(PUBLIC))
    [info] = lookup("public.example", 443)
    assert info[4] == (PUBLIC, 443)
    helpers["audit_hook"]("socket.connect", (sock(), info[4]))  # no error


def test_an_answer_with_the_metadata_address_raises(executor):
    helpers = guard(executor)
    lookup = helpers["wrap_getaddrinfo"](
        lambda *args, **kwargs: answer("169.254.169.254", port=80)
    )
    with pytest.raises(PermissionError, match=DENIED):
        lookup("metadata.example", 80)


def test_a_second_answer_is_checked_at_connect(executor):
    """Rebinding: the first lookup answers a public address, a second one
    (through a resolver the wrapper does not see) 10.0.0.1. Connecting to
    that one raises."""
    helpers = guard(executor)
    answers = [answer(PUBLIC), answer("10.0.0.1")]

    def resolver(*args, **kwargs):
        return answers.pop(0)

    [first] = helpers["wrap_getaddrinfo"](resolver)("rebind.example", 443)
    helpers["audit_hook"]("socket.connect", (sock(), first[4]))
    [second] = resolver("rebind.example", 443)
    with pytest.raises(PermissionError, match=DENIED):
        helpers["audit_hook"]("socket.connect", (sock(), second[4]))


def test_a_dual_stack_answer_keeps_its_ipv4_entries(executor):
    helpers = guard(executor)
    public_ipv6 = "2606:2800:21f:cb07:6820:80da:af6b:8b2c"
    kept = helpers["check_answer"](answer(PUBLIC, public_ipv6))
    assert [info[4][0] for info in kept] == [PUBLIC]
    for addresses in [(PUBLIC, "::1"), (public_ipv6,), (PUBLIC, "10.0.0.1")]:
        with pytest.raises(PermissionError, match=DENIED):
            helpers["check_answer"](answer(*addresses))


@pytest.mark.parametrize(
    ("address", "port"),
    [
        ("127.0.0.1", 8060),
        ("::1", 443),
        ("100.100.100.200", 80),
        ("168.63.129.16", 80),
        ("fd00:ec2::254", 80),
        ("::ffff:169.254.169.254", 80),
        ("64:ff9b:1::a9fe:a9fe", 80),
    ],
)
def test_internal_literals_raise(executor, address, port):
    helpers = guard(executor)
    assert helpers["ip_class"](address) != "public"
    if ":" in address:
        target, family = (address, port, 0, 0), socket.AF_INET6
    else:
        target, family = (address, port), socket.AF_INET
    with pytest.raises(PermissionError, match=DENIED):
        helpers["audit_hook"]("socket.connect", (sock(family), target))
    # Given an IPv4 socket, the literal still raises.
    with pytest.raises(PermissionError, match=DENIED):
        helpers["audit_hook"]("socket.connect", (sock(), (address, port)))
    with pytest.raises(PermissionError, match=DENIED):
        helpers["check_answer"](answer(address, port=port))


@pytest.mark.parametrize(
    ("family", "target"),
    [
        (socket.AF_INET, ("example.com", 443)),  # a name, resolved by C code
        (socket.AF_INET, ("127.1", 80)),
        (socket.AF_INET, ("093.184.215.14", 443)),
        (socket.AF_INET, (PUBLIC,)),
        (socket.AF_INET6, ("2606:4700:4700::1111", 443, 0, 0)),
        (getattr(socket, "AF_UNIX", 1), "/var/run/docker.sock"),
    ],
)
def test_only_a_literal_public_ipv4_address_is_connected_to(executor, family, target):
    with pytest.raises(PermissionError, match=DENIED):
        guard(executor)["audit_hook"]("socket.connect", (sock(family), target))


def test_the_cluster_cidrs_are_blocked_too(executor):
    helpers = guard(executor, extra=POD_CIDRS)
    with pytest.raises(PermissionError, match=DENIED):
        helpers["check_answer"](answer("34.118.224.5"))
    with pytest.raises(PermissionError, match=DENIED):
        helpers["audit_hook"]("socket.connect", (sock(), ("34.118.224.5", 443)))
    helpers["check_answer"](answer(PUBLIC))


def test_datagrams_go_to_the_resolver_only(executor):
    hook = guard(executor)["audit_hook"]
    udp = sock(kind=socket.SOCK_DGRAM)
    hook("socket.sendto", (udp, (DNS_IP, 53)))
    hook("socket.connect", (udp, (DNS_IP, 53)))
    hook("socket.sendmsg", (udp, None))  # connected: its connect was checked
    for event, target in (
        ("socket.sendto", ("8.8.8.8", 53)),
        ("socket.sendto", (DNS_IP, 5353)),
        ("socket.sendmsg", (PUBLIC, 443)),
        ("socket.connect", (PUBLIC, 443)),
    ):
        with pytest.raises(PermissionError, match=DENIED):
            hook(event, (udp, target))
    with pytest.raises(PermissionError, match="binding"):
        hook("socket.bind", (sock(), ("0.0.0.0", 8080)))


def test_a_loopback_resolver_is_reached_on_port_53_only_in_process(executor):
    hook = guard(executor, dns_ip="127.0.0.11")["audit_hook"]
    hook("socket.connect", (sock(kind=socket.SOCK_DGRAM), ("127.0.0.11", 53)))
    hook("socket.connect", (sock(), ("127.0.0.11", 53)))
    hook("socket.sendto", (sock(kind=socket.SOCK_DGRAM), ("127.0.0.11", 53)))
    for target in (("127.0.0.1", 8060), ("127.0.0.11", 80), ("127.0.0.1", 53)):
        with pytest.raises(PermissionError, match=DENIED):
            hook("socket.connect", (sock(), target))


@pytest.mark.parametrize(
    "event, args",
    [
        ("socket.connect", (sock(), (PUBLIC, 443))),
        ("socket.connect", (sock(), ("127.0.0.1", 8060))),
        ("socket.bind", (sock(), ("0.0.0.0", 0))),
        ("socket.sendto", (sock(kind=socket.SOCK_DGRAM), (DNS_IP, 53))),
        ("socket.sendmsg", (sock(kind=socket.SOCK_DGRAM), None)),
        ("socket.getaddrinfo", ("example.com", 443, 0, 0, 0)),
        ("http.client.connect", (None, "example.com", 443)),
        ("urllib.Request", ("https://example.com/", None, {}, "GET")),
    ],
)
def test_network_off_blocks_every_network_call(executor, event, args):
    with pytest.raises(PermissionError, match=DISABLED):
        guard(executor, allow=False, dns_ip=None)["audit_hook"](event, args)


@pytest.mark.parametrize(
    "address",
    [
        "8.8.8.8",
        PUBLIC,
        "0.0.0.0",
        "0.1.2.3",
        "10.1.2.3",
        "100.64.0.1",
        "100.100.100.200",
        "100.128.0.1",
        "127.0.0.1",
        "168.63.129.16",
        "169.254.169.254",
        "172.16.5.4",
        "172.32.0.1",
        "192.0.2.1",
        "192.168.1.1",
        "198.18.0.1",
        "198.51.100.7",
        "203.0.113.9",
        "224.0.0.1",
        "239.255.255.250",
        "240.0.0.1",
        "255.255.255.255",
        "::",
        "::1",
        "::127.0.0.1",
        "::ffff:8.8.8.8",
        "::ffff:169.254.169.254",
        "::ffff:0:a9fe:a9fe",
        "64:ff9b::808:808",
        "64:ff9b::a9fe:a9fe",
        "64:ff9b:1::a9fe:a9fe",
        "100::1",
        "2001:0:4136:e378:8000:63bf:3fff:fdd2",
        "2001:db8::1",
        "2002:808:808::1",
        "2002:a9fe:a9fe::1",
        "2606:4700:4700::1111",
        "fc00::1",
        "fd00:ec2::254",
        "fd00:c1::a9fe:a9fe",
        "fd20:ce::254",
        "fe80::1",
        "fec0::1",
        "ff02::1",
    ],
)
def test_the_classifier_copy_agrees_with_the_backend(executor, address):
    from tfc.utils.ssrf_guard import classify_ip

    assert guard(executor)["ip_class"](address) == classify_ip(address).value


def test_the_script_installs_the_guard_the_setting_asks_for(executor, monkeypatch):
    script = executor._build_python_script("def evaluate(**kw): return 1", {})
    assert (
        "_network_guard(allow_public_egress=False, dns_ip=None, blocked=[])" in script
    )
    monkeypatch.setattr(executor, "CODE_EXECUTOR_ALLOW_NETWORK", True)
    monkeypatch.setenv("CODE_EXECUTOR_DNS_IP", DNS_IP)
    monkeypatch.setenv("CODE_EXECUTOR_BLOCKED_CIDRS", POD_CIDRS[0])
    script = executor._build_python_script("def evaluate(**kw): return 1", {})
    blocked = [*executor.BLOCKED_IPV4_NETWORKS, POD_CIDRS[0]]
    expected = (
        f"_network_guard(allow_public_egress=True, dns_ip={DNS_IP!r}, "
        f"blocked={blocked!r})"
    )
    assert expected in script


# Each step's outcome. A connect the guard lets through stops in the next
# audit hook ("reached"), before any packet is sent.
PROBE = """
import socket, sys

def evaluate(**kwargs):
    def reached(event, args):
        if event == "socket.connect":
            raise ConnectionAbortedError("reached")

    sys.addaudithook(reached)
    outcomes = []

    def attempt(step):
        try:
            step()
            outcomes.append("no error")
        except OSError as e:
            outcomes.append(str(e))

    def connect(address, kind=socket.SOCK_STREAM):
        s = socket.socket(socket.AF_INET, kind)
        try:
            s.connect(address)
        finally:
            s.close()

    def send(address):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.sendto(b"x", address)
        finally:
            s.close()

    attempt(lambda: connect(("93.184.215.14", 443)))
    attempt(lambda: socket.create_connection(("169.254.169.254", 80), timeout=1))
    attempt(lambda: connect(("127.0.0.1", 8060)))
    attempt(lambda: socket.getaddrinfo("100.100.100.200", 80))
    attempt(lambda: send(("8.8.8.8", 53)))
    return {"result": 1.0, "reason": " | ".join(outcomes)}
"""


def test_a_python_run_with_network_on_connects_to_public_ipv4_only(
    executor, monkeypatch
):
    monkeypatch.setattr(executor, "CODE_EXECUTOR_ALLOW_NETWORK", True)
    monkeypatch.setenv("CODE_EXECUTOR_DNS_IP", DNS_IP)
    result = executor._execute_python_fallback(PROBE, {}, 10)
    assert result["status"] == "success", result
    outcomes = result["data"]["reason"].split(" | ")
    assert outcomes[0] == "reached"
    for outcome in outcomes[1:]:
        assert DENIED in outcome, outcomes


def test_a_python_run_with_network_off_reaches_nothing(executor):
    result = executor._execute_python_fallback(PROBE, {}, 10)
    assert result["status"] == "success", result
    outcomes = result["data"]["reason"].split(" | ")
    assert outcomes == [DISABLED] * 5, outcomes


# --- In process: the JavaScript guard ---------------------------------------

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="needs Node.js")

JS_STEPS = """
const dgram = require('dgram');
const dns = require('dns');
const net = require('net');
const outcomes = {};
function attempt(name, step) {
    try {
        step();
        outcomes[name] = 'no error';
    } catch (error) {
        outcomes[name] = error.message;
    }
}
function lookup(name, host, options) {
    return new Promise(function (resolve) {
        try {
            dns.lookup(host, options, function (error, address) {
                outcomes[name] = error ? error.message : JSON.stringify(address);
                resolve();
            });
        } catch (error) {
            outcomes[name] = error.message;
            resolve();
        }
    });
}
attempt('loopback', function () { net.connect({ host: '127.0.0.1', port: 8060 }); });
attempt('ipv6', function () { net.connect(443, '::1'); });
attempt('metadata', function () { net.createConnection(80, '169.254.169.254'); });
attempt('alibaba', function () { new net.Socket().connect(80, '100.100.100.200'); });
attempt('pipe', function () { net.connect('/var/run/docker.sock'); });
attempt('udp', function () {
    const socket = dgram.createSocket('udp4');
    try {
        socket.send('x', 53, '8.8.8.8');
    } finally {
        socket.close();
    }
});
attempt('listen', function () { net.createServer().listen(0); });
Promise.all([
    lookup('public', '93.184.215.14', {}),
    lookup('publicAll', '93.184.215.14', { all: true }),
    lookup('lookupMetadata', '169.254.169.254', {}),
    lookup('lookupIpv6', '::1', {}),
    new Promise(function (resolve) {
        try {
            const socket = net.connect({
                host: 'rebind.example',
                port: 443,
                lookup: function (host, options, callback) {
                    callback(null, '10.0.0.1', 4);
                },
            });
            socket.on('error', function (error) {
                outcomes.ownLookup = error.message;
                resolve();
            });
        } catch (error) {
            outcomes.ownLookup = error.message;
            resolve();
        }
    }),
]).then(function () {
    console.log(JSON.stringify(outcomes));
    process.exit(0);
});
"""


def run_js_steps(executor, tmp_path):
    script = tmp_path / "steps.js"
    script.write_text("'use strict';\n" + executor._js_network_guard() + JS_STEPS)
    proc = subprocess.run(
        [NODE, str(script)], capture_output=True, text=True, timeout=30, check=True
    )
    return json.loads(proc.stdout.strip().splitlines()[-1])


@needs_node
def test_a_javascript_run_with_network_on_connects_to_public_ipv4_only(
    executor, monkeypatch, tmp_path
):
    monkeypatch.setattr(executor, "CODE_EXECUTOR_ALLOW_NETWORK", True)
    monkeypatch.setenv("CODE_EXECUTOR_DNS_IP", DNS_IP)
    outcomes = run_js_steps(executor, tmp_path)
    for name in (
        "loopback",
        "ipv6",
        "metadata",
        "alibaba",
        "pipe",
        "udp",
        "lookupMetadata",
        "lookupIpv6",
        "ownLookup",
    ):
        assert outcomes[name] == DENIED, (name, outcomes)
    assert "listening" in outcomes["listen"]
    assert outcomes["public"] == json.dumps(PUBLIC)
    assert json.loads(outcomes["publicAll"]) == [{"address": PUBLIC, "family": 4}]


@needs_node
def test_a_javascript_run_with_network_off_reaches_nothing(executor, tmp_path):
    outcomes = run_js_steps(executor, tmp_path)
    assert set(outcomes.values()) == {DISABLED}, outcomes


def test_the_javascript_guard_comes_first_in_the_script(executor):
    script = executor._build_js_script("function evaluate() { return 1; }", {})
    assert script.startswith("'use strict';\n(function (config) {")
    assert '{"allow_public_egress": false, "dns_ip": null, "blocked": []}' in script
    assert script.index("})({") < script.index("const inputData")
