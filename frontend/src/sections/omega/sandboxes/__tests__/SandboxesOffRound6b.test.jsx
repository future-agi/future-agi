import React from "react";
import {
  act,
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
import SandboxesOffState from "../components/SandboxesOffState";
import CreateSandboxDrawer from "../create/CreateSandboxDrawer";
import {
  buildSettingsPayload,
  reconcileDefaults,
  settingsFormFrom,
  validateSettings,
} from "../lib/settingsForm";
import { CAPS_V2, fakeApi, renderSandboxes, settingsView } from "./helpers";
import { session } from "./session-mock";

// An org Owner: the 503 path (no data to say) reads the admin off state.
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
const { default: SandboxSettingsPage } = await import(
  "../settings/SandboxSettingsPage"
);

const SCHEMA = "omega-workspace-sandboxes/v1";
const SIZES_BELOW = "Small and Medium can run here. Offer one below.";
const TEMPLATES_BELOW =
  "Base, Python data and Browser can run here. Offer one below.";
const SIZES_ADMIN =
  "Small and Medium can run here. Offer one in Sandbox settings.";
const DEPLOYMENT_ADMIN =
  "the person who runs Future AGI for your organization, often your IT or platform team";
// R7: with a reason (or from a 503) the title says not available; the
// reason, or where the answer came from, is the body.
const NOT_RIGHT_NOW = "Sandboxes are unavailable on this deployment";
const NO_HOST_ADMIN = "No sandbox host is connected.";
const SERVER_SAID =
  "The Sandboxes service answered 503 Service unavailable but did not say why.";
const HOST_REASON =
  "Too big for the machines this deployment runs sandboxes on.";
const TEMPLATE_HOST_REASON = "Not available on this deployment right now.";
const STORED_SIZES_REASON =
  "This workspace offers only Large and XL, and none of them can run here. A workspace owner or admin can offer Small and Medium in the workspace's sandbox settings.";

/** Large refused by the host, XL by the ceiling: Small and Medium can run. */
const COLIMA_SIZES = CAPS_V2.sizes.map((size) =>
  size.id === "large"
    ? {
        ...size,
        available: false,
        refusedBy: "host",
        reason:
          "The container host has 3.8 GB of memory; this size needs 4 GB.",
      }
    : size.id === "xl"
      ? {
          ...size,
          refusedBy: "ceiling",
          reason: "Above this deployment's sandbox limit (2 CPUs, 4 GB).",
        }
      : size,
);

/** Every size refused by the host: nothing in Settings can be turned on. */
const NO_SIZES = CAPS_V2.sizes.map((size) => ({
  ...size,
  available: false,
  refusedBy: "host",
  reason: "The container host is too small.",
}));

/** Every operator template refused by the host. */
const NO_TEMPLATES = CAPS_V2.templates.map((template) => ({
  ...template,
  available: false,
  refusedBy: "host",
  reason: "This template's image is not on the container host yet.",
}));

const refusedCaps = (field, extra = {}) => ({
  ...CAPS_V2,
  settings: { canEdit: true },
  createRefusal: {
    field,
    code: "sandboxes_unavailable",
    reason: field === "size" ? STORED_SIZES_REASON : "No template can run.",
  },
  ...extra,
});

const apiFor = (caps, view = settingsView({ caps })) =>
  fakeApi({
    list: vi.fn(async () => ({ schemaVersion: SCHEMA, sandboxes: [], caps })),
    settings: vi.fn(async () => view),
  });

// The migrated list needs a confirmed HTTP answer, not a bare data object.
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
const offList = (
  canEdit,
  reason = "Sandboxes are not enabled on this deployment.",
) =>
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
        reason,
      },
    },
  });

const offError = (message = "Sandboxes are not enabled on this deployment.") =>
  new OmegaError({
    state: "unavailable",
    status: 503,
    code: "sandboxes_unavailable",
    message,
  });

async function findRecoveryPanel(cause) {
  const state = await screen.findByTestId("sandboxes-recovery");
  expect(state).toHaveAttribute("data-cause", cause);
  expect(screen.queryByTestId("sandboxes-unavailable")).not.toBeInTheDocument();
  return state;
}

function expectNoSetupDocs(state) {
  const panel = within(state);
  for (const role of ["link", "button"]) {
    expect(
      panel.queryByRole(role, {
        name: /setup guide|learn more|set up a sandbox host/i,
      }),
    ).not.toBeInTheDocument();
  }
  expect(
    panel.queryByTestId("recovery-action-open-setup-guide"),
  ).not.toBeInTheDocument();
  expect(
    panel.queryByTestId("recovery-action-learn-more"),
  ).not.toBeInTheDocument();
}

function setupGuide(state) {
  const panel = within(state);
  const guide = panel.getByRole("button", { name: "Open setup guide" });
  expect(guide).toBe(panel.getByTestId("recovery-action-open-setup-guide"));
  return guide;
}

function expectSetupGuideDestination(state) {
  const open = vi.spyOn(window, "open").mockImplementation(() => null);
  try {
    fireEvent.click(setupGuide(state));
    expect(open).toHaveBeenCalledExactlyOnceWith(
      SELF_HOST_DOCS,
      "_blank",
      "noopener,noreferrer",
    );
  } finally {
    open.mockRestore();
  }
}

const settle = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

function deferred() {
  let resolve;
  const promise = new Promise((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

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

describe("Settings shows the stored offer as it is", () => {
  it("R6B-STORED-OFFER-TRUTH (sizes): stored sizes this deployment can't run show checked with why, can be removed, and can't be put back", async () => {
    const caps = refusedCaps("size", { sizes: COLIMA_SIZES });
    const view = settingsView({
      caps,
      settings: { sizes: ["large", "xl"], defaultSize: "large" },
    });
    const api = apiFor(caps, view);
    renderSandboxes(<SandboxSettingsPage />, { api });
    await screen.findByTestId("sandbox-settings");
    const large = screen.getByTestId("settings-size-large");
    const xl = screen.getByTestId("settings-size-xl");
    for (const box of [large, xl]) {
      expect(box).toBeChecked();
      expect(box).toBeEnabled();
    }
    expect(screen.getByTestId("settings-size-large-detail").textContent).toBe(
      HOST_REASON,
    );
    expect(screen.getByTestId("settings-size-xl-detail").textContent).toBe(
      "Above this deployment's sandbox limit (2 CPUs, 4 GB).",
    );
    // What can run is not on offer, so it is unchecked and can be turned on.
    expect(screen.getByTestId("settings-size-small")).not.toBeChecked();
    expect(screen.getByTestId("settings-size-small")).toBeEnabled();
    // Nothing runnable is offered yet: Save waits for a runnable size.
    expect(screen.getByTestId("sandbox-settings-save")).toBeDisabled();

    // Remove Large: it goes, and cannot be offered again.
    fireEvent.click(large);
    expect(screen.getByTestId("settings-size-large")).not.toBeChecked();
    expect(screen.getByTestId("settings-size-large")).toBeDisabled();
    fireEvent.click(screen.getByTestId("settings-size-large"));
    expect(screen.getByTestId("settings-size-large")).not.toBeChecked();

    // Offer Small: Save sends the kept XL with it, and a runnable default.
    fireEvent.click(screen.getByTestId("settings-size-small"));
    expect(screen.getByTestId("sandbox-settings-save")).toBeEnabled();
    fireEvent.click(screen.getByTestId("sandbox-settings-save"));
    await waitFor(() => expect(api.saveSettings).toHaveBeenCalledTimes(1));
    expect(api.saveSettings.mock.calls[0][0]).toEqual({
      sizes: ["small", "xl"],
    });
  });

  it("R6B-STORED-OFFER-TRUTH (sizes): the form keeps the stored sizes, never defaults to one, and a save never needs them", () => {
    const view = settingsView({
      caps: { ...CAPS_V2, sizes: COLIMA_SIZES },
      settings: { sizes: ["large", "xl"], defaultSize: "large" },
    });
    const form = settingsFormFrom(view);
    expect(form.sizes).toEqual(["large", "xl"]);
    expect(form.defaultSize).toBe("");
    // R7: the error names the fix.
    expect(validateSettings(form, view).sizes).toBe(
      "Keep at least one size this deployment can run, such as Small.",
    );
    // Removing both and offering Small sends only Small; both defaults come
    // back among what can run.
    const fixed = reconcileDefaults({ ...form, sizes: ["small"] }, view);
    expect(fixed).toMatchObject({
      defaultSize: "small",
      defaultTemplate: "base",
    });
    expect(validateSettings(fixed, view)).toEqual({});
    expect(buildSettingsPayload(fixed, view)).toEqual({ sizes: ["small"] });
  });

  it("R6B-STORED-OFFER-TRUTH (templates): a stored template this deployment can't run shows checked with why, can be removed, and can't be put back", async () => {
    const caps = refusedCaps("template");
    const view = settingsView({
      caps,
      settings: { templates: ["base", "omega-agent"] },
    });
    const api = apiFor(caps, view);
    renderSandboxes(<SandboxSettingsPage />, { api });
    await screen.findByTestId("sandbox-settings");
    const agent = screen.getByTestId("settings-template-omega-agent");
    expect(agent).toBeChecked();
    expect(agent).toBeEnabled();
    // Keep the cause on its row without the backend wording or instructions.
    expect(
      screen.getByTestId("settings-template-omega-agent-detail"),
    ).toHaveTextContent("This template's image is missing on this deployment.");
    expect(screen.getByTestId("settings-templates")).not.toHaveTextContent(
      TEMPLATE_HOST_REASON,
    );
    // Kept, it never becomes the default.
    fireEvent.mouseDown(
      within(screen.getByTestId("settings-templates")).getByRole("combobox"),
    );
    expect(screen.queryByRole("option", { name: "Omega agent" })).toBeNull();
    fireEvent.keyDown(screen.getByRole("listbox"), { key: "Escape" });

    fireEvent.click(agent);
    expect(
      screen.getByTestId("settings-template-omega-agent"),
    ).not.toBeChecked();
    expect(screen.getByTestId("settings-template-omega-agent")).toBeDisabled();
    fireEvent.click(screen.getByTestId("settings-template-omega-agent"));
    expect(
      screen.getByTestId("settings-template-omega-agent"),
    ).not.toBeChecked();
    fireEvent.click(screen.getByTestId("sandbox-settings-save"));
    await waitFor(() => expect(api.saveSettings).toHaveBeenCalledTimes(1));
    expect(api.saveSettings.mock.calls[0][0]).toEqual({ templates: ["base"] });
  });

  it("R6B-STORED-OFFER-TRUTH (templates): a save that leaves the kept template on keeps it in the list", () => {
    const view = settingsView({
      settings: { templates: ["base", "omega-agent"] },
    });
    const form = settingsFormFrom(view);
    expect(form.templates).toEqual(["base", "omega-agent"]);
    expect(form.defaultTemplate).toBe("base");
    expect(validateSettings(form, view)).toEqual({});
    expect(
      buildSettingsPayload({ ...form, allowNetwork: false }, view),
    ).toEqual({ templates: ["base", "omega-agent"], allowNetwork: false });
  });
});

describe("A refusal points where something can be done", () => {
  it("R6B-NONE-RUNNABLE-DOCS (sizes, Settings): a runnable size: name what can run without jumping to the next card", async () => {
    const caps = refusedCaps("size", { sizes: COLIMA_SIZES });
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps) });
    const banner = await screen.findByTestId("sandbox-settings-refusal");
    expect(banner).toHaveTextContent(SIZES_BELOW);
    expect(
      within(banner).queryByTestId("sandbox-settings-refusal-action"),
    ).not.toBeInTheDocument();
  });

  it("R6B-NONE-RUNNABLE-DOCS (sizes, Settings): no size can run: the deployment's words and Learn more, no Go to", async () => {
    const caps = refusedCaps("size", { sizes: NO_SIZES });
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps) });
    const banner = await screen.findByTestId("sandbox-settings-refusal");
    expect(banner).toHaveTextContent(DEPLOYMENT_ADMIN);
    expect(banner).not.toHaveTextContent(SIZES_BELOW);
    const action = within(banner).getByTestId(
      "sandbox-settings-refusal-action",
    );
    expect(action).toHaveTextContent("Learn more");
    expect(action).toHaveAttribute("href", SELF_HOST_DOCS);
    expect(within(banner).queryByText("Go to Sizes")).toBeNull();
  });

  it("R6B-NONE-RUNNABLE-DOCS (sizes, list): no size can run: Learn more, never Open sandbox settings", async () => {
    const caps = refusedCaps("size", { sizes: NO_SIZES });
    const api = apiFor(caps);
    renderSandboxes(<SandboxesListPage />, { api });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await waitFor(() => expect(api.settings).toHaveBeenCalled());
    await settle();
    expect(banner).toHaveTextContent(DEPLOYMENT_ADMIN);
    const action = within(banner).getByTestId(
      "sandboxes-create-refusal-settings",
    );
    expect(action).toHaveTextContent("Learn more");
    expect(action).toHaveAttribute("href", SELF_HOST_DOCS);
    expect(within(banner).queryByText("Open sandbox settings")).toBeNull();
  });

  it("R6B-NONE-RUNNABLE-DOCS (sizes, list): a runnable size: Open sandbox settings at the Sizes card", async () => {
    const caps = refusedCaps("size", { sizes: COLIMA_SIZES });
    renderSandboxes(<SandboxesListPage />, { api: apiFor(caps) });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await waitFor(() =>
      expect(
        within(banner).getByTestId("sandboxes-create-refusal-settings"),
      ).toHaveTextContent("Open sandbox settings"),
    );
    expect(banner).toHaveTextContent(SIZES_ADMIN);
    expect(banner).not.toHaveTextContent(DEPLOYMENT_ADMIN);
    fireEvent.click(
      within(banner).getByTestId("sandboxes-create-refusal-settings"),
    );
    expect(screen.getByTestId("location").getAttribute("data-hash")).toBe(
      "#sizes",
    );
  });

  it("R6B-NONE-RUNNABLE-DOCS (templates, Settings): a runnable template: name what can run and link to Templates", async () => {
    const caps = refusedCaps("template");
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps) });
    const banner = await screen.findByTestId("sandbox-settings-refusal");
    expect(banner).toHaveTextContent(TEMPLATES_BELOW);
    expect(
      within(banner).getByTestId("sandbox-settings-refusal-action"),
    ).toHaveTextContent("Go to Templates");
  });

  it("R6B-NONE-RUNNABLE-DOCS (templates, Settings and list): no template can run: the deployment's words and Learn more", async () => {
    const caps = refusedCaps("template", { templates: NO_TEMPLATES });
    const settings = renderSandboxes(<SandboxSettingsPage />, {
      api: apiFor(caps),
    });
    let banner = await screen.findByTestId("sandbox-settings-refusal");
    expect(banner).toHaveTextContent(DEPLOYMENT_ADMIN);
    expect(
      within(banner).getByTestId("sandbox-settings-refusal-action"),
    ).toHaveAttribute("href", SELF_HOST_DOCS);
    expect(within(banner).queryByText("Go to Templates")).toBeNull();
    settings.unmount();

    const api = apiFor(caps);
    renderSandboxes(<SandboxesListPage />, { api });
    banner = await screen.findByTestId("sandboxes-create-refusal");
    await waitFor(() => expect(api.settings).toHaveBeenCalled());
    await settle();
    expect(banner).toHaveTextContent(DEPLOYMENT_ADMIN);
    expect(
      within(banner).getByTestId("sandboxes-create-refusal-settings"),
    ).toHaveAttribute("href", SELF_HOST_DOCS);
    expect(within(banner).queryByText("Open sandbox settings")).toBeNull();
  });
});

describe("The off state with a reason doesn't blame a missing host", () => {
  let clock;
  beforeEach(() => {
    clock = vi
      .spyOn(Date, "now")
      .mockReturnValue(Date.parse("2026-11-27T14:32:15Z"));
  });
  afterEach(() => clock.mockRestore());

  it("R6B-REASON-NOT-HOST: with an unconfirmed reason, the body is neutral and the admin gets a copy request", async () => {
    renderSandboxes(<SandboxesListPage />, {
      api: fakeApi({
        list: vi.fn(async () =>
          offList(true, "Sandboxes are paused for this region."),
        ),
      }),
    });
    const state = await findRecoveryPanel("NEUTRAL");
    const panel = within(state);
    expect(
      panel.getByRole("heading", {
        level: 2,
        name: "Sandboxes are off on this deployment",
      }),
    ).toBeInTheDocument();
    expect(panel.getByText("No reason was confirmed.")).toBeVisible();
    expect(state).not.toHaveTextContent(
      /Details:|Server message|Sandboxes are paused for this region\./i,
    );
    expect(state).not.toHaveTextContent("No sandbox host is connected");
    expectNoSetupDocs(state);
    fireEvent.click(
      panel.getByRole("button", { name: "Show what will be copied" }),
    );
    const preview = panel.getByTestId("recovery-preview");
    expect(preview).toHaveTextContent("For: your deployment admin");
    expect(preview).toHaveTextContent("No reason was confirmed.");
    expect(preview).not.toHaveTextContent(
      /Details:|Server message|Sandboxes are paused for this region\./i,
    );
    expect(
      panel.queryByTestId("recovery-action-copy-details"),
    ).not.toBeInTheDocument();
    expect(
      within(state).getByRole("button", {
        name: "Copy request for your deployment admin",
      }),
    ).toHaveClass("MuiButton-contained");
    expect(
      within(state).getByRole("button", { name: "Check again" }),
    ).toBeInTheDocument();
  });

  it("R6B-REASON-NOT-HOST: with the deployment's reason, a member's copied request doesn't claim a missing host", async () => {
    reader.user.organization_role = "Member";
    try {
      renderSandboxes(<SandboxesListPage />, {
        api: fakeApi({
          list: vi.fn(async () =>
            offList(false, "Sandboxes are paused for this region."),
          ),
        }),
      });
      const state = await findRecoveryPanel("NEUTRAL");
      expect(
        within(state).getByRole("heading", {
          level: 2,
          name: "Sandboxes are off on this deployment",
        }),
      ).toBeInTheDocument();
      fireEvent.click(
        within(state).getByRole("button", {
          name: "Copy request for your workspace admin",
        }),
      );
      await waitFor(() =>
        expect(navigator.clipboard.writeText).toHaveBeenCalledTimes(1),
      );
      const text = navigator.clipboard.writeText.mock.calls[0][0];
      expect(text).toBe(
        "Workspace: Acme Labs\nNo reason was confirmed.\nPlease pass this to the deployment admin and ask them to check Sandboxes and restore access.\nChecked at: 27 Nov 2026, 14:32:15 UTC",
      );
      expect(text).not.toMatch(/sandbox host/);
    } finally {
      reader.user.organization_role = "Owner";
    }
  });

  it("R6B-REASON-NOT-HOST: with no reason, a member's copied request still asks for a sandbox host", async () => {
    reader.user.organization_role = "Member";
    try {
      renderSandboxes(<SandboxesListPage />, {
        api: fakeApi({ list: vi.fn(async () => offList(false)) }),
      });
      const state = await findRecoveryPanel("HOST");
      fireEvent.click(
        within(state).getByRole("button", {
          name: "Copy request for your workspace admin",
        }),
      );
      await waitFor(() =>
        expect(navigator.clipboard.writeText).toHaveBeenCalledTimes(1),
      );
      expect(navigator.clipboard.writeText.mock.calls[0][0]).toBe(
        "Workspace: Acme Labs\nNo sandbox host is connected.\nPlease pass this to the deployment admin and ask them to connect a sandbox host to this deployment.\nChecked at: 27 Nov 2026, 14:32:15 UTC",
      );
    } finally {
      reader.user.organization_role = "Owner";
    }
  });

  it("R6B-REASON-NOT-HOST: with no reason, the admin still reads the host setup and its action", async () => {
    renderSandboxes(<SandboxesListPage />, {
      api: fakeApi({ list: vi.fn(async () => offList(true)) }),
    });
    const state = await findRecoveryPanel("HOST");
    expect(
      within(state).getByRole("heading", {
        level: 2,
        name: "Sandboxes are off on this deployment",
      }),
    ).toBeVisible();
    expect(state).toHaveTextContent(NO_HOST_ADMIN);
    expect(state).not.toHaveTextContent(NOT_RIGHT_NOW);
    expectSetupGuideDestination(state);
  });
});

describe("A 503 with no data still says where the answer came from", () => {
  it("R6B-503-DETAILS: a generic 503 shows an unknown cause and the admin status row", async () => {
    renderSandboxes(<SandboxesListPage />, {
      api: fakeApi({
        list: vi.fn(() =>
          listAnswer(503, {
            code: "sandboxes_unavailable",
            message: "Sandboxes are not enabled on this deployment.",
          }),
        ),
      }),
    });
    const state = await findRecoveryPanel("SERVICE");
    expect(
      within(state).getByRole("heading", {
        level: 2,
        name: "Sandboxes are unavailable",
      }),
    ).toBeInTheDocument();
    expect(
      within(state).getByText(
        "We don't know what's preventing Sandboxes from opening.",
      ),
    ).toBeInTheDocument();
    expect(
      within(state).getByTestId("recovery-visible-status"),
    ).toHaveTextContent(/^Status: 503 — unavailable$/);
  });

  it.each([
    ["list", () => <SandboxesListPage />, "list"],
    ["Settings", () => <SandboxSettingsPage />, "settings"],
  ])(
    "R6B-503-DETAILS: a generic 409 with no data on the %s keeps the host-setup copy, as on a sandbox's page",
    async (_name, page, method) => {
      const conflict = new OmegaError({
        state: "conflict",
        status: 409,
        code: "sandboxes_unavailable",
        message: "Sandboxes are not enabled on this deployment.",
      });
      renderSandboxes(page(), {
        api: fakeApi({
          [method]: vi.fn(async () => {
            if (method === "settings") throw conflict;
            return listAnswer(409, {
              code: conflict.code,
              message: conflict.message,
            });
          }),
        }),
      });
      const state =
        method === "list"
          ? await findRecoveryPanel("HOST")
          : await screen.findByTestId("sandboxes-unavailable");
      expect(state).not.toHaveTextContent(SERVER_SAID);
      expect(state).not.toHaveTextContent(NOT_RIGHT_NOW);
      expect(state).toHaveTextContent(NO_HOST_ADMIN);
      if (method === "list") {
        expect(
          within(state).getByRole("heading", {
            level: 2,
            name: "Sandboxes are off on this deployment",
          }),
        ).toBeVisible();
        expect(
          within(state).queryByTestId("recovery-visible-status"),
        ).not.toBeInTheDocument();
        expectSetupGuideDestination(state);
      } else {
        expect(
          within(state).getByRole("link", { name: "Set up a sandbox host" }),
        ).toHaveAttribute("href", SELF_HOST_DOCS);
      }
    },
  );

  it("R6B-503-DETAILS: a 503 with a message a customer may read shows that message instead", async () => {
    renderSandboxes(<SandboxSettingsPage />, {
      api: fakeApi({
        settings: vi.fn(async () =>
          Promise.reject(offError("Sandboxes are paused for maintenance.")),
        ),
      }),
    });
    const state = await screen.findByTestId("sandboxes-unavailable");
    expect(
      within(state).getByText("Sandboxes are paused for maintenance."),
    ).toBeInTheDocument();
    expect(state).not.toHaveTextContent("Details:");
    expect(state).not.toHaveTextContent(SERVER_SAID);
    expect(state).toHaveTextContent(NOT_RIGHT_NOW);
  });
});

describe("The primary refusal action and the quiet docs link", () => {
  it("R6B-ACTION-BUTTON: list, drawer and Settings render the template action as a small contained button", async () => {
    const caps = refusedCaps("template");
    const isButton = (action) => {
      expect(action).toHaveClass("MuiButton-root");
      expect(action).toHaveClass("MuiButton-contained");
      expect(action).toHaveClass("MuiButton-sizeSmall");
    };
    const list = renderSandboxes(<SandboxesListPage />, { api: apiFor(caps) });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await waitFor(() =>
      expect(
        within(banner).getByTestId("sandboxes-create-refusal-settings"),
      ).toHaveTextContent("Open sandbox settings"),
    );
    isButton(within(banner).getByTestId("sandboxes-create-refusal-settings"));
    list.unmount();

    const drawer = renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={caps}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
      { api: apiFor(caps) },
    );
    await waitFor(() =>
      expect(screen.getByTestId("create-refusal-settings")).toHaveTextContent(
        "Open sandbox settings",
      ),
    );
    expect(screen.getByTestId("create-refusal-settings")).toHaveClass(
      "MuiButton-contained",
      "MuiButton-sizeSmall",
    );
    drawer.unmount();

    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps) });
    await screen.findByTestId("sandbox-settings-refusal");
    isButton(screen.getByTestId("sandbox-settings-refusal-action"));
  });

  it("R6B-ACTION-BUTTON: Learn more to the docs is a quiet link", async () => {
    const caps = refusedCaps("template", { templates: NO_TEMPLATES });
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps) });
    const action = await screen.findByTestId("sandbox-settings-refusal-action");
    expect(action).toHaveClass("MuiLink-root");
    expect(action).not.toHaveClass("MuiButton-root");
    expect(action).toHaveAttribute("href", SELF_HOST_DOCS);
  });
});

describe("Learn more keeps its arrow", () => {
  it("R6B-LEARN-MORE-NOWRAP: the legacy member's Learn more never wraps, and its arrow sits in the same link", async () => {
    reader.user.organization_role = "Member";
    try {
      const list = renderSandboxes(<SandboxesListPage />, {
        api: fakeApi({ list: vi.fn(async () => offList(false)) }),
      });
      const state = await findRecoveryPanel("HOST");
      expectNoSetupDocs(state);
      list.unmount();
      // Later gates still use the legacy member link.
      renderSandboxes(
        <SandboxesOffState title="Sandboxes are off on this deployment" />,
      );
      const link = screen.getByRole("link", { name: /Learn more/ });
      expect(link).toHaveAttribute("href", SELF_HOST_DOCS);
      expect(link).toHaveStyle("white-space: nowrap");
      expect(link.querySelector("svg")).not.toBeNull();
    } finally {
      reader.user.organization_role = "Owner";
    }
  });

  it("R6B-LEARN-MORE-NOWRAP: an admin's Open setup guide never wraps either", async () => {
    renderSandboxes(<SandboxesListPage />, {
      api: fakeApi({ list: vi.fn(async () => offList(true)) }),
    });
    const state = await findRecoveryPanel("HOST");
    const guide = setupGuide(state);
    expect(guide).toHaveStyle("white-space: nowrap");
    expect(guide.querySelector(".MuiButton-endIcon svg")).toBeInTheDocument();
  });
});

describe("Polish", () => {
  it("R6B-FOCUS-VISIBLE: a mouse press on the primary action leaves no ripple tint; keyboard focus still shows", async () => {
    renderSandboxes(<SandboxesListPage />, {
      api: fakeApi({ list: vi.fn(async () => offList(true)) }),
    });
    const state = await findRecoveryPanel("HOST");
    const primary = within(state).getByRole("button", {
      name: "Copy request for your deployment admin",
    });
    fireEvent.mouseDown(primary);
    expect
      .soft(primary.querySelector(".MuiTouchRipple-root"))
      .not.toBeInTheDocument();
    fireEvent.mouseUp(primary);
    fireEvent.keyDown(document.body, { key: "Tab" });
    act(() => primary.focus());
    expect(primary).toHaveFocus();
    expect(primary).toHaveClass("Mui-focusVisible");
  });

  it("R6B-SPINNER: Checking shows a 16px spinner in the button's own text colour", async () => {
    let pending = null;
    const list = vi.fn(async () => {
      if (pending) await pending.promise;
      return offList(true);
    });
    renderSandboxes(<SandboxesListPage />, { api: fakeApi({ list }) });
    const state = await findRecoveryPanel("HOST");
    const button = within(state).getByRole("button", { name: "Check again" });
    const idleColor = getComputedStyle(button).color;
    pending = deferred();
    fireEvent.click(button);
    const busy = await within(state).findByRole("button", {
      name: /Checking…/,
    });
    try {
      const spinner = within(busy).getByRole("progressbar");
      expect(spinner).toHaveClass("MuiCircularProgress-colorInherit");
      // Not the faded disabled colour: the same colour the label had.
      expect(getComputedStyle(busy).color).toBe(idleColor);
      // The list design calls for a 16 × 16 px ring, not just a 16 px slot.
      expect(spinner).toHaveStyle({ width: "16px", height: "16px" });
    } finally {
      await act(async () => pending.resolve());
    }
  });

  it("R6B-PAGE-TITLE: the list and Settings titles use the page-title type, m1 at 600", async () => {
    const list = renderSandboxes(<SandboxesListPage />);
    let title = await screen.findByRole("heading", { level: 1 });
    expect(title).toHaveClass("MuiTypography-m1");
    expect(title).toHaveStyle({ fontWeight: 600 });
    list.unmount();
    renderSandboxes(<SandboxSettingsPage />);
    title = await screen.findByRole("heading", { level: 1 });
    expect(title).toHaveClass("MuiTypography-m1");
    expect(title).toHaveStyle({ fontWeight: 600 });
  });

  it("R6B-COPIED-GAP: Copied and its check icon replace the label and copy icon in the same button", async () => {
    reader.user.organization_role = "Member";
    try {
      renderSandboxes(<SandboxesListPage />, {
        api: fakeApi({ list: vi.fn(async () => offList(false)) }),
      });
      const state = await findRecoveryPanel("HOST");
      const panel = within(state);
      const button = panel.getByRole("button", {
        name: "Copy request for your workspace admin",
      });
      const label = within(button).getByText(
        "Copy request for your workspace admin",
      );
      const copied = within(button).getByText("Copied");
      const icon = button.querySelector(".MuiButton-startIcon svg");
      expect(icon).toBeInTheDocument();
      const idleIcon = icon.innerHTML;
      expect(label).toBeVisible();
      expect(copied).not.toBeVisible();
      fireEvent.click(button);
      await waitFor(() => expect(copied).toBeVisible());
      expect(button).toBe(panel.getByTestId("recovery-action-copy-request"));
      expect(button).toHaveClass("MuiButton-outlined");
      expect(label).not.toBeVisible();
      // Both labels occupy the same grid cell to reserve the width for either.
      expect(label.parentElement).toBe(copied.parentElement);
      expect(label.parentElement).toHaveStyle({ display: "grid" });
      for (const text of [label, copied]) {
        expect(
          getComputedStyle(text).getPropertyValue("grid-area").replace(/\s/g, ""),
        ).toBe("1/1");
      }
      const confirmationIcon = button.querySelector(".MuiButton-startIcon svg");
      expect(confirmationIcon).toBeInTheDocument();
      expect(confirmationIcon.innerHTML).not.toBe(idleIcon);
      const status = panel.getByTestId("recovery-copy-status");
      expect(status).toHaveAttribute("aria-live", "polite");
      expect(status).toHaveTextContent(
        /^Request copied\. Paste it to your workspace admin\.$/,
      );
    } finally {
      reader.user.organization_role = "Owner";
    }
  });
});
