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

import {
  OPERATOR_REASON,
  createRefusalCopy,
  refusalRequestText,
} from "../lib/offerCopy";
import { CAPS_V2, fakeApi, renderSandboxes, settingsView } from "./helpers";
import { session } from "./session-mock";

// Round 9, the size and template refusal banners (s7*, s8*): a title that
// says only what is true ("offered" only when the workspace offers items),
// a way to reach the person who runs the deployment for an admin as well as
// a member, and an operator-restricted item said as such, with no advice an
// admin can't follow.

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
const OFFERED = /\boffered\b/i;
const UNCHECK = /Uncheck them, or offer one that can/;
const TO_DEPLOYMENT = "Request copied. Paste it to your deployment admin.";

/** Every size refused by the host. */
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

/** The only template, Python data, turned off by whoever runs the deployment. */
const ONLY_PYTHON_OFF = CAPS_V2.templates
  .filter((template) => template.id === "python-data")
  .map((template) => ({
    ...template,
    available: false,
    refusedBy: "operator",
    reason: "An operator has not offered this template.",
  }));

const refusedCaps = (field, extra, { canEdit = true, reason } = {}) => ({
  ...CAPS_V2,
  settings: { canEdit },
  createRefusal: {
    field,
    code: "sandboxes_unavailable",
    reason:
      reason ??
      (field === "size" ? "No size can run." : "No template can run."),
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

const bannerTitle = (banner) =>
  banner.querySelector(".MuiAlertTitle-root")?.textContent ?? "";

// An action's label: Copy request and Check again also hold their other
// states' labels, hidden, to keep one width.
const LABEL =
  /^(Copy request|Learn more|Check again|Open sandbox settings|Go to \w+)/;

/** The banner's action labels, in order. */
const actionLabels = (banner) =>
  [...banner.querySelectorAll("a, button")]
    .map((node) => node.textContent.trim())
    .filter(Boolean)
    .map((text) => text.match(LABEL)?.[1] ?? text);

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

describe("R9A titles: offered only when the workspace offers items", () => {
  it("R9A-1 (s7e): Settings with no size that can run and nothing stored says no size can run, never offered", async () => {
    const caps = refusedCaps("size", { sizes: NO_SIZES });
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps) });
    const banner = await screen.findByTestId("sandbox-settings-refusal");
    await settle();
    expect(bannerTitle(banner)).toBe(
      "No size can run without a deployment change",
    );
    expect(bannerTitle(banner)).not.toMatch(OFFERED);
  });

  it("R9A-2 (s7d, s8d): the list with nothing runnable and nothing stored says no size or template can run", async () => {
    let page = renderSandboxes(<SandboxesListPage />, {
      api: apiFor(refusedCaps("size", { sizes: NO_SIZES })),
    });
    let banner = await screen.findByTestId("sandboxes-create-refusal");
    await settle();
    expect(bannerTitle(banner)).toBe(
      "No size can run without a deployment change",
    );
    page.unmount();
    page = renderSandboxes(<SandboxesListPage />, {
      api: apiFor(refusedCaps("template", { templates: NO_TEMPLATES })),
    });
    banner = await screen.findByTestId("sandboxes-create-refusal");
    await settle();
    expect(bannerTitle(banner)).toBe(
      "No template can run without a deployment change",
    );
    page.unmount();
  });

  it("R9A-3: offered is said only for a stored list of two or more; unknown with something runnable names the workspace's sizes", () => {
    const refusal = {
      field: "size",
      code: "sandboxes_unavailable",
      reason: "",
    };
    expect(createRefusalCopy(refusal, { stored: 2 }).title).toBe(
      "No offered size can run without a deployment change",
    );
    expect(createRefusalCopy(refusal, { stored: 1 }).title).toBe(
      "This size can't run without a deployment change",
    );
    expect(createRefusalCopy(refusal, { stored: 0 }).title).toBe(
      "No size can run without a deployment change",
    );
    expect(createRefusalCopy(refusal, { canOffer: true }).title).toBe(
      "This workspace's sizes can't run on this deployment",
    );
  });
});

describe("R9A contact path: the admin can reach whoever runs the deployment", () => {
  it("R9A-4 (s7d): the admin's nothing-runnable banner offers Copy request, Check again and Learn more", async () => {
    renderSandboxes(<SandboxesListPage />, {
      api: apiFor(refusedCaps("size", { sizes: NO_SIZES })),
    });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await settle();
    expect(banner).toHaveTextContent(
      "Copy a request for your deployment admin — the person who runs Future AGI for your organization, often your IT or platform team.",
    );
    expect(actionLabels(banner)).toEqual([
      "Copy request",
      "Check again",
      "Learn more",
    ]);
    expect(
      within(banner).getByRole("link", { name: /Learn more/ }),
    ).toHaveAttribute("href", SELF_HOST_DOCS);
    fireEvent.click(
      within(banner).getByRole("button", { name: /Copy request/ }),
    );
    await waitFor(() =>
      expect(navigator.clipboard.writeText).toHaveBeenCalled(),
    );
    const text = navigator.clipboard.writeText.mock.calls[0][0];
    expect(text).toContain("Acme Labs");
    expect(text).toMatch(/which sandbox sizes this deployment can run/);
    expect(text).not.toMatch(OFFERED);
    expect(await screen.findByText(TO_DEPLOYMENT)).toBeInTheDocument();
  });

  it("R9A-5 (s8d): the template banner gets the same contact path, its line said once", async () => {
    renderSandboxes(<SandboxesListPage />, {
      api: apiFor(refusedCaps("template", { templates: NO_TEMPLATES })),
    });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await settle();
    expect(actionLabels(banner)[0]).toBe("Copy request");
    const person = banner.textContent.match(/person who runs/g) ?? [];
    expect(person).toHaveLength(1);
  });

  it("R9A-6 (s7g): the member's banner shares the admin's first step, Copy request, and says who to send it to", async () => {
    reader.user = { organization_role: "Member" };
    const caps = refusedCaps("size", { sizes: NO_SIZES }, { canEdit: false });
    renderSandboxes(<SandboxesListPage />, {
      api: apiFor(caps, settingsView({ caps, canEdit: false })),
    });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await settle();
    expect(actionLabels(banner)[0]).toBe("Copy request");
    expect(banner).toHaveTextContent(
      "Copy a request for your deployment admin",
    );
  });
});

describe("R9A restricted: an item turned off on this deployment", () => {
  const caps = refusedCaps("template", { templates: ONLY_PYTHON_OFF });
  const view = settingsView({
    caps,
    settings: { templates: ["python-data"] },
  });

  it("R9A-7 (s8h): Settings names who can make the only template available, with no advice the admin can't follow", async () => {
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps, view) });
    const banner = await screen.findByTestId("sandbox-settings-refusal");
    await settle();
    expect(bannerTitle(banner)).toBe(
      "Only your deployment admin can make Python data available",
    );
    expect(banner.textContent).not.toMatch(UNCHECK);
    expect(banner).toHaveTextContent(
      "Copy a request for your deployment admin",
    );
    expect(actionLabels(banner)).toEqual([
      "Copy request",
      "Check again",
      "Learn more",
    ]);
    fireEvent.click(
      within(banner).getByRole("button", { name: /Copy request/ }),
    );
    await waitFor(() =>
      expect(navigator.clipboard.writeText).toHaveBeenCalled(),
    );
    expect(navigator.clipboard.writeText.mock.calls[0][0]).toBe(
      "Could you turn on the Python data sandbox template on this deployment for our Acme Labs workspace? It is restricted on this deployment. This is blocking new sandbox creation.",
    );
  });

  it("R9A-8 (s8g admin, list): the headline names who can make the restricted template available", async () => {
    renderSandboxes(<SandboxesListPage />, { api: apiFor(caps, view) });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await waitFor(() =>
      expect(bannerTitle(banner)).toBe(
        "Only your deployment admin can make Python data available",
      ),
    );
    expect(actionLabels(banner)[0]).toBe("Copy request");
  });
});

describe("R9A verifier: restricted items in the plural", () => {
  it("R9AV-1: two restricted items read 'them', never 'it'", () => {
    const copy = createRefusalCopy(
      { field: "template", reason: "No template can run." },
      {
        canEdit: true,
        canOffer: false,
        inSettings: true,
        kept: [
          { label: "Base", reason: OPERATOR_REASON },
          { label: "Python", reason: OPERATOR_REASON },
        ],
      },
    );
    expect(copy.title).toBe(
      "Only your deployment admin can make Base and Python available",
    );
    const request = refusalRequestText("Acme Labs", "template", copy);
    expect(request).toMatch(/They are restricted/);
    expect(request).not.toMatch(/It is restricted/);
  });
});
