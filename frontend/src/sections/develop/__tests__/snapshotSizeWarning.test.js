import { describe, expect, it } from "vitest";
import {
  IMPORT_SNAPSHOT_WARN_BYTES,
  MAX_VERSION_SNAPSHOT_ROWS,
  getGridSnapshotWarning,
  getImportSnapshotWarning,
} from "../snapshotSizeWarning";

describe("snapshotSizeWarning", () => {
  it("stays silent below row and byte warning thresholds", () => {
    expect(getImportSnapshotWarning({ size: 1024 }, 100)).toBeNull();
    expect(getImportSnapshotWarning({ file: { size: 1024 } }, 100)).toBeNull();
    expect(getGridSnapshotWarning(500)).toBeNull();
    expect(getGridSnapshotWarning(MAX_VERSION_SNAPSHOT_ROWS)).toBeNull();
  });

  it("warns during import when row count exceeds the snapshot row limit", () => {
    const msg = getImportSnapshotWarning(
      { size: 1024 },
      MAX_VERSION_SNAPSHOT_ROWS + 1,
    );
    expect(msg).toBeTruthy();
    expect(msg).toMatch(/Snapshots support/i);
    expect(msg).toMatch(/version snapshot limit/i);
  });

  it("warns during import when file byte size exceeds the warning threshold", () => {
    const msg = getImportSnapshotWarning(
      { size: IMPORT_SNAPSHOT_WARN_BYTES + 1024 },
      50,
    );
    expect(msg).toBeTruthy();
    expect(msg).toMatch(/Snapshots support/i);
    expect(msg).toMatch(/MB/i);

    const wrappedMsg = getImportSnapshotWarning(
      { file: { size: IMPORT_SNAPSHOT_WARN_BYTES + 1024 } },
      null,
    );
    expect(wrappedMsg).toBe(msg);
  });

  it("warns in the data grid before edits are staged on large datasets", () => {
    const msg = getGridSnapshotWarning(MAX_VERSION_SNAPSHOT_ROWS + 500);
    expect(msg).toBeTruthy();
    expect(msg).toMatch(/Snapshots support/i);
    expect(msg).toMatch(/rows/i);
  });
});
