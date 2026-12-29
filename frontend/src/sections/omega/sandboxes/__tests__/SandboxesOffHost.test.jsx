import React from "react";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { CAPS, fakeApi, renderSandboxes } from "./helpers";
import { c1, neutral } from "./recoveryFixtures";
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

const TITLE = "Sandboxes are off on this deployment";
const ONE_LINE = "No sandbox host is connected.";
const SET_UP = "Set up a sandbox host";
const COPY_REQUEST = "Copy request for your workspace admin";
const SETTINGS_PATH = "/dashboard/settings/sandboxes";
const SELF_HOST_DOCS = "https://docs.futureagi.com/docs/self-hosting";
const SCHEMA = "omega-workspace-sandboxes/v1";

function refusal(
  field,
  reason = "Sandboxes are not enabled on this deployment.",
) {
  return { field, code: "sandboxes_unavailable", reason };
}

function offCaps(canEdit, createRefusal) {
  return {
    ...CAPS,
    sizes: [],
    templates: [],
    settings: { canEdit },
    createRefusal,
  };
}

const offList = (canEdit, createRefusal = refusal("deployment")) => ({
  schemaVersion: SCHEMA,
  sandboxes: [],
  caps: offCaps(canEdit, createRefusal),
});

const offSettings = (canEdit, createRefusal = refusal("deployment")) => ({
  schemaVersion: SCHEMA,
  settings: {},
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
  caps: offCaps(canEdit, createRefusal),
});

async function renderList(
  canEdit,
  { createRefusal, facts = c1.wire, cause = "HOST" } = {},
) {
  viewerRole = canEdit ? "Admin" : "Member";
  const api = fakeApi({
    list: vi.fn(async () => ({ ...offList(canEdit, createRefusal), facts })),
  });
  renderSandboxes(<SandboxesListPage />, { api });
  const state = await screen.findByTestId("sandboxes-recovery");
  expect(state).toHaveAttribute("data-cause", cause);
  expect(screen.queryByTestId("sandboxes-unavailable")).toBeNull();
  return state;
}

function expectNoAction(panel, id, name) {
  expect(panel.queryByRole("link", { name })).toBeNull();
  expect(panel.queryByRole("button", { name })).toBeNull();
  expect(panel.queryByTestId(`recovery-action-${id}`)).toBeNull();
}

async function renderSettings(canEdit, createRefusal) {
  const api = fakeApi({
    settings: vi.fn(async () => offSettings(canEdit, createRefusal)),
  });
  renderSandboxes(<SandboxSettingsPage />, { api });
  return screen.findByTestId("sandboxes-unavailable");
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
afterEach(() => vi.restoreAllMocks());

describe("Sandboxes with no sandbox host", () => {
  it("FAOFF2-COPY: names the missing host and never says someone turns them on", async () => {
    const state = await renderList(true);
    expect(
      within(state).getByRole("heading", { level: 2, name: TITLE }),
    ).toBeInTheDocument();
    expect(within(state).getByText(ONE_LINE)).toBeVisible();
    expect(document.body.textContent).not.toContain("turns them on in");
  });

  it("FAOFF2-COPY: with an out-of-catalogue reason, shows the neutral off state without the reason", async () => {
    const reason = "Sandboxes are paused for this region.";
    const state = await renderList(false, {
      createRefusal: refusal("deployment", reason),
      facts: neutral.wire,
      cause: "NEUTRAL",
    });
    expect(
      within(state).getByRole("heading", { level: 2, name: TITLE }),
    ).toBeInTheDocument();
    expect(state).not.toHaveTextContent(ONE_LINE);
    expect(within(state).getByText("No reason was confirmed.")).toBeVisible();
    expect(state).not.toHaveTextContent(reason);
  });

  it("FAOFF2-ADMIN: an admin gets the setup docs and no link back to settings", async () => {
    const state = await renderList(true);
    const panel = within(state);
    const open = vi.spyOn(window, "open").mockImplementation(() => null);
    const setUp = panel.getByRole("button", { name: "Open setup guide" });
    expect(setUp).toHaveAttribute(
      "data-testid",
      "recovery-action-open-setup-guide",
    );
    fireEvent.click(setUp);
    expect(open).toHaveBeenCalledExactlyOnceWith(
      SELF_HOST_DOCS,
      "_blank",
      "noopener,noreferrer",
    );
    expect(state.querySelector(`a[href="${SETTINGS_PATH}"]`)).toBeNull();
    expectNoAction(panel, "open-settings", /settings/i);
    expect(panel.queryByText(/Open Sandboxes settings/)).toBeNull();
    expectNoAction(panel, "learn-more", "Learn more");
    expect(panel.queryByText("Learn more")).toBeNull();
  });

  it("FAOFF2-MEMBER: a member copies a request naming the sandbox host", async () => {
    const state = await renderList(false);
    const panel = within(state);
    fireEvent.click(panel.getByRole("button", { name: COPY_REQUEST }));
    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
    expect(writeText.mock.calls[0][0]).toContain("sandbox host");
    expect(writeText.mock.calls[0][0]).not.toContain("turn them on");
    expectNoAction(panel, "learn-more", "Learn more");
    expectNoAction(panel, "open-setup-guide", "Open setup guide");
    const check = panel.getByRole("button", { name: "Check again" });
    expect(check).toBeEnabled();
    expect(check).not.toHaveAttribute("aria-disabled", "true");
  });

  it.each([true, false])(
    "FAOFF2-SETTINGS: Settings shows the same state with no self-link (canEdit %s)",
    async (canEdit) => {
      const state = await renderSettings(canEdit);
      expect(
        within(state).getByRole("heading", { name: TITLE }),
      ).toBeInTheDocument();
      expect(state).toHaveTextContent(
        canEdit
          ? ONE_LINE
          : "Agents can't run code in sandboxes. Ask your workspace admin",
      );
      expect(state.querySelector(`a[href="${SETTINGS_PATH}"]`)).toBeNull();
      if (canEdit) {
        expect(
          within(state).getByRole("link", { name: SET_UP }),
        ).toHaveAttribute("href", SELF_HOST_DOCS);
      } else {
        expect(
          within(state).getByRole("button", { name: COPY_REQUEST }),
        ).toBeInTheDocument();
      }
    },
  );

  it.each(["size", "template"])(
    "FAOFF2-NOT-OFF: a refused %s is not the off state",
    async (field) => {
      const api = fakeApi({
        list: vi.fn(async () => offList(true, refusal(field, "Nothing fits."))),
      });
      renderSandboxes(<SandboxesListPage />, { api });
      await waitFor(() => expect(api.list).toHaveBeenCalled());
      const tab = screen.getByTestId("omega-tab-sandboxes");
      // Wait for the actual list answer, not just the frame shown while loading.
      expect(await within(tab).findByTestId("sandboxes-empty")).toBeVisible();
      expect(screen.queryByTestId("sandboxes-unavailable")).toBeNull();
      expect(screen.queryByTestId("sandboxes-recovery")).toBeNull();
      expect(document.body.textContent).not.toContain(TITLE);
      expect(document.body.textContent).not.toContain(
        "Sandboxes aren't set up on this deployment",
      );
    },
  );
});
