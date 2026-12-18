import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";

import SnapshotsTab, {
  selectSnapshotsToPrune,
} from "../detail/SnapshotsTab";
import { renderSandboxes } from "./helpers";

function makeSnapshot(id, createdAt) {
  return {
    id,
    createdAt,
    mode: "filesystem",
    retentionDays: 14,
    statement: "Restores workspace files.",
    contentAddress: { sha256: `sha256-${id}`, artifactId: `art-${id}` },
  };
}

describe("SnapshotsTab delete and retention policy controls", () => {
  it("selectSnapshotsToPrune selects snapshots exceeding TTL or keep-last-N", () => {
    const now = Date.parse("2026-12-18T12:00:00Z");
    const snaps = [
      makeSnapshot("snap-new", "2026-12-18T11:00:00Z"),
      makeSnapshot("snap-mid", "2026-12-15T11:00:00Z"),
      makeSnapshot("snap-old", "2026-11-01T11:00:00Z"),
    ];
    expect(
      selectSnapshotsToPrune(snaps, { ttlDays: 7, keepLastN: "" }, now).map(
        (s) => s.id,
      ),
    ).toEqual(["snap-old"]);
    expect(
      selectSnapshotsToPrune(snaps, { ttlDays: "", keepLastN: 1 }, now).map(
        (s) => s.id,
      ),
    ).toEqual(["snap-mid", "snap-old"]);
    expect(
      selectSnapshotsToPrune(snaps, { ttlDays: "", keepLastN: "" }, now),
    ).toEqual([]);
  });

  it("deletes a snapshot via confirmation dialog and refetches", async () => {
    const snaps = [makeSnapshot("snap-1", "2026-12-18T10:00:00Z")];
    const deleteSnapshot = vi.fn().mockResolvedValue({ deleted: true });
    const snapshots = vi
      .fn()
      .mockResolvedValueOnce(snaps)
      .mockResolvedValue([]);

    renderSandboxes(
      <SnapshotsTab sandbox={{ id: "sbx-1", name: "dev-box", state: "active" }} />,
      { api: { snapshots, deleteSnapshot } },
    );

    const delBtn = await screen.findByTestId("snapshot-delete");
    fireEvent.click(delBtn);

    const confirmBtn = await screen.findByTestId("snapshot-delete-confirm");
    fireEvent.click(confirmBtn);

    await waitFor(() => {
      expect(deleteSnapshot).toHaveBeenCalledWith("sbx-1", "snap-1");
    });
  });

  it("prunes excess snapshots when keep-last-N retention policy is applied", async () => {
    const snaps = [
      makeSnapshot("snap-newest", "2026-12-18T11:00:00Z"),
      makeSnapshot("snap-older", "2026-12-10T11:00:00Z"),
    ];
    const deleteSnapshot = vi.fn().mockResolvedValue({ deleted: true });
    const snapshots = vi.fn().mockResolvedValue(snaps);

    renderSandboxes(
      <SnapshotsTab sandbox={{ id: "sbx-1", name: "dev-box", state: "active" }} />,
      { api: { snapshots, deleteSnapshot } },
    );

    await screen.findByTestId("snapshots-list");
    fireEvent.change(screen.getByTestId("snapshot-retention-keep"), {
      target: { value: "1" },
    });

    const applyBtn = screen.getByTestId("snapshot-retention-apply");
    expect(applyBtn).not.toBeDisabled();
    fireEvent.click(applyBtn);

    await waitFor(() => {
      expect(deleteSnapshot).toHaveBeenCalledTimes(1);
      expect(deleteSnapshot).toHaveBeenCalledWith("sbx-1", "snap-older");
    });
  });
});
