"""Verify bin/lib/env.ps1 restricts .env permissions on Windows and Unix."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ENV_PS1 = ROOT / "bin" / "lib" / "env.ps1"


class TestInstallEnvWindowsAcl(unittest.TestCase):
    def test_windows_acl_helper_disables_inheritance_and_scopes_principals(
        self,
    ) -> None:
        text = ENV_PS1.read_text(encoding="utf-8")
        self.assertIn("function Set-EnvPathPrivateWindows", text)
        self.assertIn("SetAccessRuleProtection($true, $false)", text)
        self.assertIn("WindowsIdentity]::GetCurrent().User", text)
        self.assertIn("WellKnownSidType]::LocalSystemSid", text)
        self.assertIn("WellKnownSidType]::BuiltinAdministratorsSid", text)
        self.assertIn("Set-Acl -LiteralPath $Path -AclObject $acl", text)

    def test_write_and_protect_apply_restrictions_on_windows_before_write(
        self,
    ) -> None:
        text = ENV_PS1.read_text(encoding="utf-8")

        protect_match = re.search(
            r"function Protect-EnvFile \{(?P<body>.*?)\n\}",
            text,
            re.DOTALL,
        )
        self.assertIsNotNone(protect_match)
        assert protect_match is not None
        protect_body = protect_match.group("body")
        self.assertNotIn("Test-EnvUnixHost", protect_body)
        self.assertIn("ReparsePoint", protect_body)

        write_match = re.search(
            r"function Write-EnvLines \{(?P<body>.*?)\n\}",
            text,
            re.DOTALL,
        )
        self.assertIsNotNone(write_match)
        assert write_match is not None
        write_body = write_match.group("body")
        self.assertNotIn("Test-EnvUnixHost", write_body)
        restrict_idx = write_body.index("Set-EnvPathPrivate $tmp")
        write_idx = write_body.index("[System.IO.File]::WriteAllLines($tmp")
        move_idx = write_body.index("Move-Item -LiteralPath $tmp -Destination $path")
        self.assertLess(restrict_idx, write_idx)
        self.assertLess(write_idx, move_idx)

    def test_windows_branch_restricts_temp_before_write_and_replaces_symlink(
        self,
    ) -> None:
        pwsh = shutil.which("pwsh")
        if not pwsh:
            self.skipTest("pwsh is not installed in this environment")
        sentinel = "fagi-env-acl-sentinel-4d8a2c1e"
        with tempfile.TemporaryDirectory() as tmpdir:
            work = Path(tmpdir)
            target = work / "external.env"
            target.write_text(f"EXISTING={sentinel}\n", encoding="utf-8")
            env_link = work / ".env"
            os.symlink(target, env_link)

            script = (
                f"Set-Location -LiteralPath '{work}'; "
                f". '{ENV_PS1}'; "
                "$script:calls = @(); "
                "function Test-EnvUnixHost { return $false }; "
                "function Set-EnvPathPrivateWindows { "
                "  param([string]$Path) "
                "  $size = (Get-Item -LiteralPath $Path -Force).Length; "
                "  $script:calls += \"$(Split-Path -Leaf $Path):$size\" "
                "}; "
                "Protect-EnvFile; "
                f"Write-EnvLines @('SECRET={sentinel}'); "
                "Protect-EnvFile; "
                "$script:calls -join '|'"
            )
            proc = subprocess.run(
                [pwsh, "-NoProfile", "-Command", script],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            combined = proc.stdout + "\n" + proc.stderr
            self.assertNotIn(sentinel, combined)

            calls = [c for c in proc.stdout.strip().split("|") if c]
            self.assertEqual(len(calls), 3, calls)
            # First Protect-EnvFile replaced the symlink via empty temp file.
            self.assertTrue(
                calls[0].startswith(".env.tmp.") and calls[0].endswith(":0")
            )
            # Explicit Write-EnvLines restricted empty temp file before write.
            self.assertTrue(
                calls[1].startswith(".env.tmp.") and calls[1].endswith(":0")
            )
            # Second Protect-EnvFile restricted .env in place without rewrite.
            self.assertTrue(calls[2].startswith(".env:"))

            self.assertFalse(env_link.is_symlink())
            self.assertEqual(
                env_link.read_text(encoding="utf-8").strip(),
                f"SECRET={sentinel}",
            )
            self.assertEqual(
                target.read_text(encoding="utf-8").strip(),
                f"EXISTING={sentinel}",
            )

    @unittest.skipUnless(sys.platform == "win32", "Requires Windows NTFS ACLs")
    def test_native_windows_ntfs_acl_fresh_and_rerun(self) -> None:
        pwsh = shutil.which("pwsh") or shutil.which("powershell")
        if not pwsh:
            self.skipTest("PowerShell is not installed in this environment")
        sentinel = "fagi-win-ntfs-sentinel-9c3e1b7f"
        with tempfile.TemporaryDirectory() as tmpdir:
            work = Path(tmpdir)
            script = (
                f"Set-Location -LiteralPath '{work}'; "
                f". '{ENV_PS1}'; "
                f"Write-EnvLines @('SECRET={sentinel}'); "
                "$acl1 = Get-Acl -LiteralPath (Join-Path (Get-Location) '.env'); "
                "if (-not $acl1.AreAccessRulesProtected) { "
                "throw 'inheritance enabled' }; "
                "$bad1 = $acl1.Access | Where-Object { "
                "  $_.IdentityReference.Value -match 'Users$|Everyone$' "
                "}; "
                "if ($bad1) { throw 'broad principal present after fresh write' }; "
                "Protect-EnvFile; "
                "$acl2 = Get-Acl -LiteralPath (Join-Path (Get-Location) '.env'); "
                "if (-not $acl2.AreAccessRulesProtected) { "
                "throw 'inheritance enabled rerun' }; "
                "'OK'"
            )
            proc = subprocess.run(
                [pwsh, "-NoProfile", "-Command", script],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "OK")
            self.assertNotIn(sentinel, proc.stdout + proc.stderr)
            self.assertEqual(
                (work / ".env").read_text(encoding="utf-8").strip(),
                f"SECRET={sentinel}",
            )
