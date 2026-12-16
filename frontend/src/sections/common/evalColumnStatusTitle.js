// "Failed: 50 of 50 cells errored". The grid API sends the counts in the
// column metadata for an evaluation column whose run errored.
export const evalColumnStatusTitle = (label, metadata) => {
  const errorCount = metadata?.error_count;
  const cellCount = metadata?.cell_count;
  if (!Number.isFinite(errorCount) || !Number.isFinite(cellCount)) {
    return label;
  }
  return `${label}: ${errorCount} of ${cellCount} ${
    cellCount === 1 ? "cell" : "cells"
  } errored`;
};
