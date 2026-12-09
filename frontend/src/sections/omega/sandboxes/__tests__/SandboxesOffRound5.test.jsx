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
import CreateSandboxDrawer from "../create/CreateSandboxDrawer";
import {
  CAPS_V2,
  fakeApi,
  renderSandboxes,
  sandboxView,
  settingsView,
} from "./helpers";
import { session } from "./session-mock";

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
const BLOCKED_LINE = "New sandboxes can't be created until this is fixed.";
// R6B: the next step names a size or template this deployment can run, or,
// with none in Settings, who decides.
const ADMIN_SIZES =
  "Small, Medium and Large can run here. Offer one in Sandbox settings.";
const MEMBER_SIZES =
  "Ask your workspace admin (an Owner or Admin of Acme Labs) to offer one in Sandbox settings.";
const ADMIN_TEMPLATES =
  "Base, Python data and Browser can run here. Offer one in Sandbox settings.";
const DEPLOYMENT_ADMIN =
  "the person who runs Future AGI for your organization, often your IT or platform team";
// EE's reason, written about the admin in the third person.
const THIRD_PERSON =
  "This workspace offers only Large and XL. A workspace admin can offer Small in the workspace's sandbox settings.";
const COPY_REQUEST = "Copy request for your workspace admin";
const HOST_LINE = "No sandbox host is connected.";
// R7: the off state's subtitle names no host.
const OFF_SUBTITLE =
  "Sizes, network and limits will appear here once sandboxes are set up.";
// R7: what an admin reads of THIRD_PERSON: its sentences not about admins.
const ADMIN_REASON = "This workspace offers only Large and XL.";

const refused = (
  field,
  { canEdit = true, reason = THIRD_PERSON, ...caps } = {},
) => ({
  ...CAPS_V2,
  settings: { canEdit },
  createRefusal: { field, code: "sandboxes_unavailable", reason },
  ...caps,
});

const listApi = (caps, sandboxes = []) =>
  fakeApi({
    list: vi.fn(async () => ({ schemaVersion: SCHEMA, sandboxes, caps })),
  });

// The list and the settings read from the same caps: whether a template
// refusal can lead to the Templates card comes from the settings read.
const listAndSettingsApi = (caps) =>
  fakeApi({
    list: vi.fn(async () => ({ schemaVersion: SCHEMA, sandboxes: [], caps })),
    settings: vi.fn(async () => settingsView({ caps })),
  });

/** Lets every pending read answer and React commit it. */
const settle = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

const settingsApi = (caps, canEdit = true) =>
  fakeApi({ settings: vi.fn(async () => settingsView({ caps, canEdit })) });

const offListBody = (
  canEdit,
  reason = "Sandboxes are not enabled on this deployment.",
) => ({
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

// Exercise the real API's HTTP provenance without changing the deferred spies.
const offList = (canEdit, reason) =>
  createSandboxesApi(
    createOmegaClient({
      mintAssertion: async () => ({ token: "test" }),
      fetchImpl: async () =>
        new Response(JSON.stringify(offListBody(canEdit, reason)), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
    }),
  ).list();

const offSettings = (canEdit) => ({
  ...settingsView({ canEdit }),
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
  caps: offListBody(canEdit).caps,
});

function deferred() {
  let resolve;
  const promise = new Promise((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

async function findRecoveryPanel(cause) {
  const state = await screen.findByTestId("sandboxes-recovery");
  expect(state).toHaveAttribute("data-cause", cause);
  expect(screen.queryByTestId("sandboxes-unavailable")).not.toBeInTheDocument();
  return state;
}

function openDrawer(caps) {
  renderSandboxes(
    <CreateSandboxDrawer
      open
      caps={caps}
      onClose={vi.fn()}
      onCreated={vi.fn()}
    />,
  );
  return screen.getByTestId("create-sandbox-drawer");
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
// No vi.restoreAllMocks(): it would also strip setupTests' matchMedia mock,
// which the table needs once sandboxes are listed.
afterEach(() => {
  vi.clearAllMocks();
});

describe("A refused size or template blocks every create", () => {
  // The line appears once, in the banner; New sandbox cannot open.
  it("R5-CREATE-PATH: New sandbox in the empty state is disabled and described by the banner", async () => {
    renderSandboxes(<SandboxesListPage />, { api: listApi(refused("size")) });
    const empty = await screen.findByTestId("sandboxes-empty");
    const button = within(empty).getByTestId("new-sandbox");
    expect(button).toBeDisabled();
    const describedBy = button.getAttribute("aria-describedby");
    expect(describedBy).toBeTruthy();
    const why = document.getElementById(describedBy);
    expect(why).toBe(screen.getByTestId("sandboxes-create-refusal"));
    expect(why).toHaveTextContent(BLOCKED_LINE);
    expect(empty).not.toHaveTextContent(BLOCKED_LINE);
  });

  it("R5-CREATE-PATH: with sandboxes listed, the header's New sandbox points at the banner that says why", async () => {
    renderSandboxes(<SandboxesListPage />, {
      api: listApi(refused("template"), [sandboxView()]),
    });
    const button = await screen.findByTestId("new-sandbox");
    expect(button).toBeDisabled();
    const banner = screen.getByTestId("sandboxes-create-refusal");
    expect(button.getAttribute("aria-describedby")).toBe(banner.id);
    expect(banner).toHaveTextContent(BLOCKED_LINE);
  });
});

describe("Template refusals never send an admin to a section that doesn't exist", () => {
  it("R5-TEMPLATE-ACTION: with templates on offer, the action opens Sandbox settings at its Templates card", async () => {
    renderSandboxes(<SandboxesListPage />, {
      api: listApi(refused("template")),
    });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    // The action waits for the settings read to say a template can be offered.
    await waitFor(() => expect(banner).toHaveTextContent(ADMIN_TEMPLATES));
    fireEvent.click(
      within(banner).getByTestId("sandboxes-create-refusal-settings"),
    );
    const location = screen.getByTestId("location");
    expect(location.textContent).toBe("/dashboard/settings/sandboxes");
    expect(location.getAttribute("data-hash")).toBe("#templates");
  });

  it("R5-TEMPLATE-ACTION: with no templates listed, the action is Learn more to the setup docs", async () => {
    const api = listAndSettingsApi(refused("template", { templates: [] }));
    renderSandboxes(<SandboxesListPage />, { api });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await waitFor(() => expect(api.settings).toHaveBeenCalled());
    await settle();
    expect(banner).toHaveTextContent(DEPLOYMENT_ADMIN);
    const link = within(banner).getByRole("link", { name: "Learn more" });
    expect(link).toHaveAttribute("href", SELF_HOST_DOCS);
    expect(link).toHaveAttribute("target", "_blank");
    expect(within(banner).queryByText("Open sandbox settings")).toBeNull();
  });

  it("R5-TEMPLATE-ACTION: on Settings the template action focuses the Templates card", async () => {
    renderSandboxes(<SandboxSettingsPage />, {
      api: settingsApi(refused("template")),
    });
    const banner = await screen.findByTestId("sandbox-settings-refusal");
    fireEvent.click(
      within(banner).getByTestId("sandbox-settings-refusal-action"),
    );
    await waitFor(() =>
      expect(document.activeElement).toBe(
        screen.getByTestId("settings-templates"),
      ),
    );
  });
});

describe("Refusal copy follows the reader's role", () => {
  // R7: an admin never reads about "a workspace admin": EE's sentence about
  // admins is left out, and there is no Details line.
  it("R5-ADMIN-REFUSAL-COPY: an admin reads direct copy, with EE's reason minus its sentence about admins", async () => {
    renderSandboxes(<SandboxesListPage />, { api: listApi(refused("size")) });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await waitFor(() => expect(banner).toHaveTextContent(ADMIN_SIZES));
    expect(banner).not.toHaveTextContent("Your admin can");
    expect(banner).toHaveTextContent(ADMIN_REASON);
    expect(banner).not.toHaveTextContent("A workspace admin");
    expect(banner).not.toHaveTextContent("Details:");
  });

  it("R5-ADMIN-REFUSAL-COPY: the drawer explains the blocker and links to Settings directly", async () => {
    const drawer = openDrawer(refused("size"));
    const action = await within(drawer).findByRole("button", {
      name: "Open sandbox settings",
    });
    expect(action).toHaveClass("MuiButton-contained");
    expect(drawer).not.toHaveTextContent(ADMIN_SIZES);
    expect(drawer).toHaveTextContent(ADMIN_REASON);
    expect(drawer).not.toHaveTextContent("A workspace admin");
  });

  it("R5-MEMBER-REFUSAL-COPY: a member reads who can fix it, with EE's reason as the body", async () => {
    renderSandboxes(<SandboxesListPage />, {
      api: listApi(refused("size", { canEdit: false })),
    });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await waitFor(() => expect(banner).toHaveTextContent(MEMBER_SIZES));
    expect(banner).toHaveTextContent(THIRD_PERSON);
    expect(banner).not.toHaveTextContent("You can offer");
    expect(banner).not.toHaveTextContent("Details:");
    expect(
      within(banner).queryByTestId("sandboxes-create-refusal-settings"),
    ).toBeNull();
  });
});

describe("Settings is primary when it can fix the refusal", () => {
  it("R5-ONE-ACTION-STYLE: list, drawer and Settings show the template action as a button under the text", async () => {
    const caps = refused("template");
    const check = async (banner, label) => {
      expect(banner.querySelector(".MuiAlert-action")).toBeNull();
      const action = await within(banner).findByRole("button", { name: label });
      expect(action.closest(".MuiAlert-message")).not.toBeNull();
      expect(action).toHaveClass("MuiButton-contained");
      expect(action).toHaveClass("MuiButton-sizeSmall");
      expect(action).not.toHaveClass("MuiLink-root");
    };

    const { unmount } = renderSandboxes(<SandboxesListPage />, {
      api: listApi(caps),
    });
    await check(
      await screen.findByTestId("sandboxes-create-refusal"),
      "Open sandbox settings",
    );
    unmount();

    renderSandboxes(<SandboxSettingsPage />, { api: settingsApi(caps) });
    await check(
      await screen.findByTestId("sandbox-settings-refusal"),
      "Go to Templates",
    );
  });
});

describe("Settings' size action stays on the page", () => {
  it("R5-SETTINGS-SIZES-FOCUS: no extra jump when the Sizes card is directly below", async () => {
    renderSandboxes(<SandboxSettingsPage />, {
      api: settingsApi(refused("size")),
    });
    const banner = await screen.findByTestId("sandbox-settings-refusal");
    expect(
      within(banner).queryByTestId("sandbox-settings-refusal-action"),
    ).not.toBeInTheDocument();
    expect(banner.nextElementSibling).toBe(
      screen.getByTestId("settings-sizes"),
    );
    expect(screen.getByTestId("location").getAttribute("data-hash")).toBe("");
  });

  it("R5-SETTINGS-SIZES-FOCUS: arriving at #sizes from the list focuses the Sizes card", async () => {
    renderSandboxes(<SandboxSettingsPage />, {
      api: settingsApi(refused("size")),
      route: "/dashboard/sandboxes#sizes",
    });
    await screen.findByTestId("sandbox-settings");
    await waitFor(() =>
      expect(document.activeElement).toBe(screen.getByTestId("settings-sizes")),
    );
  });
});

describe("Check again says what it is doing and what it found", () => {
  it("R5-CHECKING-LABEL: reads Checking… while busy, with a refresh icon before it", async () => {
    let pending = null;
    const list = vi.fn(async () => {
      if (pending) await pending.promise;
      return offList(true);
    });
    renderSandboxes(<SandboxesListPage />, { api: fakeApi({ list }) });
    const state = await findRecoveryPanel("HOST");
    const button = within(state).getByRole("button", { name: "Check again" });
    expect(button).toBe(
      within(state).getByTestId("recovery-action-check-again"),
    );
    expect(
      button.querySelector(".MuiButton-startIcon svg.component-iconify"),
    ).toBeVisible();

    pending = deferred();
    fireEvent.click(button);
    const busy = await within(state).findByRole("button", {
      name: "Checking…",
    });
    expect(busy).toBe(button);
    expect(busy).toHaveAttribute("aria-busy", "true");
    expect(busy).toHaveAttribute("aria-disabled", "true");
    expect(busy).toBeEnabled();
    expect(within(busy).getByRole("progressbar")).toBeVisible();
    const inFlight = list.mock.calls.length;
    fireEvent.click(busy);
    expect(list).toHaveBeenCalledTimes(inFlight);
    pending.resolve();
    const again = await within(state).findByRole("button", {
      name: "Check again",
    });
    expect(again).toBe(button);
    expect(again).toBeEnabled();
    expect(again).not.toHaveAttribute("aria-disabled");
    expect(within(again).queryByRole("progressbar")).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("sandboxes-unavailable"),
    ).not.toBeInTheDocument();
  });

  it("R5-CHECKED-RESULT: still off after the read, it says so under the actions, with no toast", async () => {
    const clock = vi
      .spyOn(Date, "now")
      .mockReturnValue(Date.parse("2026-11-27T14:32:15Z"));
    try {
      const list = vi.fn(async () => offList(true));
      renderSandboxes(<SandboxesListPage />, { api: fakeApi({ list }) });
      const state = await findRecoveryPanel("HOST");
      const panel = within(state);
      const actions = panel.getByTestId("recovery-actions");
      const result = panel.getByRole("status", {
        name: "Sandboxes availability check",
      });
      const line = "Still off — checked 27 Nov 2026, 14:32:15 UTC";
      expect(result).toBe(panel.getByTestId("recovery-check-result"));
      expect(actions.nextElementSibling).toBe(result);
      expect(result).toHaveAttribute("data-outcome", "");
      expect(state).not.toHaveTextContent(line);
      fireEvent.click(
        within(actions).getByRole("button", { name: "Check again" }),
      );
      await waitFor(() =>
        expect(result).toHaveAttribute("data-outcome", "same"),
      );
      expect(
        screen.queryByTestId("sandboxes-unavailable"),
      ).not.toBeInTheDocument();
      expect(
        Array.from(result.querySelectorAll("p"), (p) => p.textContent),
      ).toEqual([
        line,
        "Check again after your deployment admin connects a host.",
      ]);
      expect(screen.queryByRole("alert")).toBeNull();
    } finally {
      clock.mockRestore();
    }
  });
});

describe("The deployment's reason reads as a diagnosis", () => {
  it("R5-REASON-LABEL: uses the neutral body when the reason isn't confirmed", async () => {
    renderSandboxes(<SandboxesListPage />, {
      api: fakeApi({
        list: vi.fn(async () =>
          offList(false, "Sandboxes are paused for this region."),
        ),
      }),
    });
    const state = await findRecoveryPanel("NEUTRAL");
    expect(within(state).getByText("No reason was confirmed.")).toBeVisible();
    expect(state).not.toHaveTextContent(
      "Sandboxes are paused for this region.",
    );
    expect(state).not.toHaveTextContent("Details:");
  });
});

describe("Copied keeps the button still", () => {
  it("R5-COPIED-NO-SHIFT: the copy action keeps the longer label's width and confirms in place", async () => {
    renderSandboxes(<SandboxesListPage />, {
      api: fakeApi({ list: vi.fn(async () => offList(false)) }),
    });
    const state = await findRecoveryPanel("HOST");
    const panel = within(state);
    const button = panel.getByRole("button", { name: COPY_REQUEST });
    const restingLabel = within(button).getByText(COPY_REQUEST);
    const copiedLabel = within(button).getByText("Copied");
    const status = panel.getByTestId("recovery-copy-status");
    // The two labels share one grid cell. Hiding one leaves its width in
    // layout; the button never falls back to sizing to just “Copied”.
    expect(restingLabel.parentElement).toBe(copiedLabel.parentElement);
    expect(restingLabel.parentElement).toHaveStyle({ display: "grid" });
    expect(restingLabel).toHaveStyle("grid-area: 1/1");
    expect(copiedLabel).toHaveStyle("grid-area: 1/1");
    expect(restingLabel).toBeVisible();
    expect(copiedLabel).not.toBeVisible();
    expect(button).toHaveClass("MuiButton-contained");
    expect(status).toBeEmptyDOMElement();

    fireEvent.click(button);
    expect(await panel.findByRole("button", { name: "Copied" })).toBe(button);
    expect(writeText).toHaveBeenCalledTimes(1);
    expect(button).toContainElement(restingLabel);
    expect(restingLabel).toHaveStyle({ visibility: "hidden" });
    expect(restingLabel).not.toHaveStyle({ display: "none" });
    expect(copiedLabel).toBeVisible();
    expect(button).toHaveClass("MuiButton-outlined");
    expect(status).toHaveAttribute("aria-live", "polite");
    expect(status).toHaveTextContent(
      /^Request copied\. Paste it to your workspace admin\.$/,
    );
    expect(
      screen.queryByTestId("sandboxes-unavailable"),
    ).not.toBeInTheDocument();
  });
});

describe("Settings keeps one title", () => {
  it("R5-ONE-SETTINGS-TITLE: off, Settings is still titled Sandboxes and says what will appear", async () => {
    renderSandboxes(<SandboxSettingsPage />, {
      api: fakeApi({ settings: vi.fn(async () => offSettings(true)) }),
    });
    const state = await screen.findByTestId("sandboxes-unavailable");
    expect(
      screen.getByRole("heading", { level: 1, name: "Sandboxes" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("heading", { name: "Sandbox settings" }),
    ).toBeNull();
    expect(document.body).toHaveTextContent(OFF_SUBTITLE);
    expect(state).not.toHaveTextContent(OFF_SUBTITLE);
  });
});

describe("Follow-ups from review", () => {
  it("R5-TEMPLATE-ACTION: templates listed but none that Settings can turn on point at the setup docs", async () => {
    const templates = CAPS_V2.templates.map((template) => ({
      ...template,
      available: false,
      refusedBy: "operator",
    }));
    const api = listAndSettingsApi(refused("template", { templates }));
    renderSandboxes(<SandboxesListPage />, { api });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await waitFor(() => expect(api.settings).toHaveBeenCalled());
    await settle();
    expect(banner).toHaveTextContent(DEPLOYMENT_ADMIN);
    expect(banner).not.toHaveTextContent(ADMIN_TEMPLATES);
    expect(
      within(banner).getByRole("link", { name: "Learn more" }),
    ).toHaveAttribute("href", SELF_HOST_DOCS);
  });

  it("R5-CHECKED-RESULT: a check whose read failed does not say the host is still missing", async () => {
    let fail = false;
    const list = vi.fn(async () => {
      if (fail)
        throw new OmegaError({
          // A failure the list does not retry, so the check ends at once.
          state: "error",
          status: 400,
          code: "bad_request",
          message: "That didn't work",
        });
      return offList(true);
    });
    renderSandboxes(<SandboxesListPage />, { api: fakeApi({ list }) });
    const state = await findRecoveryPanel("HOST");
    const panel = within(state);
    const result = panel.getByTestId("recovery-check-result");
    expect(result).toHaveAttribute("data-outcome", "");
    fail = true;
    const before = list.mock.calls.length;
    fireEvent.click(panel.getByRole("button", { name: "Check again" }));
    await waitFor(() => expect(list.mock.calls.length).toBeGreaterThan(before));
    await waitFor(() =>
      expect(result).toHaveAttribute("data-outcome", "failed"),
    );
    expect(panel.getByRole("button", { name: "Check again" })).toBeEnabled();
    expect(result).toHaveTextContent("Couldn't confirm availability — tried");
    expect(
      within(result).getByText(
        "The check didn't complete. Try again in a moment.",
      ),
    ).toBeVisible();
    expect(document.body).not.toHaveTextContent("Still off — checked");
    expect(state).toHaveAttribute("data-cause", "HOST");
    expect(panel.getByText(HOST_LINE)).toBeVisible();
    expect(
      screen.queryByTestId("sandboxes-unavailable"),
    ).not.toBeInTheDocument();
  });

  it("R5-CREATE-PATH: with no reason a customer may read, the banner does not say it twice", async () => {
    renderSandboxes(<SandboxesListPage />, {
      api: listApi(
        refused("network", {
          reason: "An operator can install gVisor on this deployment.",
        }),
      ),
    });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    expect(banner).toHaveTextContent(BLOCKED_LINE);
    expect(banner).not.toHaveTextContent("cannot be created");
    expect(banner).not.toHaveTextContent("operator");
  });

  it("R5-ADMIN-REFUSAL-COPY: on Settings the next step says below, not the page's name", async () => {
    renderSandboxes(<SandboxSettingsPage />, {
      api: settingsApi(refused("size")),
    });
    const banner = await screen.findByTestId("sandbox-settings-refusal");
    expect(banner).toHaveTextContent(
      "Small, Medium and Large can run here. Offer one below.",
    );
    expect(banner).not.toHaveTextContent("in Sandbox settings");
  });
});
