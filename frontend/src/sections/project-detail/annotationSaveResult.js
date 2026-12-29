// The add_annotations endpoints answer 200 even when some labels are not
// saved; those label ids come back in `result.failed_labels`.
export const getFailedAnnotationLabelIds = (response) => {
  const failed = response?.data?.result?.failed_labels;
  return Array.isArray(failed) ? failed.map((id) => String(id)) : [];
};

// Returns null when every label was saved, otherwise the snackbar message
// and variant to show instead of the success message.
export const getAnnotationSaveFailure = (response, labels = []) => {
  const failedIds = getFailedAnnotationLabelIds(response);
  if (failedIds.length === 0) return null;

  const saved = response?.data?.result?.success_labels;
  const partial = Array.isArray(saved) && saved.length > 0;
  const known = Array.isArray(labels) ? labels : [];
  const names = failedIds
    .map((id) => known.find((label) => String(label?.id) === id)?.name)
    .filter(Boolean);
  const subject =
    names.length === failedIds.length
      ? names.join(", ")
      : `${failedIds.length} label${failedIds.length === 1 ? "" : "s"}`;
  const message = `Could not save annotations for ${subject}`;

  return partial
    ? { variant: "warning", message: `Saved some annotations. ${message}` }
    : { variant: "error", message };
};
