import React from "react";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createOmegaClient } from "src/sections/omega/shared/omegaClient";

import { createSandboxesApi } from "../api/sandboxesApi";
import { CAPS_V2, renderSandboxes } from "./helpers";
import { session } from "./session-mock";

// A sandbox's page and Settings → Sandboxes keep the cause EE names for a
// deployment-off answer (OME-1390): on screen, in the copied text, and after
// Check again, for an Owner (admin copy) and a Member (the request flow).

const viewerState = {
  orgRole: "Owner",
  authRole: null,
  workspaceRole: "Owner",
};

vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({
    authenticated: true,
    user: { id: "user-1", organization_role: viewerState.orgRole },
    role: viewerState.authRole,
  }),
  useSafeAuthContext: () => ({
    authenticated: true,
    user: { id: "user-1", organization_role: viewerState.orgRole },
    role: viewerState.authRole,
  }),
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "ws-a",
    currentWorkspaceDisplayName: "Acme Labs",
    currentWorkspaceName: "acme-labs",
    currentWorkspaceRole: viewerState.workspaceRole,
  }),
}));

vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const { default: SandboxDetailPage } = await import("../SandboxDetailPage");
const { default: SandboxSettingsPage } = await import(
  "../settings/SandboxSettingsPage"
);

const SCHEMA = "omega-workspace-sandboxes/v1";
const DETAIL_ROUTE = "/dashboard/sandboxes/sbx_0123456789abcdef01234567";
const WORKSPACE_REQUEST = "Copy request for your workspace admin";
const DEPLOYMENT_DETAILS = "Copy details for your deployment admin";

function jsonResponse(status, body) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

// EE's exact answer when hosted_sandboxes is not declared (every sandbox route).
const withheld = () =>
  jsonResponse(503, {
    schemaVersion: SCHEMA,
    error: {
      code: "sandboxes_unavailable",
      message: "Sandboxes are not enabled on this deployment.",
      cause: "product_withheld",
    },
  });

function createWiredApi(fetchImpl) {
  const client = createOmegaClient({
    basePath: "/omega/api",
    fetchImpl,
    mintAssertion: async () => ({
      token: "omega_delegate_test.a.b",
      expiresAt: Date.now() + 45_000,
    }),
    sleep: vi.fn(async () => {}),
  });
  return createSandboxesApi({
    omegaJson: client.omegaJson,
    omegaFetch: client.omegaFetch,
  });
}

function asOwner() {
  Object.assign(viewerState, {
    orgRole: "Owner",
    authRole: null,
    workspaceRole: "Owner",
  });
}

function asMember() {
  Object.assign(viewerState, {
    orgRole: "Member",
    authRole: null,
    workspaceRole: "Member",
  });
}

async function copiedText(panel, name) {
  fireEvent.click(within(panel).getByRole("button", { name }));
  await waitFor(() => expect(navigator.clipboard.writeText).toHaveBeenCalled());
  return navigator.clipboard.writeText.mock.calls.at(-1)[0];
}

beforeEach(() => {
  Object.assign(session, {
    state: "ready",
    code: null,
    title: null,
    message: null,
    retryAfter: null,
  });
  asOwner();
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText: vi.fn(async () => undefined) },
  });
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("OME-1390: a sandbox's page keeps EE's off cause", () => {
  it("names product_withheld and hosted_sandboxes for an Owner, with admin copy", async () => {
    renderSandboxes(<SandboxDetailPage />, {
      api: createWiredApi(async () => withheld()),
      route: DETAIL_ROUTE,
    });
    const state = await screen.findByTestId("sandbox-error-state");
    expect(state).toHaveTextContent("product_withheld");
    expect(state).toHaveTextContent("hosted_sandboxes");
    expect(state).not.toHaveTextContent(/did not say why/i);
    expect(
      within(state).queryByRole("button", { name: WORKSPACE_REQUEST }),
    ).toBeNull();
    const text = await copiedText(state, DEPLOYMENT_DETAILS);
    expect(text).toContain("product_withheld");
    expect(text).toContain("hosted_sandboxes");
  });

  it("names the cause for a Member, with the request flow", async () => {
    asMember();
    renderSandboxes(<SandboxDetailPage />, {
      api: createWiredApi(async () => withheld()),
      route: DETAIL_ROUTE,
    });
    const state = await screen.findByTestId("sandbox-error-state");
    expect(state).toHaveTextContent("product_withheld");
    expect(state).not.toHaveTextContent(/did not say why/i);
    expect(
      within(state).queryByRole("button", { name: DEPLOYMENT_DETAILS }),
    ).toBeNull();
    const text = await copiedText(state, WORKSPACE_REQUEST);
    expect(text).toContain("product_withheld");
    expect(text).toContain("hosted_sandboxes");
  });

  it("maps EE's sandbox_machine_required cause, not the wording, to the sandbox-machine copy", async () => {
    renderSandboxes(<SandboxDetailPage />, {
      api: createWiredApi(async () =>
        jsonResponse(409, {
          schemaVersion: SCHEMA,
          error: {
            code: "sandboxes_unavailable",
            message: "Sandboxes need a sandbox machine here.",
            cause: "sandbox_machine_required",
          },
        }),
      ),
      route: DETAIL_ROUTE,
    });
    const state = await screen.findByTestId("sandbox-error-state");
    expect(state).toHaveTextContent(/dedicated sandbox machine only/i);
    expect(
      within(state).getByRole("link", { name: "Open setup guide" }),
    ).toBeVisible();
  });
});

describe("OME-1390: Settings → Sandboxes keeps EE's off cause", () => {
  it("names the cause for an Owner, in the copied details and after Check again", async () => {
    let reads = 0;
    renderSandboxes(<SandboxSettingsPage />, {
      api: createWiredApi(async () => {
        reads += 1;
        return withheld();
      }),
    });
    const panel = await screen.findByTestId("sandboxes-unavailable");
    expect(panel).toHaveTextContent("product_withheld");
    expect(panel).toHaveTextContent("hosted_sandboxes");
    expect(panel).not.toHaveTextContent(/did not say why/i);
    expect(
      within(panel).queryByRole("button", { name: WORKSPACE_REQUEST }),
    ).toBeNull();

    const before = reads;
    fireEvent.click(within(panel).getByRole("button", { name: "Check again" }));
    await waitFor(() => expect(reads).toBeGreaterThan(before));
    const result = await within(
      screen.getByTestId("sandboxes-unavailable"),
    ).findByTestId("sandbox-check-result");
    expect(result).toHaveTextContent("product_withheld");
    expect(result).toHaveTextContent("hosted_sandboxes");
    expect(result).not.toHaveTextContent(/did not say why/i);
    const after = screen.getByTestId("sandboxes-unavailable");
    expect(after).toHaveTextContent("product_withheld");
    const text = await copiedText(after, DEPLOYMENT_DETAILS);
    expect(text).toContain("product_withheld");
    expect(text).toContain("hosted_sandboxes");
  });

  it("names the cause for a Member, with the request flow", async () => {
    asMember();
    renderSandboxes(<SandboxSettingsPage />, {
      api: createWiredApi(async () => withheld()),
    });
    const panel = await screen.findByTestId("sandboxes-unavailable");
    expect(panel).toHaveTextContent("product_withheld");
    expect(panel).not.toHaveTextContent(/did not say why/i);
    expect(
      within(panel).queryByRole("button", { name: DEPLOYMENT_DETAILS }),
    ).toBeNull();
    const text = await copiedText(panel, WORKSPACE_REQUEST);
    expect(text).toContain("product_withheld");
    expect(text).toContain("hosted_sandboxes");
  });

  it("maps createRefusal.cause sandbox_machine_required on a 200 answer for an Owner", async () => {
    renderSandboxes(<SandboxSettingsPage />, {
      api: createWiredApi(async () =>
        jsonResponse(200, {
          schemaVersion: SCHEMA,
          canEdit: false,
          caps: {
            ...CAPS_V2,
            sizes: [],
            templates: [],
            settings: { canEdit: false },
            createRefusal: {
              field: "deployment",
              code: "sandboxes_unavailable",
              cause: "sandbox_machine_required",
              reason: "Sandboxes need a sandbox machine here.",
            },
          },
        }),
      ),
    });
    const panel = await screen.findByTestId("sandboxes-unavailable");
    expect(panel).toHaveTextContent(/dedicated sandbox machine only/i);
    expect(
      within(panel).queryByRole("button", { name: WORKSPACE_REQUEST }),
    ).toBeNull();
    const text = await copiedText(panel, DEPLOYMENT_DETAILS);
    expect(text).toMatch(/dedicated sandbox machine only/i);
  });
});
