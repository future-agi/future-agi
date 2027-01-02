#!/usr/bin/env python3
"""Verify Sandbox SDK/CLI modal and SDK.md quickstart snippets.

Supports two modes:
- ``contract``: extracts the rendered Python, CLI, and REST snippets directly
  from ``SandboxSdkModal.jsx`` (and optional ``SDK.md``), checking that every
  snippet declares ``FI_BASE_URL``, ``FI_API_KEY``, and ``FI_SECRET_KEY``
  before invoking the SDK/CLI, parses cleanly with ``ast.parse`` / ``bash -n``,
  and references no retired package or CLI names.
- ``published``: runs the contract checks and then creates a clean Python
  virtualenv (installing ``--python-package``, default ``futureagi``) and a
  clean npm project (installing ``--npm-package``, default
  ``@future-agi/sdk``), executing the modal and ``SDK.md`` snippets against a
  local loopback mock gateway that requires ``FI_API_KEY`` and
  ``FI_SECRET_KEY`` auth headers.
"""

from __future__ import annotations

import argparse
import ast
import http.server
import json
import os
import re
import socketserver
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MODAL_PATH = (
    REPO_ROOT
    / "frontend"
    / "src"
    / "sections"
    / "omega"
    / "sandboxes"
    / "components"
    / "SandboxSdkModal.jsx"
)
FORBIDDEN_STRINGS = (
    "omega_client",
    "future-agi/tap/omega",
)
_FENCED_BLOCK_RE = re.compile(
    r"```(?P<lang>[a-zA-Z0-9_+-]*)[ \t]*\n(?P<code>.*?)```",
    re.DOTALL,
)


@dataclass(frozen=True)
class QuickstartSnippet:
    source: str
    mode: str
    lang: str
    code: str


def _extract_modal_snippets_node_esm(
    modal_path: Path,
    frontend_dir: Path,
    base_url: str,
) -> list[QuickstartSnippet]:
    """Fallback evaluator for ``buildSnippets`` using plain Node ESM (no frontend/node_modules)."""
    hook_source = r"""
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL, fileURLToPath } from "node:url";

let frontendDir = "";
let modalPath = "";

export async function initialize(data) {
  frontendDir = data.frontendDir;
  modalPath = path.resolve(data.modalPath);
}

const baseStubExports = new Set([
  "endpoints",
  "ClosableDialog",
  "useAuthContext",
  "useSnackbar",
  "useWorkspace",
  "useMemo",
  "useState",
]);

function namedImportsFor(parentURL, specifier) {
  const names = new Set(baseStubExports);
  if (parentURL && parentURL.startsWith("file:")) {
    try {
      const src = fs.readFileSync(fileURLToPath(parentURL), "utf8");
      const esc = specifier.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const re = new RegExp(`import\\s+[^;]*?\\{([^}]*)\\}\\s+from\\s+["']${esc}["']`, "g");
      let m;
      while ((m = re.exec(src)) !== null) {
        for (const part of m[1].split(",")) {
          const ident = part.trim().split(/\s+as\s+/)[0].trim();
          if (/^[A-Za-z_$][A-Za-z0-9_$]*$/.test(ident)) {
            names.add(ident);
          }
        }
      }
    } catch {
      // Ignore unreadable parent
    }
  }
  return [...names];
}

function resolveFile(base) {
  for (const candidate of [
    base,
    base + ".js",
    base + ".jsx",
    base + ".mjs",
    path.join(base, "index.js"),
    path.join(base, "index.jsx"),
  ]) {
    if (fs.existsSync(candidate) && fs.statSync(candidate).isFile()) {
      return candidate;
    }
  }
  return null;
}

export async function resolve(specifier, context, nextResolve) {
  if (specifier.startsWith("node:") || specifier.startsWith("data:") || specifier.startsWith("file:")) {
    return nextResolve(specifier, context);
  }
  const makeStub = () => {
    const names = namedImportsFor(context.parentURL, specifier);
    return {
      url: "stub:" + encodeURIComponent(specifier) + "?names=" + encodeURIComponent(names.join(",")),
      shortCircuit: true,
    };
  };
  if (
    /^src\/(components\/custom-dialog|utils\/axios|auth\/.*|contexts\/.*|components\/snackbar.*)$/.test(specifier)
  ) {
    return makeStub();
  }
  if (specifier.startsWith("src/")) {
    const resolved = resolveFile(path.join(frontendDir, specifier));
    if (resolved) {
      return { url: pathToFileURL(resolved).href, shortCircuit: true };
    }
    return makeStub();
  }
  if (specifier.startsWith(".") && context.parentURL && context.parentURL.startsWith("file:")) {
    const parentDir = path.dirname(fileURLToPath(context.parentURL));
    const resolved = resolveFile(path.resolve(parentDir, specifier));
    if (resolved) {
      return { url: pathToFileURL(resolved).href, shortCircuit: true };
    }
  }
  if (!specifier.startsWith(".") && !specifier.startsWith("/")) {
    return makeStub();
  }
  return nextResolve(specifier, context);
}

export async function load(url, context, nextLoad) {
  if (url.startsWith("stub:")) {
    const qIdx = url.indexOf("?names=");
    const names = qIdx === -1 ? [] : decodeURIComponent(url.slice(qIdx + 7)).split(",").filter(Boolean);
    const lines = [
      "const _noop = () => ({});",
      "export default { get: async () => ({}), post: async () => ({}), put: async () => ({}), patch: async () => ({}), delete: async () => ({}), request: async () => ({}) };",
    ];
    for (const name of names) {
      if (name === "endpoints") {
        lines.push("export const endpoints = {};");
      } else if (name === "useSnackbar") {
        lines.push("export const useSnackbar = () => ({ enqueueSnackbar: () => {} });");
      } else if (name === "useMemo") {
        lines.push("export const useMemo = (fn) => fn();");
      } else if (name === "useState") {
        lines.push("export const useState = (v) => [v, () => {}];");
      } else {
        lines.push(`export const ${name} = _noop;`);
      }
    }
    return { format: "module", source: lines.join("\n"), shortCircuit: true };
  }
  if (url.startsWith("file:")) {
    const filePath = fileURLToPath(url);
    let source = fs.readFileSync(filePath, "utf8");
    source = source.replace(/import\.meta\.env/g, "({})");
    if (path.resolve(filePath) === modalPath) {
      for (const marker of [
        "export function SandboxSdkSnippets",
        "export default function SandboxSdkModal",
      ]) {
        const idx = source.indexOf(marker);
        if (idx !== -1) {
          source = source.slice(0, idx);
          break;
        }
      }
    }
    return { format: "module", source, shortCircuit: true };
  }
  return nextLoad(url, context);
}
"""
    driver = r"""
const path = require("node:path");
const moduleApi = require("node:module");
const { pathToFileURL } = require("node:url");

const frontendDir = process.argv[1];
const modalPath = process.argv[2];
const baseUrl = process.argv[3];
const hookSource = process.argv[4];

moduleApi.register(
  "data:text/javascript;base64," + Buffer.from(hookSource, "utf8").toString("base64"),
  { data: { frontendDir, modalPath } }
);

(async () => {
  const mod = await import(pathToFileURL(path.resolve(modalPath)).href);
  const caps = {
    defaultImage: "omega-sandbox/base:1.0.0",
    images: ["omega-sandbox/base:1.0.0"],
    limits: {
      default: { cpus: 0.5, memoryMb: 1024, pidsLimit: 256 },
      min: { cpus: 0.1, memoryMb: 64, pidsLimit: 16 },
      max: { cpus: 2, memoryMb: 4096, pidsLimit: 1024 },
    },
    networkModes: ["none", "full"],
    defaultNetwork: "none",
    egressAllowList: { supported: false, reason: "" },
    idleTtlSeconds: { default: 1800, min: 60, max: 604800 },
    exec: { defaultTimeoutSeconds: 60, maxTimeoutSeconds: 900, maxOutputBytes: 1000000 },
    files: { maxReadBytes: 8388608, maxWriteBytes: 8388608 },
    maxActiveSandboxes: 10,
    sizes: [
      { id: "small", label: "Small", cpus: 0.5, memoryMb: 1024, pidsLimit: 256 },
    ],
  };
  const scope = { workspaceId: "ws-quickstart" };
  const out = {
    create: mod.buildSnippets(null, caps, true, { baseUrl, scope }),
    connect: mod.buildSnippets("sbx-quickstart-1", caps, true, { baseUrl, scope }),
  };
  process.stdout.write(JSON.stringify(out));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [
            "node",
            "-e",
            driver,
            str(frontend_dir),
            str(modal_path),
            base_url,
            hook_source,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"failed to extract modal snippets from {modal_path} via Node ESM: {proc.stderr.strip()}"
        )
    data = json.loads(proc.stdout)
    snippets: list[QuickstartSnippet] = []
    for mode in ("create", "connect"):
        entry = data[mode]
        snippets.append(
            QuickstartSnippet(
                "SandboxSdkModal.jsx", mode, "python", entry["python"]["code"]
            )
        )
        snippets.append(
            QuickstartSnippet("SandboxSdkModal.jsx", mode, "bash", entry["cli"]["code"])
        )
        snippets.append(
            QuickstartSnippet(
                "SandboxSdkModal.jsx", mode, "rest", entry["rest"]["code"]
            )
        )
    return snippets


def extract_modal_snippets(
    modal_path: Path = DEFAULT_MODAL_PATH,
    *,
    base_url: str = "https://selfhost.example/omega/api",
) -> list[QuickstartSnippet]:
    """Evaluate ``buildSnippets`` from ``SandboxSdkModal.jsx`` using esbuild + Node."""
    frontend_dir = REPO_ROOT / "frontend"
    esbuild_entry = frontend_dir / "node_modules" / "esbuild"
    if not esbuild_entry.exists():
        return _extract_modal_snippets_node_esm(modal_path, frontend_dir, base_url)

    driver = r"""
const path = require("node:path");
const fs = require("node:fs");
const esbuild = require(path.join(process.argv[1], "node_modules", "esbuild"));
const modalPath = process.argv[2];
const baseUrl = process.argv[3];
const source = fs.readFileSync(modalPath, "utf8");

// Bundle buildSnippets with lightweight stubs for UI-only imports so we execute
// the real snippet builder without spinning up a browser DOM.
const stubPlugin = {
  name: "stub-ui",
  setup(build) {
    build.onResolve({ filter: /^src\/(components\/custom-dialog|utils\/axios|auth\/.*|contexts\/.*|components\/snackbar.*)$/ }, (args) => ({
      path: args.path,
      namespace: "stub",
    }));
    build.onResolve({ filter: /^src\// }, (args) => {
      const base = path.join(process.argv[1], args.path);
      for (const candidate of [
        base,
        base + ".js",
        base + ".jsx",
        base + ".ts",
        base + ".tsx",
        path.join(base, "index.js"),
        path.join(base, "index.jsx"),
        path.join(base, "index.ts"),
      ]) {
        if (fs.existsSync(candidate) && fs.statSync(candidate).isFile()) {
          return { path: candidate };
        }
      }
      return { path: args.path, namespace: "stub" };
    });
    build.onLoad({ filter: /.*/, namespace: "stub" }, () => ({
      contents: [
        "export default { get: async () => ({}), post: async () => ({}), put: async () => ({}), patch: async () => ({}), delete: async () => ({}), request: async () => ({}) };",
        "export const endpoints = {};",
        "export const ClosableDialog = () => null;",
        "export const useAuthContext = () => ({});",
        "export const useSnackbar = () => ({ enqueueSnackbar: () => {} });",
        "export const useWorkspace = () => ({});",
      ].join("\n"),
      loader: "js",
    }));
  },
};

(async () => {
  const result = await esbuild.build({
    stdin: {
      contents: source,
      resolveDir: path.dirname(modalPath),
      sourcefile: modalPath,
      loader: "jsx",
    },
    bundle: true,
    format: "cjs",
    platform: "node",
    write: false,
    define: { "import.meta.env": "{}" },
    logLevel: "error",
    plugins: [stubPlugin],
  });
  const mod = { exports: {} };
  const fn = new Function("require", "module", "exports", result.outputFiles[0].text);
  fn(require, mod, mod.exports);
  const caps = {
    defaultImage: "omega-sandbox/base:1.0.0",
    images: ["omega-sandbox/base:1.0.0"],
    limits: {
      default: { cpus: 0.5, memoryMb: 1024, pidsLimit: 256 },
      min: { cpus: 0.1, memoryMb: 64, pidsLimit: 16 },
      max: { cpus: 2, memoryMb: 4096, pidsLimit: 1024 },
    },
    networkModes: ["none", "full"],
    defaultNetwork: "none",
    egressAllowList: { supported: false, reason: "" },
    idleTtlSeconds: { default: 1800, min: 60, max: 604800 },
    exec: { defaultTimeoutSeconds: 60, maxTimeoutSeconds: 900, maxOutputBytes: 1000000 },
    files: { maxReadBytes: 8388608, maxWriteBytes: 8388608 },
    maxActiveSandboxes: 10,
    sizes: [
      { id: "small", label: "Small", cpus: 0.5, memoryMb: 1024, pidsLimit: 256, available: true },
    ],
    templates: [{ id: "base", label: "Base" }],
  };
  const scope = { workspaceId: "ws-quickstart" };
  const out = {
    create: mod.exports.buildSnippets(null, caps, true, { baseUrl, scope }),
    connect: mod.exports.buildSnippets("sbx-quickstart-1", caps, true, { baseUrl, scope }),
  };
  process.stdout.write(JSON.stringify(out));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        ["node", "-e", driver, str(frontend_dir), str(modal_path), base_url],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Failed to evaluate SandboxSdkModal.jsx buildSnippets:\n{proc.stderr}"
        )
    data = json.loads(proc.stdout)
    snippets: list[QuickstartSnippet] = []
    for mode in ("create", "connect"):
        entry = data[mode]
        snippets.append(
            QuickstartSnippet(
                "SandboxSdkModal.jsx", mode, "python", entry["python"]["code"]
            )
        )
        snippets.append(
            QuickstartSnippet("SandboxSdkModal.jsx", mode, "bash", entry["cli"]["code"])
        )
        snippets.append(
            QuickstartSnippet(
                "SandboxSdkModal.jsx", mode, "rest", entry["rest"]["code"]
            )
        )
    return snippets


def extract_markdown_snippets(sdk_md_path: Path) -> list[QuickstartSnippet]:
    """Extract fenced python, bash/sh, and js/ts code blocks from an SDK.md document."""
    text = sdk_md_path.read_text(encoding="utf-8")
    snippets: list[QuickstartSnippet] = []
    lang_map = {
        "python": "python",
        "py": "python",
        "bash": "bash",
        "sh": "bash",
        "shell": "bash",
        "ts": "ts",
        "typescript": "ts",
        "js": "js",
        "javascript": "js",
        "mjs": "js",
    }
    for index, match in enumerate(_FENCED_BLOCK_RE.finditer(text), start=1):
        raw_lang = match.group("lang").strip().lower()
        norm_lang = lang_map.get(raw_lang)
        if not norm_lang:
            continue
        code = match.group("code").strip()
        if not code:
            continue
        snippets.append(
            QuickstartSnippet(sdk_md_path.name, f"block-{index}", norm_lang, code)
        )
    return snippets


def validate_contract(
    modal_snippets: list[QuickstartSnippet],
    sdk_md_snippets: list[QuickstartSnippet] | None = None,
) -> list[str]:
    """Return a list of contract violation strings (empty means PASS)."""
    errors: list[str] = []
    for snippet in modal_snippets:
        for forbidden in FORBIDDEN_STRINGS:
            if forbidden in snippet.code:
                errors.append(
                    f"{snippet.source} ({snippet.mode}/{snippet.lang}) contains retired reference {forbidden!r}"
                )
        if snippet.lang == "python":
            try:
                ast.parse(snippet.code)
            except SyntaxError as exc:
                errors.append(
                    f"{snippet.source} ({snippet.mode}/python) syntax error: {exc}"
                )
            for var in ("FI_BASE_URL", "FI_API_KEY", "FI_SECRET_KEY"):
                if var not in snippet.code:
                    errors.append(
                        f"{snippet.source} ({snippet.mode}/python) missing {var} setup"
                    )
            import_idx = snippet.code.find("from fi.sandbox import Sandbox")
            if import_idx == -1:
                errors.append(
                    f"{snippet.source} ({snippet.mode}/python) missing 'from fi.sandbox import Sandbox'"
                )
            else:
                for var in ("FI_BASE_URL", "FI_API_KEY", "FI_SECRET_KEY"):
                    var_idx = snippet.code.find(var)
                    if var_idx == -1 or var_idx > import_idx:
                        errors.append(
                            f"{snippet.source} ({snippet.mode}/python) must set {var} before importing fi.sandbox"
                        )
        elif snippet.lang in ("bash", "rest"):
            check = subprocess.run(
                ["bash", "-n"],
                input=snippet.code,
                capture_output=True,
                text=True,
                check=False,
            )
            if check.returncode != 0:
                errors.append(
                    f"{snippet.source} ({snippet.mode}/{snippet.lang}) bash -n failed: {check.stderr.strip()}"
                )
            if snippet.lang == "bash":
                cmd_idx = snippet.code.find("futureagi-py sandbox ")
                if cmd_idx == -1:
                    errors.append(
                        f"{snippet.source} ({snippet.mode}/bash) missing 'futureagi-py sandbox' command"
                    )
                for var in ("FI_BASE_URL", "FI_API_KEY", "FI_SECRET_KEY"):
                    var_idx = snippet.code.find(var)
                    if var_idx == -1:
                        errors.append(
                            f"{snippet.source} ({snippet.mode}/bash) missing {var} setup"
                        )
                    elif cmd_idx != -1 and var_idx > cmd_idx:
                        errors.append(
                            f"{snippet.source} ({snippet.mode}/bash) must export {var} before calling futureagi-py sandbox"
                        )

    for snippet in sdk_md_snippets or []:
        for forbidden in FORBIDDEN_STRINGS:
            if forbidden in snippet.code:
                errors.append(
                    f"{snippet.source} ({snippet.mode}/{snippet.lang}) contains retired reference {forbidden!r}"
                )
        if snippet.lang == "python":
            try:
                ast.parse(snippet.code)
            except SyntaxError as exc:
                errors.append(
                    f"{snippet.source} ({snippet.mode}/python) syntax error: {exc}"
                )
        elif snippet.lang == "bash":
            check = subprocess.run(
                ["bash", "-n"],
                input=snippet.code,
                capture_output=True,
                text=True,
                check=False,
            )
            if check.returncode != 0:
                errors.append(
                    f"{snippet.source} ({snippet.mode}/bash) bash -n failed: {check.stderr.strip()}"
                )
    return errors


class _MockGatewayState:
    def __init__(self, expected_api_key: str, expected_secret_key: str) -> None:
        self.expected_api_key = expected_api_key
        self.expected_secret_key = expected_secret_key
        self.requests: list[tuple[str, str]] = []
        self.lock = threading.Lock()


def _start_mock_gateway(
    expected_api_key: str,
    expected_secret_key: str,
) -> tuple[socketserver.TCPServer, str, _MockGatewayState]:
    state = _MockGatewayState(expected_api_key, expected_secret_key)

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _authorized(self) -> bool:
            api_key = self.headers.get("X-Api-Key") or self.headers.get("x-api-key")
            secret_key = self.headers.get("X-Secret-Key") or self.headers.get(
                "x-secret-key"
            )
            auth = self.headers.get("Authorization") or ""
            if (
                api_key == state.expected_api_key
                and secret_key == state.expected_secret_key
            ):
                return True
            if auth == f"Bearer {state.expected_api_key}":
                return True
            return False

        def _handle(self, method: str) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            if length > 0:
                self.rfile.read(length)
            with state.lock:
                state.requests.append((method, self.path))
            if not self._authorized():
                payload = json.dumps({"error": "unauthorized"}).encode("utf-8")
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            if self.path.endswith("/exec") or "/exec" in self.path:
                body: dict[str, Any] = {
                    "exitCode": 0,
                    "exit_code": 0,
                    "stdout": "42\n",
                    "stderr": "",
                }
            elif method == "DELETE":
                body = {"deleted": True, "id": "sbx-quickstart-1"}
            else:
                body = {
                    "id": "sbx-quickstart-1",
                    "sandboxId": "sbx-quickstart-1",
                    "sandbox": {"id": "sbx-quickstart-1", "status": "running"},
                    "status": "running",
                }
            payload = json.dumps(body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:  # noqa: N802
            self._handle("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._handle("POST")

        def do_DELETE(self) -> None:  # noqa: N802
            self._handle("DELETE")

    class ReusableServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True

    server = ReusableServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}/omega/api", state


def run_published_checks(
    *,
    modal_path: Path = DEFAULT_MODAL_PATH,
    sdk_md_path: Path | None = None,
    python_package: str = "futureagi",
    npm_package: str = "@future-agi/sdk",
) -> dict[str, Any]:
    """Run modal + optional SDK.md snippets in a clean venv and clean npm project."""
    api_key = "fi-quickstart-api-key"
    secret_key = "fi-quickstart-secret-key"
    server, base_url, state = _start_mock_gateway(api_key, secret_key)
    try:
        modal_snippets = extract_modal_snippets(modal_path, base_url=base_url)
        sdk_md_snippets = extract_markdown_snippets(sdk_md_path) if sdk_md_path else []
        contract_errors = validate_contract(modal_snippets, sdk_md_snippets)
        if contract_errors:
            raise RuntimeError(
                "Quickstart contract check failed:\n- " + "\n- ".join(contract_errors)
            )

        with tempfile.TemporaryDirectory(prefix="fi-sandbox-quickstart-") as tmp:
            tmp_path = Path(tmp)
            venv_dir = tmp_path / "venv"
            npm_dir = tmp_path / "npm-project"
            npm_dir.mkdir()

            # 1. Clean Python virtualenv
            subprocess.run(
                [sys.executable, "-m", "venv", str(venv_dir)],
                check=True,
                capture_output=True,
                text=True,
            )
            venv_bin = venv_dir / "bin"
            venv_python = venv_bin / "python"
            venv_pip = venv_bin / "pip"
            install_py = subprocess.run(
                [str(venv_pip), "install", "--no-input", python_package],
                capture_output=True,
                text=True,
                check=False,
            )
            if install_py.returncode != 0:
                raise RuntimeError(
                    f"pip install {python_package!r} failed:\n{install_py.stdout}\n{install_py.stderr}"
                )

            env = os.environ.copy()
            env["PATH"] = f"{venv_bin}:{env.get('PATH', '')}"
            env["FI_BASE_URL"] = base_url
            env["FI_API_KEY"] = api_key
            env["FI_SECRET_KEY"] = secret_key

            # Verify futureagi-py sandbox --help works in clean venv
            cli_help = subprocess.run(
                [str(venv_bin / "futureagi-py"), "sandbox", "--help"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            if cli_help.returncode != 0:
                raise RuntimeError(
                    f"'futureagi-py sandbox --help' failed in clean venv:\n{cli_help.stdout}\n{cli_help.stderr}"
                )

            executed_python = 0
            executed_bash = 0
            for snippet in [*modal_snippets, *sdk_md_snippets]:
                if snippet.lang == "python" and "fi.sandbox" in snippet.code:
                    res = subprocess.run(
                        [str(venv_python), "-c", snippet.code],
                        env=env,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if res.returncode != 0:
                        raise RuntimeError(
                            f"Python snippet {snippet.source} ({snippet.mode}) failed:\n"
                            f"STDOUT: {res.stdout}\nSTDERR: {res.stderr}"
                        )
                    executed_python += 1
                elif snippet.lang == "bash" and "futureagi-py sandbox" in snippet.code:
                    res = subprocess.run(
                        ["bash", "-euo", "pipefail", "-c", snippet.code],
                        env=env,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if res.returncode != 0:
                        raise RuntimeError(
                            f"CLI snippet {snippet.source} ({snippet.mode}) failed:\n"
                            f"STDOUT: {res.stdout}\nSTDERR: {res.stderr}"
                        )
                    executed_bash += 1

            # 2. Clean npm project
            subprocess.run(
                ["npm", "init", "-y"],
                cwd=npm_dir,
                check=True,
                capture_output=True,
                text=True,
            )
            install_npm = subprocess.run(
                ["npm", "install", "--no-audit", "--no-fund", npm_package],
                cwd=npm_dir,
                capture_output=True,
                text=True,
                check=False,
            )
            if install_npm.returncode != 0:
                raise RuntimeError(
                    f"npm install {npm_package!r} failed:\n{install_npm.stdout}\n{install_npm.stderr}"
                )

            npm_smoke = (
                'import("@future-agi/sdk").then((mod) => {'
                '  if (!mod.Sandbox) { throw new Error("@future-agi/sdk does not export Sandbox"); }'
                '  console.log("Sandbox export verified:", typeof mod.Sandbox);'
                "}).catch((err) => { console.error(err); process.exit(1); });"
            )
            npm_check = subprocess.run(
                ["node", "-e", npm_smoke],
                cwd=npm_dir,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            if npm_check.returncode != 0:
                raise RuntimeError(
                    f"@future-agi/sdk Sandbox export check failed:\n{npm_check.stdout}\n{npm_check.stderr}"
                )

            executed_js = 0
            for snippet in sdk_md_snippets:
                if snippet.lang in ("js", "ts") and "@future-agi/sdk" in snippet.code:
                    script_file = npm_dir / f"snippet_{executed_js}.mjs"
                    if snippet.lang == "js":
                        script_file.write_text(snippet.code, encoding="utf-8")
                    else:
                        esbuild_path = (
                            REPO_ROOT / "frontend" / "node_modules" / "esbuild"
                        )
                        if esbuild_path.exists():
                            transpile = subprocess.run(
                                [
                                    "node",
                                    "-e",
                                    (
                                        "const fs=require('fs');"
                                        "const esbuild=require(process.argv[1]);"
                                        "const out=esbuild.transformSync(fs.readFileSync(0,'utf8'),{loader:'ts',format:'esm'});"
                                        "process.stdout.write(out.code);"
                                    ),
                                    str(esbuild_path),
                                ],
                                input=snippet.code,
                                capture_output=True,
                                text=True,
                                check=True,
                            )
                            script_file.write_text(transpile.stdout, encoding="utf-8")
                        else:
                            # Fallback when frontend/node_modules is not installed (e.g. backend CI):
                            # strip basic TS variable type annotations and type-only imports.
                            stripped = re.sub(
                                r"^\s*import\s+type\s+[^;\n]+;?\s*$",
                                "",
                                snippet.code,
                                flags=re.MULTILINE,
                            )
                            stripped = re.sub(
                                r"(\b(?:const|let|var)\s+[A-Za-z_$][A-Za-z0-9_$]*)\s*:\s*[^=;\n]+(?==)",
                                r"\1 ",
                                stripped,
                            )
                            script_file.write_text(stripped, encoding="utf-8")
                    res = subprocess.run(
                        ["node", str(script_file)],
                        cwd=npm_dir,
                        env=env,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if res.returncode != 0:
                        raise RuntimeError(
                            f"JS/TS snippet {snippet.source} ({snippet.mode}) failed:\n"
                            f"STDOUT: {res.stdout}\nSTDERR: {res.stderr}"
                        )
                    executed_js += 1

        return {
            "executed_python": executed_python,
            "executed_bash": executed_bash,
            "executed_js": executed_js,
            "gateway_requests": len(state.requests),
        }
    finally:
        server.shutdown()
        server.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mode",
        choices=("contract", "published"),
        default="contract",
        help="contract: static+AST+bash checks on modal/SDK.md; published: also run in clean venv + npm project.",
    )
    parser.add_argument(
        "--modal-path",
        type=Path,
        default=DEFAULT_MODAL_PATH,
    )
    parser.add_argument(
        "--sdk-md",
        type=Path,
        default=None,
        help="Optional path to omega-ee docs/sandboxes/SDK.md to validate alongside modal snippets.",
    )
    parser.add_argument(
        "--python-package",
        default="futureagi",
        help="PyPI spec or local path installed into the clean venv in --mode published.",
    )
    parser.add_argument(
        "--npm-package",
        default="@future-agi/sdk",
        help="npm spec or local tarball/path installed into the clean npm project in --mode published.",
    )
    args = parser.parse_args(argv)

    if args.mode == "contract":
        modal_snippets = extract_modal_snippets(args.modal_path)
        sdk_md_snippets = extract_markdown_snippets(args.sdk_md) if args.sdk_md else []
        errors = validate_contract(modal_snippets, sdk_md_snippets)
        if errors:
            for err in errors:
                print(f"ERROR: {err}", file=sys.stderr)
            return 1
        print(
            f"OK: validated {len(modal_snippets)} modal snippets"
            + (
                f" and {len(sdk_md_snippets)} SDK.md snippets"
                if sdk_md_snippets
                else ""
            )
        )
        return 0

    summary = run_published_checks(
        modal_path=args.modal_path,
        sdk_md_path=args.sdk_md,
        python_package=args.python_package,
        npm_package=args.npm_package,
    )
    print(f"OK: published quickstart checks passed: {json.dumps(summary)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
