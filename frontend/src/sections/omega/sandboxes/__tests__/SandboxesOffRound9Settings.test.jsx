import React from "react";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { refusedItems } from "../lib/settingsForm";
import { CAPS_V2, fakeApi, renderSandboxes, settingsView } from "./helpers";
import { session } from "./session-mock";

// An org Owner: the admin's Settings.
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

const { default: SandboxSettingsPage } = await import(
  "../settings/SandboxSettingsPage"
);

const SCHEMA = "omega-workspace-sandboxes/v1";
const CANT_RUN = "Can't run here";

/** Large refused by the host, XL by the ceiling: Small and Medium can run. */
const COLIMA_SIZES = CAPS_V2.sizes.map((size) =>
  size.id === "large" || size.id === "xl"
    ? { ...size, available: false, refusedBy: "host", reason: "Too small." }
    : size,
);
const NO_SIZES = CAPS_V2.sizes.map((size) => ({
  ...size,
  available: false,
  refusedBy: "host",
  reason: "The container host is too small.",
}));
const NO_TEMPLATES = CAPS_V2.templates.map((template) => ({
  ...template,
  available: false,
  refusedBy: "host",
  reason: "This template's image is not on the container host yet.",
}));

const refusedCaps = (field, extra = {}) => ({
  ...CAPS_V2,
  settings: { canEdit: true },
  createRefusal: { field, code: "sandboxes_unavailable", reason: "Refused." },
  ...extra,
});

const open = async (caps, settings = {}) => {
  const view = settingsView({ caps, settings });
  renderSandboxes(<SandboxSettingsPage />, {
    api: fakeApi({
      list: vi.fn(async () => ({ schemaVersion: SCHEMA, sandboxes: [], caps })),
      settings: vi.fn(async () => view),
    }),
  });
  await screen.findByTestId("sandbox-settings");
  return view;
};

const row = (field, id) =>
  screen.getByTestId(`settings-${field}-${id}`).closest("label");

const checkedIds = (field, items) =>
  items
    .map((item) => item.id)
    .filter((id) => screen.getByTestId(`settings-${field}-${id}`).checked);

describe("R9 Settings: what the banner names is what the card shows checked", () => {
  it("R9S-ONE-OFFER (s8e): nothing stored and no template runs: every template the banner names is checked, and every checked one that can't run is named", async () => {
    const caps = refusedCaps("template", { templates: NO_TEMPLATES });
    const view = await open(caps);
    const named = refusedItems(view, "template").map((item) => item.id);
    expect(checkedIds("template", NO_TEMPLATES)).toEqual(named);
    const banner = screen.getByTestId("sandbox-settings-refusal");
    for (const template of NO_TEMPLATES) {
      if (!named.includes(template.id))
        expect(banner).not.toHaveTextContent(template.name);
    }
  });

  it("R9S-ONE-OFFER (s8b): the stored template that can't run is checked and named, the one that can is checked and not named", async () => {
    const caps = refusedCaps("template");
    const view = await open(caps, { templates: ["base", "omega-agent"] });
    expect(refusedItems(view, "template").map((item) => item.id)).toEqual([
      "omega-agent",
    ]);
    expect(checkedIds("template", CAPS_V2.templates)).toEqual([
      "base",
      "omega-agent",
    ]);
  });
});

describe("R9 Settings: rows that can't run", () => {
  it("R9S-TAG (s8b): a kept row says it can't run here inline and can still be unchecked", async () => {
    await open(refusedCaps("template"), { templates: ["base", "omega-agent"] });
    expect(row("template", "omega-agent")).toHaveTextContent(CANT_RUN);
    expect(screen.getByTestId("settings-template-omega-agent")).toBeEnabled();
    expect(row("template", "base")).not.toHaveTextContent(CANT_RUN);
  });

  it("R9S-DESCRIPTION (s8e): every row keeps what it is and says inline why it can't run", async () => {
    await open(refusedCaps("template", { templates: NO_TEMPLATES }));
    expect(row("template", "base")).toHaveTextContent("Python and Node.");
    for (const template of NO_TEMPLATES)
      expect(row("template", template.id)).toHaveTextContent(CANT_RUN);
  });

  it("R9S-OWNER (s8h): the kept template is locked and the card only explains that it stays checked", async () => {
    await open(refusedCaps("template", { templates: NO_TEMPLATES }), {
      templates: ["python-data"],
    });
    const box = screen.getByTestId("settings-template-python-data");
    expect(box).toBeChecked();
    expect(box).toBeDisabled();
    const note = screen.getByTestId("settings-templates-kept");
    expect(note).toHaveTextContent("It can't be unchecked in these settings.");
    expect(note).not.toHaveTextContent(
      /Uncheck it, or offer one|person who runs/i,
    );
  });

  it("R9S-NO-EARLY-ERROR (s8b): the card's own error waits until the admin changes something", async () => {
    await open(refusedCaps("template"), {
      templates: ["omega-agent"],
      images: [],
    });
    expect(screen.getByTestId("settings-templates-kept")).toBeInTheDocument();
    expect(screen.queryByTestId("settings-templates-error")).toBeNull();
    fireEvent.click(screen.getByTestId("settings-template-base"));
    fireEvent.click(screen.getByTestId("settings-template-base"));
    expect(screen.getByTestId("settings-templates-error")).toBeInTheDocument();
  });
});

describe("R9 Settings: one vocabulary for the default selects", () => {
  const select = (card) =>
    within(screen.getByTestId(`settings-${card}`)).getByRole("combobox");

  it("R9S-PLACEHOLDERS (s7b): Default size asks for a size that can run", async () => {
    await open(refusedCaps("size", { sizes: COLIMA_SIZES }), {
      sizes: ["large", "xl"],
      defaultSize: "large",
    });
    await waitFor(() =>
      expect(select("sizes")).toHaveAccessibleDescription(
        "Offer a size that can run first",
      ),
    );
  });

  it("R9S-PLACEHOLDERS (s7e): Default template remains set when Default size is empty", async () => {
    await open(refusedCaps("size", { sizes: NO_SIZES }));
    await waitFor(() =>
      expect(select("sizes")).toHaveAccessibleDescription(
        "No size can run here",
      ),
    );
    expect(select("templates")).toHaveTextContent(/^Base$/);
  });

  it("R9S-PLACEHOLDERS (s8b): no runnable template offered asks for one that can run", async () => {
    await open(refusedCaps("template"), { templates: ["omega-agent"] });
    await waitFor(() =>
      expect(select("templates")).toHaveAccessibleDescription(
        "Offer a template that can run first",
      ),
    );
  });
});
