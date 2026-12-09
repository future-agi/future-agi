import React from "react";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { SnackbarProvider } from "notistack";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createOmegaClient } from "src/sections/omega/shared/omegaClient";

import { createSandboxesApi } from "../api/sandboxesApi";
import { CAPS_V2, renderSandboxes } from "./helpers";
import { session } from "./session-mock";

// An org Owner by default; a test switches to a member.
const reader = { user: { organization_role: "Owner" }, role: null };
vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => reader,
  useSafeAuthContext: () => reader,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "ws-a",
    currentWorkspaceDisplayName: "Acme Labs",
    currentWorkspaceName: "acme-labs",
  }),
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const { default: SandboxesListPage } = await import("../SandboxesListPage");
const { default: SandboxesOffState } = await import(
  "../components/SandboxesOffState"
);

const SCHEMA = "omega-workspace-sandboxes/v1";
const UPGRADE_REASON =
  "Sandboxes are turned off on this deployment during an upgrade.";
const CANONICAL_UPGRADE = "Sandboxes are paused during an upgrade.";
const PLAN_REASON = "Your plan includes no sandboxes.";
const ADMIN_NEXT =
  "Ask your deployment admin (the person who runs Future AGI for your organization) to confirm when the upgrade is complete.";
const PLAN_NEXT =
  "Ask your deployment admin (the person who runs Future AGI for your organization) to switch to a plan that includes Sandboxes.";
const ADMIN_NEXT_NO_CHECK =
  "Give the details to your deployment admin (the person who runs Future AGI for your organization, often your IT or platform team). If that's you, review the reason above.";
const MEMBER_NEXT =
  "Send the copied request to your workspace admin (an Owner or Admin of Acme Labs) so they can ask the person who runs Future AGI for your organization to confirm when the upgrade is complete.";
const COPY_FOR_DEPLOYMENT_ADMIN = "Copy request for your deployment admin";

/** The list's answer when sandboxes are off: with a reason, or none (no host). */
const offList = (canEdit, reason = null) => ({
  schemaVersion: SCHEMA,
  sandboxes: [],
  caps: {
    ...CAPS_V2,
    sizes: [],
    templates: [],
    settings: { canEdit },
    createRefusal: {
      field: "deployment",
      code: "sandboxes_unavailable",
      ...(reason && { reason }),
    },
  },
});

async function offState(canEdit, reason) {
  const view = renderSandboxes(<SandboxesListPage />, {
    api: createSandboxesApi(
      createOmegaClient({
        mintAssertion: async () => ({ token: "test" }),
        fetchImpl: async () =>
          new Response(JSON.stringify(offList(canEdit, reason)), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
      }),
    ),
  });
  const state = await screen.findByTestId("sandboxes-recovery");
  expect(state).toHaveAttribute("data-cause", reason ? "REASON" : "HOST");
  expect(screen.queryByTestId("sandboxes-unavailable")).not.toBeInTheDocument();
  return { ...view, state };
}

/** The icon tile's glyph, as drawn. */
const glyph = (state) => state.querySelector("svg")?.innerHTML ?? "";

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
  reader.user = { organization_role: "Owner" };
  reader.role = null;
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText: vi.fn(async () => undefined) },
    configurable: true,
  });
});
afterEach(() => {
  vi.clearAllMocks();
});

describe("R9 s1b: the deployment gave a reason (admin)", () => {
  it("R9-1: under the reason, one line says who can change it and what to do next", async () => {
    const { state } = await offState(true, UPGRADE_REASON);
    expect(
      within(state).getByText(CANONICAL_UPGRADE, { exact: true }),
    ).toBeVisible();
    expect(within(state).getByText(ADMIN_NEXT, { exact: true })).toBeVisible();
    // The reason comes first, then the next step.
    const text = state.textContent;
    expect(text.indexOf(CANONICAL_UPGRADE)).toBeLessThan(
      text.indexOf(ADMIN_NEXT),
    );
  });

  it("R9-1b: a plan limit gets its own next step", async () => {
    const { state } = await offState(true, PLAN_REASON);
    expect(state).toHaveTextContent(PLAN_REASON);
    expect(within(state).getByText(PLAN_NEXT, { exact: true })).toBeVisible();
  });

  it("R9-2: the primary says whom the request is for, and comes first; only Check again stays", async () => {
    const { state } = await offState(true, UPGRADE_REASON);
    const panel = within(state);
    const primary = panel.getByRole("button", {
      name: COPY_FOR_DEPLOYMENT_ADMIN,
    });
    expect(primary).toHaveClass("MuiButton-contained");
    const check = panel.getByRole("button", { name: "Check again" });
    const disclosure = panel.getByRole("button", {
      name: "Show what will be copied",
    });
    expect(panel.getAllByRole("button")).toEqual([primary, check, disclosure]);
    expect(panel.queryAllByRole("link")).toHaveLength(0);
    expect(panel.getAllByTestId(/^recovery-action-/)).toEqual([primary, check]);
    // Never the bare, ambiguous label.
    expect(
      panel.queryByRole("button", { name: "Copy details" }),
    ).not.toBeInTheDocument();
  });

  it("R9-2b: copying still sends the reason and the workspace, and the confirmation names who to send it to", async () => {
    const { state } = await offState(true, UPGRADE_REASON);
    fireEvent.click(
      within(state).getByRole("button", { name: COPY_FOR_DEPLOYMENT_ADMIN }),
    );
    await waitFor(() =>
      expect(navigator.clipboard.writeText).toHaveBeenCalled(),
    );
    const text = navigator.clipboard.writeText.mock.calls[0][0];
    expect(text.split("\n")).toContain(CANONICAL_UPGRADE);
    expect(text).toContain("Acme Labs");
    await waitFor(() =>
      expect(
        within(state).getByTestId("recovery-copy-status"),
      ).toHaveTextContent(
        /^Request copied\. Paste it to your deployment admin\.$/,
      ),
    );
  });

  it("R9-3: Check again is the only secondary in the copy action group", async () => {
    const { state } = await offState(true, UPGRADE_REASON);
    const group = within(within(state).getByTestId("recovery-actions"));
    const primary = group.getByRole("button", {
      name: COPY_FOR_DEPLOYMENT_ADMIN,
    });
    const check = group.getByRole("button", { name: "Check again" });
    expect(group.getAllByRole("button")).toEqual([primary, check]);
    expect(group.queryAllByRole("link")).toHaveLength(0);
    expect(group.getAllByTestId(/^recovery-action-/)).toEqual([primary, check]);
  });

  it("R9-4: the reason state draws its own icon, not the no-host box", async () => {
    const reasonView = await offState(true, UPGRADE_REASON);
    const reasonGlyph = glyph(reasonView.state);
    reasonView.unmount();
    const hostView = await offState(true, null);
    const hostGlyph = glyph(hostView.state);
    expect(reasonGlyph).not.toBe("");
    expect(hostGlyph).not.toBe("");
    expect(reasonGlyph).not.toBe(hostGlyph);
  });

  it("R9-5: with no Check again (a sandbox's own page), the next step doesn't ask to check again", () => {
    render(
      <SnackbarProvider>
        <SandboxesOffState
          title="Sandboxes are unavailable on this deployment"
          description={UPGRADE_REASON}
          canEdit
          hasReason
          details={UPGRADE_REASON}
        />
      </SnackbarProvider>,
    );
    const state = screen.getByRole("status");
    expect(state).toHaveTextContent(ADMIN_NEXT_NO_CHECK);
    expect(state.textContent).not.toMatch(/check again/i);
  });
});

describe("R9 s1bm: the deployment gave a reason (member)", () => {
  it("R9-6: the member is told who can look into it, and keeps Copy request and Check again", async () => {
    reader.user = { organization_role: "Member" };
    const { state } = await offState(false, UPGRADE_REASON);
    const panel = within(state);
    expect(panel.getByText(MEMBER_NEXT, { exact: true })).toBeVisible();
    const copy = panel.getByRole("button", {
      name: "Copy request for your workspace admin",
    });
    const check = panel.getByRole("button", { name: "Check again" });
    const disclosure = panel.getByRole("button", {
      name: "Show what will be copied",
    });
    expect(panel.getAllByRole("button")).toEqual([copy, check, disclosure]);
    expect(panel.queryAllByRole("link")).toHaveLength(0);
    expect(panel.getAllByTestId(/^recovery-action-/)).toEqual([copy, check]);
    expect(state).not.toHaveTextContent(ADMIN_NEXT);
  });
});

describe("R9 S1: one title grammar and one register", () => {
  it("R9-7: no host and a reason both say 'on this deployment', never 'here'", async () => {
    const host = await offState(true, null);
    const hostTitle = within(host.state).getByRole("heading", {
      level: 2,
    }).textContent;
    host.unmount();
    const reason = await offState(true, UPGRADE_REASON);
    const reasonTitle = within(reason.state).getByRole("heading", {
      level: 2,
    }).textContent;
    expect(hostTitle).toBe("Sandboxes are off on this deployment");
    expect(reasonTitle).toBe("Sandboxes are unavailable on this deployment");
    expect(hostTitle).not.toMatch(/\bhere\b/);
    expect(reasonTitle).not.toMatch(/\bhere\b/);
  });

  it("R9-8: the page's own words use contractions, never 'does not' or 'is not'", async () => {
    for (const [canEdit, reason] of [
      [true, null],
      [false, null],
      [true, UPGRADE_REASON],
      [false, UPGRADE_REASON],
    ]) {
      reader.user = { organization_role: canEdit ? "Owner" : "Member" };
      const view = await offState(canEdit, reason);
      const own = view.state.textContent.replace(reason ?? "", "");
      expect(own).not.toMatch(/\b(does|do|is|are|can) not\b/i);
      view.unmount();
    }
  });
});
