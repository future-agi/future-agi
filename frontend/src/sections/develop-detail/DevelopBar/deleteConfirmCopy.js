import { fmtCount } from "src/sections/common/format/fmt";
import { datasetDeleteDependencies } from "src/sections/develop/datasetList";

function joinList(parts) {
  if (parts.length <= 1) return parts[0] || "";
  if (parts.length === 2) return `${parts[0]} and ${parts[1]}`;
  return `${parts.slice(0, -1).join(", ")}, and ${parts[parts.length - 1]}`;
}

/**
 * Delete confirm copy for the dataset detail header: names the object,
 * identifies experiments, versions, leaderboards, and stored results, and
 * explains the impact plus export guidance.
 */
export function deleteConfirmCopy(items, options = {}) {
  const list = items ?? [];
  const dependencies = datasetDeleteDependencies(list, options);
  const { experiments, versions, leaderboards, results } = dependencies;
  const names = list.map((d) => d.name);
  const confirmLabel = list.length > 1 ? `Delete ${list.length}` : "Delete";
  const single = list.length === 1;
  const hasLeaderboardOrResults = leaderboards > 0 || results > 0;
  const downstreamParts = [
    leaderboards > 0 ? fmtCount(leaderboards, "leaderboard") : null,
    results > 0 ? fmtCount(results, "stored result") : null,
  ].filter(Boolean);
  const downstreamSentence = hasLeaderboardOrResults
    ? `Deleting ${single ? "this dataset" : "these datasets"} will stop ${joinList(downstreamParts)} from working. Export the ${single ? "dataset" : "datasets"} or results first to keep a backup.`
    : "";

  if (experiments > 0) {
    const baseBlocked = `${single ? "This dataset is" : "These datasets are"} used by ${fmtCount(experiments, "experiment")}. Delete ${experiments === 1 ? "that experiment" : "those experiments"} first, then delete the ${single ? "dataset" : "datasets"}.`;
    return {
      title: single
        ? `Can't delete "${list[0].name}"`
        : `Can't delete ${fmtCount(list.length, "dataset")}`,
      body: downstreamSentence
        ? `${baseBlocked} ${downstreamSentence}`
        : baseBlocked,
      typedConfirm: undefined,
      confirmLabel,
      blocked: true,
      names,
      dependencies,
      exportRecommended: true,
    };
  }
  const title = single
    ? `Delete "${list[0].name}"?`
    : `Delete ${fmtCount(list.length, "dataset")}?`;
  const removedParts = [
    versions > 0 ? fmtCount(versions, "version") : null,
    leaderboards > 0 ? fmtCount(leaderboards, "leaderboard") : null,
    results > 0 ? fmtCount(results, "stored result") : null,
  ].filter(Boolean);
  const body = hasLeaderboardOrResults
    ? `This also affects ${joinList(removedParts)}. Affected leaderboards and stored results will stop working. Export before deleting to keep a copy. This action cannot be undone.`
    : versions
      ? `This also removes ${fmtCount(versions, "version")}.`
      : "This action cannot be undone.";
  return {
    title,
    body,
    typedConfirm: undefined,
    confirmLabel,
    blocked: false,
    names,
    dependencies,
    exportRecommended: hasLeaderboardOrResults || versions > 0,
  };
}
