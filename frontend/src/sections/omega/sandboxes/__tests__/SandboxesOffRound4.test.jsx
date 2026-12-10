import React from "react";
import {
  cleanup,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { SELF_HOST_DOCS } from "src/sections/omega/hub/components/UploadsUnavailable";
import { createOmegaClient } from "src/sections/omega/shared/omegaClient";
import { OmegaError } from "src/sections/omega/shared/omegaStates";

import { createSandboxesApi } from "../api/sandboxesApi";
import { CAPS_V2, fakeApi, renderSandboxes } from "./helpers";
import { session } from "./session-mock";

// The viewer's roles, as the frontend's AuthContext gives them. Tests flip it.
const reader = { user: null, role: null };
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
const { default: SandboxSettingsPage } = await import(
  "../settings/SandboxSettingsPage"
);

const SCHEMA = "omega-workspace-sandboxes/v1";
const HOST_LINE = "No sandbox host is connected.";
const SERVICE_TITLE = "Sandboxes are unavailable";
const SERVICE_LINE = "We don't know what's preventing Sandboxes from opening.";
const memberLine = (change) =>
  `Send the copied request to your workspace admin (an Owner or Admin of Acme Labs) so they can ask the person who runs Future AGI for your organization to ${change}.`;
const COPY_REQUEST = "Copy request for your workspace admin";
const SET_UP = "Set up a sandbox host";
const NORMAL_SUBTITLE =
  "What people in this workspace can create, within this deployment's limits. You can narrow them here.";
// R7: the off state's subtitle names no host.
const OFF_SUBTITLE =
  "Sizes, network and limits will appear here once sandboxes are set up.";
const EE_DEFAULT_REASON = "Sandboxes are not enabled on this deployment.";

const offError = () =>
  new OmegaError({
    state: "unavailable",
    status: 503,
    code: "sandboxes_unavailable",
    message: EE_DEFAULT_REASON,
  });

// Go through the adapter so these mocked responses carry real HTTP provenance.
const listAnswer = (status, body) =>
  createSandboxesApi(
    createOmegaClient({
      mintAssertion: async () => ({ token: "test" }),
      fetchImpl: async () =>
        new Response(JSON.stringify(body), {
          status,
          headers: { "Content-Type": "application/json" },
        }),
    }),
  ).list();
const offListError = () =>
  listAnswer(503, {
    code: "sandboxes_unavailable",
    message: EE_DEFAULT_REASON,
  });

const offList = (canEdit) =>
  listAnswer(200, {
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
        reason: EE_DEFAULT_REASON,
      },
    },
  });

function deferred() {
  let resolve;
  const promise = new Promise((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

function setRoles(organizationRole, workspaceRole) {
  reader.user = organizationRole
    ? { organization_role: organizationRole }
    : null;
  reader.role = workspaceRole ?? null;
}

// Settings is not migrated in 2A and still renders the legacy 503 copy.
function expectLegacySettingsAdmin(state) {
  expect(state).toHaveTextContent("Sandboxes service is unavailable");
  expect(state).toHaveTextContent(
    "The Sandboxes service answered 503 Service unavailable but did not say why.",
  );
  expect(
    within(state).queryByRole("link", { name: "Open Updates" }),
  ).not.toBeInTheDocument();
  expect(
    within(state).getByRole("button", {
      name: "Copy details for your deployment admin",
    }),
  ).toHaveClass("MuiButton-contained");
  expect(
    within(state).getByRole("link", { name: /Learn more/ }),
  ).toBeInTheDocument();
  expect(within(state).queryByRole("link", { name: SET_UP })).toBeNull();
  expect(
    within(state).getByRole("button", { name: "Check again" }),
  ).toBeInTheDocument();
  expect(
    within(state).queryByRole("button", { name: COPY_REQUEST }),
  ).toBeNull();
}

async function findRecoveryPanel(cause) {
  const state = await screen.findByTestId("sandboxes-recovery");
  expect(state).toHaveAttribute("data-cause", cause);
  expect(screen.queryByTestId("sandboxes-unavailable")).not.toBeInTheDocument();
  return state;
}

function expectNoRecoveryAction(state, id, name) {
  const panel = within(state);
  expect(panel.queryByRole("link", { name })).not.toBeInTheDocument();
  expect(panel.queryByRole("button", { name })).not.toBeInTheDocument();
  expect(panel.queryByTestId(`recovery-action-${id}`)).not.toBeInTheDocument();
}

function expectService(state) {
  expect(
    within(state).getByRole("heading", { name: SERVICE_TITLE, level: 2 }),
  ).toBeVisible();
  expect(within(state).getByText(SERVICE_LINE)).toBeVisible();
}

function expectMember(state, { fromError = false } = {}) {
  if (fromError) {
    expectService(state);
    expect(state).not.toHaveTextContent("Status: 503 — unavailable");
    expect(
      within(state).queryByTestId("recovery-visible-status"),
    ).not.toBeInTheDocument();
  } else {
    expect(within(state).getByText(HOST_LINE)).toBeVisible();
  }
  const change = fromError
    ? "check Sandboxes and restore access"
    : "connect a sandbox host to this deployment";
  expect(within(state).getByText(memberLine(change))).toBeVisible();
  expect(
    within(state).getByRole("button", { name: COPY_REQUEST }),
  ).toHaveAttribute("data-testid", "recovery-action-copy-request");
  expect(
    within(state).getByRole("button", { name: "Check again" }),
  ).toHaveClass("MuiButton-outlined");
  expectNoRecoveryAction(
    state,
    "open-setup-guide",
    /Open setup guide|Set up a sandbox host|Learn more/i,
  );
}

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
  setRoles(null, null);
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText: vi.fn(async () => undefined) },
    configurable: true,
  });
});
afterEach(() => {
  vi.restoreAllMocks();
});

describe("Sandboxes off state when an older EE answers 503", () => {
  it.each([
    ["org Admin", "Admin", "workspace_member"],
    ["org Owner", "Owner", null],
    ["workspace_admin", "Member", "workspace_admin"],
  ])(
    "R4-ADMIN-ON-ERROR-PATH: %s on the list sees the admin diagnosis, Copy details and Check again",
    async (_name, organizationRole, workspaceRole) => {
      setRoles(organizationRole, workspaceRole);
      const api = fakeApi({
        list: vi.fn(offListError),
      });
      renderSandboxes(<SandboxesListPage />, { api });
      const state = await findRecoveryPanel("SERVICE");
      const panel = within(state);
      expectService(state);
      const status = panel.getByTestId("recovery-visible-status");
      expect(status).toHaveTextContent(/^Status: 503 — unavailable$/);
      expect(status).toBeVisible();
      expectNoRecoveryAction(state, "open-updates", "Open Updates");
      // Generic Learn more is gone; the setup guide is the only docs action.
      expectNoRecoveryAction(
        state,
        "open-setup-guide",
        /Open setup guide|Set up a sandbox host|Learn more/i,
      );
      const copy = panel.getByRole("button", {
        name: "Copy details for your deployment admin",
      });
      expect(copy).toBe(panel.getByTestId("recovery-action-copy-details"));
      expect(copy).toHaveClass("MuiButton-contained");
      expect(panel.getByRole("button", { name: "Check again" })).toBeVisible();
      expectNoRecoveryAction(state, "copy-request", COPY_REQUEST);
    },
  );

  it.each([
    ["member", "Member", "workspace_member"],
    ["viewer", "Viewer", "workspace_viewer"],
    ["no role", null, null],
  ])(
    "R4-ADMIN-ON-ERROR-PATH: a %s on the list still reads the member line and the copy button",
    async (_name, organizationRole, workspaceRole) => {
      setRoles(organizationRole, workspaceRole);
      const api = fakeApi({
        list: vi.fn(offListError),
      });
      renderSandboxes(<SandboxesListPage />, { api });
      expectMember(await findRecoveryPanel("SERVICE"), { fromError: true });
    },
  );

  it("R4-ADMIN-ON-ERROR-PATH: an admin on deployment-off keeps deployment-admin guidance even when EE sends canEdit false", async () => {
    setRoles("Admin", "workspace_admin");
    const api = fakeApi({ list: vi.fn(async () => offList(false)) });
    renderSandboxes(<SandboxesListPage />, { api });
    const panel = await findRecoveryPanel("HOST");
    expect(
      within(panel).getByRole("button", {
        name: "Copy request for your deployment admin",
      }),
    ).toBeVisible();
    expect(
      within(panel).queryByRole("button", { name: COPY_REQUEST }),
    ).toBeNull();
  });

  it.each([
    ["no role", null, null],
    ["member-ish role", "Member", "workspace_member"],
  ])(
    "R4-SETTINGS-ADMIN-ON-ERROR-PATH: Settings reads the admin line (%s in the mock; the route admits admins only)",
    async (_name, organizationRole, workspaceRole) => {
      setRoles(organizationRole, workspaceRole);
      const api = fakeApi({
        settings: vi.fn(async () => {
          throw offError();
        }),
      });
      renderSandboxes(<SandboxSettingsPage />, { api });
      expectLegacySettingsAdmin(
        await screen.findByTestId("sandboxes-unavailable"),
      );
    },
  );
});

describe("Open setup guide", () => {
  // The rendered glyph of an Iconify icon: the offline Icon renders the SVG
  // body without the icon's name, so the markup inside the <svg> identifies it.
  const glyph = (element) => {
    const svg = element.querySelector("svg.component-iconify");
    expect(svg).not.toBeNull();
    expect(svg.getAttribute("data-missing-icon")).toBeNull();
    return svg.innerHTML;
  };

  it("R4-EXTERNAL-CUE-EXACT: the setup button renders the same external-link icon Learn more renders", async () => {
    // Unmigrated Settings still renders the legacy Learn more link.
    renderSandboxes(<SandboxSettingsPage />, {
      api: fakeApi({
        settings: vi.fn(async () => {
          throw offError();
        }),
      }),
    });
    const settings = await screen.findByTestId("sandboxes-unavailable");
    const learnMore = within(settings).getByRole("link", {
      name: "Learn more",
    });
    const learnMoreGlyph = glyph(learnMore);
    expect(learnMoreGlyph).not.toBe("");
    cleanup();
    setRoles("Owner", "workspace_admin");

    renderSandboxes(<SandboxesListPage />, {
      api: fakeApi({ list: vi.fn(async () => offList(true)) }),
    });
    const admin = await findRecoveryPanel("HOST");
    const setUp = within(admin).getByRole("button", {
      name: "Open setup guide",
    });
    expect(setUp).toHaveAttribute(
      "data-testid",
      "recovery-action-open-setup-guide",
    );
    expect(glyph(setUp)).toBe(learnMoreGlyph);
    const open = vi.spyOn(window, "open").mockImplementation(() => null);
    fireEvent.click(setUp);
    expect(open).toHaveBeenCalledExactlyOnceWith(
      SELF_HOST_DOCS,
      "_blank",
      "noopener,noreferrer",
    );
  });
});

describe("Check again", () => {
  it("R4-CHECK-AGAIN-STRICT: leaves its loading state under StrictMode once the read returns", async () => {
    let pending = null;
    const list = vi.fn(async () => {
      if (pending) await pending.promise;
      return offList(true);
    });
    renderSandboxes(
      <React.StrictMode>
        <SandboxesListPage />
      </React.StrictMode>,
      { api: fakeApi({ list }) },
    );
    const state = await findRecoveryPanel("HOST");
    const button = within(state).getByRole("button", { name: "Check again" });
    expect(button).toBeEnabled();

    pending = deferred();
    const before = list.mock.calls.length;
    fireEvent.click(button);
    await waitFor(() => expect(list.mock.calls.length).toBeGreaterThan(before));
    const busy = await within(state).findByRole("button", {
      name: "Checking…",
    });
    expect(busy).toHaveAttribute("aria-busy", "true");
    expect(busy).toHaveAttribute("aria-disabled", "true");
    expect(busy).toBeEnabled();
    const inFlight = list.mock.calls.length;
    fireEvent.click(busy);
    expect(list).toHaveBeenCalledTimes(inFlight);

    pending.resolve();
    const again = await within(state).findByRole("button", {
      name: "Check again",
    });
    expect(again).toBe(button);
    expect(again).toBeEnabled();
    expect(again).not.toHaveAttribute("aria-busy");
    expect(again).not.toHaveAttribute("aria-disabled");
    expect(within(again).queryByRole("progressbar")).toBeNull();
    expect(
      screen.queryByTestId("sandboxes-unavailable"),
    ).not.toBeInTheDocument();
  });
});

describe("Settings header while the settings load", () => {
  it("R4-NO-SUBTITLE-WHILE-LOADING: shows the title with no subtitle until the read returns", async () => {
    const read = deferred();
    const settings = vi.fn(() => read.promise);
    const api = fakeApi({ settings });
    renderSandboxes(<SandboxSettingsPage />, { api });
    await waitFor(() => expect(settings).toHaveBeenCalled());
    expect(
      screen.getByRole("heading", { level: 1, name: "Sandboxes" }),
    ).toBeInTheDocument();
    expect(document.body).not.toHaveTextContent(NORMAL_SUBTITLE);
    expect(document.body).not.toHaveTextContent(OFF_SUBTITLE);

    read.resolve(await fakeApi().settings());
    expect(await screen.findByTestId("sandbox-settings")).toBeInTheDocument();
    expect(document.body).toHaveTextContent(NORMAL_SUBTITLE);
    expect(document.body).not.toHaveTextContent(OFF_SUBTITLE);
  });
});
