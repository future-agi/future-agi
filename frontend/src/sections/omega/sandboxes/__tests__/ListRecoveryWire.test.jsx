import React from "react";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createOmegaClient } from "src/sections/omega/shared";

import { createSandboxesApi } from "../api/sandboxesApi";
import { fakeApi, renderSandboxes } from "./helpers";
import { session } from "./session-mock";

// The list page over the REAL Omega client and sandboxes wire adapter, with
// only fetch scripted. Each scripted cause must reach the redesigned recovery
// screen built from resolveRecovery's model, for admin and member, and never
// the legacy off screen (data-testid "sandboxes-unavailable").

const viewer = { role: "admin" };
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "ws-a",
    currentWorkspaceDisplayName: "Acme Labs",
    currentWorkspaceName: "acme-labs",
    currentWorkspaceRole: viewer.role === "admin" ? "Admin" : "Member",
  }),
}));
vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useSafeAuthContext: () => ({
    authenticated: false,
    user: { id: "user-a" },
    role: viewer.role === "admin" ? "Admin" : "Member",
  }),
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const { default: SandboxesListPage } = await import("../SandboxesListPage");

const OFF = "sandboxes_unavailable";
const SCHEMA = "omega-workspace-sandboxes/v1";
const LEGACY = "sandboxes-unavailable";
const RECOVERY = "sandboxes-recovery";

const json = (status, body) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });

const offList = (canEdit, reason) => ({
  schemaVersion: SCHEMA,
  sandboxes: [],
  caps: {
    sizes: [],
    templates: [],
    settings: { canEdit },
    createRefusal: {
      field: "deployment",
      code: OFF,
      ...(reason === undefined ? {} : { reason }),
    },
  },
});

/**
 * The five scripted causes: how the deployment answers the list read, and the
 * redesigned screen (resolver cause, title, first body sentence, inline New
 * sandbox reason) that must render for it.
 */
const CAUSES = [
  {
    name: "off by admin (Sandboxes not enabled on this deployment)",
    answer: (canEdit) =>
      json(
        200,
        offList(canEdit, "Sandboxes are not enabled on this deployment."),
      ),
    cause: "HOST",
    title: "Sandboxes are off on this deployment",
    sentence: "No sandbox host is connected.",
    createReason: "Can't create sandboxes: no sandbox host is connected.",
  },
  {
    name: "off by deployment (file storage and account services missing)",
    answer: () =>
      json(409, {
        code: OFF,
        reason:
          "Sandboxes need file storage and account services, and neither is connected.",
      }),
    cause: "REASON",
    title: "Sandboxes are unavailable on this deployment",
    sentence:
      "Sandboxes need file storage and account services, and neither is connected.",
    createReason:
      "Can't create sandboxes: file storage and account services aren't connected.",
  },
  {
    name: "not available on this install (no sandbox host, no reason)",
    answer: (canEdit) => json(200, offList(canEdit)),
    cause: "HOST",
    title: "Sandboxes are off on this deployment",
    sentence: "No sandbox host is connected.",
    createReason: "Can't create sandboxes: no sandbox host is connected.",
  },
  {
    name: "recovering (upgrade in progress)",
    answer: (canEdit) =>
      json(200, offList(canEdit, "Sandboxes are paused during an upgrade.")),
    cause: "REASON",
    title: "Sandboxes are unavailable on this deployment",
    sentence: "Sandboxes are paused during an upgrade.",
    createReason: "Can't create sandboxes: an upgrade is in progress.",
  },
  {
    name: "unknown (answered 503 with no reason)",
    answer: () => json(503, { code: OFF }),
    cause: "SERVICE",
    title: "Sandboxes are unavailable",
    sentence: "We don't know what's preventing Sandboxes from opening.",
    createReason: "Can't create sandboxes: Sandboxes are unavailable.",
  },
];

function realListApi(answer) {
  const fetchImpl = vi.fn(async () => answer());
  const client = createOmegaClient({
    basePath: "/omega/api",
    fetchImpl,
    mintAssertion: async () => ({
      token: "omega_delegate_example.a.b",
      expiresAt: Date.now() + 45_000,
    }),
    sleep: vi.fn(async () => {}),
  });
  const real = createSandboxesApi({
    omegaJson: client.omegaJson,
    omegaFetch: client.omegaFetch,
  });
  return { api: fakeApi({ list: real.list }), fetchImpl };
}

async function renderCause(cause, role) {
  viewer.role = role;
  const canEdit = role === "admin";
  const { api, fetchImpl } = realListApi(() => cause.answer(canEdit));
  renderSandboxes(<SandboxesListPage />, { api });
  const panel = await screen.findByTestId(RECOVERY);
  return { panel, fetchImpl };
}

let writeText;
beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
  writeText = vi.fn(async () => undefined);
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText },
    configurable: true,
  });
});
afterEach(() => vi.restoreAllMocks());

describe.each(CAUSES)("Sandboxes list, cause: $name", (cause) => {
  it.each(["admin", "member"])(
    "renders the redesigned screen from the resolver for a %s, never the legacy off screen",
    async (role) => {
      const { panel } = await renderCause(cause, role);
      expect(panel).toHaveAttribute("data-cause", cause.cause);
      expect(
        within(panel).getByRole("heading", { level: 2, name: cause.title }),
      ).toBeInTheDocument();
      expect(panel).toHaveTextContent(cause.sentence);
      expect(screen.queryByTestId(LEGACY)).toBeNull();
      // Exactly one filled recovery action, then the outlined Check again.
      const actions = within(panel).getByTestId("recovery-actions");
      const buttons = within(actions).getAllByRole("button");
      expect(
        buttons.filter((button) =>
          button.className.includes("MuiButton-contained"),
        ),
      ).toHaveLength(1);
      expect(buttons.at(-1)).toHaveTextContent("Check again");
      // New sandbox stays visible but disabled, with the resolver's reason.
      const create = screen.getByTestId("new-sandbox");
      expect(create).toBeDisabled();
      expect(screen.getByText(cause.createReason)).toBeInTheDocument();
    },
  );

  it("the admin's request goes to the deployment admin; the member's to the workspace admin", async () => {
    const admin = await renderCause(cause, "admin");
    const adminCopy = within(admin.panel).getByTestId(
      cause.cause === "SERVICE"
        ? "recovery-action-copy-details"
        : "recovery-action-copy-request",
    );
    expect(adminCopy).toHaveTextContent("your deployment admin");
    fireEvent.click(adminCopy);
    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
    expect(writeText.mock.calls[0][0]).toContain("Workspace: Acme Labs");
    expect(writeText.mock.calls[0][0]).toContain(
      cause.cause === "SERVICE" ? `Finding: ${cause.sentence}` : cause.sentence,
    );
    expect(
      await within(admin.panel).findByText(
        "Request copied. Paste it to your deployment admin.",
      ),
    ).toBeInTheDocument();
  });

  it("a member copies a forwarding request for the workspace admin", async () => {
    const { panel } = await renderCause(cause, "member");
    const copy = within(panel).getByTestId("recovery-action-copy-request");
    expect(copy).toHaveTextContent("Copy request for your workspace admin");
    fireEvent.click(copy);
    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
    expect(writeText.mock.calls[0][0]).toContain(
      "Please pass this to the deployment admin",
    );
    expect(panel).not.toHaveTextContent("Open setup guide");
    expect(panel).not.toHaveTextContent("Open Updates");
  });
});

describe("Sandboxes list recovery details", () => {
  it("an admin on no sandbox host gets the setup guide as a secondary and the operator line", async () => {
    const { panel } = await renderCause(CAUSES[2], "admin");
    expect(
      within(panel).getByTestId("recovery-action-open-setup-guide"),
    ).toHaveTextContent("Open setup guide");
    expect(panel).toHaveTextContent(
      "If you run this deployment, open the setup guide to connect a host.",
    );
    expect(panel).toHaveTextContent(
      "Check again after your deployment admin connects a host.",
    );
  });

  it("an admin on an unknown 503 sees the status row before the actions", async () => {
    const { panel } = await renderCause(CAUSES[4], "admin");
    expect(
      within(panel).getByTestId("recovery-visible-status"),
    ).toHaveTextContent("Status: 503 — unavailable");
  });

  it("Check again reads the list again and reports the same cause in the result slot", async () => {
    const { panel, fetchImpl } = await renderCause(CAUSES[3], "admin");
    const before = fetchImpl.mock.calls.length;
    fireEvent.click(within(panel).getByTestId("recovery-action-check-again"));
    await waitFor(() =>
      expect(
        within(screen.getByTestId(RECOVERY)).getByTestId(
          "recovery-check-result",
        ),
      ).toHaveTextContent(/Still unavailable — checked/),
    );
    expect(fetchImpl.mock.calls.length).toBeGreaterThan(before);
    expect(screen.getByTestId("recovery-check-result")).toHaveTextContent(
      "Try again after the upgrade finishes.",
    );
    expect(screen.queryByTestId(LEGACY)).toBeNull();
  });

  it("a confirmed healthy list after Check again leaves the recovery screen for the list", async () => {
    let off = true;
    viewer.role = "admin";
    const { api } = realListApi(() =>
      off
        ? json(200, offList(true))
        : json(200, {
            schemaVersion: SCHEMA,
            sandboxes: [],
            caps: {
              sizes: [],
              templates: [],
              settings: { canEdit: true },
              createRefusal: null,
            },
          }),
    );
    renderSandboxes(<SandboxesListPage />, { api });
    const panel = await screen.findByTestId(RECOVERY);
    off = false;
    fireEvent.click(within(panel).getByTestId("recovery-action-check-again"));
    await waitFor(() => expect(screen.queryByTestId(RECOVERY)).toBeNull());
    expect(screen.queryByTestId(LEGACY)).toBeNull();
  });
});

describe("Sandboxes list recovery, review follow-ups", () => {
  it("uses the server's explicit edit permission over the viewer's role", async () => {
    // An admin by role whose list answer says canEdit false gets the
    // member handoff, not the deployment-admin request or the setup guide.
    viewer.role = "admin";
    const { api } = realListApi(() => json(200, offList(false)));
    renderSandboxes(<SandboxesListPage />, { api });
    const panel = await screen.findByTestId(RECOVERY);
    expect(
      within(panel).getByTestId("recovery-action-copy-request"),
    ).toHaveTextContent("Copy request for your workspace admin");
    expect(panel).not.toHaveTextContent("Open setup guide");
    expect(panel).not.toHaveTextContent(
      "A sandbox host is a machine that gives agents an isolated place to run code.",
    );
  });

  it("keeps the confirmed cause when a later read answers 200 with an unreadable body", async () => {
    viewer.role = "admin";
    let body = offList(true);
    const { api } = realListApi(() => json(200, body));
    renderSandboxes(<SandboxesListPage />, { api });
    const panel = await screen.findByTestId(RECOVERY);
    body = {};
    fireEvent.click(within(panel).getByTestId("recovery-action-check-again"));
    await waitFor(() =>
      expect(screen.getByTestId("recovery-check-result")).toHaveAttribute(
        "data-outcome",
        "failed",
      ),
    );
    expect(screen.getByTestId(RECOVERY)).toHaveAttribute("data-cause", "HOST");
    expect(screen.queryByTestId("sandboxes-empty")).toBeNull();
  });

  it("labels the result slot and keeps its timestamp on one line", async () => {
    const { panel } = await renderCause(CAUSES[3], "admin");
    fireEvent.click(within(panel).getByTestId("recovery-action-check-again"));
    const slot = await screen.findByRole("status", {
      name: "Sandboxes availability check",
    });
    await waitFor(() => expect(slot).toHaveTextContent(/Still unavailable/));
    const stamp = within(slot).getByText(/\d{4}, \d{2}:\d{2}:\d{2} UTC/);
    expect(stamp).toHaveStyle({ whiteSpace: "nowrap" });
  });
});
