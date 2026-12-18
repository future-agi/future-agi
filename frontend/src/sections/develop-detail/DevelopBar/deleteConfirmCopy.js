import { fmtCount } from "src/sections/common/format/fmt";

/**
 * Delete confirm copy: title names the object, body states what else goes,
 * typed confirm only when experiments use the dataset.
 */
export function deleteConfirmCopy(items) {
  const list = items ?? [];
  const experiments = list.reduce(
    (n, d) => n + (Number(d.numberOfExperiments) || 0),
    0,
  );
  const versions = list.reduce(
    (n, d) => n + (Number(d.latest_version?.number) || 0),
    0,
  );
  const names = list.map((d) => d.name);
  const confirmLabel = list.length > 1 ? `Delete ${list.length}` : "Delete";
  if (experiments > 0) {
    return {
      title:
        list.length === 1
          ? `Can't delete "${list[0].name}"`
          : `Can't delete ${fmtCount(list.length, "dataset")}`,
      body: `${list.length === 1 ? "This dataset is" : "These datasets are"} used by ${fmtCount(experiments, "experiment")}. Delete ${experiments === 1 ? "that experiment" : "those experiments"} first, then delete the ${list.length === 1 ? "dataset" : "datasets"}.`,
      typedConfirm: undefined,
      confirmLabel,
      blocked: true,
      names,
    };
  }
  const title =
    list.length === 1
      ? `Delete "${list[0].name}"?`
      : `Delete ${fmtCount(list.length, "dataset")}?`;
  const body = versions
    ? `This also removes ${fmtCount(versions, "version")}.`
    : "This action cannot be undone.";
  return {
    title,
    body,
    typedConfirm: undefined,
    confirmLabel,
    blocked: false,
    names,
  };
}
