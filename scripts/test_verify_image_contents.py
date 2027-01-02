"""Tests for scripts/verify-image-contents.sh slim-image git refusal verification."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
VERIFY_SCRIPT = REPO_ROOT / "scripts" / "verify-image-contents.sh"


def _write_fake_runtime(root: Path, *, mode: str) -> None:
    """Create a minimal Python package tree simulating a slim backend image."""
    (root / "django").mkdir(parents=True, exist_ok=True)
    (root / "django" / "__init__.py").write_text(
        "def setup():\n    return None\n", encoding="utf-8"
    )
    for package in ("optuna", "gepa"):
        (root / package).mkdir(parents=True, exist_ok=True)
        (root / package / "__init__.py").write_text("", encoding="utf-8")
    (root / "nltk").mkdir(parents=True, exist_ok=True)
    (root / "nltk" / "__init__.py").write_text(
        textwrap.dedent(
            """\
            class _Data:
                @staticmethod
                def find(_path):
                    return True

            data = _Data()

            def word_tokenize(_text):
                return ["Future", "AGI"]

            def pos_tag(_tokens):
                return [("Future", "NN")]
            """
        ),
        encoding="utf-8",
    )
    (root / "tfc" / "capabilities").mkdir(parents=True, exist_ok=True)
    (root / "tfc" / "__init__.py").write_text("", encoding="utf-8")
    (root / "tfc" / "capabilities" / "__init__.py").write_text("", encoding="utf-8")
    (root / "tfc" / "capabilities" / "service.py").write_text(
        textwrap.dedent(
            """\
            from types import SimpleNamespace

            def get_deployment_flavor():
                return SimpleNamespace(value="self_hosted_ee_image")
            """
        ),
        encoding="utf-8",
    )
    (root / "simulate" / "services").mkdir(parents=True, exist_ok=True)
    (root / "simulate" / "__init__.py").write_text("", encoding="utf-8")
    (root / "simulate" / "services" / "__init__.py").write_text("", encoding="utf-8")
    (root / "simulate" / "services" / "hosted_harness.py").write_text(
        textwrap.dedent(
            """\
            class HostedHarnessError(Exception):
                def __init__(self, code, message="", *, status_code=400, retryable=False):
                    super().__init__(message)
                    self.code = code
                    self.status_code = status_code
                    self.retryable = retryable
            """
        ),
        encoding="utf-8",
    )
    if mode == "refuse":
        body = (
            "from simulate.services.hosted_harness import HostedHarnessError\n\n"
            "def candidate_patch(_before, _after, _edits):\n"
            "    raise HostedHarnessError('git_unavailable', 'git is not installed', status_code=501, retryable=False)\n"
        )
    elif mode == "wrong_code":
        body = (
            "from simulate.services.hosted_harness import HostedHarnessError\n\n"
            "def candidate_patch(_before, _after, _edits):\n"
            "    raise HostedHarnessError('unexpected_error', 'boom', status_code=500, retryable=True)\n"
        )
    elif mode == "no_refusal":
        body = (
            "def candidate_patch(_before, _after, _edits):\n"
            "    return 'diff --git a/notes.txt b/notes.txt'\n"
        )
    else:
        raise ValueError(f"unknown mode: {mode}")
    (root / "simulate" / "services" / "agent_fix_engine.py").write_text(
        body, encoding="utf-8"
    )


def _write_docker_shim(bin_dir: Path, runtime_dir: Path) -> None:
    """Create a docker shim that executes image_python payloads against runtime_dir."""
    shim = bin_dir / "docker"
    shim.write_text(
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import os
            import subprocess
            import sys

            args = sys.argv[1:]
            if args[:2] == ["image", "inspect"]:
                if "--format" in args:
                    print("|")
                sys.exit(0)
            if args[:2] == ["manifest", "inspect"]:
                sys.exit(0)
            if not args or args[0] != "run":
                sys.exit(0)

            entrypoint = None
            i = 1
            while i < len(args):
                if args[i] == "--entrypoint" and i + 1 < len(args):
                    entrypoint = args[i + 1]
                    i += 2
                elif args[i] in ("--user", "-e") and i + 1 < len(args):
                    i += 2
                elif args[i].startswith("-"):
                    i += 1
                else:
                    # args[i] is image name, args[i+1:] are command args
                    cmd = args[i + 1 :]
                    break
            else:
                sys.exit(0)

            if entrypoint == "python" and len(cmd) >= 2 and cmd[0] == "-c":
                code = cmd[1]
                # Execute slim git-refusal and Django/NLTK assertions in real Python;
                # skip container-only filesystem/URL-resolver checks.
                if "NamedTemporaryFile" in code or "resolve(" in code or "get_resolver" in code:
                    sys.exit(0)
                env = dict(os.environ)
                env["PYTHONPATH"] = {str(runtime_dir)!r}
                proc = subprocess.run([sys.executable, "-c", code], env=env)
                sys.exit(proc.returncode)

            # Shell checks: fail for absent-expected items (ee/cloud, uv, git), pass others.
            joined = " ".join(cmd)
            if any(tok in joined for tok in ("/app/backend/ee/cloud", "command -v uv", "command -v git")):
                sys.exit(1)
            sys.exit(0)
            """
        ),
        encoding="utf-8",
    )
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _run_verifier(tmp_path: Path, *, mode: str) -> subprocess.CompletedProcess[str]:
    runtime_dir = tmp_path / f"runtime_{mode}"
    bin_dir = tmp_path / f"bin_{mode}"
    bin_dir.mkdir(parents=True, exist_ok=True)
    _write_fake_runtime(runtime_dir, mode=mode)
    _write_docker_shim(bin_dir, runtime_dir)

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["OSS_IMAGE"] = "futureagi/future-agi:v9.9.9-slim"
    env["OSS_VARIANT"] = "slim"
    env["EXPECTED_FFMPEG_FLAVOR"] = "minimal"
    return subprocess.run(
        ["bash", str(VERIFY_SCRIPT), "v9.9.9", "oss"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_slim_verifier_passes_when_runtime_returns_typed_git_unavailable(
    tmp_path: Path,
):
    res = _run_verifier(tmp_path, mode="refuse")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "PASS: Has prompt optimization packages" in res.stdout
    assert (
        "PASS: Slim runtime refuses git-dependent patching with typed 501 git_unavailable"
        in res.stdout
    )


def test_slim_verifier_fails_when_runtime_does_not_refuse_git_patching(tmp_path: Path):
    res = _run_verifier(tmp_path, mode="no_refusal")
    assert res.returncode != 0, res.stdout + res.stderr
    assert (
        "FAIL: Slim runtime refuses git-dependent patching with typed 501 git_unavailable"
        in res.stdout
    )


def test_slim_verifier_fails_when_runtime_returns_wrong_error_code(tmp_path: Path):
    res = _run_verifier(tmp_path, mode="wrong_code")
    assert res.returncode != 0, res.stdout + res.stderr
    assert (
        "FAIL: Slim runtime refuses git-dependent patching with typed 501 git_unavailable"
        in res.stdout
    )
