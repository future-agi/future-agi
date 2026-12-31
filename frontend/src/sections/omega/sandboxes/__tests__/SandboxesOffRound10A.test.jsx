import React from "react";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import SettingsLayout from "src/pages/dashboard/settings/SettingsLayout";

import SandboxPageFrame from "../components/SandboxPageFrame";
import { SANDBOX_SETTINGS_PATH } from "../lib/links";
import { CAPS_V2, fakeApi, renderSandboxes, settingsView } from "./helpers";
import { session } from "./session-mock";

const reader = { user: { organization_role: "Owner" }, role: null };
vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => reader,
  useSafeAuthContext: () => reader,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws-a" }),
}));
vi.mock("src/hooks/useDeploymentMode", async (importOriginal) => ({
  ...(await importOriginal()),
  useDeploymentMode: () => ({ isCloud: false }),
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const { default: SandboxSettingsPage } = await import(
  "../settings/SandboxSettingsPage"
);

const HOST_REASON =
  "Too big for the machines this deployment runs sandboxes on.";
const CEILING_REASON = "Above this deployment's sandbox limit (2 CPUs, 4 GB).";
const NO_TEMPLATE = "No template can run here";
const TEMPLATE_FIRST = "Offer a template that can run first";
const OFF_SUBTITLE =
  "Sizes, network and limits will appear here once sandboxes are set up.";

const hostReject = (size) => ({ ...size, available: false, refusedBy: "host" });
const noSizes = CAPS_V2.sizes.map(hostReject);
const someSizes = CAPS_V2.sizes.map((size) =>
  size.id === "small" ? size : hostReject(size),
);
const noTemplates = CAPS_V2.templates.map((template) => ({
  ...template,
  available: false,
  refusedBy: "host",
  reason: "This template's image isn't installed.",
}));
const pythonOff = CAPS_V2.templates
  .filter(({ id }) => id === "python-data")
  .map((template) => ({
    ...template,
    available: false,
    refusedBy: "operator",
  }));

const capsWith = (field, choices = {}) => ({
  ...CAPS_V2,
  ...choices,
  createRefusal: { field, code: "sandboxes_unavailable", reason: null },
});

async function open(caps, settings = {}) {
  const api = fakeApi({
    settings: vi.fn(async () => settingsView({ caps, settings })),
  });
  renderSandboxes(<SandboxSettingsPage />, { api });
  await screen.findByTestId("sandbox-settings");
}

const card = (field) => within(screen.getByTestId(`settings-${field}s`));
const select = (field) => card(field).getByRole("combobox");
const sizeBox = (id) => screen.getByTestId(`settings-size-${id}`);

function expectEmptyField(field, message) {
  const control = select(field);
  expect(control).toHaveAttribute("aria-disabled", "true");
  // MUI renders a zero-width space when the select has no value.
  expect(control.textContent.replace(/\u200b/gu, "").trim()).toBe("");
  expect(control).toHaveAccessibleDescription(message);
  expect(card(field).getByText(message)).toBeVisible();
}

describe("R10 Settings defaults", () => {
  it("R10A-1 (s7b): keeps the stored template default when only the sizes are blocked", async () => {
    await open(capsWith("size", { sizes: someSizes }), {
      sizes: ["large", "xl"],
      defaultSize: "large",
      defaultTemplate: "python-data",
    });
    const template = select("template");
    expect(template).toHaveTextContent(/^Python data$/);
    expect(template).not.toHaveAttribute("aria-disabled");
    expect(template).not.toHaveAccessibleDescription();
    fireEvent.click(sizeBox("small"));
    expect(template).toHaveTextContent(/^Python data$/);
  });

  it("R10A-2 (s7e): shows an offered template default even when no size can run", async () => {
    await open(capsWith("size", { sizes: noSizes }), {
      templates: ["python-data"],
      defaultTemplate: "base",
    });
    expect(select("template")).toHaveTextContent(/^Python data$/);
    expect(select("template")).not.toHaveAttribute("aria-disabled");
  });

  it("R10A-3 (s7b): puts the size instruction below a truly empty disabled select", async () => {
    await open(capsWith("size", { sizes: someSizes }), { sizes: ["large"] });
    expectEmptyField("size", "Offer a size that can run first");
  });

  it.each([
    ["s8b", CAPS_V2.templates, ["omega-agent"], TEMPLATE_FIRST],
    ["s8e", noTemplates, undefined, NO_TEMPLATE],
    ["s8h", pythonOff, ["python-data"], NO_TEMPLATE],
  ])(
    "R10A-4 (%s): uses the same empty disabled template field with its own helper",
    async (_scene, templates, offered, helper) => {
      await open(capsWith("template", { templates }), { templates: offered });
      expectEmptyField("template", helper);
      const field = select("template").closest(".MuiFormControl-root");
      const sizeField = select("size").closest(".MuiFormControl-root");
      expect(getComputedStyle(field).width).toBe(
        getComputedStyle(sizeField).width,
      );
      expect(getComputedStyle(field).width).toMatch(/^[1-9]\d*px$/);
    },
  );

  it("R10A-5: an incompatible template selection has a template-only default message", async () => {
    await open(CAPS_V2, { sizes: ["small"], templates: ["browser"] });
    expectEmptyField("template", "No compatible template is offered");
    expect(card("template").getByText(/Needs at least Medium/)).toBeVisible();
  });
});

describe("R10 Settings cards", () => {
  it("R10A-6 (s7e): rejects clicks on unavailable rows and explains the shared reason once", async () => {
    await open(capsWith("size", { sizes: noSizes }), { sizes: ["large"] });
    expect(card("size").getAllByText(HOST_REASON)).toHaveLength(1);
    for (const { id } of noSizes) {
      const box = sizeBox(id);
      expect(box).toBeDisabled();
      expect(box).toHaveAccessibleDescription(HOST_REASON);
      fireEvent.click(box.closest("label"));
      if (id === "large") expect(box).toBeChecked();
      else expect(box).not.toBeChecked();
    }
  });

  it("R10A-7 (s7b): groups the shared size reason without hiding a distinct limit or locking a removable choice", async () => {
    const sizes = someSizes.map((size) =>
      size.id === "xl"
        ? {
            ...size,
            refusedBy: "ceiling",
            reason: CEILING_REASON,
          }
        : size,
    );
    await open(capsWith("size", { sizes }), { sizes: ["large", "xl"] });
    const shared = card("size").getAllByText(new RegExp(HOST_REASON));
    expect(shared).toHaveLength(1);
    expect(shared[0]).toHaveTextContent(/Medium and Large/);
    expect(card("size").getByText(CEILING_REASON)).toBeVisible();
    expect(sizeBox("small")).toBeEnabled();
    expect(sizeBox("medium")).toBeDisabled();
    const large = sizeBox("large");
    expect(large).toBeChecked();
    expect(large).toBeEnabled();
    fireEvent.click(large);
    expect(large).not.toBeChecked();
    expect(large).toBeDisabled();
  });

  it("R10A-8 (s8b): names the single kept template and says how to change it", async () => {
    const templates = CAPS_V2.templates.map((template) =>
      template.id === "python-data"
        ? {
            ...template,
            available: false,
            refusedBy: "host",
            reason: "This image isn't installed.",
          }
        : template,
    );
    await open(capsWith("template", { templates }), {
      templates: ["python-data"],
    });
    expect(screen.getByTestId("settings-templates-kept")).toHaveTextContent(
      "Python data is in this workspace's offer but can't run here. Uncheck it, or offer one that can.",
    );
  });

  it("R10A-9 (s8h): explains the locked choice on the card without repeating who can fix it", async () => {
    await open(capsWith("template", { templates: pythonOff }), {
      templates: ["python-data"],
    });
    expect(screen.getByTestId("settings-template-python-data")).toBeDisabled();
    const note = screen.getByTestId("settings-templates-kept");
    expect(note).toHaveTextContent(
      "Python data is in this workspace's offer but can't run here. It can't be unchecked in these settings.",
    );
    expect(note).not.toHaveTextContent(/person who runs|deployment admin/i);
  });
});

describe("R10 Settings page", () => {
  it("R10A-10 (s5): explains when settings will appear without assuming a missing host", async () => {
    const caps = capsWith("deployment");
    renderSandboxes(<SandboxSettingsPage />, {
      api: fakeApi({ settings: vi.fn(async () => settingsView({ caps })) }),
    });
    await screen.findByTestId("sandboxes-unavailable");
    expect(await screen.findByText(OFF_SUBTITLE)).toBeVisible();
    expect(screen.queryByTestId("settings-sizes")).not.toBeInTheDocument();
  });

  it("R10A-11 (s9b): the phone inset from Settings and Sandboxes is the same", () => {
    // Compare the base (phone) declarations with the live Settings outlet.
    // At sm and up the page may add its own inset.
    const original = session.state;
    session.state = "checking";
    try {
      const { container } = renderSandboxes(
        <SandboxPageFrame title="Sandboxes" testId="list-frame" />,
      );
      const listFrame = screen.getByTestId("list-frame");
      const settings = render(
        <QueryClientProvider client={new QueryClient()}>
          <ThemeProvider theme={createTheme()}>
            <MemoryRouter initialEntries={[SANDBOX_SETTINGS_PATH]}>
              <Routes>
                <Route path="/dashboard/settings" element={<SettingsLayout />}>
                  <Route path="sandboxes" element={<SandboxSettingsPage />} />
                </Route>
              </Routes>
            </MemoryRouter>
          </ThemeProvider>
        </QueryClientProvider>,
      );
      const shell = settings.container.firstElementChild.firstElementChild;
      const page = shell.firstElementChild;
      const px = (element) => parseFloat(getComputedStyle(element).paddingLeft);
      expect(px(shell) + px(page)).toBe(px(listFrame));
      expect(container).toContainElement(listFrame);
    } finally {
      session.state = original;
    }
  });
});
