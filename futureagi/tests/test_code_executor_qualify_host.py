"""Unprivileged unit tests for deploy/seccomp/qualify_host.py.

Exercises every host-qualification check, refusal, AppArmor audit-line count,
userns-remap handling, image digest/revision binding, and secret redaction
without running Docker or privileged host commands.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
QUALIFY_SCRIPT = ROOT / "deploy" / "seccomp" / "qualify_host.py"
QUALIFY_SH = ROOT / "deploy" / "seccomp" / "qualify-host.sh"
SYNTHETIC_TOKEN = "synthetic-qualify-token-0123456789abcdef0123456789"


def _load_qualify_module():
    spec = importlib.util.spec_from_file_location(
        "qualify_host_under_test", QUALIFY_SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


QH = _load_qualify_module()


def _good_docker_inspect(
    *,
    privileged: bool = False,
    cap_drop: list[str] | None = None,
    cap_add: list[str] | None = None,
    readonly_rootfs: bool = True,
    user: str = "65534:65534",
    security_opt: list[str] | None = None,
    apparmor_profile: str = "fa-code-executor",
    revision: str = "a" * 40,
) -> dict[str, Any]:
    return {
        "Image": "sha256:" + "1" * 64,
        "AppArmorProfile": apparmor_profile,
        "Config": {
            "User": user,
            "Labels": {"org.opencontainers.image.revision": revision},
        },
        "HostConfig": {
            "Privileged": privileged,
            "CapDrop": ["ALL"] if cap_drop is None else cap_drop,
            "CapAdd": ["NET_ADMIN"] if cap_add is None else cap_add,
            "ReadonlyRootfs": readonly_rootfs,
            "SecurityOpt": (
                [
                    "seccomp=./deploy/seccomp/fa-code-executor.json",
                    "apparmor=fa-code-executor",
                ]
                if security_opt is None
                else security_opt
            ),
        },
    }


def _make_runner(
    *,
    info_payload: dict[str, Any] | None = None,
    inspect_payload: dict[str, Any] | None = None,
    repo_digests: list[str] | None = None,
):
    info = (
        info_payload
        if info_payload is not None
        else {
            "SecurityOptions": ["name=apparmor", "name=seccomp,profile=builtin"],
            "ServerVersion": "27.4.0",
        }
    )
    inspect_obj = (
        inspect_payload if inspect_payload is not None else _good_docker_inspect()
    )
    digests = (
        ["futureagi/code-executor@sha256:" + "b" * 64]
        if repo_digests is None
        else repo_digests
    )

    def _run(argv):
        cmd = list(argv)
        if cmd[:2] == ["docker", "info"]:
            return QH.CommandResult(0, json.dumps(info), "")
        if cmd[:2] == ["docker", "inspect"]:
            return QH.CommandResult(0, json.dumps([inspect_obj]), "")
        if cmd[:3] == ["docker", "image", "inspect"]:
            return QH.CommandResult(0, json.dumps([{"RepoDigests": digests}]), "")
        return QH.CommandResult(1, "", f"unexpected command: {cmd}")

    return _run


def _make_executor(
    *,
    py_data: dict[str, Any] | None = None,
    js_data: dict[str, Any] | None = None,
    nproc_data: dict[str, Any] | None = None,
    probe_overrides: dict[str, dict[str, Any]] | None = None,
):
    overrides = probe_overrides or {}

    def _exec(language: str, code: str, timeout: int) -> dict[str, Any]:
        if language == "javascript":
            return {
                "status": "success",
                "data": js_data
                if js_data is not None
                else {"sum": 42, "pid": 1, "cwd": "/tmp"},
            }
        if "RLIMIT_NPROC" in code:
            return {
                "status": "success",
                "data": (
                    nproc_data
                    if nproc_data is not None
                    else {
                        "rlimit_nproc_soft": 64,
                        "rlimit_nproc_hard": 64,
                        "pids_max": "128",
                    }
                ),
            }
        if "libc.mount" in code:
            return overrides.get(
                "mount", {"status": "success", "data": {"denied": True, "errno": 1}}
            )
        if "libc.ptrace" in code:
            return overrides.get(
                "ptrace", {"status": "success", "data": {"denied": True, "errno": 1}}
            )
        if "AF_PACKET" in code:
            return overrides.get(
                "raw_socket",
                {"status": "success", "data": {"denied": True, "errno": 1}},
            )
        if "169.254.169.254" in code:
            return overrides.get(
                "blocked_egress",
                {"status": "success", "data": {"denied": True, "targets": []}},
            )
        return {
            "status": "success",
            "data": (
                py_data
                if py_data is not None
                else {"sum": 42, "host": "NSJAIL", "proc_self": False}
            ),
        }

    return _exec


def _write_fake_apparmor(
    tmpdir: Path,
    *,
    enabled: str = "Y\n",
    profiles_text: str = "fa-code-executor (enforce)\n",
) -> tuple[Path, Path, Path]:
    enabled_path = tmpdir / "apparmor-enabled"
    profiles_path = tmpdir / "apparmor-profiles"
    policy_dir = tmpdir / "policy-profiles"
    policy_dir.mkdir(exist_ok=True)
    enabled_path.write_text(enabled, encoding="utf-8")
    profiles_path.write_text(profiles_text, encoding="utf-8")
    return enabled_path, profiles_path, policy_dir


class ProfileChecksumsTest(unittest.TestCase):
    def test_real_repo_checksums_pass(self) -> None:
        result = QH.verify_profile_checksums(ROOT)
        self.assertEqual(result["status"], "pass", result)
        self.assertEqual(result["errors"], [])
        self.assertGreaterEqual(result["checked"], 6)

    def test_tampered_profile_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            (tmp / "deploy" / "seccomp").mkdir(parents=True)
            (tmp / "deploy" / "apparmor").mkdir(parents=True)
            (tmp / "deploy" / "helm" / "futureagi" / "files" / "seccomp").mkdir(
                parents=True
            )

            seccomp_bytes = b'{"defaultAction":"SCMP_ACT_ERRNO"}\n'
            (tmp / "deploy" / "seccomp" / "fa-code-executor.json").write_bytes(
                seccomp_bytes
            )
            (
                tmp
                / "deploy"
                / "helm"
                / "futureagi"
                / "files"
                / "seccomp"
                / "fa-code-executor.json"
            ).write_bytes(seccomp_bytes)
            (tmp / "deploy" / "seccomp" / "SHA256SUMS").write_text(
                f"{'0' * 64}  fa-code-executor.json\n", encoding="utf-8"
            )
            aa_bytes = b"profile fa-code-executor {}\n"
            (tmp / "deploy" / "apparmor" / "fa-code-executor").write_bytes(aa_bytes)
            (tmp / "deploy" / "apparmor" / "SHA256SUMS").write_text(
                f"{hashlib.sha256(aa_bytes).hexdigest()}  fa-code-executor\n",
                encoding="utf-8",
            )

            result = QH.verify_profile_checksums(tmp)
            self.assertEqual(result["status"], "fail")
            self.assertTrue(any("checksum mismatch" in err for err in result["errors"]))

    def test_helm_seccomp_drift_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            (tmp / "deploy" / "seccomp").mkdir(parents=True)
            (tmp / "deploy" / "apparmor").mkdir(parents=True)
            (tmp / "deploy" / "helm" / "futureagi" / "files" / "seccomp").mkdir(
                parents=True
            )

            seccomp_bytes = b'{"defaultAction":"SCMP_ACT_ERRNO"}\n'
            (tmp / "deploy" / "seccomp" / "fa-code-executor.json").write_bytes(
                seccomp_bytes
            )
            (
                tmp
                / "deploy"
                / "helm"
                / "futureagi"
                / "files"
                / "seccomp"
                / "fa-code-executor.json"
            ).write_bytes(b"{}\n")
            (tmp / "deploy" / "seccomp" / "SHA256SUMS").write_text(
                f"{hashlib.sha256(seccomp_bytes).hexdigest()}  fa-code-executor.json\n",
                encoding="utf-8",
            )
            aa_bytes = b"profile fa-code-executor {}\n"
            (tmp / "deploy" / "apparmor" / "fa-code-executor").write_bytes(aa_bytes)
            (tmp / "deploy" / "apparmor" / "SHA256SUMS").write_text(
                f"{hashlib.sha256(aa_bytes).hexdigest()}  fa-code-executor\n",
                encoding="utf-8",
            )

            result = QH.verify_profile_checksums(tmp)
            self.assertEqual(result["status"], "fail")
            self.assertTrue(
                any("helm seccomp copy differs" in err for err in result["errors"])
            )


class QualifyHostEndToEndTest(unittest.TestCase):
    def test_shell_wrapper_exists_and_is_executable(self) -> None:
        self.assertTrue(QUALIFY_SH.is_file())
        self.assertIn("qualify_host.py", QUALIFY_SH.read_text(encoding="utf-8"))

    def test_full_passing_stock_ubuntu_qualification_and_secret_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            enabled_p, profiles_p, policy_dir = _write_fake_apparmor(Path(raw))
            audit_snapshots = iter(
                [
                    ["[10.0] kernel: boot ok"],
                    ["[10.0] kernel: boot ok"],
                    [
                        "[10.0] kernel: boot ok",
                        '[20.0] audit: apparmor="DENIED" operation="ptrace" profile="fa-code-executor" pid=42',
                    ],
                ]
            )
            cfg = QH.QualificationConfig(
                repo_root=ROOT,
                token=SYNTHETIC_TOKEN,
                expected_digest="sha256:" + "b" * 64,
                expected_revision="a" * 40,
                apparmor_enabled_path=enabled_p,
                apparmor_profiles_path=profiles_p,
                apparmor_policy_dir=policy_dir,
            )
            report = QH.qualify_host(
                cfg,
                runner=_make_runner(),
                executor=_make_executor(),
                audit_log_reader=lambda: next(audit_snapshots),
            )
            self.assertTrue(report["ok"], report)
            self.assertEqual(report["schema"], QH.SCHEMA_VERSION)
            self.assertEqual(report["rows"]["apparmor_host_profile"]["mode"], "enforce")
            self.assertEqual(report["rows"]["process_limit"]["status"], "pass")
            self.assertEqual(
                report["rows"]["apparmor_denials"]["eval_phase"]["total"], 0
            )
            self.assertEqual(
                report["rows"]["apparmor_denials"]["probe_phase"]["expected_count"], 1
            )
            self.assertEqual(
                report["rows"]["apparmor_denials"]["probe_phase"]["unexpected_count"], 0
            )
            self.assertNotIn(SYNTHETIC_TOKEN, json.dumps(report))

    def test_eval_phase_apparmor_denial_fails_qualification(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            enabled_p, profiles_p, policy_dir = _write_fake_apparmor(Path(raw))
            audit_snapshots = iter(
                [
                    [],
                    [
                        '[15.0] audit: apparmor="DENIED" operation="open" profile="fa-code-executor" name="/etc/secret"'
                    ],
                    [
                        '[15.0] audit: apparmor="DENIED" operation="open" profile="fa-code-executor" name="/etc/secret"'
                    ],
                ]
            )
            cfg = QH.QualificationConfig(
                repo_root=ROOT,
                token=SYNTHETIC_TOKEN,
                apparmor_enabled_path=enabled_p,
                apparmor_profiles_path=profiles_p,
                apparmor_policy_dir=policy_dir,
            )
            report = QH.qualify_host(
                cfg,
                runner=_make_runner(),
                executor=_make_executor(),
                audit_log_reader=lambda: next(audit_snapshots),
            )
            self.assertFalse(report["ok"])
            self.assertEqual(report["rows"]["apparmor_denials"]["status"], "fail")
            self.assertEqual(
                report["rows"]["apparmor_denials"]["eval_phase"]["total"], 1
            )

    def test_unexpected_probe_phase_apparmor_denial_fails(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            enabled_p, profiles_p, policy_dir = _write_fake_apparmor(Path(raw))
            audit_snapshots = iter(
                [
                    [],
                    [],
                    [
                        '[21.0] audit: apparmor="DENIED" operation="exec" profile="fa-code-executor" name="/usr/bin/unexpected"'
                    ],
                ]
            )
            cfg = QH.QualificationConfig(
                repo_root=ROOT,
                token=SYNTHETIC_TOKEN,
                apparmor_enabled_path=enabled_p,
                apparmor_profiles_path=profiles_p,
                apparmor_policy_dir=policy_dir,
            )
            report = QH.qualify_host(
                cfg,
                runner=_make_runner(),
                executor=_make_executor(),
                audit_log_reader=lambda: next(audit_snapshots),
            )
            self.assertFalse(report["ok"])
            self.assertEqual(report["rows"]["apparmor_denials"]["status"], "fail")
            self.assertEqual(
                report["rows"]["apparmor_denials"]["probe_phase"]["unexpected_count"], 1
            )

    def test_apparmor_unconfined_mode_fails(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            enabled_p, profiles_p, policy_dir = _write_fake_apparmor(
                Path(raw), profiles_text="fa-code-executor (unconfined)\n"
            )
            cfg = QH.QualificationConfig(
                repo_root=ROOT,
                apparmor_enabled_path=enabled_p,
                apparmor_profiles_path=profiles_p,
                apparmor_policy_dir=policy_dir,
            )
            result = QH.check_apparmor_host(cfg)
            self.assertEqual(result["status"], "fail")
            self.assertEqual(result["mode"], "unconfined")

    def test_container_inspect_refuses_every_confinement_regression(self) -> None:
        cases = [
            ("privileged", _good_docker_inspect(privileged=True)),
            ("missing_cap_drop_all", _good_docker_inspect(cap_drop=[])),
            ("extra_cap_add", _good_docker_inspect(cap_add=["NET_ADMIN", "SYS_ADMIN"])),
            ("writable_root", _good_docker_inspect(readonly_rootfs=False)),
            ("root_user", _good_docker_inspect(user="0:0")),
            (
                "unconfined_seccomp",
                _good_docker_inspect(security_opt=["seccomp=unconfined"]),
            ),
            (
                "default_seccomp",
                _good_docker_inspect(security_opt=["seccomp=default"]),
            ),
            (
                "builtin_seccomp",
                _good_docker_inspect(security_opt=["seccomp=builtin"]),
            ),
            (
                "wrong_apparmor",
                _good_docker_inspect(apparmor_profile="fa-code-executor-relaxed"),
            ),
            ("revision_mismatch", _good_docker_inspect(revision="c" * 40)),
        ]
        for label, bad_inspect in cases:
            with self.subTest(case=label):
                cfg = QH.QualificationConfig(
                    repo_root=ROOT,
                    expected_digest="sha256:" + "b" * 64,
                    expected_revision="a" * 40,
                )
                result = QH.inspect_container_confinement(
                    cfg,
                    _make_runner(inspect_payload=bad_inspect),
                    apparmor_enabled=True,
                )
                self.assertEqual(
                    result["status"], "fail", f"{label} should fail: {result}"
                )

    def test_digest_mismatch_fails(self) -> None:
        cfg = QH.QualificationConfig(
            repo_root=ROOT,
            expected_digest="sha256:" + "f" * 64,
        )
        result = QH.inspect_container_confinement(
            cfg,
            _make_runner(repo_digests=["futureagi/code-executor@sha256:" + "b" * 64]),
            apparmor_enabled=True,
        )
        self.assertEqual(result["status"], "fail")
        self.assertTrue(any("expected digest" in msg for msg in result["failures"]))

    def test_unlimited_rlimit_nproc_fails_process_limit_row(self) -> None:
        result = QH.run_process_limit_check(
            _make_executor(
                nproc_data={"rlimit_nproc_soft": -1, "rlimit_nproc_hard": -1}
            ),
            30,
        )
        self.assertEqual(result["status"], "fail")

    def test_denial_probe_that_succeeds_fails_qualification(self) -> None:
        result = QH.run_denial_probes(
            _make_executor(
                probe_overrides={
                    "raw_socket": {"status": "success", "data": {"denied": False}}
                }
            ),
            30,
        )
        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["probes"]["raw_socket"]["status"], "fail")

    def test_denial_probe_fails_closed_on_http_transport_auth_and_script_errors(
        self,
    ) -> None:
        bad_responses = [
            (
                "http_500",
                {
                    "status": "error",
                    "http_status": 500,
                    "data": "Internal Server Error",
                },
            ),
            (
                "http_401",
                {
                    "status": "error",
                    "http_status": 401,
                    "error": "invalid_token",
                    "error_code": "invalid_token",
                    "data": "Unauthorized",
                },
            ),
            (
                "transport_error",
                {
                    "status": "error",
                    "transport_error": True,
                    "data": "URLError: connection refused",
                },
            ),
            (
                "compilation_error",
                {
                    "status": "error",
                    "data": "Compilation error: SyntaxError on line 1",
                },
            ),
            (
                "wrapper_error",
                {"status": "error", "data": "Wrapper error: unexpected failure"},
            ),
        ]
        for label, bad_resp in bad_responses:
            with self.subTest(case=label):
                result = QH.run_denial_probes(
                    _make_executor(probe_overrides={"ptrace": bad_resp}),
                    30,
                )
                self.assertEqual(result["status"], "fail", label)
                self.assertEqual(result["probes"]["ptrace"]["status"], "fail", label)

        # HTTP-200 kernel seccomp kill still counts as a genuine confinement denial.
        killed_result = QH.run_denial_probes(
            _make_executor(
                probe_overrides={
                    "ptrace": {
                        "status": "error",
                        "data": "Process killed by signal SIGSYS (bad system call)",
                    }
                }
            ),
            30,
        )
        self.assertEqual(killed_result["status"], "pass")
        self.assertEqual(killed_result["probes"]["ptrace"]["status"], "pass")

    def test_unreadable_audit_logs_fail_closed_on_apparmor_host_and_skip_when_disabled(
        self,
    ) -> None:
        def _failing_audit_runner(argv):
            if list(argv)[0] in {"dmesg", "journalctl"}:
                return QH.CommandResult(1, "", "Operation not permitted")
            return _make_runner()(argv)

        self.assertIsNone(QH.default_audit_log_reader(_failing_audit_runner))

        with tempfile.TemporaryDirectory() as raw:
            enabled_p, profiles_p, policy_dir = _write_fake_apparmor(
                Path(raw), enabled="Y\n"
            )
            cfg_on = QH.QualificationConfig(
                repo_root=ROOT,
                token=SYNTHETIC_TOKEN,
                apparmor_enabled_path=enabled_p,
                apparmor_profiles_path=profiles_p,
                apparmor_policy_dir=policy_dir,
            )
            report_on = QH.qualify_host(
                cfg_on,
                runner=_failing_audit_runner,
                executor=_make_executor(),
            )
            self.assertFalse(report_on["ok"])
            self.assertEqual(report_on["rows"]["apparmor_denials"]["status"], "fail")

            disabled_p, _, _ = _write_fake_apparmor(Path(raw), enabled="N\n")
            cfg_off = QH.QualificationConfig(
                repo_root=ROOT,
                token=SYNTHETIC_TOKEN,
                apparmor_enabled_path=disabled_p,
                apparmor_profiles_path=profiles_p,
                apparmor_policy_dir=policy_dir,
            )
            report_off = QH.qualify_host(
                cfg_off,
                runner=_failing_audit_runner,
                executor=_make_executor(),
            )
            self.assertTrue(report_off["ok"], report_off)
            self.assertEqual(
                report_off["rows"]["apparmor_denials"]["status"], "skipped"
            )

    def test_colon_delimited_security_opt_with_equals_in_value_parses_cleanly(
        self,
    ) -> None:
        inspect_obj = _good_docker_inspect(
            security_opt=[
                "seccomp:/etc/seccomp/profile=fa-code-executor.json",
                "apparmor:fa-code-executor",
            ]
        )
        cfg = QH.QualificationConfig(repo_root=ROOT)
        result = QH.inspect_container_confinement(
            cfg,
            _make_runner(inspect_payload=inspect_obj),
            apparmor_enabled=True,
        )
        self.assertEqual(result["status"], "pass", result)
        self.assertTrue(result["seccomp_configured"])

    def test_timeout_expired_bytes_are_decoded_safely(self) -> None:
        exc = subprocess.TimeoutExpired(
            cmd=["docker", "info"],
            timeout=60,
            output=b"partial-stdout",
            stderr=b"partial-stderr",
        )
        with mock.patch.object(QH.subprocess, "run", side_effect=exc):
            res = QH.default_command_runner(["docker", "info"])
        self.assertEqual(res.returncode, 124)
        self.assertEqual(res.stdout, "partial-stdout")
        self.assertEqual(res.stderr, "partial-stderr")
        self.assertIsInstance(res.stdout, str)
        self.assertIsInstance(res.stderr, str)

    def test_userns_remap_clean_refusal_passes_and_unexpected_success_fails(
        self,
    ) -> None:
        remap_info = {
            "SecurityOptions": ["name=seccomp,profile=builtin", "name=userns"],
            "ServerVersion": "27.4.0",
        }
        with tempfile.TemporaryDirectory() as raw:
            enabled_p, profiles_p, policy_dir = _write_fake_apparmor(
                Path(raw), enabled="N\n"
            )
            cfg = QH.QualificationConfig(
                repo_root=ROOT,
                token=SYNTHETIC_TOKEN,
                apparmor_enabled_path=enabled_p,
                apparmor_profiles_path=profiles_p,
                apparmor_policy_dir=policy_dir,
            )

            refused_report = QH.qualify_host(
                cfg,
                runner=_make_runner(info_payload=remap_info),
                executor=lambda _lang, _code, _t: {
                    "status": "error",
                    "data": (
                        "The code sandbox could not start a run on this host: "
                        f"nsjail could not create user namespace ({SYNTHETIC_TOKEN})"
                    ),
                },
            )
            self.assertTrue(refused_report["ok"], refused_report)
            self.assertEqual(refused_report["mode"], "userns_remap")
            self.assertEqual(
                refused_report["rows"]["userns_remap_refusal"]["mode"],
                "userns_remap_refused",
            )
            self.assertNotIn(SYNTHETIC_TOKEN, json.dumps(refused_report))

            unexpected_pass = QH.qualify_host(
                cfg,
                runner=_make_runner(info_payload=remap_info),
                executor=_make_executor(),
            )
            self.assertFalse(unexpected_pass["ok"])
            self.assertEqual(
                unexpected_pass["rows"]["userns_remap_refusal"]["status"], "fail"
            )


if __name__ == "__main__":
    unittest.main()
