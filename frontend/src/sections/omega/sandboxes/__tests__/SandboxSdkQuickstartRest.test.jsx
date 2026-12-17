import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";

import SandboxSdkModal, {
  buildRestSnippet,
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

  it("uses real fi.sandbox and futureagi CLI snippets when SDK/CLI tabs are enabled", () => {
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
    expect(modal.textContent).toContain("pip install futureagi");
    expect(modal.textContent).toContain("from fi.sandbox import Sandbox");
    expect(modal.textContent).not.toContain("omega_client");
    expect(modal.textContent).not.toContain("future-agi/tap/omega");
  });
});
