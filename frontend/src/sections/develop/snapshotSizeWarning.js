// Version snapshot limits aligned with backend dataset_version_save.py defaults
// (100,000 rows / 128 MiB snapshot JSON; 20+ MB CSV/JSON upload often expands 2-3x in JSON).
export const MAX_VERSION_SNAPSHOT_ROWS = 100_000;
export const MAX_VERSION_SNAPSHOT_BYTES = 128 * 1024 * 1024;
export const IMPORT_SNAPSHOT_WARN_BYTES = 20 * 1024 * 1024;

export function getImportSnapshotWarning(file, estimatedRows = null) {
  if (
    typeof estimatedRows === "number" &&
    estimatedRows > MAX_VERSION_SNAPSHOT_ROWS
  ) {
    return (
      `Snapshots support up to ${MAX_VERSION_SNAPSHOT_ROWS.toLocaleString()} rows. ` +
      `This file has about ${estimatedRows.toLocaleString()} rows, which exceeds the ` +
      "version snapshot limit. Rows can still be imported, but saving a dataset " +
      "version snapshot above this limit is not supported."
    );
  }
  const targetFile = file?.file ?? file;
  const size = typeof targetFile?.size === "number" ? targetFile.size : 0;
  if (size > IMPORT_SNAPSHOT_WARN_BYTES) {
    const mb = (size / (1024 * 1024)).toFixed(1);
    return (
      `Large file (${mb} MB). Snapshots support up to ${MAX_VERSION_SNAPSHOT_ROWS.toLocaleString()} rows ` +
      "or 128 MiB of serialized row data; larger datasets can be imported, " +
      "but cannot be saved as a single version snapshot."
    );
  }
  return null;
}

export function getGridSnapshotWarning(rowCount) {
  if (typeof rowCount === "number" && rowCount > MAX_VERSION_SNAPSHOT_ROWS) {
    return (
      `Snapshots support up to ${MAX_VERSION_SNAPSHOT_ROWS.toLocaleString()} rows. ` +
      `This dataset has ${rowCount.toLocaleString()} rows, above the ` +
      "version snapshot limit. Staged grid edits cannot be saved as a version " +
      "snapshot until the dataset is reduced below the limit."
    );
  }
  return null;
}
