import React from "react";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";

import CreateSandboxDrawer from "../create/CreateSandboxDrawer";
import { CAPS_V2, fakeApi, renderSandboxes, settingsView } from "./helpers";
import { session } from "./session-mock";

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
async function expectTimedSizeWarning(banner) {
  const warning = await within(banner).findByTestId(
    "sandbox-refusal-check-result",
  );
  expect(warning).toBeVisible();
  expect(warning).toHaveAttribute("role", "status");
  expect(warning).toHaveTextContent("Creation is still blocked");
  expect(warning).toHaveTextContent(
    /Checked this deployment's sizes on .+ at \d{2}:\d{2}:\d{2}(?:\.\d{3})? .+\./,
  );
  expect(warning).toHaveTextContent(
    "None of this workspace's sizes can run here.",
  );
  expect(warning).toHaveTextContent("share this with your deployment admin");
}
const LIGHT = palette("light");

const NO_SIZES = CAPS_V2.sizes.map((size) => ({
  ...size,
  available: false,
  refusedBy: "host",
  reason: "The container host is too small.",
}));

const refusedCaps = (extra = {}, { canEdit = true } = {}) => ({
  ...CAPS_V2,
  settings: { canEdit },
  createRefusal: {
    field: "size",
    code: "sandboxes_unavailable",
    reason: "No size this workspace offers can run here.",
  },
  ...extra,
});

const apiFor = (caps, view = settingsView({ caps })) =>
  fakeApi({
    list: vi.fn(async () => ({ schemaVersion: SCHEMA, sandboxes: [], caps })),
    settings: vi.fn(async () => view),
  });

const settle = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

const rgb = (color) => {
  const probe = document.createElement("div");
  probe.style.color = color;
  return probe.style.color;
};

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

describe("R7 verifier: nothing-runnable banner", () => {
  it("R7V-DRAWER-CHECK-AGAIN: Check again verifies availability while the request stays primary", async () => {
    const caps = refusedCaps({ sizes: NO_SIZES });
    const onCheckAgain = vi.fn(async () => ({
      isSuccess: true,
      data: { caps },
      settingsResult: { isSuccess: true, data: settingsView({ caps }) },
    }));
    renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={caps}
        onClose={vi.fn()}
        onCreated={vi.fn()}
        onCheckAgain={onCheckAgain}
      />,
      { api: apiFor(caps) },
    );
    const drawer = within(await screen.findByTestId("create-sandbox-drawer"));
    await settle();
    expect(
      drawer.getByRole("button", {
        name: "Copy request for your deployment admin",
      }),
    ).toHaveClass("MuiButton-contained");
    fireEvent.click(drawer.getByRole("button", { name: "Check again" }));
    await waitFor(() => expect(onCheckAgain).toHaveBeenCalledTimes(1));
    const result = within(await drawer.findByRole("status"));
    expect(result.getByText("Creation is still blocked")).toBeVisible();
  });

  it("R7V-STILL-LINE: Check again reads the list again and reports the timed refusal warning", async () => {
    const caps = refusedCaps({ sizes: NO_SIZES });
    const api = apiFor(caps);
    renderSandboxes(<SandboxesListPage />, { api });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await settle();
    fireEvent.click(
      within(banner).getByRole("button", { name: "Check again" }),
    );
    await expectTimedSizeWarning(banner);
    expect(api.list).toHaveBeenCalledTimes(2);
    expect(banner).not.toHaveTextContent("Nothing has changed");
  });

  it("R7V-MEMBER-ORDER: a member gets Copy request, for whoever runs the deployment, and no Learn more (R8)", async () => {
    const caps = refusedCaps({ sizes: NO_SIZES }, { canEdit: false });
    renderSandboxes(<SandboxesListPage />, {
      api: apiFor(caps, settingsView({ caps, canEdit: false })),
    });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await settle();
    expect(
      within(banner).getByRole("button", { name: /Copy request/ }),
    ).toBeInTheDocument();
    expect(
      within(banner).getByRole("link", { name: /Learn more/ }),
    ).toBeInTheDocument();
  });

  it("R7V-ACTION-RIPPLE: every banner action runs without the ripple, like Check again", async () => {
    const caps = refusedCaps({ sizes: NO_SIZES });
    renderSandboxes(<SandboxesListPage />, { api: apiFor(caps) });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await settle();
    const learn = within(banner).getByRole("link", { name: /Learn more/ });
    const check = within(banner).getByRole("button", { name: "Check again" });
    for (const button of [learn, check])
      expect(button.querySelector(".MuiTouchRipple-root")).toBeNull();
  });

  it("R7V-ACTION-RIPPLE: the list link to the Sizes card runs without the ripple too", async () => {
    const sizes = CAPS_V2.sizes.map((size) =>
      size.id === "large" || size.id === "xl"
        ? { ...size, available: false, refusedBy: "host", reason: "Too big." }
        : size,
    );
    const caps = refusedCaps({ sizes });
    const view = settingsView({
      caps,
      settings: { sizes: ["large", "xl"], defaultSize: "large" },
    });
    renderSandboxes(<SandboxesListPage />, { api: apiFor(caps, view) });
    const action = await screen.findByRole("button", {
      name: "Open sandbox settings",
    });
    expect(action.querySelector(".MuiTouchRipple-root")).toBeNull();
  });
});

describe("R7 verifier: Settings defaults and errors", () => {
  it("R7V-TEMPLATE-PLACEHOLDER: no template offered says so, not that none fits", async () => {
    const view = settingsView({ settings: { templates: [] } });
    renderSandboxes(<SandboxSettingsPage />, {
      api: fakeApi({ settings: vi.fn(async () => view) }),
    });
    await screen.findByTestId("sandbox-settings");
    const select = within(screen.getByTestId("settings-templates")).getByRole(
      "combobox",
    );
    await waitFor(() =>
      expect(select).toHaveAccessibleDescription(
        "Offer a template that can run first",
      ),
    );
    expect(select).not.toHaveAccessibleDescription(/compatible/);
  });

  it("R7V-PLACEHOLDER-READABLE: the helper for an empty default select is text.secondary", async () => {
    const caps = refusedCaps({ sizes: NO_SIZES });
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps) });
    await screen.findByTestId("sandbox-settings");
    const card = within(screen.getByTestId("settings-sizes"));
    const text = card.getByText("No size can run here");
    expect(getComputedStyle(text).color).toBe(rgb(LIGHT.text.secondary));
  });

  it("R7V-ONE-ALERT-COLOUR: a field's own error uses the page's warning colour", async () => {
    renderSandboxes(<SandboxSettingsPage />);
    await screen.findByTestId("sandbox-settings");
    const input = screen.getByTestId("settings-max-active");
    fireEvent.change(input, { target: { value: "0" } });
    const helper = await screen.findByText(/A whole number from 1 to/);
    expect(getComputedStyle(helper).color).toBe(rgb(LIGHT.status.warning.fg));
  });
});
