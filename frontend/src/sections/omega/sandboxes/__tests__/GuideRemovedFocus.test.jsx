import React from "react";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createOmegaClient } from "src/sections/omega/shared";

import { createSandboxesApi } from "../api/sandboxesApi";
import { fakeApi, renderSandboxes } from "./helpers";
import { session } from "./session-mock";

// OME-36 R2-FOCUS-KBD guide-disappears: the admin opens the setup guide in a
// new tab, and while that tab is open a newer list answer removes the guide.
// The recovery panel's own rule moves focus off the removed control to the
// heading; the guide's return target is "the guide, else Check again", so
// focus must end on Check again even when the page never loses focus (the
// headless browser case, where no window focus event follows).

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "ws-a",
    currentWorkspaceDisplayName: "Acme Labs",
    currentWorkspaceName: "acme-labs",
    currentWorkspaceRole: "Admin",
  }),
}));
vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useSafeAuthContext: () => ({
    authenticated: false,
    user: { id: "user-a" },
    role: "Admin",
  }),
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const { default: SandboxesListPage } = await import("../SandboxesListPage");

const SCHEMA = "omega-workspace-sandboxes/v1";
const RECOVERY = "sandboxes-recovery";
const UPGRADE = "Sandboxes are paused during an upgrade.";

const json = (status, body) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });

const offList = (reason) => ({
  schemaVersion: SCHEMA,
  sandboxes: [],
  caps: {
    sizes: [],
    templates: [],
    settings: { canEdit: true },
    createRefusal: {
      field: "deployment",
      code: "sandboxes_unavailable",
      ...(reason === undefined ? {} : { reason }),
    },
  },
});

/** The list page over the real Omega client; `answer.reason` is read live. */
async function renderHostAnswer() {
  const answer = { reason: undefined, unknown: false };
  const client = createOmegaClient({
    basePath: "/omega/api",
    fetchImpl: vi.fn(async () =>
      answer.unknown
        ? json(503, { code: "sandboxes_unavailable" })
        : json(200, offList(answer.reason)),
    ),
    mintAssertion: async () => ({
      token: "omega_delegate_example.a.b",
      expiresAt: Date.now() + 45_000,
    }),
    sleep: vi.fn(async () => {}),
  });
  const real = createSandboxesApi({
    omegaJson: client.omegaJson,
    omegaFetch: client.omegaFetch,
  });
  const { queryClient } = renderSandboxes(<SandboxesListPage />, {
    api: fakeApi({ list: real.list }),
  });
  const panel = await screen.findByTestId(RECOVERY);
  expect(panel).toHaveAttribute("data-cause", "HOST");
  // A passive read of the list (no click on the page), as a background
  // refetch would do while the guide's tab is in front.
  const reread = async (reason, { unknown = false } = {}) => {
    answer.reason = reason;
    answer.unknown = unknown;
    await act(() =>
      queryClient.refetchQueries({ queryKey: ["omega-sandboxes"] }),
    );
  };
  return { reread };
}

const panel = () => screen.getByTestId(RECOVERY);
const guide = () =>
  within(panel()).queryByTestId("recovery-action-open-setup-guide");
const checkAgain = () =>
  within(panel()).getByTestId("recovery-action-check-again");

let open;
beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
  open = vi.spyOn(window, "open").mockImplementation(() => null);
});
afterEach(() => vi.restoreAllMocks());

describe("Setup guide removed while its tab is open", () => {
  it("moves focus to Check again, not the heading, when a newer answer removes the opened guide", async () => {
    const { reread } = await renderHostAnswer();
    const button = guide();
    act(() => button.focus());
    fireEvent.click(button);
    expect(open).toHaveBeenCalledTimes(1);
    expect(document.activeElement).toBe(button);

    await reread(UPGRADE);
    await waitFor(() =>
      expect(panel()).toHaveAttribute("data-cause", "REASON"),
    );
    expect(guide()).toBeNull();
    expect(document.activeElement).toBe(checkAgain());
    expect(document.activeElement).not.toHaveAttribute("data-recovery-heading");
  });

  it("still returns to the guide when it reappears before the viewer comes back", async () => {
    const { reread } = await renderHostAnswer();
    const button = guide();
    act(() => button.focus());
    fireEvent.click(button);

    await reread(UPGRADE);
    await waitFor(() =>
      expect(panel()).toHaveAttribute("data-cause", "REASON"),
    );
    expect(document.activeElement).toBe(checkAgain());

    await reread(undefined);
    await waitFor(() => expect(panel()).toHaveAttribute("data-cause", "HOST"));
    expect(guide()).toBeInTheDocument();

    // Back from the guide's tab.
    act(() => {
      window.dispatchEvent(new Event("focus"));
    });
    expect(document.activeElement).toBe(guide());
  });

  it("leaves a heading the viewer focused afterwards where it is on a later answer", async () => {
    const { reread } = await renderHostAnswer();
    const button = guide();
    act(() => button.focus());
    fireEvent.click(button);

    await reread(UPGRADE);
    await waitFor(() =>
      expect(panel()).toHaveAttribute("data-cause", "REASON"),
    );
    expect(document.activeElement).toBe(checkAgain());
    const ids = () =>
      Array.from(panel().querySelectorAll("[data-recovery-action]")).map(
        (node) => node.getAttribute("data-recovery-action"),
      );
    const before = ids();

    const heading = panel().querySelector("[data-recovery-heading]");
    act(() => heading.focus());
    await reread(undefined, { unknown: true });
    await waitFor(() => expect(ids()).not.toEqual(before));
    expect(guide()).toBeNull();
    expect(document.activeElement).toBe(heading);
  });

  it("leaves a heading the viewer focused alone after the guide was removed while focus was outside the panel", async () => {
    const { reread } = await renderHostAnswer();
    const outside = document.createElement("button");
    document.body.appendChild(outside);
    try {
      const button = guide();
      act(() => button.focus());
      fireEvent.click(button);
      act(() => outside.focus());

      await reread(UPGRADE);
      await waitFor(() =>
        expect(panel()).toHaveAttribute("data-cause", "REASON"),
      );
      expect(document.activeElement).toBe(outside);

      const heading = panel().querySelector("[data-recovery-heading]");
      act(() => heading.focus());
      await reread(undefined, { unknown: true });
      await waitFor(() =>
        expect(
          panel().querySelector('[data-recovery-action="copy-details"]'),
        ).not.toBeNull(),
      );
      expect(document.activeElement).toBe(heading);
    } finally {
      outside.remove();
    }
  });

  it("leaves focus on the guide when a newer answer keeps it", async () => {
    const { reread } = await renderHostAnswer();
    const button = guide();
    act(() => button.focus());
    fireEvent.click(button);

    await reread(undefined);
    expect(panel()).toHaveAttribute("data-cause", "HOST");
    expect(document.activeElement).toBe(guide());
  });

  it("keeps the heading rule when the guide was focused but never opened", async () => {
    const { reread } = await renderHostAnswer();
    act(() => guide().focus());

    await reread(UPGRADE);
    await waitFor(() =>
      expect(panel()).toHaveAttribute("data-cause", "REASON"),
    );
    expect(open).not.toHaveBeenCalled();
    expect(document.activeElement).toHaveAttribute("data-recovery-heading");
  });
});
