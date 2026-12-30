import React from "react";
import { screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { fakeApi, renderSandboxes, sandboxView } from "./helpers";
import { session, workspace } from "./session-mock";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const { default: SandboxDetailPage } = await import("../SandboxDetailPage");

const REASON =
  "Only the member who created this sandbox can run commands in it, change its files or change its state.";

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
});

async function open(view) {
  const sandbox = sandboxView(view);
  renderSandboxes(<SandboxDetailPage />, {
    api: fakeApi({ get: vi.fn(async () => sandbox) }),
    route: `/dashboard/sandboxes/${sandbox.id}`,
  });
  await screen.findByTestId("sandbox-state");
}
const operate = (available, reason) => ({
  actions: { pause: { available: false }, operate: { available, reason } },
});

describe("a sandbox that somebody else made", () => {
  it("says once why the reader can't work in it, and offers no Resume", async () => {
    await open({ state: "hibernated", ...operate(false, REASON) });
    expect(screen.getAllByText(REASON)).toHaveLength(1);
    expect(screen.queryByTestId("sandbox-resume")).toBeNull();
    // An owner or admin may delete it all the same.
    expect(screen.getByTestId("sandbox-delete")).toBeEnabled();
  });

  it.each([
    ["the reader may", operate(true)],
    ["an older server does not say it", {}],
  ])("is as before when %s", async (_name, view) => {
    await open({ state: "hibernated", ...view });
    expect(screen.queryByTestId("sandbox-not-yours")).toBeNull();
    expect(screen.getByTestId("sandbox-resume")).toBeEnabled();
  });
});
