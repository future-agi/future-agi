import React from "react";
import {
  act,
  cleanup,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { CAPS_V2, fakeApi, renderSandboxes } from "./helpers";
import { c1 } from "./recoveryFixtures";
import { session } from "./session-mock";

let viewerRole;

vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useSafeAuthContext: () => ({ authenticated: false, role: viewerRole }),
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
const { default: SandboxSettingsPage } = await import(
  "../settings/SandboxSettingsPage"
);

const SCHEMA = "omega-workspace-sandboxes/v1";
const ADMIN_LINE = "No sandbox host is connected.";
const DEPLOYMENT_ADMIN_LINE =
  "Ask your deployment admin (the person who runs Future AGI for your organization) to connect a sandbox host to this deployment.";
const MEMBER_LINE =
  "Send the copied request to your workspace admin (an Owner or Admin of Acme Labs) so they can ask the person who runs Future AGI for your organization to connect a sandbox host to this deployment.";
const COPY_REQUEST = "Copy request for your workspace admin";
// R7: the off state's subtitle never names a host (the cause may be another).
const SUBTITLE =
  "Sizes, network and limits will appear here once sandboxes are set up.";

const offRefusal = (
  reason = "Sandboxes are not enabled on this deployment.",
) => ({
  field: "deployment",
  code: "sandboxes_unavailable",
  reason,
});

function offCaps(canEdit, createRefusal = offRefusal()) {
  return {
    ...CAPS_V2,
    sizes: [],
    templates: [],
    settings: { canEdit },
    createRefusal,
  };
}

const offList = (canEdit) => ({
  schemaVersion: SCHEMA,
  sandboxes: [],
  facts: c1.wire,
  caps: offCaps(canEdit),
});

const offSettings = (canEdit) => ({
  schemaVersion: SCHEMA,
  operator: {
    templates: [],
    defaultTemplate: null,
    images: [],
    sizes: [],
    defaultSize: null,
    allowNetwork: false,
    maxActivePerWorkspace: 10,
    idleTtlSeconds: 1800,
    customLimits: false,
  },
  canEdit,
  caps: offCaps(canEdit),
});

async function findHostRecovery() {
  const state = await screen.findByTestId("sandboxes-recovery");
  expect(state).toHaveAttribute("data-cause", "HOST");
  expect(screen.queryByTestId("sandboxes-unavailable")).toBeNull();
  return state;
}

async function renderList(canEdit, api) {
  viewerRole = canEdit ? "Admin" : "Member";
  const list = api || fakeApi({ list: vi.fn(async () => offList(canEdit)) });
  renderSandboxes(<SandboxesListPage />, { api: list });
  return findHostRecovery();
}

let writeText;
beforeEach(() => {
  viewerRole = undefined;
  Object.assign(session, { state: "ready", code: null, message: null });
  writeText = vi.fn(async () => undefined);
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText },
    configurable: true,
  });
});
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("Sandboxes off state, round 3", () => {
  it("R3-ADMIN-LINE: an admin reads who can connect a host", async () => {
    const state = await renderList(true);
    expect(within(state).getByText(ADMIN_LINE)).toBeVisible();
    expect(within(state).getByText(DEPLOYMENT_ADMIN_LINE)).toBeVisible();
    expect(state).not.toHaveTextContent("Whoever runs this deployment");
    expect(state).not.toHaveTextContent("Your admin can connect one");
  });

  it("R3-MEMBER-LINE: a member reads the line that names their admin", async () => {
    const state = await renderList(false);
    expect(within(state).getByText(MEMBER_LINE)).toBeVisible();
    expect(state).toHaveTextContent("your workspace admin");
    expect(state).not.toHaveTextContent("Whoever runs this deployment");
    expect(state).not.toHaveTextContent("Connect one to let agents");
  });

  it("R3-SETTINGS-SUBTITLE: Settings says what the page holds, naming no host, in this state only", async () => {
    const api = fakeApi({ settings: vi.fn(async () => offSettings(true)) });
    renderSandboxes(<SandboxSettingsPage />, { api });
    const state = await screen.findByTestId("sandboxes-unavailable");
    expect(document.body).toHaveTextContent(SUBTITLE);
    expect(document.body).not.toHaveTextContent("You can narrow them here.");
    // The page keeps its one title, "Sandboxes", in this state too.
    expect(
      screen.getByRole("heading", { name: "Sandboxes", level: 1 }),
    ).toBeInTheDocument();
    expect(state).toBeInTheDocument();
  });

  it("R3-CHECK-AGAIN: reads again, and the same off state returns without an error toast", async () => {
    const list = vi.fn(async () => offList(true));
    const state = await renderList(true, fakeApi({ list }));
    const before = list.mock.calls.length;
    fireEvent.click(within(state).getByRole("button", { name: "Check again" }));
    await waitFor(() => {
      expect(screen.getByTestId("recovery-check-result")).toHaveAttribute(
        "data-outcome",
        "same",
      );
    });
    expect(list.mock.calls.length).toBeGreaterThan(before);
    const panel = within(await findHostRecovery());
    expect(panel.getByText(ADMIN_LINE)).toBeVisible();
    const result = panel.getByRole("status", {
      name: "Sandboxes availability check",
    });
    expect(result).toHaveTextContent(/Still off — checked /);
    expect(result).toHaveTextContent(
      "Check again after your deployment admin connects a host.",
    );
    const check = panel.getByRole("button", { name: "Check again" });
    expect(check).toBeEnabled();
    expect(check).not.toHaveAttribute("aria-disabled", "true");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("GUARD-MEMBER-CHECK: a member is offered Check again", async () => {
    const state = await renderList(false);
    const check = within(state).getByRole("button", { name: "Check again" });
    expect(check).toBeEnabled();
    expect(check).not.toHaveAttribute("aria-disabled", "true");
  });

  it("R3-COPIED-STATE: shows Copied for four seconds, then reverts, and the inline status says where to paste it", async () => {
    const panel = within(await renderList(false));
    const copy = panel.getByRole("button", { name: COPY_REQUEST });
    const status = panel.getByTestId("recovery-copy-status");
    vi.useFakeTimers({ shouldAdvanceTime: false });
    await act(async () => fireEvent.click(copy));
    expect(panel.getByRole("button", { name: "Copied" })).toBe(copy);
    expect(status).toHaveTextContent(
      /^Request copied\. Paste it to your workspace admin\.$/,
    );
    act(() => {
      vi.advanceTimersByTime(3999);
    });
    expect(panel.getByRole("button", { name: "Copied" })).toBe(copy);
    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(panel.getByRole("button", { name: COPY_REQUEST })).toBe(copy);
    expect(status).toBeEmptyDOMElement();
  });

  it("GUARD-COPY-FAILURE: a refused clipboard keeps the button and says so", async () => {
    writeText.mockRejectedValueOnce(new Error("denied"));
    const panel = within(await renderList(false));
    const copy = panel.getByRole("button", { name: COPY_REQUEST });
    fireEvent.click(copy);
    const requestText = await panel.findByRole("textbox", {
      name: "Request text",
    });
    expect(panel.getByTestId("recovery-copy-status")).toHaveTextContent(
      /^Couldn't copy the request\. Try again\.$/,
    );
    expect(panel.getByRole("button", { name: COPY_REQUEST })).toBe(copy);
    expect(requestText).toHaveValue(writeText.mock.calls[0][0]);
    expect(requestText).toHaveAttribute("readonly");
    expect(requestText).toHaveFocus();
  });
});

describe("Refusal banners name what was refused, round 3", () => {
  const refused = (field, reason) => ({
    ...CAPS_V2,
    createRefusal: { field, code: "sandboxes_unavailable", reason },
  });

  it.each([
    // R9: with no stored list to read, "offered" would claim an offer
    // nobody made. On the list caps show sizes and templates that can run,
    // so it is the workspace's that can't; on Settings the deployment offers
    // none that can, so none can.
    [
      "size",
      "R3-SIZE-TITLE",
      "This workspace's sizes can't run on this deployment",
      "No size can run without a deployment change",
    ],
    [
      "template",
      "R3-TEMPLATE-TITLE",
      "This workspace's templates can't run on this deployment",
      "No template can run without a deployment change",
    ],
  ])("%s: %s", async (field, _name, title, settingsTitle) => {
    const reason =
      "This workspace offers only Large and XL. A workspace admin can offer Small in the workspace's sandbox settings.";
    const caps = refused(field, reason);
    const api = fakeApi({
      list: vi.fn(async () => ({ sandboxes: [], caps, provider: {} })),
    });
    renderSandboxes(<SandboxesListPage />, { api });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    expect(within(banner).getByText(title)).toBeInTheDocument();
    // R7: an admin reads EE's reason without its sentence about admins.
    expect(banner).toHaveTextContent(
      "This workspace offers only Large and XL.",
    );
    expect(banner).not.toHaveTextContent("A workspace admin");
    cleanup();
    const settings = fakeApi({
      settings: vi.fn(async () => ({
        ...offSettings(true),
        operator: { ...offSettings(true).operator, sizes: [] },
        caps,
      })),
    });
    renderSandboxes(<SandboxSettingsPage />, { api: settings });
    const banner2 = await screen.findByTestId("sandbox-settings-refusal");
    expect(within(banner2).getByText(settingsTitle)).toBeInTheDocument();
    expect(banner2).toHaveTextContent(
      "This workspace offers only Large and XL.",
    );
    expect(banner2).not.toHaveTextContent("A workspace admin");
  });
});
