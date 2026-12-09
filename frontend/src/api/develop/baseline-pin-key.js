// The mutation key of a dataset's baseline pin and unpin. The ci-summary
// block reads it to tag the newly pinned run before the dataset's runs are
// read again.
export const baselinePinKey = (datasetId) => [
  "develop",
  "dataset-baseline",
  datasetId,
];
