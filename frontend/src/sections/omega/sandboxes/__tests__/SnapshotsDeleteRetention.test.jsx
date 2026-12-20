import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";

import SnapshotsTab, {
  selectSnapshotsToPrune,
} from "../detail/SnapshotsTab";
import { renderSandboxes, sandboxView } from "./helpers";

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
      <SnapshotsTab sandbox={sandboxView({ id: "sbx-1", name: "dev-box", state: "active" })} />,
      { api: { snapshots, deleteSnapshot } },
    );

    const delBtn = await screen.findByTestId("snapshot-delete");
    fireEvent.click(delBtn);

    const confirmBtn = await screen.findByTestId("snapshot-delete-confirm");
    fireEvent.click(confirmBtn);

    await waitFor(() => {
      expect(deleteSnapshot).toHaveBeenCalledWith("sbx-1", "snap-1");
    });
    await waitFor(() => {
      expect(snapshots.mock.calls.length).toBeGreaterThanOrEqual(2);
    });
  });

  it("requires explicit confirmation showing the count before bulk pruning", async () => {
    const snaps = [
      makeSnapshot("snap-newest", "2026-12-18T11:00:00Z"),
      makeSnapshot("snap-older", "2026-12-10T11:00:00Z"),
      makeSnapshot("snap-oldest", "2026-12-01T11:00:00Z"),
    ];
    const deleteSnapshot = vi.fn().mockResolvedValue({ deleted: true });
    const snapshots = vi.fn().mockResolvedValue(snaps);

    renderSandboxes(
      <SnapshotsTab sandbox={sandboxView({ id: "sbx-1", name: "dev-box", state: "active" })} />,
      { api: { snapshots, deleteSnapshot } },
    );

    await screen.findByTestId("snapshots-list");
    fireEvent.change(screen.getByTestId("snapshot-retention-keep"), {
      target: { value: "1" },
    });

    const applyBtn = screen.getByTestId("snapshot-retention-apply");
    expect(applyBtn).not.toBeDisabled();
    fireEvent.click(applyBtn);

    // Must open confirmation dialog first without calling deleteSnapshot yet.
    const dialog = await screen.findByTestId("snapshot-prune-dialog");
    expect(dialog).toHaveTextContent(/2 snapshots/i);
    expect(deleteSnapshot).not.toHaveBeenCalled();

    // Confirming executes the deletions and refetches.
    fireEvent.click(screen.getByTestId("snapshot-prune-confirm"));
    await waitFor(() => {
      expect(deleteSnapshot).toHaveBeenCalledTimes(2);
      expect(deleteSnapshot).toHaveBeenNthCalledWith(1, "sbx-1", "snap-older");
      expect(deleteSnapshot).toHaveBeenNthCalledWith(2, "sbx-1", "snap-oldest");
    });
  });

  it("always refetches snapshots when bulk prune fails partway", async () => {
    const snaps = [
      makeSnapshot("snap-newest", "2026-12-18T11:00:00Z"),
      makeSnapshot("snap-older", "2026-12-10T11:00:00Z"),
      makeSnapshot("snap-oldest", "2026-12-01T11:00:00Z"),
    ];
    const deleteSnapshot = vi
      .fn()
      .mockResolvedValueOnce({ deleted: true })
      .mockRejectedValueOnce(new Error("Upstream failure on second delete"));
    const snapshots = vi
      .fn()
      .mockResolvedValueOnce(snaps)
      .mockResolvedValue([snaps[0], snaps[2]]);

    renderSandboxes(
      <SnapshotsTab sandbox={sandboxView({ id: "sbx-1", name: "dev-box", state: "active" })} />,
      { api: { snapshots, deleteSnapshot } },
    );

    await screen.findByTestId("snapshots-list");
    fireEvent.change(screen.getByTestId("snapshot-retention-keep"), {
      target: { value: "1" },
    });
    fireEvent.click(screen.getByTestId("snapshot-retention-apply"));
    fireEvent.click(await screen.findByTestId("snapshot-prune-confirm"));

    await waitFor(() => {
      expect(screen.getByTestId("snapshot-prune-error")).toHaveTextContent(
        /Upstream failure on second delete/i,
      );
    });
    await waitFor(() => {
      expect(snapshots.mock.calls.length).toBeGreaterThanOrEqual(2);
    });
  });

  it("preserves the read-only guard for agent-run sandboxes without fetching or showing controls", () => {
    const snapshots = vi.fn().mockResolvedValue([]);
    renderSandboxes(
      <SnapshotsTab
        sandbox={sandboxView({
          id: "sbx-run",
          name: "run-box",
          readOnly: true,
          origin: "agent_run",
        })}
      />,
      { api: { snapshots } },
    );

    expect(screen.getByText("Snapshots belong to the run")).toBeInTheDocument();
    expect(screen.queryByTestId("snapshot-take")).toBeNull();
    expect(screen.queryByTestId("snapshot-retention-panel")).toBeNull();
    expect(screen.queryByTestId("snapshot-delete")).toBeNull();
    expect(snapshots).not.toHaveBeenCalled();
  });
});
