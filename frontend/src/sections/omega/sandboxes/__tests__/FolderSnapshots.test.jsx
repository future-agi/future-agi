import React from "react";
import { fireEvent, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import SnapshotsTab from "../detail/SnapshotsTab";
import { selectOldSnapshots } from "../lib/oldSnapshots";
import { whatTheyHold } from "../lib/snapshotWhat";
import { fakeApi, renderSandboxes, sandboxView } from "./helpers";
import { workspace } from "./session-mock";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));

const DAY = 24 * 60 * 60 * 1000;
const taken = (id, daysAgo, subpath) => ({
  id,
  sandboxId: "sbx_1",
  kind: "files",
  statement: "Files only.",
  createdAt: new Date(Date.now() - daysAgo * DAY).toISOString(),
  contentAddress: { artifactId: `a-${id}`, sha256: "ab".repeat(32) },
  ...(subpath ? { subpath } : {}),
});

describe("A snapshot of one folder", () => {
  it("names the folder in the list and before it is restored", async () => {
    const list = [
      taken("snap_data", 1, "data/raw"),
      { ...taken("snap_all", 2), name: "before-upgrade" },
    ];
    renderSandboxes(<SnapshotsTab sandbox={sandboxView()} />, {
      api: fakeApi({ snapshots: vi.fn(async () => list) }),
    });
    const [folder, whole] = await screen.findAllByTestId("snapshot-row");
    expect(folder).toHaveTextContent(/^Only \/workspace\/data\/raw · 1 d ago/);
    expect(whole).toHaveTextContent(
      /^before-upgrade · Files snapshot · 2 d ago/,
    );
    fireEvent.click(within(folder).getByTestId("snapshot-restore"));
    expect(screen.getByRole("dialog")).toHaveTextContent(
      "A restore of this snapshot gives back only /workspace/data/raw. A new sandbox starts with that and no other files,",
    );
    expect(screen.getByTestId("snapshot-timeline-spine")).toHaveTextContent(
      "Checkpoint 1 · only /workspace/data/raw",
    );
  });

  it("is named before it is deleted, alone or among others", async () => {
    const list = [
      taken("snap_d1", 1, "data"),
      taken("snap_d2", 2, "data"),
      taken("snap_a1", 3),
      taken("snap_a2", 4),
    ];
    renderSandboxes(<SnapshotsTab sandbox={sandboxView()} />, {
      api: fakeApi({ snapshots: vi.fn(async () => list) }),
    });
    const [folder] = await screen.findAllByTestId("snapshot-row");
    expect(screen.getByTestId("snapshot-retention-note")).toHaveTextContent(
      "The newest are counted for each folder by itself, and for those of everything.",
    );
    fireEvent.click(within(folder).getByTestId("snapshot-delete"));
    expect(screen.getByTestId("snapshot-delete-dialog")).toHaveTextContent(
      "Permanently delete snapshot snap_d1 of only /workspace/data? This cannot be undone.",
    );
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.change(screen.getByTestId("snapshot-retention-keep"), {
      target: { value: "1" },
    });
    fireEvent.click(screen.getByTestId("snapshot-retention-apply"));
    expect(
      await screen.findByTestId("snapshot-prune-dialog"),
    ).toHaveTextContent(
      "1 of everything and 1 of only /workspace/data. This can't be undone.",
    );
  });

  it("is told apart only where there is something to tell apart", () => {
    expect(whatTheyHold([])).toBe("");
    expect(whatTheyHold([taken("a", 1), taken("b", 2)])).toBe("");
    const many = ["a", "b", "c", "d", "e", "f"].map((path) =>
      taken(path, 1, path),
    );
    expect(whatTheyHold(many)).toBe(
      "1 of only /workspace/a, 1 of only /workspace/b, 1 of only /workspace/c, 1 of only /workspace/d and others of 2 more folders",
    );
  });

  it("is never kept in the place of one of everything", () => {
    const list = [
      taken("new-data", 1, "data"),
      taken("old-data", 2, "data"),
      taken("new-all", 3),
      taken("old-all", 4),
    ];
    const old = (numbers) => selectOldSnapshots(list, numbers).map((s) => s.id);
    expect(old({ olderThanDays: "", keepNewest: "1" })).toEqual([
      "old-data",
      "old-all",
    ]);
    expect(old({ olderThanDays: "3.5", keepNewest: "1" })).toEqual(["old-all"]);
  });
});
