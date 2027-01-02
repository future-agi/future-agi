"""Tests for the Sandbox SDK/CLI modal and SDK.md quickstart verifier."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "verify_sandbox_sdk_quickstarts.py"


def _load_verifier():
    spec = importlib.util.spec_from_file_location(
        "verify_sandbox_sdk_quickstarts", SCRIPT_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _write_fake_python_package(pkg_dir: Path) -> Path:
    """Create a minimal installable Python package exposing fi.sandbox and futureagi-py CLI."""
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "pyproject.toml").write_text(
        """[build-system]
requires = []
build-backend = "backend"
backend-path = ["."]

[project]
name = "futureagi"
version = "0.10.0"
""",
        encoding="utf-8",
    )
    # Build a PEP 517 wheel-producing in-tree backend with zero third-party deps
    # so pip install works completely offline inside a fresh venv.
    (pkg_dir / "backend.py").write_text(
        """import base64
import hashlib
import zipfile
from pathlib import Path

DIST_INFO = "futureagi-0.10.0.dist-info"
DATA_SCRIPTS = "futureagi-0.10.0.data/scripts"

METADATA = "Metadata-Version: 2.1\\nName: futureagi\\nVersion: 0.10.0\\n"
WHEEL = "Wheel-Version: 1.0\\nGenerator: test\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n"
ENTRY_POINTS = "[console_scripts]\\nfutureagi-py = fi.cli:main\\n"


def _record_line(name: str, data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    return f"{name},sha256={digest},{len(data)}"


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    wheel_name = "futureagi-0.10.0-py3-none-any.whl"
    wheel_path = Path(wheel_directory) / wheel_name
    files = {
        "fi/__init__.py": b"",
        "fi/sandbox.py": (Path(__file__).parent / "fi_sandbox_impl.py").read_bytes(),
        "fi/cli.py": (Path(__file__).parent / "fi_cli_impl.py").read_bytes(),
        f"{DIST_INFO}/METADATA": METADATA.encode(),
        f"{DIST_INFO}/WHEEL": WHEEL.encode(),
        f"{DIST_INFO}/entry_points.txt": ENTRY_POINTS.encode(),
    }
    records = [_record_line(name, data) for name, data in files.items()]
    records.append(f"{DIST_INFO}/RECORD,,")
    files[f"{DIST_INFO}/RECORD"] = ("\\n".join(records) + "\\n").encode()
    with zipfile.ZipFile(wheel_path, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return wheel_name
""",
        encoding="utf-8",
    )
    (pkg_dir / "fi_sandbox_impl.py").write_text(
        """import json
import os
import urllib.request
from types import SimpleNamespace


def _request(method: str, suffix: str, body: dict | None = None) -> dict:
    base = os.environ["FI_BASE_URL"].rstrip("/")
    api_key = os.environ["FI_API_KEY"]
    secret_key = os.environ["FI_SECRET_KEY"]
    assert api_key and not api_key.startswith("<"), f"unset FI_API_KEY: {api_key!r}"
    assert secret_key and not secret_key.startswith("<"), f"unset FI_SECRET_KEY: {secret_key!r}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        f"{base}{suffix}",
        data=data,
        method=method,
        headers={
            "Content-Type": "application/json",
            "X-Api-Key": api_key,
            "X-Secret-Key": secret_key,
        },
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


class Sandbox:
    def __init__(self, sandbox_id: str):
        self.id = sandbox_id

    @classmethod
    def create(cls, **kwargs):
        data = _request("POST", "/workspace/sandboxes", kwargs)
        return cls(data["id"])

    @classmethod
    def connect(cls, sandbox_id: str):
        _request("GET", f"/workspace/sandboxes/{sandbox_id}")
        return cls(sandbox_id)

    def exec(self, command: str):
        data = _request("POST", f"/workspace/sandboxes/{self.id}/exec", {"command": command})
        return SimpleNamespace(stdout=data["stdout"], stderr=data["stderr"], exit_code=data["exit_code"])

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        _request("DELETE", f"/workspace/sandboxes/{self.id}")
        return False
""",
        encoding="utf-8",
    )
    (pkg_dir / "fi_cli_impl.py").write_text(
        """import sys
from fi.sandbox import Sandbox


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:2] == ["sandbox", "--help"]:
        print("usage: futureagi-py sandbox {create,exec}")
        return 0
    if args[:2] == ["sandbox", "create"]:
        sb = Sandbox.create(template="base")
        print(sb.id)
        return 0
    if args[:2] == ["sandbox", "exec"]:
        sb = Sandbox.connect(args[2])
        res = sb.exec(args[-1])
        sys.stdout.write(res.stdout)
        return 0
    print(f"unexpected args: {args}", file=sys.stderr)
    return 2
""",
        encoding="utf-8",
    )
    return pkg_dir


def _write_fake_npm_package(pkg_dir: Path) -> Path:
    """Create a minimal local @future-agi/sdk npm package exposing Sandbox."""
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "package.json").write_text(
        json.dumps(
            {
                "name": "@future-agi/sdk",
                "version": "0.5.0",
                "type": "module",
                "exports": {".": "./index.mjs"},
            }
        ),
        encoding="utf-8",
    )
    (pkg_dir / "index.mjs").write_text(
        """export class Sandbox {
  constructor(id) {
    this.id = id;
  }
  static async create(opts = {}) {
    const base = process.env.FI_BASE_URL.replace(/\\/$/, "");
    const res = await fetch(`${base}/workspace/sandboxes`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Api-Key": process.env.FI_API_KEY,
        "X-Secret-Key": process.env.FI_SECRET_KEY,
      },
      body: JSON.stringify(opts),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    return new Sandbox(data.id);
  }
}
""",
        encoding="utf-8",
    )
    return pkg_dir


def test_modal_quickstart_contract_passes_with_credentials():
    verifier = _load_verifier()
    snippets = verifier.extract_modal_snippets()
    assert len(snippets) == 6
    errors = verifier.validate_contract(snippets)
    assert errors == []


def test_published_runner_executes_modal_and_sdk_md_in_clean_venv_and_npm(tmp_path):
    verifier = _load_verifier()
    py_pkg = _write_fake_python_package(tmp_path / "py-pkg")
    npm_pkg = _write_fake_npm_package(tmp_path / "npm-pkg")
    sdk_md = tmp_path / "SDK.md"
    sdk_md.write_text(
        """# Sandbox SDK

```python
from fi.sandbox import Sandbox

with Sandbox.create(template="base") as sb:
    print(sb.exec("echo hi").stdout)
```

```ts
import { Sandbox } from "@future-agi/sdk";

const sb: Sandbox = await Sandbox.create({ template: "base" });
console.log(sb.id);
```
""",
        encoding="utf-8",
    )

    summary = verifier.run_published_checks(
        sdk_md_path=sdk_md,
        python_package=str(py_pkg),
        npm_package=str(npm_pkg),
    )
    assert summary["executed_python"] == 3
    assert summary["executed_bash"] == 2
    assert summary["executed_js"] == 1
    assert summary["gateway_requests"] >= 8
