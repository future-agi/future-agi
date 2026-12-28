import React from "react";
import { fireEvent, screen, waitFor } from "@testing-library/react";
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

const ID = sandboxView().id;
const snapshot = (n) => ({
  id: `snap_${n}`,
  sandboxId: ID,
  createdAt: new Date(Date.now() - n * 60_000).toISOString(),
  kind: "files",
  contentAddress: { artifactId: `art_${n}` },
});

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
});

function open(snapshots, { tab = "", state = "destroyed", ...view } = {}) {
  const api = fakeApi({
    get: vi.fn(async () => sandboxView({ state, ...view })),
    snapshots,
  });
  renderSandboxes(<SandboxDetailPage />, {
    api,
    route: `/dashboard/sandboxes/${ID}${tab}`,
  });
  return api;
}
const place = () => screen.getByTestId("location").textContent;

describe("a deleted sandbox whose snapshots are still stored", () => {
  it("says so, and leads to them", async () => {
    open(vi.fn(async () => [snapshot(1), snapshot(2)]));
    expect(await screen.findByTestId("sandbox-left")).toHaveTextContent(
      "2 snapshots of its files are still stored, at the latest until this record goes. To remove those files now, delete what is under Snapshots.",
    );
    fireEvent.click(screen.getByTestId("tab-snapshots"));
    expect(await screen.findAllByTestId("snapshot-row")).toHaveLength(2);
    expect(screen.getAllByTestId("snapshot-restore")[0]).toBeEnabled();
    expect(screen.getAllByTestId("snapshot-delete")[0]).toBeEnabled();
  });

  it("opens them from their own address", async () => {
    open(
      vi.fn(async () => [snapshot(1)]),
      { tab: "/snapshots" },
    );
    expect(await screen.findAllByTestId("snapshot-row")).toHaveLength(1);
    expect(screen.getByTestId("sandbox-left")).toHaveTextContent(
      "1 snapshot of its files is still stored",
    );
    expect(place()).toBe(`/dashboard/sandboxes/${ID}/snapshots`);
  });

  it.each([
    "Only the member who created this sandbox can change its state.",
    "A viewer can look at sandboxes, but not change them.",
  ])(
    "does not tell a reader to delete what they may not: %s",
    async (reason) => {
      open(
        vi.fn(async () => [snapshot(1)]),
        { actions: { operate: { available: false, reason } } },
      );
      const notice = await screen.findByTestId("sandbox-left");
      expect(notice).toHaveTextContent(
        `1 snapshot of its files is still stored, at the latest until this record goes. You can't restore or delete it. ${reason}`,
      );
      expect(notice).not.toHaveTextContent("To remove those files now");
      expect(screen.queryByTestId("sandbox-not-yours")).toBeNull();
    },
  );

  it.each([
    ["none are left", async () => []],
    [
      "they can't be read",
      async () => {
        throw new Error("no answer");
      },
    ],
  ])("leads to Activity as before when %s", async (_name, answer) => {
    open(vi.fn(answer), { tab: "/snapshots" });
    await waitFor(() =>
      expect(place()).toBe(`/dashboard/sandboxes/${ID}/activity`),
    );
    expect(screen.queryByTestId("tab-snapshots")).toBeNull();
    expect(screen.queryByTestId("sandbox-left")).toBeNull();
  });

  it("a sandbox that runs is not asked for them on its other tabs", async () => {
    const api = open(
      vi.fn(async () => [snapshot(1)]),
      { state: "active" },
    );
    await screen.findByTestId("sandbox-state");
    expect(screen.queryByTestId("sandbox-left")).toBeNull();
    expect(api.snapshots).not.toHaveBeenCalled();
  });
});
