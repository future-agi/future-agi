import React from "react";
import { fireEvent, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import SnapshotsTab from "../detail/SnapshotsTab";
import { selectOldSnapshots } from "../lib/oldSnapshots";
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
    const list = [taken("snap_data", 1, "data/raw"), taken("snap_all", 2)];
    renderSandboxes(<SnapshotsTab sandbox={sandboxView()} />, {
      api: fakeApi({ snapshots: vi.fn(async () => list) }),
    });
    const [folder, whole] = await screen.findAllByTestId("snapshot-row");
    expect(folder).toHaveTextContent(/^Only data\/raw · 1 d ago/);
    expect(whole).toHaveTextContent(/^Files snapshot · 2 d ago/);
    fireEvent.click(within(folder).getByTestId("snapshot-restore"));
    expect(screen.getByRole("dialog")).toHaveTextContent(
      "This snapshot holds only data/raw. A new sandbox starts with that and no other files,",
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
