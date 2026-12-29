"""Security contract: the code executor runs under named, repo-held confinement profiles.

Text checks only. Nothing here loads an AppArmor profile, installs a seccomp
filter or starts a container.

* (a) No compose file or chart runs the executor with an unconfined seccomp
  default or ``privileged: true``; each names the repo-held seccomp profile.
* (b) deploy/seccomp/fa-code-executor.json denies by default, allows exactly
  the namespace calls nsjail 3.4 makes in ``-Mo`` mode on top of the ordinary
  runtime set, and allows none of a named list of escape-relevant calls.
* (c) deploy/apparmor/fa-code-executor is a named, enforcing profile, and the
  compose default names it instead of ``unconfined``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SECCOMP = ROOT / "deploy/seccomp/fa-code-executor.json"
CHART = ROOT / "deploy/helm/futureagi"
CHART_SECCOMP = CHART / "files/seccomp/fa-code-executor.json"
APPARMOR = ROOT / "deploy/apparmor/fa-code-executor"
APPARMOR_ABI3 = ROOT / "deploy/apparmor/fa-code-executor-abi3"
APPARMOR_RELAXED = ROOT / "deploy/apparmor/fa-code-executor-relaxed"
APPARMOR_RELAXED_ABI3 = ROOT / "deploy/apparmor/fa-code-executor-relaxed-abi3"
APPARMOR_SUMS = ROOT / "deploy/apparmor/SHA256SUMS"

# Compose files whose code-executor service a host runs, with the path from
# the compose file's directory to the seccomp profile.
COMPOSE = {
    "docker-compose.yml": "./deploy/seccomp/fa-code-executor.json",
    "docker-compose.distributed.yml": "./deploy/seccomp/fa-code-executor.json",
    "futureagi/docker-compose.yml": "../deploy/seccomp/fa-code-executor.json",
    "slots/compose/executor.yaml": "../../deploy/seccomp/fa-code-executor.json",
}

# nsjail 3.4 (Dockerfile.base NSJAIL_COMMIT 079d70dd) in the standalone ONCE
# mode server.py runs (-Mo): clone with CLONE_NEWUSER|NEWNS|NEWPID|NEWIPC|
# NEWUTS|NEWCGROUP[|NEWNET] (subproc.cc:583), mount and umount2 (mnt.cc:133,
# 138, 279, 390-416, 436), pivot_root (mnt.cc:430) and sethostname (uts.cc:37).
# Docker's default profile allows the first four only with CAP_SYS_ADMIN in the
# container's set and pivot_root not at all; the executor has no SYS_ADMIN.
NSJAIL_NAMESPACE_CALLS = ("clone", "mount", "umount2", "pivot_root", "sethostname")
# Calls nsjail, executor init (executor_init.c/.py, egress_runtime.py), gunicorn,
# CPython and Node make that an ordinary allowlist already holds; a profile
# without them could not run a job.
RUNTIME_CALLS = (
    "execve", "wait4", "waitid", "prctl", "capget", "capset", "setresuid",
    "setresgid", "setgroups", "prlimit64", "setpriority", "setsid",
    "openat", "read", "write", "close", "mmap", "mprotect", "munmap", "brk",
    "rt_sigaction", "rt_sigprocmask", "rt_sigreturn", "futex", "exit_group",
    "bind", "listen", "accept4", "connect", "sendmsg", "recvmsg",
    "setsockopt", "getsockopt", "epoll_create1", "epoll_ctl", "epoll_wait",
    "pipe2", "dup2", "fcntl", "memfd_create", "seccomp", "landlock_create_ruleset",
    "landlock_add_rule", "landlock_restrict_self", "getrandom", "set_robust_list",
    "rseq", "statx", "newfstatat", "getdents64", "chdir", "mkdirat", "kill",
)
# Escape-relevant calls no part of the executor makes (nsjail 3.4 sources grep
# clean for each). Allowing any of them, even behind an argument filter or a
# capability condition, fails this check.
DENIED = {
    "kexec_load": "replaces the running kernel",
    "kexec_file_load": "replaces the running kernel",
    "open_by_handle_at": "opens host inodes by handle (the 'shocker' escape)",
    "name_to_handle_at": "mints the handles open_by_handle_at consumes",
    "init_module": "loads kernel code",
    "finit_module": "loads kernel code",
    "delete_module": "unloads kernel code",
    "bpf": "eBPF loader and verifier attack surface",
    "perf_event_open": "kernel attack surface and side channels",
    "keyctl": "kernel keyrings are not namespaced",
    "add_key": "kernel keyrings are not namespaced",
    "request_key": "kernel keyrings are not namespaced",
    "userfaultfd": "a common race-exploit primitive",
    "ptrace": "every jail and the server share uid 65534; nsjail never traces",
    "process_vm_readv": "reads another same-uid process's memory",
    "process_vm_writev": "writes another same-uid process's memory",
    "kcmp": "cross-process kernel object inspection",
    "pidfd_getfd": "steals another process's file descriptors",
    "unshare": "nsjail -Mo creates namespaces with clone only (unshare is -Me)",
    "setns": "nsjail never joins a namespace",
    "chroot": "nsjail pivots; chroot is only for --chroot/--no_pivotroot",
    "umount": "legacy call; nsjail uses umount2",
    "open_tree": "new mount API nsjail 3.4 does not use; grafts detached trees",
    "move_mount": "new mount API nsjail 3.4 does not use; grafts detached trees",
    "fsopen": "new mount API nsjail 3.4 does not use",
    "fsconfig": "new mount API nsjail 3.4 does not use",
    "fsmount": "new mount API nsjail 3.4 does not use",
    "fspick": "new mount API nsjail 3.4 does not use",
    "mount_setattr": "new mount API nsjail 3.4 does not use",
    "swapon": "host memory administration",
    "swapoff": "host memory administration",
    "reboot": "host or pid-namespace reboot",
    "iopl": "raw I/O port access",
    "ioperm": "raw I/O port access",
    "acct": "host process accounting",
    "settimeofday": "host clock",
    "clock_settime": "host clock",
    "quotactl": "file system administration",
    "lookup_dcookie": "obsolete profiling call",
    "syslog": "kernel log (KASLR leaks)",
    "io_uring_setup": "large kernel attack surface; the runtimes fall back",
    "io_uring_enter": "large kernel attack surface; the runtimes fall back",
    "io_uring_register": "large kernel attack surface; the runtimes fall back",
    "vhangup": "terminal administration",
    "setdomainname": "nsjail sets only the hostname",
}
# Socket families by number: the executor needs AF_UNIX (gunicorn's socket, the
# health probe, nsjail's socketpair), AF_INET/AF_INET6 (the API, egress runs) and
# AF_NETLINK (nft, the netfilter monitor, nsjail's libnl). Nothing needs the rest.
SOCKET_FAMILIES = {1, 2, 10, 16}
DENIED_FAMILIES = {"AF_PACKET": 17, "AF_ALG": 38, "AF_VSOCK": 40, "AF_BLUETOOTH": 31, "AF_KEY": 15}
FAIL_ACTIONS = {"SCMP_ACT_ERRNO", "SCMP_ACT_KILL", "SCMP_ACT_KILL_PROCESS", "SCMP_ACT_KILL_THREAD"}
NON_NATIVE_ARCHES = {"SCMP_ARCH_X86", "SCMP_ARCH_X32", "SCMP_ARCH_ARM"}


def executor_service(name: str) -> dict:
    services = yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))["services"]
    return services["code-executor"] if "code-executor" in services else services["executor"]


def security_opts(name: str) -> dict[str, str]:
    opts = {}
    for entry in executor_service(name).get("security_opt") or []:
        key, sep, value = str(entry).partition(":")
        if not sep:
            key, _, value = str(entry).partition("=")
        opts[key] = value
    return opts


def seccomp_profile() -> dict:
    return json.loads(SECCOMP.read_text(encoding="utf-8"))


def rules_naming(profile: dict, call: str) -> list[dict]:
    return [rule for rule in profile.get("syscalls", []) if call in rule.get("names", [])]


def apparmor_rules(text: str) -> list[str]:
    """The profile's rules, one per entry, without comments or blank lines.

    A rule ends at a comma that ends its line, or at a block brace; braces
    inside a rule (``@{PROC}``, ``{uid_map,gid_map}``) stay part of it.
    """
    body = "\n".join(line.split("#", 1)[0] for line in text.splitlines())
    parts = re.split(r",[ \t]*$|\{[ \t]*$|^[ \t]*\}[ \t]*$", body, flags=re.MULTILINE)
    return [rule.strip() for rule in parts if rule.strip()]


class ComposeConfinementTest(unittest.TestCase):
    """(a) and (c): the compose defaults name the repo-held profiles."""

    def test_no_compose_file_runs_the_executor_privileged(self) -> None:
        for name in COMPOSE:
            with self.subTest(file=name):
                self.assertNotIn(executor_service(name).get("privileged"), (True, "true"))

    def test_seccomp_default_is_the_repo_profile_not_unconfined(self) -> None:
        for name, path in COMPOSE.items():
            with self.subTest(file=name):
                value = security_opts(name).get("seccomp", "")
                self.assertNotEqual(value, "unconfined")
                self.assertEqual(value, "${CODE_EXECUTOR_SECCOMP_PROFILE:-%s}" % path)
                self.assertEqual((ROOT / name).parent.joinpath(path).resolve(), SECCOMP.resolve())

    def test_apparmor_default_is_the_named_profile_not_unconfined(self) -> None:
        for name in COMPOSE:
            with self.subTest(file=name):
                value = security_opts(name).get("apparmor", "")
                self.assertEqual(value, "${CODE_EXECUTOR_APPARMOR_PROFILE:-fa-code-executor}")
                self.assertNotIn("unconfined", value)

    def test_no_compose_file_sets_an_unconfined_default(self) -> None:
        for name in COMPOSE:
            with self.subTest(file=name):
                for entry in executor_service(name).get("security_opt") or []:
                    self.assertNotRegex(str(entry), r"unconfined\}?$")

    def test_host_helper_reads_the_named_default(self) -> None:
        helper = (ROOT / "bin/lib/sandbox-host.sh").read_text(encoding="utf-8")
        self.assertNotIn("CODE_EXECUTOR_APPARMOR_PROFILE unconfined", helper)
        self.assertNotIn("CODE_EXECUTOR_APPARMOR_PROFILE:-unconfined", helper)
        self.assertIn("CODE_EXECUTOR_APPARMOR_PROFILE:-fa-code-executor", helper)


class ChartConfinementTest(unittest.TestCase):
    """(a) for the Helm chart: the executor defaults to the Localhost profiles."""

    def setUp(self) -> None:
        self.template = (CHART / "templates/code-executor/deployment.yaml").read_text(encoding="utf-8")

    def test_chart_carries_the_same_seccomp_profile(self) -> None:
        self.assertTrue(CHART_SECCOMP.is_file(), CHART_SECCOMP)
        self.assertEqual(CHART_SECCOMP.read_bytes(), SECCOMP.read_bytes())

    def test_template_defaults_to_the_localhost_profiles(self) -> None:
        self.assertIn("type: Localhost", self.template)
        self.assertRegex(self.template, r"localhostProfile: .*fa-code-executor\.json")
        self.assertIn("localhost/fa-code-executor", self.template)

    def test_unconfined_needs_the_named_relaxed_opt_out(self) -> None:
        # Unconfined may appear only in the branch the documented opt-out selects.
        lines = self.template.splitlines()
        for index, line in enumerate(lines):
            if re.search(r"\bUnconfined\b|: unconfined\b", line):
                with self.subTest(line=index + 1):
                    before = "\n".join(lines[max(0, index - 4):index])
                    self.assertIn('"relaxed"', before, f"line {index + 1} is unconfined outside the relaxed opt-out")

    def test_schema_documents_the_opt_out(self) -> None:
        schema = json.loads((CHART / "values.schema.json").read_text(encoding="utf-8"))
        confinement = schema["properties"]["codeExecutor"]["properties"]["confinement"]
        self.assertEqual(confinement.get("enum"), ["profiles", "relaxed"])

    def test_upgrading_guide_names_the_node_profiles_and_the_opt_out(self) -> None:
        # An upgrade from the privileged executor needs the node files or the opt-out first.
        text = (CHART / "UPGRADING.md").read_text(encoding="utf-8")
        section = text.split("### Code executor confinement", 1)[1].split("\n### ", 1)[0]
        self.assertIn("/var/lib/kubelet/seccomp/futureagi/fa-code-executor.json", section)
        self.assertIn("deploy/apparmor/fa-code-executor", section)
        self.assertIn("codeExecutor.confinement=relaxed", section)


class SeccompProfileTest(unittest.TestCase):
    """(b): the seccomp profile allows the nsjail set and denies the rest."""

    def test_shipped_sha256sums_pin_the_profiles(self) -> None:
        # The install step refuses a profile whose bytes do not match its SHA256SUMS line,
        # so a profile edit without its new line must fail here, not on every host.
        for profile, sums in ((SECCOMP, ROOT / "deploy/seccomp/SHA256SUMS"),
                              (APPARMOR, ROOT / "deploy/apparmor/SHA256SUMS"),
                              (APPARMOR_RELAXED, ROOT / "deploy/apparmor/SHA256SUMS")):
            with self.subTest(profile=profile.name):
                lines = {}
                for line in sums.read_text(encoding="utf-8").splitlines():
                    match = re.fullmatch(r"([0-9a-f]{64}) [ *](.+)", line)
                    self.assertIsNotNone(match, f"{sums}: malformed line {line!r}")
                    lines[match.group(2)] = match.group(1)
                self.assertIn(profile.name, lines, f"{sums} has no line for {profile.name}")
                self.assertEqual(lines[profile.name], hashlib.sha256(profile.read_bytes()).hexdigest(),
                                 f"{sums}: {profile.name} changed; record its new sha256")

    def test_profile_is_json_and_denies_by_default(self) -> None:
        profile = seccomp_profile()
        self.assertIn(profile.get("defaultAction"), FAIL_ACTIONS)

    def test_only_native_architectures(self) -> None:
        arches = set()
        for entry in seccomp_profile().get("archMap") or []:
            arches.add(entry.get("architecture"))
            arches.update(entry.get("subArchitectures") or [])
        arches.update(seccomp_profile().get("architectures") or [])
        self.assertTrue(arches, "the profile names no architecture")
        self.assertFalse(arches & NON_NATIVE_ARCHES, arches & NON_NATIVE_ARCHES)

    def test_nsjail_namespace_calls_are_allowed_unconditionally(self) -> None:
        profile = seccomp_profile()
        for call in NSJAIL_NAMESPACE_CALLS + RUNTIME_CALLS:
            with self.subTest(call=call):
                rules = rules_naming(profile, call)
                self.assertTrue(
                    any(rule["action"] == "SCMP_ACT_ALLOW" and not rule.get("args")
                        and not rule.get("includes") and not rule.get("excludes") for rule in rules),
                    f"{call} has no unconditional allow rule",
                )

    def socket_families(self, call: str) -> set[int]:
        families = set()
        for rule in rules_naming(seccomp_profile(), call):
            if rule["action"] in FAIL_ACTIONS:
                continue
            args = rule.get("args") or []
            self.assertEqual(len(args), 1, f"{call} is allowed for every family")
            self.assertEqual((args[0]["index"], args[0]["op"]), (0, "SCMP_CMP_EQ"))
            families.add(args[0]["value"])
        return families

    def test_socket_families_are_the_ones_the_executor_uses(self) -> None:
        self.assertEqual(self.socket_families("socket"), SOCKET_FAMILIES)
        self.assertEqual(self.socket_families("socketpair"), {1})
        for name, family in DENIED_FAMILIES.items():
            with self.subTest(family=name):
                self.assertNotIn(family, self.socket_families("socket"))

    def test_clone3_answers_enosys(self) -> None:
        # nsjail (subproc.cc:562-565) and glibc fall back to clone only on ENOSYS;
        # clone3's flags sit in memory where seccomp cannot inspect them.
        rules = rules_naming(seccomp_profile(), "clone3")
        self.assertEqual([(r["action"], r.get("errnoRet")) for r in rules], [("SCMP_ACT_ERRNO", 38)])

    def test_escape_relevant_calls_are_never_allowed(self) -> None:
        profile = seccomp_profile()
        for call, reason in DENIED.items():
            with self.subTest(call=call, reason=reason):
                allowed = [r for r in rules_naming(profile, call) if r["action"] not in FAIL_ACTIONS]
                self.assertEqual(allowed, [], f"{call} must stay denied: {reason}")

    def test_no_rule_depends_on_container_capabilities(self) -> None:
        # A later cap_add (SYS_ADMIN, SYS_PTRACE) must not quietly re-enable a call.
        for rule in seccomp_profile().get("syscalls", []):
            with self.subTest(names=rule.get("names", [])[:3]):
                self.assertNotIn("caps", rule.get("includes") or {})
                self.assertNotIn("caps", rule.get("excludes") or {})


class AppArmorProfileTest(unittest.TestCase):
    """(c): a named, enforcing AppArmor profile with exactly nsjail's needs."""

    def setUp(self) -> None:
        self.text = APPARMOR.read_text(encoding="utf-8")
        self.rules = apparmor_rules(self.text)

    def test_profile_is_named_and_enforcing(self) -> None:
        header = re.search(r"(?m)^profile\s+(\S+)(?:\s+flags=\(([^)]*)\))?\s*\{", self.text)
        self.assertIsNotNone(header, "no profile header")
        self.assertEqual(header.group(1), "fa-code-executor")
        flags = {flag.strip() for flag in (header.group(2) or "").split(",")}
        self.assertFalse(flags & {"unconfined", "complain", "kill", "prompt"}, flags)
        self.assertEqual(self.text.count("{"), self.text.count("}"))

    def test_profile_allows_what_nsjail_needs(self) -> None:
        for rule in ("userns", "pivot_root", "umount"):
            with self.subTest(rule=rule):
                self.assertIn(rule, self.rules)
        self.assertTrue(any(rule.startswith("mount") for rule in self.rules))
        allowed = {r.split()[1] for r in self.rules if r.startswith("capability ")}
        for capability in ("sys_admin", "setuid", "setgid", "setpcap", "net_admin"):
            with self.subTest(capability=capability):
                self.assertIn(capability, allowed)

    def test_profile_denies_the_rest(self) -> None:
        self.assertNotIn("capability", self.rules, "a bare capability rule allows every capability")
        denied = {r.split()[2] for r in self.rules if r.startswith("deny capability ")}
        for capability in ("sys_module", "sys_rawio", "sys_boot", "sys_time", "sys_ptrace",
                           "mac_admin", "mac_override", "syslog", "bpf", "perfmon", "sys_pacct"):
            with self.subTest(capability=capability):
                self.assertIn(capability, denied)
        self.assertTrue(any(r.startswith("deny ptrace") and "trace" in r for r in self.rules))
        for path in ("@{PROC}/sysrq-trigger", "@{PROC}/kcore", "/sys/kernel/security/**", "@{PROC}/sys/"):
            with self.subTest(path=path):
                self.assertTrue(any(r.startswith("deny ") and path in r for r in self.rules), path)
        for forbidden in ("change_profile", "change_hat"):
            self.assertFalse(any(r.startswith(forbidden) for r in self.rules), forbidden)

    def test_abi3_variant_targets_apparmor_3_without_bare_remount_or_userns(self) -> None:
        text = APPARMOR_ABI3.read_text(encoding="utf-8")
        rules = apparmor_rules(text)
        self.assertIn("abi <abi/3.0>", rules)
        self.assertNotIn("abi <abi/4.0>", rules)
        self.assertNotIn("userns", rules)
        self.assertNotIn("remount", rules)
        self.assertTrue(
            any(
                r.startswith("mount options=(remount, bind) options in (")
                and "ro" in r
                and "rw" in r
                and "relatime" in r
                for r in rules
            )
        )
        for required in ("pivot_root", "umount", "capability sys_admin", "capability net_admin"):
            self.assertIn(required, rules)

    def test_relaxed_opt_out_is_a_separate_named_profile(self) -> None:
        text = APPARMOR_RELAXED.read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^profile fa-code-executor-relaxed flags=\(unconfined\) \{")
        self.assertIn("userns", apparmor_rules(text))

        text_abi3 = APPARMOR_RELAXED_ABI3.read_text(encoding="utf-8")
        self.assertRegex(text_abi3, r"(?m)^profile fa-code-executor-relaxed flags=\(unconfined\) \{")
        rules_abi3 = apparmor_rules(text_abi3)
        self.assertIn("abi <abi/3.0>", rules_abi3)
        self.assertNotIn("userns", rules_abi3)

    def test_apparmor_sha256sums_cover_all_profiles(self) -> None:
        lines = APPARMOR_SUMS.read_text(encoding="utf-8").splitlines()
        listed = {line.split()[-1]: line.split()[0] for line in lines if line.strip()}
        expected = {
            "fa-code-executor": APPARMOR,
            "fa-code-executor-abi3": APPARMOR_ABI3,
            "fa-code-executor-relaxed": APPARMOR_RELAXED,
            "fa-code-executor-relaxed-abi3": APPARMOR_RELAXED_ABI3,
        }
        self.assertEqual(set(listed), set(expected))
        for name, path in expected.items():
            self.assertEqual(listed[name], hashlib.sha256(path.read_bytes()).hexdigest())



if __name__ == "__main__":
    unittest.main()
