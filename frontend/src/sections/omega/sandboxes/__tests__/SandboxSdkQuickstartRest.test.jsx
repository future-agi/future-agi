import { execFileSync } from "node:child_process";
import React from "react";
import { describe, expect, it } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";

import SandboxSdkModal, {
  buildRestSnippet,
  buildSnippets,
} from "../components/SandboxSdkModal";
import { CAPS_V2 } from "./helpers";

// The API quickstart is the one tab every deployment shows. Its HTTP snippet
// must run from a program: the stack's absolute gateway URL, the personal API
// key headers the gateway accepts, and a create body this deployment offers
// (the New sandbox drawer's defaults), never a browser-relative fetch with no
// credentials or a fixed image the deployment may not have.

const BASE = "https://app.example.com/omega/api";
const SCOPE = { organizationId: "org-1", workspaceId: "ws-1" };

describe("Sandbox API quickstart HTTP snippet", () => {
  it("creates with the drawer's defaults against the absolute gateway, with key headers", () => {
    const { code, install } = buildRestSnippet(null, CAPS_V2, {
      baseUrl: BASE,
      scope: SCOPE,
      canCreate: true,
    });
    expect(install).toContain("FI_API_KEY");
    expect(code).toContain(`-X POST '${BASE}/workspace/sandboxes'`);
    expect(code).toContain('-H "X-Api-Key: $FI_API_KEY"');
    expect(code).toContain('-H "X-Secret-Key: $FI_SECRET_KEY"');
    expect(code).toContain("-H 'X-Workspace-Id: ws-1'");
    expect(code).toContain('"template":"base"');
    expect(code).toContain("Idempotency-Key: ");
    expect(code).toContain(`'${BASE}/workspace/sandboxes/SANDBOX_ID/exec'`);
    expect(code).not.toMatch(/fetch\(\s*["']\/omega\/api/);
    expect(code).not.toContain("omega/python-3.12");
    expect(code).not.toContain('"template":"python"');
  });

  it("makes a new sandbox at every run: each one sends a key of its own", () => {
    const { code } = buildRestSnippet(null, CAPS_V2, {
      baseUrl: BASE,
      scope: SCOPE,
      canCreate: true,
    });
    const create = code.slice(0, code.indexOf("# Run a command"));
    // A stand-in for curl that prints the arguments it is given. In sh, where
    // `$RANDOM` is empty, and twice in one script, which is one shell.
    const run = (shell) =>
      [
        ...execFileSync(
          shell,
          ["-c", `curl() { printf '%s\\n' "$@"; }\n${create}\n${create}`],
          { encoding: "utf8" },
        ).matchAll(/^Idempotency-Key: (.+)$/gm),
      ].map(([, key]) => key);
    const keys = [...run("sh"), ...run("sh"), ...run("bash")];
    expect(new Set(keys).size).toBe(6);
    for (const key of keys) expect(key).toMatch(/^[A-Za-z0-9-]{8,64}$/);
  });

  it("runs a streamed command in the sandbox it was opened for", () => {
    const { code } = buildRestSnippet("sbx-42", CAPS_V2, {
      baseUrl: BASE,
      scope: SCOPE,
    });
    expect(code).toContain(
      `curl -sS -N -X POST '${BASE}/workspace/sandboxes/sbx-42/exec'`,
    );
    expect(code).toContain("Accept: text/event-stream");
    expect(code).toContain('-H "X-Api-Key: $FI_API_KEY"');
  });

  it("offers no create body when this deployment refuses creates", () => {
    const { code } = buildRestSnippet(
      null,
      { ...CAPS_V2, createRefusal: { code: "no_templates" } },
      { baseUrl: BASE, scope: SCOPE, canCreate: true },
    );
    expect(code).not.toContain(`-X POST '${BASE}/workspace/sandboxes' `);
    expect(code).not.toContain("Idempotency-Key");
    expect(code).toContain("/workspace/sandboxes/SANDBOX_ID/exec");
  });

  it("offers no create while the page's New button would not create (at the cap, off)", () => {
    const { code } = buildRestSnippet(null, CAPS_V2, {
      baseUrl: BASE,
      scope: SCOPE,
      canCreate: false,
    });
    expect(code).not.toContain("Idempotency-Key");
    expect(code).not.toContain('"template"');
    expect(code).toContain("/workspace/sandboxes/SANDBOX_ID/exec");
  });

  it("renders the modal's HTTP tab from the page's caps on this origin", () => {
    render(
      <SandboxSdkModal open onClose={() => {}} caps={CAPS_V2} canCreate />,
    );
    const modal = screen.getByTestId("sandbox-sdk-modal");
    const text = modal.textContent;
    expect(text).toContain(
      `${window.location.origin}/omega/api/workspace/sandboxes`,
    );
    expect(text).toContain("X-Api-Key: $FI_API_KEY");
    expect(text).toContain('"template":"base"');
    expect(text).not.toContain('fetch("/omega/api');
  });

  it("uses real fi.sandbox and futureagi CLI snippets with FI_BASE_URL when SDK/CLI tabs are enabled", () => {
    render(
      <SandboxSdkModal
        open
        onClose={() => {}}
        caps={CAPS_V2}
        canCreate
        pythonSdkReleased
        cliReleased
      />,
    );
    const modal = screen.getByTestId("sandbox-sdk-modal");
    const expectedBase = `${window.location.origin}/omega/api`;
    expect(modal.textContent).toContain("pip install futureagi");
    expect(modal.textContent).toContain(
      `os.environ["FI_BASE_URL"] = "${expectedBase}"`,
    );
    expect(modal.textContent).toContain('os.environ.setdefault("FI_API_KEY"');
    expect(modal.textContent).toContain(
      'os.environ.setdefault("FI_SECRET_KEY"',
    );
    expect(modal.textContent).toContain("from fi.sandbox import Sandbox");
    expect(modal.textContent).not.toContain("omega_client");
    expect(modal.textContent).not.toContain("future-agi/tap/omega");

    fireEvent.click(screen.getByTestId("sdk-tab-cli"));
    expect(modal.textContent).toContain(`export FI_BASE_URL='${expectedBase}'`);
    expect(modal.textContent).toContain('export FI_API_KEY="${FI_API_KEY:-');
    expect(modal.textContent).toContain(
      'export FI_SECRET_KEY="${FI_SECRET_KEY:-',
    );
    expect(modal.textContent).toContain("futureagi-py sandbox create");
  });

  it("sets FI_BASE_URL before SDK import and CLI invocation in both create and connect modes", () => {
    for (const sandboxId of [null, "sbx-42"]) {
      const snippets = buildSnippets(sandboxId, CAPS_V2, true, {
        baseUrl: BASE,
        scope: SCOPE,
      });

      const pyCode = snippets.python.code;
      const pyEnvIdx = pyCode.indexOf(`os.environ["FI_BASE_URL"] = "${BASE}"`);
      const pyApiKeyIdx = pyCode.indexOf('os.environ.setdefault("FI_API_KEY"');
      const pySecretKeyIdx = pyCode.indexOf(
        'os.environ.setdefault("FI_SECRET_KEY"',
      );
      const pyImportIdx = pyCode.indexOf("from fi.sandbox import Sandbox");
      expect(pyEnvIdx).toBeGreaterThan(-1);
      expect(pyApiKeyIdx).toBeGreaterThan(pyEnvIdx);
      expect(pySecretKeyIdx).toBeGreaterThan(pyApiKeyIdx);
      expect(pyImportIdx).toBeGreaterThan(pyEnvIdx);
      expect(pyImportIdx).toBeGreaterThan(pySecretKeyIdx);

      const cliCode = snippets.cli.code;
      const cliEnvIdx = cliCode.indexOf(`export FI_BASE_URL='${BASE}'`);
      const cliApiKeyIdx = cliCode.indexOf('export FI_API_KEY="${FI_API_KEY:-');
      const cliSecretKeyIdx = cliCode.indexOf(
        'export FI_SECRET_KEY="${FI_SECRET_KEY:-',
      );
      const cliCmdIdx = cliCode.indexOf("futureagi-py sandbox ");
      expect(cliEnvIdx).toBeGreaterThan(-1);
      expect(cliApiKeyIdx).toBeGreaterThan(cliEnvIdx);
      expect(cliSecretKeyIdx).toBeGreaterThan(cliApiKeyIdx);
      expect(cliCmdIdx).toBeGreaterThan(cliEnvIdx);
      expect(cliCmdIdx).toBeGreaterThan(cliSecretKeyIdx);
    }
  });

  it("hides the CLI tab when cliReleased is false", () => {
    render(
      <SandboxSdkModal
        open
        onClose={() => {}}
        caps={CAPS_V2}
        canCreate
        pythonSdkReleased={false}
        cliReleased={false}
      />,
    );
    expect(screen.queryByTestId("sdk-tab-python")).toBeNull();
    expect(screen.queryByTestId("sdk-tab-cli")).toBeNull();
    expect(screen.getByTestId("sdk-tab-rest")).toBeInTheDocument();
  });

  it("generates syntactically valid Python and bash quickstart snippets across all modes", () => {
    const cases = [
      buildSnippets(null, CAPS_V2, true, { baseUrl: BASE, scope: SCOPE }),
      buildSnippets(null, CAPS_V2, false, { baseUrl: BASE, scope: SCOPE }),
      buildSnippets("sbx-42", CAPS_V2, true, { baseUrl: BASE, scope: SCOPE }),
    ];

    for (const snippets of cases) {
      execFileSync(
        "python3",
        ["-c", "import ast, sys; ast.parse(sys.stdin.read())"],
        { input: snippets.python.code, encoding: "utf8" },
      );
      execFileSync("bash", ["-n"], {
        input: snippets.cli.code,
        encoding: "utf8",
      });
      execFileSync("bash", ["-n"], {
        input: snippets.rest.code,
        encoding: "utf8",
      });
    }
  });
});
