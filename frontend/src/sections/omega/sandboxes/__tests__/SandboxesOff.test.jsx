import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import Iconify from "src/components/iconify";

import { CAPS, fakeApi, renderSandboxes } from "./helpers";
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

const TITLE = "Sandboxes are off on this deployment";
const HOST_SENTENCE = "No sandbox host is connected.";
const COPY_REQUEST = "Copy request for your workspace admin";
const SETTINGS_PATH = "/dashboard/settings/sandboxes";
const SELF_HOST_DOCS = "https://docs.futureagi.com/docs/self-hosting";
const SETUP_GUIDE = "Open setup guide";

function offList(canEdit) {
  return {
    schemaVersion: "omega-workspace-sandboxes/v1",
    sandboxes: [],
    facts: c1.wire,
    caps: {
      ...CAPS,
      sizes: [],
      templates: [],
      settings: { canEdit },
      createRefusal: {
        field: "deployment",
        code: "sandboxes_unavailable",
        reason: "Sandboxes are not enabled on this deployment.",
      },
    },
  };
}

async function renderOff(canEdit) {
  viewerRole = canEdit ? "Admin" : "Member";
  const api = fakeApi({ list: vi.fn(async () => offList(canEdit)) });
  renderSandboxes(<SandboxesListPage />, { api });
  const state = await screen.findByTestId("sandboxes-recovery");
  expect(state).toHaveAttribute("data-cause", "HOST");
  expect(screen.queryByTestId("sandboxes-unavailable")).toBeNull();
  return state;
}

function expectNoSettings(panel) {
  expect(panel.queryByRole("link", { name: /settings/i })).toBeNull();
  expect(panel.queryByRole("button", { name: /settings/i })).toBeNull();
  expect(panel.queryByTestId("recovery-action-open-settings")).toBeNull();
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

describe("Sandboxes off state", () => {
  it("FAOFF-TITLE: shows the title and the host diagnosis", async () => {
    const state = await renderOff(false);
    expect(
      within(state).getByRole("heading", { level: 2, name: TITLE }),
    ).toBeInTheDocument();
    expect(within(state).getByText(HOST_SENTENCE)).toBeInTheDocument();
  });

  it("FAOFF-ADMIN: an admin gets the setup docs, not a link back to settings", async () => {
    const state = await renderOff(true);
    const panel = within(state);
    const open = vi.spyOn(window, "open").mockImplementation(() => null);
    const setUp = panel.getByRole("button", { name: SETUP_GUIDE });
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
    expectNoSettings(panel);
    expect(panel.queryByText(COPY_REQUEST)).toBeNull();
    expect(panel.queryByRole("button", { name: COPY_REQUEST })).toBeNull();
    expect(
      panel.getByRole("button", {
        name: "Copy request for your deployment admin",
      }),
    ).toHaveAttribute("data-testid", "recovery-action-copy-request");
  });

  it("FAOFF-MEMBER: a member copies a request naming the workspace and the sandbox host", async () => {
    vi.spyOn(Date, "now").mockReturnValue(c1.checkedAt);
    const panel = within(await renderOff(false));
    expectNoSettings(panel);
    fireEvent.click(panel.getByRole("button", { name: COPY_REQUEST }));
    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
    const text = writeText.mock.calls[0][0];
    expect(text).toEqual(
      "Workspace: Acme Labs\nNo sandbox host is connected.\nPlease pass this to the deployment admin and ask them to connect a sandbox host to this deployment.\nChecked at: 27 Nov 2026, 14:32:15 UTC",
    );
    await waitFor(() => {
      expect(panel.getByTestId("recovery-copy-status")).toHaveTextContent(
        /^Request copied\. Paste it to your workspace admin\.$/,
      );
    });
  });

  it("FAOFF-MEMBER: says so when the clipboard refuses", async () => {
    writeText.mockRejectedValueOnce(new Error("denied"));
    const panel = within(await renderOff(false));
    fireEvent.click(panel.getByRole("button", { name: COPY_REQUEST }));
    const requestText = await panel.findByRole("textbox", {
      name: "Request text",
    });
    expect(panel.getByTestId("recovery-copy-status")).toHaveTextContent(
      /^Couldn't copy the request\. Try again\.$/,
    );
    expect(requestText).toHaveValue(writeText.mock.calls[0][0]);
  });

  it.each([true, false])(
    "FAOFF-NO-NEW-URL: recovery actions only navigate to known routes or constants (canEdit %s)",
    async (canEdit) => {
      const state = await renderOff(canEdit);
      const panel = within(state);
      const actions = within(panel.getByTestId("recovery-actions"));
      const buttons = actions.getAllByRole("button");
      expect(
        buttons.map((button) => button.getAttribute("data-testid")),
      ).toEqual([
        "recovery-action-copy-request",
        ...(canEdit ? ["recovery-action-open-setup-guide"] : []),
        "recovery-action-check-again",
      ]);
      expect(state.querySelectorAll("a[href]")).toHaveLength(0);
      const open = vi.spyOn(window, "open").mockImplementation(() => null);
      for (const button of buttons) {
        await act(async () => fireEvent.click(button));
        expect(screen.getByTestId("location")).toHaveTextContent(
          /^\/dashboard\/sandboxes$/,
        );
      }
      expect(open.mock.calls).toEqual(
        canEdit ? [[SELF_HOST_DOCS, "_blank", "noopener,noreferrer"]] : [],
      );
    },
  );

  it("uses a registered box icon, not the warning glyph", async () => {
    const state = await renderOff(false);
    const icon = state.querySelector("svg.component-iconify");
    const { container } = render(<Iconify icon="solar:box-linear" />);
    const box = container.querySelector("svg.component-iconify");
    expect(icon).toBeInTheDocument();
    expect(icon).not.toHaveAttribute("data-missing-icon");
    expect(box).toBeInTheDocument();
    expect(box).not.toHaveAttribute("data-missing-icon");
    expect(box.innerHTML).not.toBe("");
    expect(icon.innerHTML).toBe(box.innerHTML);
  });
});
