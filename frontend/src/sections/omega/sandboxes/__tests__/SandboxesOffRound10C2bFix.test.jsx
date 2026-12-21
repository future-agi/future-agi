import React from "react";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createOmegaClient } from "src/sections/omega/shared";

import { createSandboxesApi } from "../api/sandboxesApi";

import { CAPS_V2, renderSandboxes } from "./helpers";
import { session } from "./session-mock";

const reader = { authenticated: true, user: null, role: "Admin" };
const deployment = { isSuccess: true, mode: "oss" };
vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => reader,
  useSafeAuthContext: () => reader,
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ isReady: true, currentOrganizationId: "org-a" }),
}));
vi.mock("src/hooks/useDeploymentMode", async (importOriginal) => ({
  ...(await importOriginal()),
  useDeploymentMode: () => deployment,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceDisplayName: "Acme Labs" }),
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const { default: SandboxesListPage } = await import("../SandboxesListPage");

const noHost = {
  schemaVersion: "omega-workspace-sandboxes/v1",
  sandboxes: [],
  caps: {
    ...CAPS_V2,
    settings: { canEdit: true },
    createRefusal: { field: "deployment", code: "sandboxes_unavailable" },
  },
};
const service503 = () => ({
  status: 503,
  body: {
    error: { code: "sandboxes_unavailable", message: "Service unavailable." },
  },
});

async function openOffPage(list, cause) {
  const { omegaJson } = createOmegaClient({
    basePath: "/omega/api",
    mintAssertion: async () => ({
      token: "test.assertion",
      expiresAt: Date.now() + 45_000,
    }),
    fetchImpl: vi.fn(async (url) => {
      expect(url).toBe("/omega/api/workspace/sandboxes");
      const reply = await list();
      return new Response(JSON.stringify(reply.body ?? reply), {
        status: reply.status ?? 200,
        headers: { "content-type": "application/json" },
      });
    }),
  });
  const api = createSandboxesApi({ omegaJson });
  renderSandboxes(<SandboxesListPage />, { api });
  const panel = await screen.findByTestId("sandboxes-recovery");
  expect(panel).toHaveAttribute("data-cause", cause);
  expect(screen.queryByTestId("sandboxes-unavailable")).not.toBeInTheDocument();
  return { panel, off: within(panel) };
}

function reveal(off) {
  fireEvent.click(
    off.getByRole("button", { name: "Show what will be copied" }),
  );
  const preview = off.getByTestId("recovery-preview");
  expect(preview).toBeVisible();
  return preview;
}

async function recheck(off, at, outcome = "same") {
  vi.setSystemTime(new Date(`2026-11-27T${at}Z`));
  await act(async () =>
    fireEvent.click(off.getByRole("button", { name: "Check again" })),
  );
  const result = off.getByTestId("recovery-check-result");
  await waitFor(() => {
    expect(result).toHaveAttribute("data-outcome", outcome);
    expect(result).toHaveTextContent(
      `— checked 27 Nov 2026, ${at.slice(0, 8)} UTC`,
    );
  });
  expect(screen.queryByTestId("sandboxes-unavailable")).not.toBeInTheDocument();
  return result;
}

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
  reader.user = { id: "user-a", organization_role: "Owner", org_level: 15 };
  deployment.mode = "oss";
  vi.setSystemTime(new Date("2026-11-27T14:32:05.000Z"));
});

afterEach(() => vi.useRealTimers());

describe("R10 off-state rechecks and handoffs", () => {
  it.each([
    [
      "a workspace-only admin",
      { organization_role: "Member", org_level: 1 },
      "oss",
    ],
    ["an organization owner outside OSS", {}, "ee"],
  ])(
    "offers a deployment admin handoff instead of inaccessible Updates for %s",
    async (_label, user, mode) => {
      Object.assign(reader.user, user);
      deployment.mode = mode;
      const { off } = await openOffPage(service503, "SERVICE");
      for (const role of ["link", "button"])
        expect(
          off.queryByRole(role, { name: /Updates/i }),
        ).not.toBeInTheDocument();
      expect(
        off.queryByTestId("recovery-action-open-updates"),
      ).not.toBeInTheDocument();
      const diagnostic = reveal(off);
      expect(
        within(diagnostic).getByText("For: your deployment admin"),
      ).toBeVisible();
      expect(
        within(diagnostic).getByText("What was checked").nextElementSibling,
      ).toHaveTextContent(/^Sandboxes availability$/);
      expect(
        off.getByRole("button", {
          name: "Copy details for your deployment admin",
        }),
      ).toHaveClass("MuiButton-contained");
      const result = await recheck(off, "14:32:15.000");
      expect(
        within(result).getByText(
          "Share the details with your deployment admin.",
        ),
      ).toBeVisible();
      expect(result).not.toHaveTextContent(/open Updates/i);
    },
  );

  it("reports a new 503 rather than using an earlier no-host answer", async () => {
    const list = vi
      .fn()
      .mockResolvedValueOnce(noHost)
      .mockImplementation(service503);
    const { panel, off } = await openOffPage(list, "HOST");
    expect(off.getByText("No sandbox host is connected.")).toBeVisible();
    const result = await recheck(off, "14:32:15.100", "changed");
    expect(panel).toHaveAttribute("data-cause", "SERVICE");
    expect(
      off.getByText("We don't know what's preventing Sandboxes from opening."),
    ).toBeVisible();
    expect(result.querySelector("p").textContent).toBe(
      "Availability changed — checked 27 Nov 2026, 14:32:15 UTC",
    );
    expect(
      within(result).getByText("Share the details with your deployment admin."),
    ).toBeVisible();
    expect(result).not.toHaveTextContent(/no sandbox host/i);
    const status = off.getByTestId("recovery-visible-status");
    expect(status).toHaveTextContent(/^Status: 503 — unavailable$/);
    expect(status).toBeVisible();
    const diagnostic = reveal(off);
    expect(
      within(diagnostic).getByText("Checked at").nextElementSibling.textContent,
    ).toBe("27 Nov 2026, 14:32:15 UTC");
    expect(diagnostic).not.toHaveTextContent(/Server message/);
  });

  it("explains the upgrade without repeating the member heading", async () => {
    const prevUser = reader.user;
    reader.role = "Member";
    reader.user = { id: "user-a", organization_role: "Member", org_level: 1 };
    try {
      const reason =
        "Sandboxes are turned off on this deployment during an upgrade.";
      const { off } = await openOffPage(
        async () => ({
          ...noHost,
          caps: {
            ...noHost.caps,
            settings: { canEdit: false },
            createRefusal: { ...noHost.caps.createRefusal, reason },
          },
        }),
        "REASON",
      );
      expect(
        off.getByRole("heading", {
          level: 2,
          name: "Sandboxes are unavailable on this deployment",
        }),
      ).toBeVisible();
      expect(
        off.getByText("Sandboxes are paused during an upgrade."),
      ).toBeVisible();
      const preview = reveal(off);
      expect(
        within(preview).getByText("For: your workspace admin"),
      ).toBeVisible();
      const draft = [
        "Workspace: Acme Labs",
        "Sandboxes are paused during an upgrade.",
        "Please pass this to the deployment admin and ask them to confirm when the upgrade is complete.",
        "Checked at: 27 Nov 2026, 14:32:05 UTC",
      ].join("\n");
      const request = preview.querySelector("pre");
      expect(request).toBeVisible();
      expect(request.textContent).toBe(draft);
    } finally {
      reader.role = "Admin";
      reader.user = prevUser;
    }
  });

  it("distinguishes two rechecks completed in different seconds", async () => {
    const { off } = await openOffPage(service503, "SERVICE");
    const first = (await recheck(off, "14:32:15.100")).textContent;
    const second = (await recheck(off, "14:32:16.700")).textContent;
    expect(first).not.toBe(second);
    expect(first).toContain("14:32:15 UTC");
    expect(second).toContain("14:32:16 UTC");
  });
});
