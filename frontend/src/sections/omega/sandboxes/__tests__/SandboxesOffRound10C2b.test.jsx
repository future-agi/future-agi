import React from "react";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { paths } from "src/routes/paths";
import { createOmegaClient } from "src/sections/omega/shared";

import { createSandboxesApi } from "../api/sandboxesApi";

import { CAPS_V2, renderSandboxes } from "./helpers";
import { session } from "./session-mock";

const reader = {
  authenticated: true,
  user: { id: "user-a", organization_role: "Owner" },
  role: null,
};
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
  useDeploymentMode: () => ({ isSuccess: true, mode: "oss" }),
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

const REASON = "Sandboxes are paused during an upgrade.";
const AT = "2026-11-27T14:32:05.000Z";
const WORKSPACE_COPY = "Copy request for your workspace admin";
const DETAILS_COPY = "Copy details for your deployment admin";
const DEPLOYMENT_COPY = "Copy request for your deployment admin";
const SERVICE_FINDING =
  "We don't know what's preventing Sandboxes from opening.";
const DISCLOSURE = "Show what will be copied";
const INITIAL_TIME = "27 Nov 2026, 14:32:05 UTC";
const HOST = "No sandbox host is connected.";
const SELF_HOST_DOCS = "https://docs.futureagi.com/docs/self-hosting";

function requestText(cause, request, facts = []) {
  return [
    "Workspace: Acme Labs",
    cause,
    ...facts,
    request,
    `Checked at: ${INITIAL_TIME}`,
  ].join("\n");
}

function expectRequestPreview(preview, text) {
  const body = preview.querySelector("pre");
  expect(body).toBeVisible();
  expect(body.textContent).toBe(text);
}

function offList({ canEdit = true, reason = null } = {}) {
  return {
    schemaVersion: "omega-workspace-sandboxes/v1",
    sandboxes: [],
    caps: {
      ...CAPS_V2,
      settings: { canEdit },
      createRefusal: {
        field: "deployment",
        code: "sandboxes_unavailable",
        reason,
      },
    },
  };
}

const serviceAnswer = () => ({
  status: 503,
  body: {
    error: { code: "sandboxes_unavailable", message: "Service unavailable." },
  },
});

async function offPage(read, cause, { version } = {}) {
  const { omegaJson } = createOmegaClient({
    basePath: "/omega/api",
    mintAssertion: async () => ({
      token: "test.assertion",
      expiresAt: Date.now() + 45_000,
    }),
    fetchImpl: vi.fn(async (url) => {
      expect(url).toBe("/omega/api/workspace/sandboxes");
      const reply = read();
      return new Response(JSON.stringify(reply.body ?? reply), {
        status: reply.status ?? 200,
        headers: { "content-type": "application/json" },
      });
    }),
  });
  const api = createSandboxesApi({
    // Version is optional already-observed metadata; the shared client does not fetch it.
    omegaJson: async (...args) => {
      try {
        return await omegaJson(...args);
      } catch (error) {
        if (version) error.version = version;
        throw error;
      }
    },
  });
  renderSandboxes(<SandboxesListPage />, { api });
  const panel = await screen.findByTestId("sandboxes-recovery");
  expect(panel).toHaveAttribute("data-cause", cause);
  expect(screen.queryByTestId("sandboxes-unavailable")).not.toBeInTheDocument();
  return within(panel);
}

function reviewPreview(off) {
  const toggle = off.getByRole("button", { name: DISCLOSURE });
  expect(toggle).toBe(off.getByTestId("recovery-preview-toggle"));
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  fireEvent.click(toggle);
  expect(toggle).toHaveAttribute("aria-expanded", "true");
  const preview = off.getByTestId("recovery-preview");
  expect(preview).toBeVisible();
  return preview;
}

function expectNoAction(off, name, id) {
  for (const role of ["link", "button"])
    expect(off.queryByRole(role, { name })).not.toBeInTheDocument();
  expect(off.queryByTestId(`recovery-action-${id}`)).not.toBeInTheDocument();
}

beforeEach(() => {
  vi.setSystemTime(new Date(AT));
  Object.assign(session, { state: "ready", code: null, message: null });
  reader.user = { id: "user-a", organization_role: "Owner" };
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText: vi.fn().mockResolvedValue(undefined) },
  });
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
  delete navigator.clipboard;
});

describe("R10 off-state pages", () => {
  it("offers Updates as a secondary action for an unexplained 503 and shares the observed diagnostics", async () => {
    const off = await offPage(serviceAnswer, "SERVICE");
    const updates = off.getByRole("button", { name: "Open Updates" });
    expect(updates).toBe(off.getByTestId("recovery-action-open-updates"));
    expect(updates).not.toHaveClass("MuiButton-contained");
    expect(
      off.getByText(
        "See whether a newer version is available. An update isn't a confirmed fix.",
      ),
    ).toBeVisible();
    // A generic self-hosting link (formerly Learn more) is not a fix for a 503.
    expectNoAction(off, /learn more|open setup guide/i, "open-setup-guide");
    const status = off.getByTestId("recovery-visible-status");
    expect(status).toHaveTextContent(/^Status: 503 — unavailable$/);
    expect(status).toBeVisible();
    const copy = off.getByRole("button", { name: DETAILS_COPY });
    expect(copy).toHaveClass("MuiButton-contained");
    const diagnostic = reviewPreview(off);
    expect(
      within(diagnostic).getByText("For: your deployment admin"),
    ).toBeVisible();
    const expected = [
      "Workspace: Acme Labs",
      "What was checked: Sandboxes availability",
      `Finding: ${SERVICE_FINDING}`,
      "Status: 503 — unavailable",
      "Version: Not reported by the server",
      "Possible explanation: This deployment may be running an older version. This check did not confirm that.",
      `Checked at: ${INITIAL_TIME}`,
      "Requested change: Please check Sandboxes and restore access.",
    ];
    expect(
      Array.from(diagnostic.querySelectorAll("dl > dt"), (term) => {
        const value = term.nextElementSibling;
        expect(value.tagName).toBe("DD");
        return `${term.textContent}: ${value.textContent}`;
      }),
    ).toEqual(expected.filter((line) => line !== status.textContent));
    expect(diagnostic).not.toHaveTextContent(/\b(?:Status|503)\b/);
    fireEvent.click(copy);
    await waitFor(() =>
      expect(navigator.clipboard.writeText).toHaveBeenCalledWith(
        expected.join("\n"),
      ),
    );
    expect(
      await screen.findByText(
        "Request copied. Paste it to your deployment admin.",
      ),
    ).toBeVisible();
    const open = vi.spyOn(window, "open").mockImplementation(() => null);
    fireEvent.click(updates);
    expect(open).not.toHaveBeenCalled();
    expect(screen.getByTestId("location").textContent).toBe(
      paths.dashboard.settings.updates,
    );
  });

  it("reports a known server version instead of guessing a required one", async () => {
    const off = await offPage(serviceAnswer, "SERVICE", { version: "1.2.3" });
    const diagnostic = reviewPreview(off);
    expect(
      within(diagnostic).getByText("Version").nextElementSibling.textContent,
    ).toBe("1.2.3");
  });

  it("keeps the 503 handoff for a member with their workspace admin", async () => {
    reader.user = { organization_role: "Member" };
    const off = await offPage(serviceAnswer, "SERVICE");
    expectNoAction(off, /updates/i, "open-updates");
    const preview = reviewPreview(off);
    expect(off.queryByRole("table", { name: "Sandbox diagnostic" })).toBeNull();
    expect(preview.querySelector("dl")).not.toBeInTheDocument();
    expect(
      within(preview).getByText("For: your workspace admin"),
    ).toBeVisible();
    expectRequestPreview(
      preview,
      requestText(
        SERVICE_FINDING,
        "Please pass this to the deployment admin and ask them to check Sandboxes and restore access.",
        ["Status: 503"],
      ),
    );
    expect(off.getByRole("button", { name: WORKSPACE_COPY })).toBeVisible();
  });

  it.each([
    [
      "host setup",
      () => offList(),
      "HOST",
      "Still off",
      "Check again after your deployment admin connects a host.",
    ],
    [
      "a named reason",
      () => offList({ reason: REASON }),
      "REASON",
      "Still unavailable",
      "Try again after the upgrade finishes.",
    ],
    [
      "the service",
      serviceAnswer,
      "SERVICE",
      "Still unavailable",
      "Share the details with your deployment admin.",
    ],
  ])(
    "announces the next step after rechecking %s and replaces its absolute time",
    async (_label, read, cause, finding, next) => {
      const off = await offPage(read, cause);
      const check = off.getByRole("button", { name: "Check again" });
      const result = off.getByRole("status", {
        name: "Sandboxes availability check",
      });
      expect(result).toBe(off.getByTestId("recovery-check-result"));
      expect(result).toHaveAttribute("data-outcome", "");
      expect(result).toHaveAttribute("aria-live", "polite");
      const readAt = async (time) => {
        vi.setSystemTime(new Date(`2026-11-27T${time}.000Z`));
        await act(async () => fireEvent.click(check));
        await waitFor(() => {
          expect(result).toHaveAttribute("data-outcome", "same");
          expect(
            Array.from(
              result.querySelectorAll("p"),
              (line) => line.textContent,
            ),
          ).toEqual([`${finding} — checked 27 Nov 2026, ${time} UTC`, next]);
        });
        expect(
          screen.queryByTestId("sandboxes-unavailable"),
        ).not.toBeInTheDocument();
      };
      await readAt("14:32:15");
      expect(result.querySelector("svg")).toBeInTheDocument();
      await readAt("14:32:45");
      expect(result).not.toHaveTextContent("14:32:15");
    },
  );

  it("lets a workspace admin preview the upgrade request for the person who can act", async () => {
    const off = await offPage(() => offList({ reason: REASON }), "REASON");
    expect(
      off.getByText(
        "Ask your deployment admin (the person who runs Future AGI for your organization) to confirm when the upgrade is complete.",
      ),
    ).toBeVisible();
    const preview = reviewPreview(off);
    expect(
      within(preview).getByText("For: your deployment admin"),
    ).toBeVisible();
    const text = requestText(
      REASON,
      "Please confirm when the upgrade is complete.",
    );
    expectRequestPreview(preview, text);
    fireEvent.click(off.getByRole("button", { name: DEPLOYMENT_COPY }));
    await waitFor(() =>
      expect(navigator.clipboard.writeText).toHaveBeenCalledWith(text),
    );
  });

  it.each([null, REASON])(
    "lets a member preview and copy a request without repeating the heading (%s)",
    async (reason) => {
      reader.user.organization_role = "Member";
      try {
        const off = await offPage(
          () => offList({ canEdit: false, reason }),
          reason ? "REASON" : "HOST",
        );
        expect(off.getByRole("heading", { level: 2 })).not.toHaveTextContent(
          /set up/i,
        );
        const preview = reviewPreview(off);
        expect(
          within(preview).getByText("For: your workspace admin"),
        ).toBeVisible();
        const change = reason
          ? "confirm when the upgrade is complete"
          : "connect a sandbox host to this deployment";
        const cause = reason ?? HOST;
        const text = requestText(
          cause,
          `Please pass this to the deployment admin and ask them to ${change}.`,
        );
        expectRequestPreview(preview, text);
        if (reason) expect(text).toContain(reason);
        else {
          expect(off.getByText(HOST)).toBeVisible();
          expect(
            off.getByText(
              `Send the copied request to your workspace admin (an Owner or Admin of Acme Labs) so they can ask the person who runs Future AGI for your organization to ${change}.`,
            ),
          ).toBeVisible();
        }
        const copy = off.getByRole("button", { name: WORKSPACE_COPY });
        fireEvent.click(copy);
        await waitFor(() =>
          expect(navigator.clipboard.writeText).toHaveBeenCalledWith(text),
        );
        expect(await off.findByRole("button", { name: "Copied" })).toBe(copy);
        expect(off.getByTestId("recovery-copy-status")).toHaveTextContent(
          /^Request copied\. Paste it to your workspace admin\.$/,
        );
      } finally {
        reader.user.organization_role = "Owner";
      }
    },
  );

  it("names the deployment admin, explains the host and offers a setup handoff", async () => {
    const off = await offPage(() => offList(), "HOST");
    expect(
      off.getByText(
        "If you run this deployment, open the setup guide to connect a host. If someone else runs it, copy the request for them.",
      ),
    ).toBeVisible();
    expect(
      off.getByText(
        "A sandbox host is a machine that gives agents an isolated place to run code.",
      ),
    ).toBeVisible();
    const setup = off.getByRole("button", { name: "Open setup guide" });
    expect(setup).toBe(off.getByTestId("recovery-action-open-setup-guide"));
    expect(setup).not.toHaveClass("MuiButton-contained");
    const preview = reviewPreview(off);
    expect(
      within(preview).getByText("For: your deployment admin"),
    ).toBeVisible();
    const text = requestText(
      HOST,
      "Please connect a sandbox host to this deployment.",
    );
    expectRequestPreview(preview, text);
    const handoff = off.getByRole("button", { name: DEPLOYMENT_COPY });
    expect(handoff).toHaveClass("MuiButton-contained");
    fireEvent.click(handoff);
    await waitFor(() =>
      expect(navigator.clipboard.writeText).toHaveBeenCalledWith(text),
    );
  });

  it("prompts the admin to return and check again after opening the setup guide", async () => {
    const off = await offPage(() => offList(), "HOST");
    const hint =
      "The setup guide opened in a new tab. Come back and select Check again after a host is connected.";
    const timing = off.getByTestId("recovery-timing");
    expect(off.queryByText(hint)).not.toBeInTheDocument();
    const open = vi.spyOn(window, "open").mockImplementation(() => null);
    fireEvent.click(off.getByRole("button", { name: "Open setup guide" }));
    expect(open).toHaveBeenCalledExactlyOnceWith(
      SELF_HOST_DOCS,
      "_blank",
      "noopener,noreferrer",
    );
    expect(off.getByText(hint)).toBe(timing);
    expect(timing).toBeVisible();
  });
});
